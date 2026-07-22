#!/usr/bin/env python3
"""
═══════════════════════════════════════════════════════
  RS-VCP 텔레그램 봇 v2.0 (Minervini SEPA 완전판)
  핸드폰에서 티커를 보내면 분석 결과를 답장
═══════════════════════════════════════════════════════

  ★ PC에서 실행:  python rs_bot.py
  ★ 핸드폰에서 봇에게 메시지:
     005930  → 삼성전자 분석
     AAPL    → 애플 분석
     /help   → 도움말

  포함 기능:
    - IBD RS Rating (2×Q1+Q2+Q3+Q4)
    - 다단계 VCP 수축 (6주간 주별 변동폭)
    - Trend Template 완비 (MA200 상승, 52주 저점 +25%)
    - 포켓 피벗 (기관 매집 조기 감지)
    - 🔵 RS 라인 신고가 (블루칩 신호)
    - 거래량 종합분석
    - SEPA 체크리스트 (최대 12항목)
"""

import os, sys, re, time, warnings

_script_name = sys.argv[0] if sys.argv else ""
sys.argv = [_script_name]

import numpy as np
import pandas as pd
import logging
logging.getLogger("yfinance").setLevel(logging.CRITICAL)
import yfinance as yf
import requests

warnings.filterwarnings("ignore")

# ── 설정 ──
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "8786142707:AAHa0deovLW4WQkwvjX8Btgwt7ChtSec6eM")
CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID",   "7604423890")

RS_Q1=63; RS_Q2=126; RS_Q3=189; RS_Q4=252
RSI_P=14; VCP_P=5; VOL_P=50
MAX_RETRY=3; RETRY_WAIT=5

BM = {
    ".KS": ("KOSPI200","069500.KS"),
    ".KQ": ("KOSDAQ150","233740.KS"),
    "US":  ("S&P500","SPY"),
}

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
log = logging.getLogger("RS-BOT")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")


# ═══════════════════════════════════════════════════════
#  텔레그램 API
# ═══════════════════════════════════════════════════════
def tg_send(chat_id, text, parse_mode="HTML"):
    MAX_LEN = 4000
    parts = []
    while len(text) > MAX_LEN:
        cut = text.rfind("\n", 0, MAX_LEN)
        if cut == -1: cut = MAX_LEN
        parts.append(text[:cut]); text = text[cut:].lstrip("\n")
    parts.append(text)
    for part in parts:
        try:
            r = requests.post(f"{API}/sendMessage", json={
                "chat_id": chat_id, "text": part,
                "parse_mode": parse_mode, "disable_web_page_preview": True
            }, timeout=30)
            if r.status_code != 200:
                requests.post(f"{API}/sendMessage", json={
                    "chat_id": chat_id,
                    "text": re.sub(r"<[^>]+>", "", part),
                    "disable_web_page_preview": True
                }, timeout=30)
            time.sleep(0.5)
        except Exception as e:
            log.error(f"전송 오류: {e}")

def tg_get_updates(offset=None, timeout=30):
    try:
        params = {"timeout": timeout}
        if offset: params["offset"] = offset
        r = requests.get(f"{API}/getUpdates", params=params, timeout=timeout+10)
        if r.status_code == 200:
            return r.json().get("result", [])
    except Exception as e:
        log.warning(f"폴링 오류: {e}")
        time.sleep(5)
    return []


# ═══════════════════════════════════════════════════════
#  입력 검증
# ═══════════════════════════════════════════════════════
def validate(raw):
    t = raw.strip()
    if not t or len(t) > 12: return None
    blocked = ['/', '\\', '.py', '.exe', 'python', 'users', 'appdata']
    if any(x in t.lower() for x in blocked): return None
    if re.search(r'[&$@!#%^*(){}|<>?;:\'\"\\\[\]]', t): return None
    clean = t.upper().replace('.KS','').replace('.KQ','')
    if clean.isdigit():
        code = clean.zfill(6)
        if len(code) != 6: return None
        if '.KQ' in t.upper(): return code+'.KQ'
        return code+'.KS'
    if t.isdigit():
        code = t.zfill(6)
        return code+'.KS' if len(code)==6 else None
    up = t.upper()
    if re.match(r'^[A-Z][A-Z0-9.\-]{0,7}$', up): return up
    return None


# ═══════════════════════════════════════════════════════
#  yfinance 안전 호출
# ═══════════════════════════════════════════════════════
def get_hist(ticker, period="1y"):
    for i in range(1, MAX_RETRY+1):
        try:
            df = yf.Ticker(ticker).history(period=period, auto_adjust=True)
            if df is not None and not df.empty: return df
            if i < MAX_RETRY: time.sleep(RETRY_WAIT*i)
        except Exception as e:
            if 'rate' in str(e).lower() or 'limit' in str(e).lower():
                time.sleep(RETRY_WAIT*i*3)
            elif i < MAX_RETRY: time.sleep(RETRY_WAIT*i)
    return None

def get_info(ticker):
    try:
        info = yf.Ticker(ticker).info
        return info if isinstance(info, dict) else {}
    except: return {}


# ═══════════════════════════════════════════════════════
#  기술 지표
# ═══════════════════════════════════════════════════════
def pct(s, p):
    if len(s)<p+1: return np.nan
    return (s.iloc[-1]/s.iloc[-p-1]-1)*100

def rs_raw(s):
    q1=pct(s,RS_Q1)
    if np.isnan(q1): return np.nan
    v=[q1]; w=[2]
    for q in [RS_Q2,RS_Q3,RS_Q4]:
        x=pct(s,q)
        if not np.isnan(x): v.append(x); w.append(1)
    return np.average(v,weights=w)

def rsi(s,p=RSI_P):
    if len(s)<p+2: return np.nan
    d=s.diff().dropna()
    g=d.where(d>0,0.0); l=(-d.where(d<0,0.0))
    ag=g.iloc[:p].mean(); al=l.iloc[:p].mean()
    for vg,vl in zip(g.iloc[p:],l.iloc[p:]):
        ag=(ag*(p-1)+vg)/p; al=(al*(p-1)+vl)/p
    if al==0: return 100.0
    return round(100-100/(1+ag/al),1)

def vcp_tight(s,p=VCP_P):
    if len(s)<p: return np.nan
    r=s.iloc[-p:]; mn,mx=r.min(),r.max()
    if mn<=0 or pd.isna(mn): return np.nan
    return round((mx-mn)/mn*100,2)

def ma_check(s):
    if len(s)<200: return False,{}
    c=s.iloc[-1]
    m50=round(s.iloc[-50:].mean(),2); m150=round(s.iloc[-150:].mean(),2); m200=round(s.iloc[-200:].mean(),2)
    return bool(c>m50>m150>m200),{"MA50":m50,"MA150":m150,"MA200":m200}


# ═══════════════════════════════════════════════════════
#  ★ 다단계 VCP 수축
# ═══════════════════════════════════════════════════════
def detect_vcp_stages(s, weeks=6, min_stages=2):
    days_per_week = 5
    total_days = weeks * days_per_week
    if len(s) < total_days:
        weeks = len(s) // days_per_week
        if weeks < 3: return [], 0, False
    recent = s.iloc[-weeks * days_per_week:]
    weekly_ranges = []
    for w in range(weeks):
        start = w * days_per_week
        end = start + days_per_week
        wd = recent.iloc[start:end]
        if len(wd) < 3: continue
        mn, mx = wd.min(), wd.max()
        if mn > 0: weekly_ranges.append(round((mx-mn)/mn*100, 1))
    if len(weekly_ranges) < 3: return weekly_ranges, 0, False
    contractions = sum(1 for i in range(1,len(weekly_ranges)) if weekly_ranges[i] < weekly_ranges[i-1])
    return weekly_ranges, contractions, contractions >= min_stages


# ═══════════════════════════════════════════════════════
#  ★ Trend Template 추가 조건
# ═══════════════════════════════════════════════════════
def check_ma200_rising(s, lookback=22):
    if len(s) < 200 + lookback: return False
    ma_now = s.iloc[-200:].mean()
    ma_before = s.iloc[-(200+lookback):-lookback].mean()
    return ma_now > ma_before

def check_above_52w_low(s, min_pct=25):
    if len(s) < 50: return False, 0.0
    lo = s.min(); cur = s.iloc[-1]
    if lo <= 0: return False, 0.0
    pct_above = (cur-lo)/lo*100
    return pct_above >= min_pct, round(pct_above, 1)


# ═══════════════════════════════════════════════════════
#  ★ 포켓 피벗
# ═══════════════════════════════════════════════════════
def detect_pocket_pivot(cs, vs, lookback=10):
    if vs is None or len(vs)<lookback+2 or len(cs)<lookback+2: return False, 0.0
    vol=vs.dropna(); close=cs.dropna()
    if len(vol)<lookback+2 or len(close)<lookback+2: return False, 0.0
    if close.iloc[-1] <= close.iloc[-2]: return False, 0.0
    today_vol = vol.iloc[-1]
    rc = close.iloc[-(lookback+1):-1]; rv = vol.iloc[-(lookback+1):-1]
    pc = rc.diff()
    dv = rv[pc.values < 0]
    if len(dv)==0: return False, 0.0
    max_dv = dv.max()
    if today_vol > max_dv and max_dv > 0:
        return True, round(today_vol/max_dv, 2)
    return False, 0.0


# ═══════════════════════════════════════════════════════
#  ★ RS 라인 신고가 (블루칩 신호)
# ═══════════════════════════════════════════════════════
def detect_rs_line_new_high(stock_s, bm_s, lookback_pct=5):
    result = {
        "rs_new_high": False, "price_new_high": False,
        "is_blue_dot": False,
        "rs_pct_from_high": np.nan, "price_pct_from_high": np.nan,
        "rs_line_trend": "",
    }
    if bm_s is None or len(stock_s)<60 or len(bm_s)<60: return result
    common_idx = stock_s.index.intersection(bm_s.index)
    if len(common_idx)<60: return result
    sa = stock_s.loc[common_idx]; ba = bm_s.loc[common_idx]
    rs_line = (sa / ba).dropna()
    if len(rs_line)<60: return result

    rs_high=rs_line.max(); rs_cur=rs_line.iloc[-1]
    rs_pct_val=(rs_cur-rs_high)/rs_high*100 if rs_high>0 else -999
    pr_high=sa.max(); pr_cur=sa.iloc[-1]
    pr_pct_val=(pr_cur-pr_high)/pr_high*100 if pr_high>0 else -999

    result["rs_pct_from_high"]=round(rs_pct_val,1)
    result["price_pct_from_high"]=round(pr_pct_val,1)
    result["rs_new_high"] = rs_pct_val >= -lookback_pct
    result["price_new_high"] = pr_pct_val >= -lookback_pct
    result["is_blue_dot"] = result["rs_new_high"] and not result["price_new_high"]

    if len(rs_line)>=42:
        recent=rs_line.iloc[-21:].mean(); prev=rs_line.iloc[-42:-21].mean()
        if recent>prev*1.02: result["rs_line_trend"]="↑ 강세"
        elif recent<prev*0.98: result["rs_line_trend"]="↓ 약세"
        else: result["rs_line_trend"]="→ 횡보"
    return result


# ═══════════════════════════════════════════════════════
#  거래량 분석
# ═══════════════════════════════════════════════════════
def vol_analyze(cs, vs):
    r={"today":np.nan,"yesterday":np.nan,"chg":np.nan,"vs50":np.nan,
       "contraction":None,"ud":np.nan,"dry":False}
    if vs is None or len(vs)<10: return r
    v=vs.dropna(); c=cs.dropna()
    if len(v)<2: return r
    r["today"]=v.iloc[-1]; r["yesterday"]=v.iloc[-2]
    if r["yesterday"]>0: r["chg"]=round((r["today"]/r["yesterday"]-1)*100,1)
    if len(v)>=VOL_P:
        a=v.iloc[-VOL_P:].mean()
        if a>0: r["vs50"]=round(r["today"]/a*100,1)
    if len(v)>=25:
        r5=v.iloc[-5:].mean(); p20=v.iloc[-25:-5].mean()
        if p20>0: r["contraction"]=round(r5/p20,2)
    lb=min(50,len(c)-1,len(v)-1)
    if lb>=10:
        pc=c.iloc[-lb:].diff(); vr=v.iloc[-lb:]
        n=min(len(pc),len(vr)); pc=pc.iloc[-n:]; vr=vr.iloc[-n:]
        uv=vr[pc.values>0].sum(); dv=vr[pc.values<0].sum()
        if dv>0: r["ud"]=round(uv/dv,2)
    if len(v)>=VOL_P:
        a=v.iloc[-VOL_P:].mean()
        if a>0 and r["today"]<a*0.4: r["dry"]=True
    return r

def fv(v):
    if pd.isna(v) or v==0: return "N/A"
    if v>=1e9: return f"{v/1e9:.1f}B"
    elif v>=1e6: return f"{v/1e6:.1f}M"
    elif v>=1e3: return f"{v/1e3:.0f}K"
    return f"{v:.0f}"


# ═══════════════════════════════════════════════════════
#  ★ 분석 → 텔레그램 리포트
# ═══════════════════════════════════════════════════════
def analyze(ticker):
    bm_name, bm_tk = BM.get(".KS") if ".KS" in ticker else BM.get(".KQ") if ".KQ" in ticker else BM["US"]

    sdf = get_hist(ticker)
    if sdf is None or sdf.empty: return None
    time.sleep(2)
    bdf = get_hist(bm_tk)

    ss = sdf["Close"].dropna().ffill() if "Close" in sdf.columns else None
    vs = sdf["Volume"].dropna() if "Volume" in sdf.columns else None
    bs = bdf["Close"].dropna().ffill() if bdf is not None and "Close" in bdf.columns else None
    if ss is None or len(ss)<30: return None

    time.sleep(1)
    info = get_info(ticker)
    name = info.get("shortName") or info.get("longName") or ticker
    sector = info.get("sector") or info.get("industry") or "N/A"

    # ── 기본 지표 ──
    rs_v = rs_raw(ss)
    q1=pct(ss,RS_Q1); q2=pct(ss,RS_Q2); q3=pct(ss,RS_Q3); q4=pct(ss,RS_Q4)
    bm_rs = rs_raw(bs) if bs is not None and len(bs)>RS_Q1 else None
    rsi_v = rsi(ss); vcp_v = vcp_tight(ss)
    ma_ok, ma_v = ma_check(ss)
    price=ss.iloc[-1]; hi52=ss.max(); lo52=ss.min()
    phi=((price-hi52)/hi52*100) if hi52>0 else 0
    vd = vol_analyze(ss, vs)

    # ── 고급 지표 ──
    vcp_stages, vcp_cnt, is_vcp = detect_vcp_stages(ss)
    ma200_up = check_ma200_rising(ss)
    above_low, pct_above = check_above_52w_low(ss)
    pp_ok, pp_ratio = detect_pocket_pivot(ss, vs)
    rld = detect_rs_line_new_high(ss, bs)

    # ── SEPA 체크 ──
    checks = []
    checks.append(("✅" if ma_ok else "❌","Close > MA50 > MA150 > MA200"))
    checks.append(("✅" if ma200_up else "❌","200일 MA 상승 (1개월+)"))
    if above_low: checks.append(("✅",f"52주 저점 대비 +{pct_above:.0f}% (≥25%)"))
    else: checks.append(("❌",f"52주 저점 대비 +{pct_above:.0f}% (<25%)"))
    if phi>-25: checks.append(("✅",f"52주 고가 근처 ({phi:.1f}%)"))
    else: checks.append(("❌",f"52주 고가 {phi:.1f}%"))

    if not np.isnan(rs_v):
        if bm_rs and not np.isnan(bm_rs) and rs_v>bm_rs:
            checks.append(("✅",f"RS 벤치초과 ({rs_v:+.1f} vs {bm_rs:+.1f})"))
        elif rs_v>0: checks.append(("⚠️",f"RS 양수 ({rs_v:+.1f})"))
        else: checks.append(("❌",f"RS 약세 ({rs_v:+.1f})"))
    else: checks.append(("❌","RS 부족"))

    if not np.isnan(q1) and not np.isnan(q4):
        if q1>q4/4: checks.append(("✅",f"모멘텀가속 (Q1:{q1:+.1f}%)"))
        else: checks.append(("❌",f"모멘텀둔화 (Q1:{q1:+.1f}%)"))

    if not np.isnan(rsi_v) and 40<=rsi_v<=70: checks.append(("✅",f"RSI적정 ({rsi_v:.0f})"))
    elif not np.isnan(rsi_v) and rsi_v>70: checks.append(("⚠️",f"RSI과매수 ({rsi_v:.0f})"))
    else: checks.append(("❌","RSI이탈"))

    if is_vcp: checks.append(("✅",f"VCP {vcp_cnt}단계 수축"))
    elif not np.isnan(vcp_v) and vcp_v<5: checks.append(("⚠️",f"VCP 5일 수축 ({vcp_v:.1f}%), 다단계 미확인"))
    else: checks.append(("❌","VCP 수축 미확인"))

    if vd["contraction"] is not None:
        if vd["contraction"]<0.8: checks.append(("✅",f"거래량수축 ({vd['contraction']:.2f})"))
        else: checks.append(("❌",f"거래량미수축 ({vd['contraction']:.2f})"))

    if not np.isnan(vd["ud"]):
        if vd["ud"]>=1.0: checks.append(("✅",f"매집신호 ({vd['ud']:.2f})"))
        else: checks.append(("❌",f"매도우위 ({vd['ud']:.2f})"))

    if pp_ok: checks.append(("✅",f"🔔 포켓피벗! ({pp_ratio:.1f}배)"))

    if rld["is_blue_dot"]:
        checks.append(("✅",f"🔵 RS 블루칩! (RS 신고가, 주가 {rld['price_pct_from_high']:.1f}%)"))
    elif rld["rs_new_high"] and rld["price_new_high"]:
        checks.append(("✅","RS+주가 동시 신고가"))
    elif rld["rs_new_high"]:
        checks.append(("✅",f"RS라인 신고가 ({rld['rs_pct_from_high']:.1f}%)"))
    elif not np.isnan(rld["rs_pct_from_high"]):
        checks.append(("❌",f"RS라인 고가대비 {rld['rs_pct_from_high']:.1f}%"))

    passed = sum(1 for ic,_ in checks if ic=="✅")
    total = len(checks)

    # ── 텔레그램 리포트 ──
    L=[]
    L.append("━━━━━━━━━━━━━━━━━━━━━━━━")
    L.append(f"📊 <b>{name}</b>")
    L.append(f"티커: {ticker} | 섹터: {sector}")
    L.append("━━━━━━━━━━━━━━━━━━━━━━━━")
    L.append(f"현재가: <b>{price:,.2f}</b>")
    L.append(f"52주: {lo52:,.2f} ~ {hi52:,.2f} ({phi:+.1f}%)")
    L.append(f"저점대비: +{pct_above:.0f}%{'  ✅' if above_low else '  ❌(<25%)'}")
    L.append("")

    # RS
    L.append("<b>★ IBD RS</b>")
    if not np.isnan(rs_v):
        L.append(f"RS Raw: <b>{rs_v:+.2f}</b>")
        if bm_rs and not np.isnan(bm_rs): L.append(f"벤치({bm_name}): {bm_rs:+.2f} | 초과: {rs_v-bm_rs:+.2f}")
        qp=[]
        if not np.isnan(q1): qp.append(f"Q1:{q1:+.1f}%×2★")
        if not np.isnan(q2): qp.append(f"Q2:{q2:+.1f}%")
        if not np.isnan(q3): qp.append(f"Q3:{q3:+.1f}%")
        if not np.isnan(q4): qp.append(f"Q4:{q4:+.1f}%")
        if qp: L.append(" ".join(qp))

    # RS 라인
    if not np.isnan(rld["rs_pct_from_high"]):
        if rld["is_blue_dot"]:
            L.append(f"🔵 <b>블루칩 신호!</b> RS 신고가, 주가 {rld['price_pct_from_high']:.1f}%")
        elif rld["rs_new_high"]:
            L.append(f"RS라인: 신고가 근접 ({rld['rs_pct_from_high']:.1f}%) {rld['rs_line_trend']}")
        else:
            L.append(f"RS라인: 고가대비 {rld['rs_pct_from_high']:.1f}% {rld['rs_line_trend']}")
    L.append("")

    # 지표
    L.append("<b>★ 지표</b>")
    if not np.isnan(rsi_v): L.append(f"RSI: <b>{rsi_v:.1f}</b>{'  ⚠과매수' if rsi_v>=70 else ''}")
    if not np.isnan(vcp_v): L.append(f"VCP 5일: <b>{vcp_v:.2f}%</b>{'  🎯' if vcp_v<5 else ''}")
    if vcp_stages:
        icon="🎯" if is_vcp else "➖"
        L.append(f"VCP 다단계: {icon} {vcp_cnt}단계 수축")
        L.append(f"  주별: {' → '.join(f'{x:.0f}%' for x in vcp_stages[-6:])}")
    L.append(f"MA: {'✅정배열' if ma_ok else '➖역배열'} | 200MA: {'↑상승' if ma200_up else '↓'}")
    L.append("")

    # 거래량
    L.append("<b>★ 거래량</b>")
    L.append(f"오늘: {fv(vd['today'])} | 전일: {fv(vd['yesterday'])}")
    if not np.isnan(vd["chg"]):
        tag="📈급증" if vd["chg"]>50 else "↑" if vd["chg"]>0 else "↓"
        L.append(f"전일대비: {vd['chg']:+.1f}% {tag}")
    if not np.isnan(vd["vs50"]):
        L.append(f"50일대비: {vd['vs50']:.0f}%{'  🔥폭발!' if vd['vs50']>=150 else ''}")
    if vd["contraction"] is not None:
        cr=vd["contraction"]
        L.append(f"VCP거래량: {cr:.2f}{'  🎯매도소진' if cr<0.6 else '  수축중' if cr<0.8 else ''}")
    if not np.isnan(vd["ud"]):
        L.append(f"매집비율: {vd['ud']:.2f} ({'🟢매집' if vd['ud']>=1.5 else '매수우위' if vd['ud']>=1 else '매도우위'})")
    if vd["dry"]: L.append("⚡거래량고갈! 돌파임박?")
    if pp_ok: L.append(f"🔔 포켓피벗! (하락일 최대의 {pp_ratio:.1f}배)")
    L.append("")

    # SEPA
    L.append(f"<b>── SEPA ({total}항목) ──</b>")
    for ic,desc in checks: L.append(f"  {ic} {desc}")
    L.append(f"📋 충족: <b>{passed}/{total}</b>")
    if passed>=total-1: L.append("🌟 주도주 후보!")
    elif passed>=total*0.6: L.append("👀 관심 종목")
    elif passed>=3: L.append("🔍 모니터링")
    elif passed>=1: L.append("⏸️ 관망")
    else: L.append("🏃 도망가자!")

    return "\n".join(L)


# ═══════════════════════════════════════════════════════
#  메시지 처리
# ═══════════════════════════════════════════════════════
HELP_TEXT = """📊 <b>RS-VCP 봇 v2.0 (SEPA 완전판)</b>

<b>티커를 보내면 분석합니다:</b>
  005930 → 삼성전자
  AAPL → 애플
  005930 AAPL → 여러 종목

<b>명령어:</b>
  /help → 도움말
  /ping → 봇 상태

<b>분석 항목:</b>
  ★ IBD RS Rating (2×Q1+Q2+Q3+Q4)
  ★ 🔵 RS 라인 신고가 (블루칩 신호)
  ★ 다단계 VCP 수축 (6주간)
  ★ Trend Template 완비 (MA200↑, 저점+25%)
  ★ 🔔 포켓 피벗 (기관 매집)
  ★ 거래량 (전일대비, 매집비율, 수축)
  ★ SEPA 체크리스트 (최대 12항목)"""


def handle_message(chat_id, text):
    text = text.strip()
    if text.startswith("/help") or text.startswith("/start"):
        tg_send(chat_id, HELP_TEXT); return
    if text.startswith("/ping"):
        tg_send(chat_id, "🟢 봇 동작 중! (v2.0 SEPA 완전판)"); return
    if text.startswith("/"):
        tg_send(chat_id, "❓ /help 로 사용법 확인"); return

    tokens = [x.strip() for x in text.replace(","," ").split() if x.strip()]
    tickers = [validate(t) for t in tokens]
    tickers = [t for t in tickers if t]

    if not tickers:
        tg_send(chat_id, "⚠ 유효한 티커가 없습니다.\n예시: 005930, AAPL, TSLA")
        return

    for i, tk in enumerate(tickers):
        tg_send(chat_id, f"⏳ {tk} 분석 중...")
        log.info(f"분석: {tk} (chat {chat_id})")
        try:
            report = analyze(tk)
            if report:
                tg_send(chat_id, report)
                log.info(f"✅ {tk} 전송 완료")
            else:
                tg_send(chat_id, f"❌ {tk} 데이터 없음. 티커 확인해주세요.")
        except Exception as e:
            log.error(f"오류 {tk}: {e}")
            tg_send(chat_id, f"❌ {tk} 분석 오류: {e}")
        if i < len(tickers)-1:
            time.sleep(3)


# ═══════════════════════════════════════════════════════
#  메인 — Long Polling
# ═══════════════════════════════════════════════════════
def main():
    log.info("="*50)
    log.info("  📊 RS-VCP 텔레그램 봇 v2.0 (SEPA 완전판)")
    log.info("  🔵 RS 블루칩 + 🔔 포켓피벗 + 다단계VCP")
    log.info("="*50)

    if BOT_TOKEN in ("YOUR_BOT_TOKEN_HERE",""):
        log.error("❌ TELEGRAM_BOT_TOKEN 미설정!")
        log.error("   set TELEGRAM_BOT_TOKEN=your_token")
        log.error("   set TELEGRAM_CHAT_ID=your_chat_id")
        return

    try:
        r = requests.get(f"{API}/getMe", timeout=10)
        if r.status_code == 200:
            bot_name = r.json().get("result",{}).get("username","unknown")
            log.info(f"  봇: @{bot_name}")
            log.info(f"  핸드폰에서 @{bot_name} 에게 티커를 보내세요!")
        else:
            log.error(f"  봇 연결 실패: {r.text}"); return
    except Exception as e:
        log.error(f"  연결 오류: {e}"); return

    log.info("  대기 중... (Ctrl+C 종료)")
    offset = None

    while True:
        try:
            updates = tg_get_updates(offset=offset, timeout=30)
            for update in updates:
                offset = update["update_id"] + 1
                msg = update.get("message")
                if not msg: continue
                chat_id = msg["chat"]["id"]
                text = msg.get("text","")
                user = msg.get("from",{}).get("first_name","")
                if not text: continue
                log.info(f"📩 [{user}] {text}")
                if CHAT_ID not in ("YOUR_CHAT_ID_HERE",""):
                    if str(chat_id) != str(CHAT_ID):
                        tg_send(chat_id, "⚠ 권한 없음"); continue
                handle_message(chat_id, text)
        except KeyboardInterrupt:
            log.info("\n👋 봇 종료"); break
        except Exception as e:
            log.error(f"루프 오류: {e}"); time.sleep(5)


if __name__ == "__main__":
    main()
