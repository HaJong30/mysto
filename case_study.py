#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
  과거 대시세 종목 연구 데이터베이스 (Minervini SEPA Case Study DB) v1.0
=============================================================================
목적
----
  과거 대시세(폭발적 상승) 종목을 입력하면, "대시세 시작 직전 시점(Pivot)"
  기준으로 SEPA/VCP 정량 지표를 자동 계산해 SQLite DB에 적재한다.
  정성 항목(촉매, 베이스 유형, 시장 국면, 이후 거동)은 직접 입력한다.

  rs_vcp_scanner_v3.py 의 계산 로직(RS 가중공식, VCP 계단식 수축,
  거래량 고갈(VDU), MA200 상승, 52주 고/저 필터)을 그대로 재사용한다.

핵심 개념: Pivot
----------------
  "대시세 시작일(start_date)" = 종목이 베이스를 뚫고 폭등을 시작한 날.
  Pivot = start_date 직전 마지막 거래일. 모든 정량 지표는 이 Pivot 시점
  까지의 데이터만 사용해 계산한다 (미래 데이터 누설 방지).

데이터 기간
----------
  RS_Q4(252일) + MA200(200일) + MA200 추세 lookback(100일) 을 만족하려면
  Pivot 기준 최소 300거래일(약 1.2년) 데이터가 필요하다. 이 스크립트는
  start_date 기준 과거 FETCH_BUFFER_DAYS(달력일)만큼 데이터를 추가로
  받아와 안전마진을 확보한다.

RS Score 안내
-------------
  IBD/Minervini의 진짜 RS Rating(1~99 percentile)은 전체 시장 종목과의
  비교가 필요해 개별 종목 분석에서는 계산할 수 없다. 대신 이 도구는
  "RS 초과강도(rs_excess)" = (종목의 가중 RS_raw) - (벤치마크의 가중 RS_raw)
  를 계산한다. 0보다 크면 벤치마크(시장)를 이긴 종목이라는 의미다.
  (벤치마크: 미국=^GSPC, 한국=KS11/코스피)

설치
----
  pip install yfinance FinanceDataReader pandas numpy

사용법
------
  # 1) 사례 추가 (정성 항목은 대화형으로 입력)
  python case_study_db.py add NVDA US 2023-01-03 2023-07-31

  # 2) 정성 항목 입력 없이 빠르게 정량값만 적재 (나중에 edit으로 보완)
  python case_study_db.py add 005930 KR 2020-04-01 2021-01-15 --no-prompt

  # 3) 목록 보기
  python case_study_db.py list

  # 4) 사례 상세 보기
  python case_study_db.py show 1

  # 5) 정성 항목 수정
  python case_study_db.py edit 1

  # 6) 사례 삭제
  python case_study_db.py delete 1

  # 7) 통계 요약 (평균 베이스 깊이, VCP 수축 비율, RS 선행 비율 등)
  python case_study_db.py stats

DB 파일: case_studies.db (현재 작업 디렉토리에 생성)
=============================================================================
"""

import os
import sys
import sqlite3
import argparse
import warnings
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

try:
    import yfinance as yf
except ImportError:
    yf = None

try:
    import FinanceDataReader as fdr
    HAS_FDR = True
except ImportError:
    HAS_FDR = False


# ═══════════════════════════════════════════════════════════════
#  설정 (rs_vcp_scanner_v3.py 기준값과 동일)
# ═══════════════════════════════════════════════════════════════
DB_PATH = "case_studies.db"

# RS 가중 공식: 2×Q1 + Q2 + Q3 + Q4 (가중평균)
RS_Q1, RS_Q2, RS_Q3, RS_Q4 = 63, 126, 189, 252

# VCP 계단식 수축: vcp20 > vcp10 + GAP > vcp5 + GAP*2
VCP_MIN_GAP = 1.0

# 거래량 고갈(Volume Dry-Up)
VDU_RECENT_DAYS = 5
VDU_BASELINE_DAYS = 50
VDU_THRESHOLD = 0.5     # 최근/기준 <= 0.5 → 메마름

# 52주 필터 기준 (참고용 출력)
LOW_52W_FACTOR = 1.30
HIGH_52W_MAX_DIST = -25.0  # %

# MA200 상승 판정 lookback (거래일)
MA200_RISING_LOOKBACK = 100

# 베이스(직전 고점→저점) 탐색 최대 거래일
BASE_SEARCH_LOOKBACK = 252

# RS 선행(price보다 RS가 먼저 신고가) 판정 윈도우
RS_LEAD_WINDOW = 60

# Pivot 이전 추가 확보할 달력일 (300거래일+ 확보 목적)
FETCH_BUFFER_DAYS = 600

US_BENCHMARK = "^GSPC"
KR_BENCHMARK = "KS11"


# ═══════════════════════════════════════════════════════════════
#  DB 스키마
# ═══════════════════════════════════════════════════════════════
# (컬럼명, sqlite 타입)
SCHEMA = [
    ("ticker", "TEXT"),
    ("name", "TEXT"),
    ("market", "TEXT"),
    ("start_date", "TEXT"),
    ("end_date", "TEXT"),
    ("pivot_date", "TEXT"),
    ("gain_pct", "REAL"),
    ("duration_days", "INTEGER"),
    # ── 정량: 베이스 구조 ──
    ("base_depth_pct", "REAL"),
    ("base_length_days", "INTEGER"),
    ("base_peak_date", "TEXT"),
    # ── 정량: VCP ──
    ("vcp5", "REAL"),
    ("vcp10", "REAL"),
    ("vcp20", "REAL"),
    ("vcp_contraction", "INTEGER"),
    ("volume_dryup", "INTEGER"),
    ("volume_pattern", "TEXT"),
    # ── 정량: RS ──
    ("rs_excess", "REAL"),
    ("rs_leading", "INTEGER"),
    # ── 정량: 52주 / MA ──
    ("pct_from_52w_high", "REAL"),
    ("pct_above_52w_low", "REAL"),
    ("ma200_rising", "INTEGER"),
    ("price_vs_ma200_pct", "REAL"),
    ("ma_aligned", "INTEGER"),
    ("stage", "TEXT"),
    # ── 정성 ──
    ("catalyst", "TEXT"),
    ("base_type", "TEXT"),
    ("market_regime", "TEXT"),
    ("post_behavior", "TEXT"),
    # ── 메타 ──
    ("created_at", "TEXT"),
]
COLUMNS = [c for c, _ in SCHEMA]


def init_db(conn):
    cols_sql = ",\n            ".join(f"{c} {t}" for c, t in SCHEMA)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS cases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            {cols_sql}
        )
    """)
    conn.commit()


def insert_case(conn, d):
    placeholders = ",".join(["?"] * len(COLUMNS))
    values = []
    for c in COLUMNS:
        v = d.get(c)
        if isinstance(v, bool):
            v = int(v)
        elif isinstance(v, (float, np.floating)) and np.isnan(v):
            v = None
        elif isinstance(v, (np.integer,)):
            v = int(v)
        elif isinstance(v, (np.floating,)):
            v = float(v)
        values.append(v)
    conn.execute(
        f"INSERT INTO cases ({','.join(COLUMNS)}) VALUES ({placeholders})",
        values,
    )
    conn.commit()


# ═══════════════════════════════════════════════════════════════
#  데이터 다운로드
# ═══════════════════════════════════════════════════════════════
def fetch_price_volume(ticker, market, start, end):
    """종목의 종가/거래량 시리즈(날짜 인덱스, 오름차순) 반환."""
    if market == "US":
        if yf is None:
            raise RuntimeError("yfinance가 설치되어 있지 않습니다. pip install yfinance")
        df = yf.Ticker(ticker).history(start=start, end=end)
        if df.empty:
            raise ValueError(f"{ticker}: 데이터를 가져오지 못했습니다.")
        df.index = pd.to_datetime(df.index).tz_localize(None)
        close, vol = df["Close"], df["Volume"]
    elif market == "KR":
        if not HAS_FDR:
            raise RuntimeError("FinanceDataReader가 설치되어 있지 않습니다. pip install FinanceDataReader")
        df = fdr.DataReader(ticker, start, end)
        if df.empty:
            raise ValueError(f"{ticker}: 데이터를 가져오지 못했습니다.")
        df.index = pd.to_datetime(df.index)
        close, vol = df["Close"], df["Volume"]
    else:
        raise ValueError("market은 'US' 또는 'KR'만 지원합니다.")
    return close.sort_index().dropna(), vol.sort_index()


def fetch_benchmark(market, start, end):
    """벤치마크 지수 종가 시리즈 반환 (미국=S&P500, 한국=코스피)."""
    if market == "US":
        if yf is None:
            raise RuntimeError("yfinance가 설치되어 있지 않습니다.")
        df = yf.Ticker(US_BENCHMARK).history(start=start, end=end)
        df.index = pd.to_datetime(df.index).tz_localize(None)
        return df["Close"].sort_index().dropna()
    else:
        if not HAS_FDR:
            raise RuntimeError("FinanceDataReader가 설치되어 있지 않습니다.")
        df = fdr.DataReader(KR_BENCHMARK, start, end)
        df.index = pd.to_datetime(df.index)
        return df["Close"].sort_index().dropna()


_KR_LISTING_CACHE = None


def fetch_name(ticker, market):
    """종목명 조회 (실패 시 ticker 그대로 반환)."""
    global _KR_LISTING_CACHE
    try:
        if market == "US":
            if yf is None:
                return ticker
            info = yf.Ticker(ticker).info
            return info.get("shortName") or info.get("longName") or ticker
        else:
            if not HAS_FDR:
                return ticker
            if _KR_LISTING_CACHE is None:
                _KR_LISTING_CACHE = fdr.StockListing("KRX")
            row = _KR_LISTING_CACHE[_KR_LISTING_CACHE["Code"] == ticker]
            if not row.empty:
                return row.iloc[0]["Name"]
    except Exception:
        pass
    return ticker


# ═══════════════════════════════════════════════════════════════
#  보조 계산 함수 (rs_vcp_scanner_v3.py 로직 재사용/확장)
# ═══════════════════════════════════════════════════════════════
def pct_change_n(s, n):
    """s의 마지막 값 기준, n거래일 전 대비 변화율(%)."""
    if len(s) <= n:
        return np.nan
    base = s.iloc[-1 - n]
    if pd.isna(base) or base == 0:
        return np.nan
    return (s.iloc[-1] - base) / base * 100


def calc_rs_raw(s):
    """미너비니 가중 RS_raw = (2×Q1 + Q2 + Q3 + Q4) 가중평균 (s 마지막 시점 기준)."""
    q1 = pct_change_n(s, RS_Q1)
    if np.isnan(q1):
        return np.nan
    vals, wts = [q1], [2]
    for q in (RS_Q2, RS_Q3, RS_Q4):
        v = pct_change_n(s, q)
        if not np.isnan(v):
            vals.append(v)
            wts.append(1)
    return float(np.average(vals, weights=wts))


def rolling_rs_raw(s):
    """RS_raw를 시리즈 전체에 대해 벡터화 계산 (RS 선행 판정용)."""
    q1 = s.pct_change(RS_Q1) * 100
    q2 = s.pct_change(RS_Q2) * 100
    q3 = s.pct_change(RS_Q3) * 100
    q4 = s.pct_change(RS_Q4) * 100
    return (2 * q1 + q2 + q3 + q4) / 5.0


def calc_vcp(s, period):
    if len(s) < period:
        return np.nan
    r = s.iloc[-period:]
    mn, mx = r.min(), r.max()
    if mn <= 0 or pd.isna(mn):
        return np.nan
    return round((mx - mn) / mn * 100, 2)


def check_vcp_contraction(vcp5, vcp10, vcp20):
    """계단식 수축: vcp20 > vcp10 + GAP > vcp5 + GAP*2."""
    vals = [vcp5, vcp10, vcp20]
    if any(pd.isna(v) for v in vals):
        return None
    return bool((vcp20 > vcp10 + VCP_MIN_GAP) and (vcp10 > vcp5 + VCP_MIN_GAP))


def check_volume_dryup(vol_s):
    if vol_s is None or len(vol_s) < VDU_BASELINE_DAYS + VDU_RECENT_DAYS:
        return None
    recent_avg = vol_s.iloc[-VDU_RECENT_DAYS:].mean()
    base_avg = vol_s.iloc[-VDU_BASELINE_DAYS:].mean()
    if base_avg <= 0 or pd.isna(base_avg):
        return None
    return bool((recent_avg / base_avg) <= VDU_THRESHOLD)


def classify_volume_pattern(vol_s):
    if vol_s is None or len(vol_s) < VDU_BASELINE_DAYS + VDU_RECENT_DAYS:
        return "N/A (데이터 부족)"
    recent = vol_s.iloc[-VDU_RECENT_DAYS:].mean()
    base = vol_s.iloc[-VDU_BASELINE_DAYS:].mean()
    if base <= 0 or pd.isna(base):
        return "N/A"
    ratio = recent / base
    if ratio <= VDU_THRESHOLD:
        return f"메마름(dry-up) recent/base={ratio:.2f}"
    elif ratio >= 1.3:
        return f"증가(increasing) recent/base={ratio:.2f}"
    else:
        return f"보통(neutral) recent/base={ratio:.2f}"


def calc_ma_metrics(s):
    """MA50/150/200, 정배열 여부, MA200 상승 여부, 가격-MA200 이격도(%)."""
    out = {
        "ma50": None, "ma150": None, "ma200": None,
        "ma_aligned": None, "ma200_rising": None,
        "price_vs_ma200_pct": None,
    }
    if len(s) < 200:
        return out
    c = s.iloc[-1]
    ma50 = s.iloc[-50:].mean()
    ma150 = s.iloc[-150:].mean()
    ma200 = s.iloc[-200:].mean()
    out["ma50"], out["ma150"], out["ma200"] = round(ma50, 2), round(ma150, 2), round(ma200, 2)
    out["ma_aligned"] = bool(c > ma50 > ma150 > ma200)
    out["price_vs_ma200_pct"] = round((c - ma200) / ma200 * 100, 2)
    if len(s) >= 200 + MA200_RISING_LOOKBACK:
        ma200_before = s.iloc[-(200 + MA200_RISING_LOOKBACK):-MA200_RISING_LOOKBACK].mean()
        out["ma200_rising"] = bool(ma200 > ma200_before)
    return out


def calc_52w_metrics(s):
    window = s.iloc[-252:] if len(s) >= 252 else s
    hi, lo, cur = window.max(), window.min(), s.iloc[-1]
    pct_from_high = round((cur - hi) / hi * 100, 2) if hi > 0 else None
    pct_above_low = round((cur - lo) / lo * 100, 2) if lo > 0 else None
    return {"pct_from_52w_high": pct_from_high, "pct_above_52w_low": pct_above_low}


def detect_base(s, lookback=BASE_SEARCH_LOOKBACK):
    """
    Pivot 직전 베이스(고점→저점) 탐지 (단순 휴리스틱).
      1) 최근 lookback 거래일 구간에서 최고가(peak) 탐색
      2) peak 이후 ~ Pivot 까지의 최저가(trough) 탐색
      3) depth = (peak-trough)/peak*100, length = peak~Pivot 거래일 수
    반환: (depth_pct, length_days, peak_date_str) — 계산 불가 시 (None,None,None)
    """
    if len(s) < 10:
        return None, None, None
    window = s.iloc[-lookback:] if len(s) > lookback else s
    peak_pos = int(np.argmax(window.values))
    peak_price = window.iloc[peak_pos]
    after_peak = window.iloc[peak_pos:]
    if len(after_peak) < 2 or peak_price <= 0:
        return None, None, None
    trough_price = after_peak.min()
    depth_pct = round((peak_price - trough_price) / peak_price * 100, 2)
    length_days = len(after_peak) - 1
    peak_date = window.index[peak_pos].strftime("%Y-%m-%d")
    return depth_pct, length_days, peak_date


def determine_stage(ma_metrics, pct_from_high):
    """Weinstein 스테이지 단순 판정."""
    ma200 = ma_metrics["ma200"]
    if ma200 is None:
        return "N/A (200일 데이터 부족)"
    ma50 = ma_metrics["ma50"]
    aligned = ma_metrics["ma_aligned"]
    ma200_rising = ma_metrics["ma200_rising"]
    price_vs_ma200 = ma_metrics["price_vs_ma200_pct"]

    if aligned and ma200_rising:
        return "Stage 2 (상승 국면)"
    if ma200_rising is False and price_vs_ma200 is not None and price_vs_ma200 < 0:
        return "Stage 4 (하락 국면)"
    if price_vs_ma200 is not None and price_vs_ma200 < 0:
        return "Stage 3 (천정/하락전환 가능)"
    if ma50 is not None and pct_from_high is not None and pct_from_high < -15:
        return "Stage 3 (천정/하락전환 가능)"
    return "Stage 1 (바닥/다지기 국면)"


def check_rs_leading(close_s, bench_close_s):
    """
    RS 선행 여부: 최근 RS_LEAD_WINDOW일 중 'RS 초과강도'는 신고치인데
    '주가'는 아직 신고가를 만들지 못한 상태인지 확인.
    데이터 부족 시 None.
    """
    if len(close_s) < RS_Q4 + RS_LEAD_WINDOW:
        return None
    bench_aligned = bench_close_s.reindex(close_s.index).ffill()
    stock_rs = rolling_rs_raw(close_s)
    bench_rs = rolling_rs_raw(bench_aligned)
    excess_rs = (stock_rs - bench_rs).dropna()
    if len(excess_rs) < RS_LEAD_WINDOW:
        return None
    window_rs = excess_rs.iloc[-RS_LEAD_WINDOW:]
    window_price = close_s.loc[window_rs.index]
    price_at_high = window_price.iloc[-1] >= window_price.max() * 0.999
    rs_at_high = window_rs.iloc[-1] >= window_rs.max() * 0.999
    return bool(rs_at_high and not price_at_high)


# ═══════════════════════════════════════════════════════════════
#  케이스 처리 (메인 파이프라인)
# ═══════════════════════════════════════════════════════════════
def process_case(ticker, market, start_date, end_date):
    start_dt = pd.to_datetime(start_date)
    end_dt = pd.to_datetime(end_date)
    if end_dt <= start_dt:
        raise ValueError("종료일은 시작일보다 이후여야 합니다.")

    fetch_start = (start_dt - timedelta(days=FETCH_BUFFER_DAYS)).strftime("%Y-%m-%d")
    fetch_end = (end_dt + timedelta(days=5)).strftime("%Y-%m-%d")

    close, vol = fetch_price_volume(ticker, market, fetch_start, fetch_end)

    # ── Pivot = 대시세 시작일 직전 마지막 거래일 ──
    before_start = close.index[close.index < start_dt]
    if len(before_start) == 0:
        raise ValueError("대시세 시작일 이전 데이터가 부족합니다. start_date를 더 뒤로 잡거나 데이터 범위를 확인하세요.")
    pivot_date = before_start[-1]
    close_asof = close.loc[:pivot_date]
    vol_asof = vol.loc[:pivot_date]

    if len(close_asof) < 300:
        print(f"  ⚠ 경고: Pivot 시점까지 데이터가 {len(close_asof)}거래일 뿐입니다. "
              f"(권장 300일 이상 — RS_Q4/MA200 계산이 부정확할 수 있음)")

    # ── 정량 지표 계산 ──
    vcp5 = calc_vcp(close_asof, 5)
    vcp10 = calc_vcp(close_asof, 10)
    vcp20 = calc_vcp(close_asof, 20)
    vcp_contraction = check_vcp_contraction(vcp5, vcp10, vcp20)
    volume_dryup = check_volume_dryup(vol_asof)
    volume_pattern = classify_volume_pattern(vol_asof)

    ma = calc_ma_metrics(close_asof)
    w52 = calc_52w_metrics(close_asof)
    base_depth, base_length, base_peak_date = detect_base(close_asof)
    stage = determine_stage(ma, w52["pct_from_52w_high"])

    rs_excess = np.nan
    rs_leading = None
    try:
        bench_close = fetch_benchmark(market, fetch_start, fetch_end)
        bench_asof = bench_close.loc[:pivot_date]
        stock_rs = calc_rs_raw(close_asof)
        bench_rs = calc_rs_raw(bench_asof)
        if not np.isnan(stock_rs) and not np.isnan(bench_rs):
            rs_excess = round(stock_rs - bench_rs, 2)
        rs_leading = check_rs_leading(close_asof, bench_asof)
    except Exception as e:
        print(f"  ⚠ 벤치마크 RS 계산 실패: {e}")

    # ── 대시세 수익률 / 기간 ──
    after_start = close.index[close.index >= start_dt]
    before_end = close.index[close.index <= end_dt]
    if len(after_start) == 0 or len(before_end) == 0:
        raise ValueError("시작일/종료일 범위에 데이터가 없습니다.")
    actual_start_date = after_start[0]
    actual_end_date = before_end[-1]
    start_price = close.loc[actual_start_date]
    end_price = close.loc[actual_end_date]
    gain_pct = round((end_price - start_price) / start_price * 100, 2)
    duration_days = (actual_end_date - actual_start_date).days

    name = fetch_name(ticker, market)

    return {
        "ticker": ticker, "name": name, "market": market,
        "start_date": actual_start_date.strftime("%Y-%m-%d"),
        "end_date": actual_end_date.strftime("%Y-%m-%d"),
        "pivot_date": pivot_date.strftime("%Y-%m-%d"),
        "gain_pct": gain_pct, "duration_days": duration_days,
        "base_depth_pct": base_depth, "base_length_days": base_length,
        "base_peak_date": base_peak_date,
        "vcp5": vcp5, "vcp10": vcp10, "vcp20": vcp20,
        "vcp_contraction": vcp_contraction, "volume_dryup": volume_dryup,
        "volume_pattern": volume_pattern,
        "rs_excess": rs_excess, "rs_leading": rs_leading,
        "pct_from_52w_high": w52["pct_from_52w_high"],
        "pct_above_52w_low": w52["pct_above_52w_low"],
        "ma200_rising": ma["ma200_rising"],
        "price_vs_ma200_pct": ma["price_vs_ma200_pct"],
        "ma_aligned": ma["ma_aligned"],
        "stage": stage,
    }


# ═══════════════════════════════════════════════════════════════
#  출력 헬퍼
# ═══════════════════════════════════════════════════════════════
def fmt(v, suffix=""):
    if v is None:
        return "N/A"
    if isinstance(v, float) and np.isnan(v):
        return "N/A"
    return f"{v}{suffix}"


def yn(v):
    if v is None:
        return "N/A"
    return "✅ Yes" if v else "❌ No"


def print_summary(d):
    W = 56
    print("\n  " + "═" * W)
    print(f"  {d['name']} ({d['ticker']}, {d['market']})")
    print("  " + "─" * W)
    print(f"  대시세 구간     : {d['start_date']} ~ {d['end_date']}  ({d['duration_days']}일)")
    print(f"  상승률          : {d['gain_pct']:+.1f}%")
    print(f"  분석 기준일(Pivot, 시작 직전 거래일): {d['pivot_date']}")
    print("  " + "─" * W)
    print(f"  베이스 깊이     : {fmt(d['base_depth_pct'], '%')}  (직전 고점일: {fmt(d['base_peak_date'])})")
    print(f"  베이스 길이     : {fmt(d['base_length_days'], '거래일')}")
    print(f"  VCP 5/10/20일   : {fmt(d['vcp5'])} / {fmt(d['vcp10'])} / {fmt(d['vcp20'])}")
    print(f"  VCP 계단식 수축 : {yn(d['vcp_contraction'])}")
    print(f"  거래량 패턴     : {d['volume_pattern']}")
    print(f"  거래량 메마름(VDU): {yn(d['volume_dryup'])}")
    print("  " + "─" * W)
    print(f"  RS 초과강도(벤치마크 대비, raw): {fmt(d['rs_excess'])}")
    print(f"  RS 선행(가격보다 RS가 먼저 신고가): {yn(d['rs_leading'])}")
    print(f"  52주 고가 대비  : {fmt(d['pct_from_52w_high'], '%')}")
    print(f"  52주 저가 대비  : {fmt(d['pct_above_52w_low'], '%')}")
    print(f"  MA200 상승      : {yn(d['ma200_rising'])}")
    print(f"  가격-MA200 이격 : {fmt(d['price_vs_ma200_pct'], '%')}")
    print(f"  추세 정배열(C>50>150>200): {yn(d['ma_aligned'])}")
    print(f"  스테이지        : {d['stage']}")
    print("  " + "═" * W)


# ═══════════════════════════════════════════════════════════════
#  CLI 명령어
# ═══════════════════════════════════════════════════════════════
def cmd_add(args):
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    market = args.market.upper()
    print(f"\n📊 {args.ticker} ({market}) 분석 중... ({args.start} ~ {args.end})")
    data = process_case(args.ticker, market, args.start, args.end)
    print_summary(data)

    if not args.no_prompt:
        print("\n  ── 정성 항목 입력 (Enter로 건너뛰기) ──")
        data["catalyst"] = input("  촉매 (실적 서프라이즈/신제품/신사업 등): ").strip()
        data["base_type"] = input("  베이스 유형 (VCP/컵앤핸들/플랫/더블바텀 등): ").strip()
        data["market_regime"] = input("  당시 시장 국면 메모 (지수 상태 등): ").strip()
        data["post_behavior"] = input("  이후 거동 (천정 패턴, 청산 시점 등): ").strip()
    else:
        for k in ("catalyst", "base_type", "market_regime", "post_behavior"):
            data[k] = ""

    data["created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    insert_case(conn, data)
    conn.close()
    print("\n  ✅ 저장 완료.")


def cmd_list(args):
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    rows = conn.execute("""
        SELECT id, ticker, name, market, start_date, end_date, gain_pct,
               base_depth_pct, vcp_contraction, volume_dryup, stage
        FROM cases ORDER BY id
    """).fetchall()
    conn.close()
    if not rows:
        print("저장된 사례가 없습니다. 'add' 명령으로 추가하세요.")
        return

    print(f"\n{'ID':>3}  {'티커':<8} {'종목명':<16} {'시장':<4} {'기간':<23} "
          f"{'상승률':>8} {'베이스깊이':>9} {'VCP':>4} {'VDU':>4}  스테이지")
    print("-" * 100)
    for r in rows:
        (cid, ticker, name, market, sd, ed, gain, depth, vcp_c, vdu, stage) = r
        period = f"{sd}~{ed}"
        gain_s = f"{gain:+.1f}%" if gain is not None else "N/A"
        depth_s = f"{depth:.1f}%" if depth is not None else "N/A"
        vcp_s = "Y" if vcp_c else ("N" if vcp_c is not None else "-")
        vdu_s = "Y" if vdu else ("N" if vdu is not None else "-")
        name = (name or "")[:16]
        print(f"{cid:>3}  {ticker:<8} {name:<16} {market:<4} {period:<23} "
              f"{gain_s:>8} {depth_s:>9} {vcp_s:>4} {vdu_s:>4}  {stage}")


def cmd_show(args):
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    row = conn.execute("SELECT * FROM cases WHERE id=?", (args.id,)).fetchone()
    if row is None:
        print(f"ID {args.id} 사례가 없습니다.")
        conn.close()
        return
    cols = [d[0] for d in conn.execute("SELECT * FROM cases LIMIT 0").description]
    conn.close()
    d = dict(zip(cols, row))
    print_summary(d)
    print("\n  ── 정성 항목 ──")
    print(f"  촉매        : {d['catalyst'] or '(미입력)'}")
    print(f"  베이스 유형 : {d['base_type'] or '(미입력)'}")
    print(f"  시장 국면   : {d['market_regime'] or '(미입력)'}")
    print(f"  이후 거동   : {d['post_behavior'] or '(미입력)'}")
    print(f"\n  등록일: {d['created_at']}")


def cmd_edit(args):
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    row = conn.execute("SELECT * FROM cases WHERE id=?", (args.id,)).fetchone()
    if row is None:
        print(f"ID {args.id} 사례가 없습니다.")
        conn.close()
        return
    cols = [c[0] for c in conn.execute("SELECT * FROM cases LIMIT 0").description]
    d = dict(zip(cols, row))
    print(f"\n{d['ticker']} ({d['name']}) — 정성 항목 수정 (Enter = 기존 값 유지)")
    for field, label in [("catalyst", "촉매"), ("base_type", "베이스 유형"),
                          ("market_regime", "시장 국면"), ("post_behavior", "이후 거동")]:
        cur = d.get(field) or ""
        new = input(f"  {label} [{cur}]: ").strip()
        if new:
            conn.execute(f"UPDATE cases SET {field}=? WHERE id=?", (new, args.id))
    conn.commit()
    conn.close()
    print("✅ 수정 완료.")


def cmd_delete(args):
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    cur = conn.execute("DELETE FROM cases WHERE id=?", (args.id,))
    conn.commit()
    conn.close()
    if cur.rowcount:
        print(f"✅ ID {args.id} 삭제 완료.")
    else:
        print(f"ID {args.id} 사례가 없습니다.")


def cmd_stats(args):
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    df = pd.read_sql_query("SELECT * FROM cases", conn)
    conn.close()
    if df.empty:
        print("저장된 사례가 없습니다.")
        return

    n = len(df)
    print(f"\n══════ 사례 통계 (n={n}) ══════")
    print(f"평균 상승률             : {df['gain_pct'].mean():+.1f}%")
    print(f"평균 대시세 기간        : {df['duration_days'].mean():.0f}일")
    if df['base_depth_pct'].notna().any():
        print(f"평균 베이스 깊이        : {df['base_depth_pct'].mean():.1f}%")
    if df['base_length_days'].notna().any():
        print(f"평균 베이스 길이        : {df['base_length_days'].mean():.0f}거래일")
    if df['rs_excess'].notna().any():
        print(f"평균 RS 초과강도(raw)   : {df['rs_excess'].mean():+.1f}")

    def pct_true(col):
        s = df[col].dropna()
        if len(s) == 0:
            return "N/A (데이터 없음)"
        return f"{s.mean()*100:.0f}%  (n={len(s)})"

    print(f"\nVCP 계단식 수축 충족 비율 : {pct_true('vcp_contraction')}")
    print(f"거래량 메마름(VDU) 비율   : {pct_true('volume_dryup')}")
    print(f"MA200 상승 비율           : {pct_true('ma200_rising')}")
    print(f"추세 정배열 비율          : {pct_true('ma_aligned')}")
    print(f"RS 선행 비율              : {pct_true('rs_leading')}")

    print("\n── 스테이지 분포 ──")
    print(df['stage'].value_counts().to_string())

    bt = df['base_type'].replace("", np.nan).dropna()
    if len(bt):
        print("\n── 베이스 유형 분포 (입력된 사례) ──")
        print(bt.value_counts().to_string())

    print("\n── 베이스 깊이 분포 ──")
    if df['base_depth_pct'].notna().any():
        print(df['base_depth_pct'].describe().to_string())


# ═══════════════════════════════════════════════════════════════
#  메인
# ═══════════════════════════════════════════════════════════════
def main():
    parser = argparse.ArgumentParser(
        description="과거 대시세 종목 연구 데이터베이스 (Minervini SEPA)"
    )
    sub = parser.add_subparsers(dest="command")

    p_add = sub.add_parser("add", help="새 사례 추가 (정량 자동계산 + 정성 입력)")
    p_add.add_argument("ticker", help="티커 (미국: AAPL / 한국: 005930)")
    p_add.add_argument("market", help="US 또는 KR")
    p_add.add_argument("start", help="대시세 시작일 YYYY-MM-DD")
    p_add.add_argument("end", help="대시세 종료일 YYYY-MM-DD")
    p_add.add_argument("--no-prompt", action="store_true", help="정성 항목 입력 건너뛰기")

    sub.add_parser("list", help="저장된 사례 목록")

    p_show = sub.add_parser("show", help="사례 상세 보기")
    p_show.add_argument("id", type=int)

    p_edit = sub.add_parser("edit", help="정성 항목 수정")
    p_edit.add_argument("id", type=int)

    p_del = sub.add_parser("delete", help="사례 삭제")
    p_del.add_argument("id", type=int)

    sub.add_parser("stats", help="전체 사례 통계 요약")

    args = parser.parse_args()

    # yfinance 내부 라이브러리와 sys.argv 충돌 방지
    sys.argv = sys.argv[:1]

    if args.command == "add":
        cmd_add(args)
    elif args.command == "list":
        cmd_list(args)
    elif args.command == "show":
        cmd_show(args)
    elif args.command == "edit":
        cmd_edit(args)
    elif args.command == "delete":
        cmd_delete(args)
    elif args.command == "stats":
        cmd_stats(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()