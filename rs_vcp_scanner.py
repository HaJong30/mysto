#!/usr/bin/env python3
"""
=============================================================================
  한국/미국 통합 주도주 RS-VCP 스캐너 v3.2 (Minervini SEPA 완전판)
=============================================================================
  v3.2 수정 (미너비니 1원칙 반영):
    [FIX-7] MA 정배열을 Hard Filter로 격상
             Close > MA50 > MA150 > MA200 미충족 → 즉시 탈락
             (이전: 태그만 붙이고 통과 → 1원칙 위반이었음)
    [FIX-8] 🎯 이모지를 정배열+VCP 계단수축 동시 충족 시에만 표시
             (이전: VCP만 맞으면 정배열 아니어도 🎯 찍힘 → 모순)
    [FIX-9] 펀더멘털 엔진 기저효과(base effect) 오탐 수정
             - eps_ok OR rev_ok → AND로 전환 (매출 없이 EPS만으로 통과 불가)
             - Net Income → Diluted EPS 우선 사용 (자사주 매입 왜곡 완화)
             - 매출-EPS 성장률 괴리(%p), 전년 기저 이상치, 3년 EPS CAGR,
               가속/감속 추세를 계산해 pass/warn/block 3단계로 판정
             - CVS/TRV 케이스(매출 저성장+감속인데 EPS만 급등)를 잡기 위한
               복합조건 하드필터 + 단일신호 경고플래그 구조
             - 검증: fund_validation.py (CVS/TRV를 FP로 하드코딩, 임계값 튜닝용)
=============================================================================
"""

import os, sys, re, time, logging, warnings
from datetime import datetime
from zoneinfo import ZoneInfo
from io import StringIO

# ★ [FIX-6] sys.argv 초기화
_script_name = sys.argv[0] if sys.argv else ""
sys.argv = [_script_name]

import numpy as np
import pandas as pd

logging.getLogger("yfinance").setLevel(logging.CRITICAL)

import requests
import yfinance as yf

try:
    import FinanceDataReader as fdr
    HAS_FDR = True
except ImportError:
    HAS_FDR = False

warnings.filterwarnings("ignore")

# ═══════════════════════════════════════════════════════════════
#  설정
# ═══════════════════════════════════════════════════════════════
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "8786142707:AAHa0deovLW4WQkwvjX8Btgwt7ChtSec6eM")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID",   "7604423890")

CHUNK_SIZE  = 50
CHUNK_SLEEP = 2.0
TOP_N       = 30
SECTOR_MIN  = 2
RSI_PERIOD  = 14
DATA_PERIOD = "2y"

RS_Q1 = 63; RS_Q2 = 126; RS_Q3 = 189; RS_Q4 = 252

# Hard Filter 기준값
RS_SCORE_MIN       = 70
MA200_RISING_DAYS  = 100
LOW_52W_FACTOR     = 1.30
HIGH_52W_MAX_DIST  = -0.25

# VDU 파라미터
VDU_RECENT_DAYS   = 5
VDU_BASELINE_DAYS = 50
VDU_THRESHOLD     = 0.50

# VCP 계단 수축 최소 차이
VCP_MIN_GAP = 1.0  # ★ [FIX-3] 최소 1%p 차이 필요

# 펀더멘털 파라미터
FUND_MAX_TICKERS = 50
EPS_GROWTH_MIN   = 0.25
REV_GROWTH_MIN   = 0.20

# 펀더멘털 품질 엔진 (기저효과/괴리 탐지) — [FIX-9]
# ※ 아직 실증 검증 전 초기값. fund_validation.py로 케이스가 쌓이는 대로 튜닝할 것.
FUND_GAP_PP_HARD  = 45.0  # 매출-EPS 성장률 괴리(%p)가 이 이상 + 감속/이상치 동반 → 하드 차단
FUND_GAP_PP_WARN  = 20.0  # 이 이상이면 단독으로도 경고 플래그
BASE_ANOMALY_PCT  = 30.0  # 전년동기 값이 주변 분기 평균보다 이 이상(%) 낮으면 '기저 이상치'
TREND_EPSILON_PP  = 1.0   # 가속/감속 판정 시 노이즈 무시용 최소 차이(%p)

BENCHMARKS = {
    "KOSPI200": "069500.KS", "KOSDAQ150": "233740.KS",
    "SP500": "SPY", "NASDAQ100": "QQQ",
}
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("RS-VCP")

_fund_cache: dict = {}


# ═══════════════════════════════════════════════════════════════
#  컬럼 감지
# ═══════════════════════════════════════════════════════════════
def _detect_name_col(df):
    for t in ['Name','name','NAME','종목명','종목이름',
              'ISU_ABBRV','ISU_SRT_NM','ISU_NM','ISU_ENG_NM','KOR_ISIN_NM']:
        if t in df.columns: return t
    for c in df.columns:
        if any(kw in str(c).lower() for kw in ['name','종목명','isu_nm','isu_abbrv','abbrv']): return c
    best=None; best_r=0.0
    for c in df.columns:
        try:
            s=df[c].dropna().head(20).astype(str)
            if not len(s): continue
            r=sum(1 for v in s if re.search(r'[가-힣]',str(v)))/len(s)
            if r>best_r and r>=0.5: best_r=r; best=c
        except: continue
    return best

def _detect_code_col(df):
    for t in ['Code','code','CODE','종목코드','Symbol','symbol','Ticker','ticker','ISU_SRT_CD','ISU_CD']:
        if t in df.columns: return t
    for c in df.columns:
        if any(kw in str(c).lower() for kw in ['code','symbol','ticker','종목코드']): return c
    return df.columns[0] if len(df.columns)>0 else None

def _detect_sector_col(df):
    for t in ['Industry','industry','업종','업종명','산업','Sector','sector']:
        if t in df.columns: return t
    for c in df.columns:
        if any(kw in str(c).lower() for kw in ['industry','sector','업종','산업']): return c
    return None


# ═══════════════════════════════════════════════════════════════
#  코드 정규화 + 맵
# ═══════════════════════════════════════════════════════════════
def _digits(s): return re.sub(r"[^0-9]","",str(s).strip())

def _register(m, code_raw, val):
    if not val or val=="nan": return
    d=_digits(code_raw)
    if not d: return
    c6=d.zfill(6); st=d.lstrip("0") or "0"
    for k in [c6,st,f"{c6}.KS",f"{c6}.KQ",f"{st}.KS",f"{st}.KQ",str(code_raw).strip()]:
        m[k]=val

def _get(m, ticker):
    if ticker in m: return m[ticker]
    raw=ticker.replace(".KS","").replace(".KQ","")
    if raw in m: return m[raw]
    d=_digits(raw)
    if d:
        if d.zfill(6) in m: return m[d.zfill(6)]
        s=d.lstrip("0") or "0"
        if s in m: return m[s]
    return ""


# ═══════════════════════════════════════════════════════════════
#  텔레그램
# ═══════════════════════════════════════════════════════════════
def send_telegram(text, parse_mode="HTML"):
    MAX_LEN=4000
    url=f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    parts=[]
    while len(text)>MAX_LEN:
        cut=text.rfind("\n",0,MAX_LEN)
        if cut==-1: cut=MAX_LEN
        parts.append(text[:cut]); text=text[cut:].lstrip("\n")
    parts.append(text)
    for i,part in enumerate(parts):
        try:
            r=requests.post(url,json={"chat_id":TELEGRAM_CHAT_ID,"text":part,
                            "parse_mode":parse_mode,"disable_web_page_preview":True},timeout=30)
            if r.status_code!=200:
                requests.post(url,json={"chat_id":TELEGRAM_CHAT_ID,
                              "text":re.sub(r"<[^>]+>","",part),"disable_web_page_preview":True},timeout=30)
            if i<len(parts)-1: time.sleep(1.5)
        except Exception as e: log.error(f"텔레그램: {e}")


# ═══════════════════════════════════════════════════════════════
#  미국 티커 수집
# ═══════════════════════════════════════════════════════════════
def _fetch_wiki(url, match):
    try:
        s=requests.Session(); s.headers.update(HTTP_HEADERS)
        r=s.get(url,timeout=30); r.raise_for_status()
        tables=pd.read_html(StringIO(r.text))
        for t in tables:
            if match.lower() in " ".join(str(c).lower() for c in t.columns): return t
        return max(tables,key=len) if tables else None
    except Exception as e: log.warning(f"위키 실패: {e}"); return None

def _find_col_us(df,candidates):
    for c in df.columns:
        for kw in candidates:
            if kw in str(c).lower(): return c
    return None

def get_sp500_tickers():
    result={}
    df=_fetch_wiki("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies","symbol")
    if df is not None and len(df)>100:
        sym=_find_col_us(df,["symbol","ticker"]); sec=_find_col_us(df,["gics sector","sector"])
        if sym:
            for _,row in df.iterrows():
                try:
                    s=str(row[sym]).strip().replace(".","-")
                    sc=str(row[sec]).strip() if sec and pd.notna(row.get(sec)) else "N/A"
                    if s and s!="nan" and 1<=len(s)<=6: result[s]=sc
                except: pass
    if len(result)>100: log.info(f"  SP500 위키: {len(result)}개"); return result
    if HAS_FDR:
        try:
            df2=fdr.StockListing("S&P500"); sym=_find_col_us(df2,["symbol","ticker","code"]) or df2.columns[0]
            sec=_find_col_us(df2,["sector","industry"])
            for _,row in df2.iterrows():
                s=str(row[sym]).strip(); sc=str(row[sec]).strip() if sec and pd.notna(row.get(sec)) else "N/A"
                if s and s!="nan": result[s]=sc
            log.info(f"  SP500 FDR: {len(result)}개")
        except Exception as e: log.error(f"  SP500 FDR: {e}")
    return result

def get_nasdaq100_tickers():
    result={}
    df=_fetch_wiki("https://en.wikipedia.org/wiki/Nasdaq-100","ticker")
    if df is not None and len(df)>50:
        sym=_find_col_us(df,["ticker","symbol"]); sec=_find_col_us(df,["gics sector","sector","gics sub-industry"])
        if sym:
            for _,row in df.iterrows():
                try:
                    s=str(row[sym]).strip().replace(".","-")
                    sc=str(row[sec]).strip() if sec and pd.notna(row.get(sec)) else "N/A"
                    if s and s!="nan" and 1<=len(s)<=6: result[s]=sc
                except: pass
    if len(result)>50: log.info(f"  NQ100 위키: {len(result)}개"); return result
    if HAS_FDR:
        try:
            df2=fdr.StockListing("NASDAQ100"); sym=_find_col_us(df2,["symbol","ticker","code"]) or df2.columns[0]
            sec=_find_col_us(df2,["sector","industry"])
            for _,row in df2.iterrows():
                s=str(row[sym]).strip(); sc=str(row[sec]).strip() if sec and pd.notna(row.get(sec)) else "N/A"
                if s and s!="nan": result[s]=sc
            log.info(f"  NQ100 FDR: {len(result)}개")
        except Exception as e: log.error(f"  NQ100 FDR: {e}")
    return result

def enrich_us_sectors(m, max_n=40):
    missing=[t for t,s in m.items() if s in ("N/A","nan","",None)][:max_n]
    for sym in missing:
        try:
            sec=yf.Ticker(sym).info.get("sector","")
            if sec: m[sym]=sec
        except: pass
        time.sleep(0.3)
    return m


# ═══════════════════════════════════════════════════════════════
#  한국 티커 + 종목명/섹터
# ═══════════════════════════════════════════════════════════════
def get_kr_all():
    nm={}; sm={}; kp=[]; kq=[]
    if not HAS_FDR: return kp,kq,nm,sm
    for src in ["KRX-DESC","KRX","KOSPI","KOSDAQ"]:
        try:
            df=fdr.StockListing(src)
            if df is None or df.empty: continue
            cc=_detect_code_col(df); nc=_detect_name_col(df); sc=_detect_sector_col(df)
            if not cc: continue
            for _,row in df.iterrows():
                try:
                    code=str(row[cc]).strip()
                    if not code or code=="nan": continue
                    if nc:
                        v=row.get(nc)
                        if pd.notna(v):
                            n=str(v).strip()
                            if n and n!="nan" and len(n)>=2: _register(nm,code,n)
                    if sc:
                        v=row.get(sc)
                        if pd.notna(v):
                            s=str(v).strip()
                            if s and s!="nan": _register(sm,code,s)
                except: continue
        except: continue
    for market,suffix,limit in [("KOSPI",".KS",200),("KOSDAQ",".KQ",150)]:
        try:
            df=fdr.StockListing(market)
            if df is None or df.empty: continue
            cc=_detect_code_col(df); nc=_detect_name_col(df)
            if not cc: continue
            tickers=[]
            for _,row in df.iterrows():
                try:
                    code=str(row[cc]).strip()
                    if not code or code=="nan" or len(code)!=6: continue
                    tickers.append(f"{code}{suffix}")
                    if nc:
                        v=row.get(nc)
                        if pd.notna(v):
                            n=str(v).strip()
                            if n and n!="nan" and len(n)>=2: _register(nm,code,n)
                except: continue
            tickers=tickers[:limit]
            if market=="KOSPI": kp=tickers
            else: kq=tickers
            log.info(f"  [{market}] {len(tickers)}개")
        except: continue
    log.info(f"  name={len(nm)}, sector={len(sm)}")
    return kp,kq,nm,sm


# ═══════════════════════════════════════════════════════════════
#  가격 + 거래량 다운로드
# ═══════════════════════════════════════════════════════════════
def _build_reverse_map(orig, yf_cols):
    rev={}
    for col in yf_cols:
        cs=str(col)
        if cs in orig: rev[cs]=cs; continue
        cd=_digits(cs).lstrip("0") or "0"
        for o in orig:
            od=_digits(o).lstrip("0") or "0"
            if cd==od: rev[cs]=o; break
    return rev

def _extract_field(data, chunk, field):
    """
    ★ [FIX-2] MultiIndex/flat DataFrame에서 특정 필드를 안전하게 추출.
    """
    try:
        if isinstance(data.columns, pd.MultiIndex):
            for lv in range(data.columns.nlevels):
                if field in data.columns.get_level_values(lv):
                    extracted = data.xs(field, axis=1, level=lv)
                    if isinstance(extracted, pd.Series):
                        extracted = extracted.to_frame(name=chunk[0])
                    return extracted
        else:
            # flat 컬럼 — 단일 종목일 때만 처리
            if field in data.columns and len(chunk) == 1:
                df_out = data[[field]].copy()
                df_out.columns = [chunk[0]]
                return df_out
    except Exception:
        pass
    return None


def download_prices(tickers, period=DATA_PERIOD):
    """
    Close + Volume 동시 다운로드.
    Returns: (close_df, volume_df)
    """
    all_close  = pd.DataFrame()
    all_volume = pd.DataFrame()

    for i in range(0, len(tickers), CHUNK_SIZE):
        chunk = tickers[i:i+CHUNK_SIZE]
        for attempt in range(1, 4):
            try:
                log.info(f"    청크{i//CHUNK_SIZE+1}: {i+1}~{i+len(chunk)}/{len(tickers)}")
                data = yf.download(
                    " ".join(chunk), period=period,
                    progress=False, threads=True,
                    group_by="ticker", auto_adjust=True
                )
                if data.empty: break

                close_df = _extract_field(data, chunk, "Close")
                vol_df   = _extract_field(data, chunk, "Volume")

                if close_df is not None and not close_df.empty:
                    all_close = pd.concat([all_close, close_df], axis=1)
                if vol_df is not None and not vol_df.empty:
                    all_volume = pd.concat([all_volume, vol_df], axis=1)
                break
            except Exception:
                if attempt < 3: time.sleep(CHUNK_SLEEP * 2)
        time.sleep(CHUNK_SLEEP)

    # ★ [FIX-1] ffill을 원본에 직접 적용
    if not all_close.empty:
        all_close = all_close.ffill().dropna(axis=1, how="all")
        all_close = all_close.loc[:, ~all_close.columns.duplicated()]
    if not all_volume.empty:
        all_volume = all_volume.ffill().dropna(axis=1, how="all")
        all_volume = all_volume.loc[:, ~all_volume.columns.duplicated()]

    # 역매핑
    rev = _build_reverse_map(tickers, list(all_close.columns))
    if rev:
        all_close = all_close.rename(columns=rev)
        vol_rev = {k: v for k, v in rev.items() if k in all_volume.columns}
        if vol_rev:
            all_volume = all_volume.rename(columns=vol_rev)

    log.info(f"    최종: {all_close.shape[1]}종목×{all_close.shape[0]}일 "
             f"(거래량: {all_volume.shape[1]}종목)")
    return all_close, all_volume


# ═══════════════════════════════════════════════════════════════
#  기술 지표
# ═══════════════════════════════════════════════════════════════
def calc_pct(s, period):
    if len(s)<period+1: return np.nan
    return (s.iloc[-1]/s.iloc[-period-1]-1)*100

def calc_rs_raw(s):
    q1=calc_pct(s,RS_Q1)
    if np.isnan(q1): return np.nan
    v=[q1]; w=[2]
    for q in [RS_Q2,RS_Q3,RS_Q4]:
        x=calc_pct(s,q)
        if not np.isnan(x): v.append(x); w.append(1)
    return np.average(v,weights=w)

def calc_rsi(s, p=RSI_PERIOD):
    if len(s)<p+2: return np.nan
    d=s.diff().dropna()
    g=d.where(d>0,0.0); l=(-d.where(d<0,0.0))
    ag=g.iloc[:p].mean(); al=l.iloc[:p].mean()
    for vg,vl in zip(g.iloc[p:],l.iloc[p:]):
        ag=(ag*(p-1)+vg)/p; al=(al*(p-1)+vl)/p
    if al==0: return 100.0
    return round(100-100/(1+ag/al),1)

def calc_vcp(s, period):
    if len(s)<period: return np.nan
    r=s.iloc[-period:]; mn,mx=r.min(),r.max()
    if mn<=0 or pd.isna(mn): return np.nan
    return round((mx-mn)/mn*100,2)

def check_ma_alignment(s):
    if len(s)<200: return False
    c=s.iloc[-1]
    return bool(c>s.iloc[-50:].mean()>s.iloc[-150:].mean()>s.iloc[-200:].mean())

def calc_52w_high_dist(s):
    if len(s)<50: return np.nan
    hi=s.max(); cur=s.iloc[-1]
    if hi<=0: return np.nan
    return round((cur-hi)/hi*100,1)


# ═══════════════════════════════════════════════════════════════
#  Hard Filters
# ═══════════════════════════════════════════════════════════════
def hf_52w_low(s):
    if len(s)<50: return False
    lo=s.min()
    if lo<=0: return False
    return s.iloc[-1] >= lo * LOW_52W_FACTOR

def hf_52w_high(s):
    if len(s)<50: return False
    hi=s.max()
    if hi<=0: return False
    return (s.iloc[-1]-hi)/hi >= HIGH_52W_MAX_DIST

def hf_ma200_rising(s):
    lookback=MA200_RISING_DAYS
    if len(s)<200+lookback: return False
    now=s.iloc[-200:].mean()
    before=s.iloc[-(200+lookback):-lookback].mean()
    return now > before


# ═══════════════════════════════════════════════════════════════
#  VCP 고도화
# ═══════════════════════════════════════════════════════════════
def check_vcp_contraction(vcp5, vcp10, vcp20):
    if any(v >= 99 or pd.isna(v) for v in [vcp5, vcp10, vcp20]):
        return False
    # [추가된 강력한 마크 미너비니 필터]
    if vcp20 > 35.0: return False  # 20일간 35% 이상 출렁인 투기 종목 컷
    if vcp5 < 0.5: return False    # 변동성이 아예 죽어버린 소외주 컷
    
    return (vcp20 > vcp10 + VCP_MIN_GAP) and (vcp10 > vcp5 + VCP_MIN_GAP)

def check_volume_dryup(vol_s):
    if vol_s is None or len(vol_s)<VDU_BASELINE_DAYS+VDU_RECENT_DAYS:
        return False
    recent_avg=vol_s.iloc[-VDU_RECENT_DAYS:].mean()
    baseline_avg=vol_s.iloc[-VDU_BASELINE_DAYS:].mean()
    if baseline_avg<=0: return False
    return (recent_avg/baseline_avg) <= VDU_THRESHOLD


# ═══════════════════════════════════════════════════════════════
#  펀더멘털 엔진 (미국 전용)
# ═══════════════════════════════════════════════════════════════
REV_KEYS = ["Total Revenue", "Revenue", "OperatingRevenue"]
EPS_KEYS = ["Diluted EPS", "Basic EPS"]
NI_KEYS  = ["Net Income", "Net Income Common Stockholders"]


def _row_from(df, keys):
    """financials 계열 DataFrame에서 후보 키 중 첫 매치되는 행을 반환 (내림차순=최근이 앞 가정)."""
    if df is None or df.empty:
        return None
    for k in keys:
        if k in df.index:
            row = df.loc[k].dropna()
            if len(row) > 0:
                return row
    return None


def _yoy_growth_series(row, max_points=4):
    """
    row: 최근이 index0인 시계열(분기).
    각 분기 시점 기준 YoY 성장률(%)을 최근순으로 최대 max_points개 반환.
    데이터가 부족하거나 분모가 0/NaN이면 그 지점에서 중단.
    """
    out = []
    n_possible = max(len(row) - 4, 0)
    for i in range(min(max_points, n_possible)):
        base = row.iloc[i + 4]
        cur = row.iloc[i]
        if pd.isna(base) or base == 0 or pd.isna(cur):
            break
        out.append((cur - base) / abs(base) * 100)
    return out


def _classify_trend(growths):
    """
    growths[0]=최근 분기 YoY%, growths[1]=직전 분기 YoY%, ...
    ★ [FIX-9] 가속/감속/횡보 판정 + 연속 감속 스텝 수(decel_streak) 반환.
    """
    if len(growths) < 2:
        return None, 0
    streak = 0
    for i in range(len(growths) - 1):
        if growths[i] < growths[i + 1] - TREND_EPSILON_PP:
            streak += 1
        else:
            break
    if streak >= 1:
        return "decelerating", streak
    if growths[0] > growths[1] + TREND_EPSILON_PP:
        return "accelerating", 0
    return "flat", 0


def _detect_base_anomaly(row):
    """
    ★ [FIX-9] YoY 비교의 분모로 쓰인 '전년 동기'(row.iloc[4])가
    그 "직전" 4개 분기 평균(row.iloc[5:9], 전년동기 자신은 제외) 대비
    비정상적으로 낮았는지 판정.
    (CVS/TRV처럼 손상차손·준비금 조정으로 기저가 눌린 경우를 잡기 위함)
    데이터 부족 시 None(판정불가).
    """
    if len(row) < 7:  # idx4(기준분기) + 최소 2개 이상의 baseline(idx5,6)
        return None
    baseline_window = row.iloc[5:9] if len(row) >= 9 else row.iloc[5:]
    if len(baseline_window) < 2:
        return None
    baseline_avg = baseline_window.mean()
    base_val = row.iloc[4]
    if pd.isna(baseline_avg) or baseline_avg == 0 or pd.isna(base_val):
        return None
    dev_pct = (base_val - baseline_avg) / abs(baseline_avg) * 100
    return dev_pct <= -BASE_ANOMALY_PCT


def _calc_eps_cagr_3y(tk_obj):
    """
    ★ [FIX-9] 연간 재무제표 기준 3년 EPS CAGR(%). 데이터 부족/부호반전(적자 포함) 시 None.
    단기 EPS 급등이 장기 추세와 배치되는지(CVS -24.8% 사례) 보조 확인용.
    """
    try:
        af = tk_obj.financials
        if af is None or af.empty:
            return None
        af = af.sort_index(axis=1, ascending=False)
        row = _row_from(af, EPS_KEYS)
        if row is None or len(row) < 4:
            return None
        recent, old = row.iloc[0], row.iloc[3]
        if pd.isna(recent) or pd.isna(old) or recent <= 0 or old <= 0:
            return None
        return round(((recent / old) ** (1 / 3) - 1) * 100, 1)
    except Exception:
        return None


def fetch_fundamental_quality(ticker):
    """
    ★ [FIX-9] 펀더멘털 품질 판정 (기저효과/괴리 오탐 방지).

    기존 fetch_fundamental_pass()의 "eps_ok OR rev_ok" 단순 통과 로직을 대체.
    반환 dict:
      verdict      : "pass" | "warn" | "block" | "unknown"
      rev_growth   : 최근 분기 매출 YoY(%)
      eps_growth   : 최근 분기 EPS(Diluted, 없으면 NI) YoY(%)
      gap_pp       : eps_growth - rev_growth (퍼센트포인트)
      base_anomaly : 전년 기저 이상치 여부 (bool|None)
      cagr_3y      : 3년 EPS CAGR(%) (float|None)
      rev_trend    : "accelerating"|"decelerating"|"flat"|None
      decel_streak : 매출 성장률 연속 감속 스텝 수
      reason       : 판정 근거 태그
    """
    if ticker in _fund_cache:
        return _fund_cache[ticker]

    out = {
        "verdict": "unknown", "rev_growth": None, "eps_growth": None,
        "gap_pp": None, "base_anomaly": None, "cagr_3y": None,
        "rev_trend": None, "eps_trend": None, "decel_streak": 0,
        "reason": "",
    }
    try:
        tk_obj = yf.Ticker(ticker)
        qf = tk_obj.quarterly_financials
        if qf is None or qf.empty:
            out["reason"] = "no_data"
            _fund_cache[ticker] = out
            return out
        qf = qf.sort_index(axis=1, ascending=False)  # ★ [FIX-4] 날짜 기준 내림차순 (최신이 앞)

        rev_row = _row_from(qf, REV_KEYS)
        eps_row = _row_from(qf, EPS_KEYS)
        ni_row = _row_from(qf, NI_KEYS)
        eps_source_row = eps_row if eps_row is not None else ni_row  # Diluted EPS 우선, 없으면 NI 폴백

        if rev_row is None or eps_source_row is None or len(rev_row) < 5 or len(eps_source_row) < 5:
            out["reason"] = "insufficient_quarters"
            _fund_cache[ticker] = out
            return out

        rev_growths = _yoy_growth_series(rev_row)
        eps_growths = _yoy_growth_series(eps_source_row)
        if not rev_growths or not eps_growths:
            out["reason"] = "growth_calc_fail"
            _fund_cache[ticker] = out
            return out

        rev_growth0 = rev_growths[0]
        eps_growth0 = eps_growths[0]
        gap_pp = eps_growth0 - rev_growth0

        rev_trend, rev_streak = _classify_trend(rev_growths)
        eps_trend, _ = _classify_trend(eps_growths)
        base_anomaly = _detect_base_anomaly(eps_source_row)
        cagr_3y = _calc_eps_cagr_3y(tk_obj)

        out.update({
            "rev_growth": round(rev_growth0, 1), "eps_growth": round(eps_growth0, 1),
            "gap_pp": round(gap_pp, 1), "base_anomaly": base_anomaly, "cagr_3y": cagr_3y,
            "rev_trend": rev_trend, "eps_trend": eps_trend, "decel_streak": rev_streak,
        })

        # ★ [FIX-9] OR → AND: 매출 없이 EPS만으로 통과 불가
        rev_ok = rev_growth0 >= REV_GROWTH_MIN * 100
        eps_ok = eps_growth0 >= EPS_GROWTH_MIN * 100

        if not (rev_ok and eps_ok):
            out["verdict"] = "block"
            out["reason"] = "base_growth_fail"
        else:
            decel = (rev_trend == "decelerating")
            anomaly = bool(base_anomaly)
            # 복합조건만 하드 차단: 괴리가 크면서 감속/이상치 중 하나라도 동반될 때만
            if gap_pp >= FUND_GAP_PP_HARD and (decel or anomaly):
                out["verdict"] = "block"
                out["reason"] = "gap_confirmed_by_decel_or_anomaly"
            elif (gap_pp >= FUND_GAP_PP_WARN) or decel or anomaly or (cagr_3y is not None and cagr_3y < 0):
                out["verdict"] = "warn"
                out["reason"] = "gap_or_decel_or_anomaly_single_signal"
            else:
                out["verdict"] = "pass"
                out["reason"] = "clean"

        _fund_cache[ticker] = out
        return out

    except Exception as e:
        out["reason"] = f"error:{e}"
        _fund_cache[ticker] = out
        return out


def apply_fundamental_filter(results, is_us):
    if not is_us:
        for r in results: r["fund_ok"] = None
        return results

    log.info(f"  📊 펀더멘털 체크 (상위 {min(len(results), FUND_MAX_TICKERS)}개)...")
    filtered = []
    checked = 0
    dropped = 0
    warned = 0

    for r in results:
        if checked >= FUND_MAX_TICKERS:
            r["fund_ok"] = None
            filtered.append(r)
            continue

        q = fetch_fundamental_quality(r["ticker"])
        checked += 1
        time.sleep(0.25)

        verdict = q["verdict"]
        r["fund_ok"] = verdict if verdict != "unknown" else None
        r["fund_gap_pp"] = q["gap_pp"]
        r["fund_cagr3y"] = q["cagr_3y"]
        r["fund_rev_trend"] = q["rev_trend"]
        r["fund_decel_streak"] = q["decel_streak"]

        if verdict == "block":
            dropped += 1
            log.info(f"    ✗ 펀더멘털 탈락: {r['ticker']} "
                     f"({q['reason']}, gap={q['gap_pp']}%p)")
        else:
            if verdict == "warn":
                warned += 1
                log.info(f"    ⚠ 펀더멘털 경고: {r['ticker']} "
                         f"(gap={q['gap_pp']}%p, 매출추세={q['rev_trend']}, "
                         f"연속감속={q['decel_streak']})")
            filtered.append(r)

    log.info(f"    펀더멘털: {checked}개 확인, {dropped}개 탈락, "
             f"{warned}개 경고(통과유지), {len(filtered)}개 최종통과")
    return filtered


# ═══════════════════════════════════════════════════════════════
#  시장 분석
# ═══════════════════════════════════════════════════════════════
def analyze_market(price_df, volume_df, name_map, sector_map,
                   market, is_kr=False, is_us=False):
    results = []
    if price_df.empty: return results, {}

    pairs = []
    for tk in price_df.columns:
        try:
            s = price_df[tk].dropna()
            if len(s) < RS_Q1 + 1: continue
            rs = calc_rs_raw(s)
            if np.isnan(rs): continue
            pairs.append((tk, rs, s))
        except: continue

    if not pairs: return results, {}
    all_raw = np.sort(np.array([x[1] for x in pairs]))

    total_candidates = len(pairs)
    cnt = {"rs": 0, "52low": 0, "52high": 0, "ma200": 0, "ma_align": 0}

    for tk, rs, s in pairs:
        try:
            pct_rank = np.searchsorted(all_raw, rs, side="right") / len(all_raw)
            score = int(np.clip(round(pct_rank * 100), 1, 99))

            if score < RS_SCORE_MIN:
                cnt["rs"] += 1; continue
            if not hf_52w_low(s):
                cnt["52low"] += 1; continue
            if not hf_52w_high(s):
                cnt["52high"] += 1; continue
            if not hf_ma200_rising(s):
                cnt["ma200"] += 1; continue

            # ★ HARD FILTER 5: 완벽한 정배열 (Close > MA50 > MA150 > MA200)
            # 미너비니 SEPA 1원칙 — 2단계 상승 국면이 아니면 쳐다보지 않는다
            ma_ok = check_ma_alignment(s)
            if not ma_ok:
                cnt["ma_align"] += 1; continue

            rsi_v = calc_rsi(s)
            vcp5  = calc_vcp(s, 5)
            vcp10 = calc_vcp(s, 10)
            vcp20 = calc_vcp(s, 20)
            hi_dist = calc_52w_high_dist(s)
            vcp_contract = check_vcp_contraction(vcp5, vcp10, vcp20)

            vol_s = (volume_df[tk].dropna()
                     if not volume_df.empty and tk in volume_df.columns
                     else None)
            vdu_ok = check_volume_dryup(vol_s)

            if is_kr:
                nm = _get(name_map, tk)
                if not nm:
                    d = _digits(tk); nm = d.zfill(6) if d else tk
            else:
                nm = tk

            sec = _get(sector_map, tk) if is_kr else sector_map.get(tk, "N/A")
            if not sec: sec = "N/A"

            results.append({
                "ticker": tk, "name": nm, "sector": sec,
                "rs_score": score, "rs_raw": round(rs, 2),
                "rsi": rsi_v if pd.notna(rsi_v) else 0.0,
                "vcp5": vcp5 if pd.notna(vcp5) else 99.9,
                "vcp10": vcp10 if pd.notna(vcp10) else 99.9,
                "vcp20": vcp20 if pd.notna(vcp20) else 99.9,
                "vcp_contracted": vcp_contract,
                "vdu_ok": vdu_ok,
                "ma_aligned": ma_ok,
                "ma200_rising": True,
                "hi_dist": hi_dist if pd.notna(hi_dist) else -99.9,
                "fund_ok": None,
                "fund_gap_pp": None, "fund_cagr3y": None,
                "fund_rev_trend": None, "fund_decel_streak": 0,
            })
        except: continue

    log.info(
        f"  [{market}] {total_candidates}개 중 Hard Filter 탈락 → "
        f"RS<70:{cnt['rs']} 52W저:{cnt['52low']} "
        f"52W고:{cnt['52high']} MA200방향:{cnt['ma200']} "
        f"MA정배열:{cnt['ma_align']} "
        f"→ 통과: {len(results)}개"
    )

    # ★ [FIX-5] 탈락 수 반환
    drop_stats = {
        "total": total_candidates,
        "rs": cnt["rs"], "52low": cnt["52low"],
        "52high": cnt["52high"], "ma200": cnt["ma200"],
        "ma_align": cnt["ma_align"],
        "passed": len(results),
        "fund_dropped": 0,
    }

    if is_us and results:
        before = len(results)
        results.sort(key=lambda x: x["rs_score"], reverse=True)
        results = apply_fundamental_filter(results, is_us=True)
        drop_stats["fund_dropped"] = before - len(results)

    if is_kr:
        named = sum(1 for r in results if not re.match(r'^\d+$', r["name"]))
        log.info(f"  [{market}] 최종 {len(results)}개 (이름: {named})")

    return results, drop_stats


# ═══════════════════════════════════════════════════════════════
#  yfinance 이름 폴백
# ═══════════════════════════════════════════════════════════════
def yf_name_fallback(results, name_map, max_n=50):
    targets=[r for r in results if re.match(r'^\d+$',r["name"]) or r["name"].startswith("0")]
    if not targets: return
    log.info(f"  yf 폴백: {min(len(targets),max_n)}개")
    for r in targets[:max_n]:
        try:
            info=yf.Ticker(r["ticker"]).info
            nm=info.get("shortName") or info.get("longName") or ""
            if nm: r["name"]=nm; _register(name_map,r["ticker"],nm)
        except: pass
        time.sleep(0.3)


# ═══════════════════════════════════════════════════════════════
#  섹터 요약
# ═══════════════════════════════════════════════════════════════
def summarize_sectors(results, top_n=10):
    sd={}
    for r in results:
        sec=r.get("sector","N/A")
        if sec and sec not in ("N/A","nan",""): sd.setdefault(sec,[]).append(r["rs_raw"])
    out=[{"sector":s,"avg":round(float(np.mean(v)),2),"count":len(v)}
         for s,v in sd.items() if len(v)>=SECTOR_MIN]
    out.sort(key=lambda x: x["avg"], reverse=True)
    return out[:top_n]


# ═══════════════════════════════════════════════════════════════
#  ★ [FIX-5] 리포트 — 탈락 통계 포함
# ═══════════════════════════════════════════════════════════════
def format_report(kospi, kosdaq, sp500, nasdaq,
                  kospi_stats, kosdaq_stats, sp_stats, nq_stats):
    kst=datetime.now(ZoneInfo("Asia/Seoul"))
    est=datetime.now(ZoneInfo("America/New_York"))
    L=[]
    L.append("━━━━━━━━━━━━━━━━━━━━━━━━")
    L.append("📊 <b>RS-VCP 주도주 스캐너 v3.2</b>")
    L.append("━━━━━━━━━━━━━━━━━━━━━━━━")
    L.append(f"🇰🇷 KST: {kst.strftime('%Y-%m-%d (%a) %H:%M')}")
    L.append(f"🇺🇸 EST: {est.strftime('%Y-%m-%d (%a) %H:%M')}")
    L.append("🔒 Hard: RS≥70 | 52W저+30% | 52W고-25% | MA200↑100일 | <b>MA정배열필수</b>")
    L.append("🇺🇸 미국: EPS/매출 YoY 성장 확인")
    L.append("")

    def render(results, title, stats, is_us=False):
        top=sorted(results, key=lambda x: x["rs_score"], reverse=True)[:TOP_N]
        L.append(f"{'─'*30}")
        L.append(f"<b>▶ {title} ({len(top)}개)</b>")

        # ★ [FIX-5] 필터링 통계
        if stats:
            total = stats.get("total", 0)
            passed = stats.get("passed", 0)
            dropped_total = total - passed
            L.append(f"  📋 {total}개 → Hard Filter → {passed}개 통과 ({dropped_total}개 탈락)")
            d = stats
            L.append(f"  └ RS:{d.get('rs',0)} 52W저:{d.get('52low',0)} "
                     f"52W고:{d.get('52high',0)} MA200↑:{d.get('ma200',0)} "
                     f"정배열:{d.get('ma_align',0)}")
            if is_us and stats.get("fund_dropped", 0) > 0:
                L.append(f"  📊 펀더멘털 탈락: {stats['fund_dropped']}개")

        L.append(f"{'─'*30}")
        if not top:
            L.append("  ⚠ 조건 충족 종목 없음"); L.append(""); return

        for i,r in enumerate(top,1):
            nm=r["name"][:14]+"…" if len(r["name"])>15 else r["name"]
            sec=r["sector"][:10]+"…" if len(r["sector"])>11 else r["sector"]
            if sec in ("N/A","nan",""): sec="N/A"

            vcp_detail=f"{r['vcp5']:.0f}/{r['vcp10']:.0f}/{r['vcp20']:.0f}"
            # ★ 정배열(ma_aligned)이고 VCP 계단수축까지 만족해야만 🎯 부여
            vcp_e="🎯" if (r["vcp_contracted"] and r["ma_aligned"]) else ""
            vdu_e="💧" if r["vdu_ok"] else ""
            ma_e="✅"  # Hard Filter 통과 = 항상 정배열

            gap_str=""
            if is_us:
                fv=r.get("fund_ok")
                if fv=="pass": fund_e="📈"
                elif fv=="warn":
                    fund_e="⚠️"
                    if r.get("fund_gap_pp") is not None:
                        gap_str=f" Δ{r['fund_gap_pp']:+.0f}%p"
                elif fv is None: fund_e="❓"
                else: fund_e=""  # "block"은 이미 리포트에서 제외된 상태
            else:
                fund_e=""

            hi_str=f"{r['hi_dist']:+.0f}%" if r["hi_dist"]>-99 else ""

            L.append(
                f"{i}. <b>{nm}</b> [{sec}] "
                f"(RS:{r['rs_score']}/RSI:{int(r['rsi'])}) "
                f"[V:{vcp_detail}][{hi_str}] "
                f"{vcp_e}{vdu_e}{ma_e}{fund_e}{gap_str}"
            )
        L.append("")

    render(kospi,  "🇰🇷 KOSPI 200",  kospi_stats)
    render(kosdaq, "🇰🇷 KOSDAQ 150", kosdaq_stats)
    render(sp500,  "🇺🇸 S&P 500",    sp_stats,  is_us=True)
    render(nasdaq, "🇺🇸 NASDAQ 100", nq_stats, is_us=True)

    # 범례
    L.append("━━━━━━━━━━━━━━━━━━━━━━━━")
    L.append("<b>범례</b>")
    L.append("(RS/RSI) [V:5일/10일/20일] [52주고가%]")
    L.append("🎯=정배열+VCP계단수축 💧=거래량고갈")
    L.append("✅=MA정배열(Hard Filter 통과 보증) 📈=펀더멘털OK "
              "⚠️=매출-EPS 괴리 경고(기저효과 의심, Δ=괴리%p) ❓=데이터없음")
    L.append("※ 표시 종목 전원: RS/52W/MA200↑/MA정배열 5중 필터 통과")
    L.append("")

    # 섹터
    for title,data in [("🇰🇷 한국 통합",kospi+kosdaq),("🇺🇸 미국 통합",sp500+nasdaq)]:
        sectors=summarize_sectors(data)
        L.append("━━━━━━━━━━━━━━━━━━━━━━━━")
        L.append(f"<b>🏭 섹터 RS ({title})</b>")
        L.append("━━━━━━━━━━━━━━━━━━━━━━━━")
        if sectors:
            for i,s in enumerate(sectors,1):
                sn=s["sector"][:14] if len(s["sector"])>14 else s["sector"]
                L.append(f"{i}. {sn} (RS:{s['avg']:+.1f}%, {s['count']}종목)")
        else: L.append("  ⚠ 데이터 부족")
        L.append("")

    L.append("━━━━━━━━━━━━━━━━━━━━━━━━")
    L.append(f"⏱ {datetime.now(ZoneInfo('Asia/Seoul')).strftime('%H:%M:%S')} KST")
    L.append("📈 RS-VCP Scanner v3.2 | SEPA Hard Filters Active")
    return "\n".join(L)


# ═══════════════════════════════════════════════════════════════
#  메인
# ═══════════════════════════════════════════════════════════════
def main():
    t0=time.time()
    log.info("="*62)
    log.info("  RS-VCP 스캐너 v3.1 — Minervini SEPA 완전판")
    log.info("  Hard: RS≥70 | 52W저+30% | 52W고-25% | MA200↑100일")
    log.info("  VCP계단수축 | VDU거래량고갈 | 펀더멘털(미국)")
    log.info("="*62)

    log.info("[1/5] 미국 티커...")
    sp={}; nq={}
    try: sp=get_sp500_tickers()
    except Exception as e: log.error(f"SP500: {e}")
    try: nq=get_nasdaq100_tickers()
    except Exception as e: log.error(f"NQ100: {e}")
    try: sp=enrich_us_sectors(sp)
    except: pass
    try: nq=enrich_us_sectors(nq)
    except: pass
    us_sec={**sp,**nq}

    log.info("[2/5] 한국 티커+종목명+섹터...")
    kospi_tk=[]; kosdaq_tk=[]; kr_name={}; kr_sec={}
    try: kospi_tk,kosdaq_tk,kr_name,kr_sec=get_kr_all()
    except Exception as e: log.error(f"한국: {e}")

    log.info("[3/5] 벤치마크...")
    bench={}
    for bn,bt in BENCHMARKS.items():
        try:
            raw=yf.download(bt,period=DATA_PERIOD,progress=False,auto_adjust=True)
            if raw.empty: continue
            cs=raw["Close"]
            if isinstance(cs,pd.DataFrame): cs=cs.iloc[:,0]
            bench[bn]=cs.ffill().dropna()
        except Exception as e: log.error(f"  {bn}: {e}")
        time.sleep(1)

    log.info("[4/5] 분석 (Hard Filter)...")
    kospi_r=[]; kosdaq_r=[]; sp_r=[]; nq_r=[]
    kospi_st={}; kosdaq_st={}; sp_st={}; nq_st={}

    if kospi_tk and "KOSPI200" in bench:
        log.info("  ── KOSPI 200 ──")
        try:
            p,v=download_prices(kospi_tk)
            kospi_r, kospi_st=analyze_market(p,v,kr_name,kr_sec,"KOSPI200",is_kr=True)
        except Exception as e: log.error(f"  KOSPI: {e}")

    if kosdaq_tk and "KOSDAQ150" in bench:
        log.info("  ── KOSDAQ 150 ──")
        try:
            p,v=download_prices(kosdaq_tk)
            kosdaq_r, kosdaq_st=analyze_market(p,v,kr_name,kr_sec,"KOSDAQ150",is_kr=True)
        except Exception as e: log.error(f"  KOSDAQ: {e}")

    if list(sp.keys()) and "SP500" in bench:
        log.info("  ── S&P 500 ──")
        try:
            p,v=download_prices(list(sp.keys()))
            sp_r, sp_st=analyze_market(p,v,{},us_sec,"SP500",is_us=True)
        except Exception as e: log.error(f"  SP500: {e}")

    if list(nq.keys()) and "NASDAQ100" in bench:
        log.info("  ── NASDAQ 100 ──")
        try:
            p,v=download_prices(list(nq.keys()))
            nq_r, nq_st=analyze_market(p,v,{},us_sec,"NASDAQ100",is_us=True)
        except Exception as e: log.error(f"  NQ100: {e}")

    kr_all=kospi_r+kosdaq_r
    unnamed=[r for r in kr_all if re.match(r'^\d+$',r["name"])]
    if unnamed:
        log.info(f"  ★ 미매핑 {len(unnamed)}개 → yf 폴백")
        yf_name_fallback(kr_all,kr_name)

    log.info("[5/5] 리포트...")
    try:
        report=format_report(
            kospi_r, kosdaq_r, sp_r, nq_r,
            kospi_st, kosdaq_st, sp_st, nq_st
        )
        print("\n"+"="*62)
        print(re.sub(r"<[^>]+>","",report))
        print("="*62)
        if TELEGRAM_BOT_TOKEN not in ("YOUR_BOT_TOKEN_HERE",""):
            send_telegram(report)
        else: log.warning("⚠ TELEGRAM_BOT_TOKEN 미설정")
    except Exception as e:
        log.error(f"리포트: {e}")
        import traceback; traceback.print_exc()

    log.info(f"총 소요: {round(time.time()-t0,1)}초")

if __name__=="__main__": main()