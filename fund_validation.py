#!/usr/bin/env python3
"""
=============================================================================
  펀더멘털 품질 엔진 검증 세트 (기저효과 오탐 방지 임계값 튜닝용)
=============================================================================
목적
----
  rs_vcp_scanner.py의 fetch_fundamental_quality()가 알려진 오탐(FP, false
  positive)/실제 대박주(TP, true positive) 사례를 올바르게 분류하는지
  확인하고, 임계값(FUND_GAP_PP_HARD/WARN, BASE_ANOMALY_PCT 등)을
  실증적으로 튜닝하기 위한 가벼운 검증 스크립트.

한계
----
  yfinance는 과거 특정 시점(point-in-time) 재무제표를 제공하지 않고
  항상 "현재 시점 기준 최근 4~5분기"만 준다. 그래서 TP(진짜 대박주)
  사례는 몇 년 전 종목을 지금 조회해서는 당시 분기 데이터를 볼 수
  없다 — 최근 1년 내 상승 흐름이 아직 이어지고 있는 종목 위주로만
  채울 수 있다는 구조적 제약이 있다. FP 쪽(CVS/TRV)은 "현재 시점"
  데이터 자체가 문제 패턴이라 이 제약에서 자유롭다.

사용법
------
  python fund_validation.py          # 전체 케이스 실행 + 결과 리포트
  python fund_validation.py --add    # 케이스 추가 형식 안내

오탐/실탐 사례가 새로 발견될 때마다 아래 CASES 리스트에 계속 추가한다.
=============================================================================
"""
import sys

from rs_vcp_scanner import fetch_fundamental_quality

# label: "FP" (반드시 걸러져야 함 → block 또는 최소 warn 기대)
#        "TP" (통과해야 함 → pass 기대)
CASES = [
    {
        "ticker": "CVS", "label": "FP",
        "note": ("2024~25년 약 57억달러 영업권 손상차손+보험준비금 적립으로 "
                 "전년 기저 왜곡. GAAP EPS Q4'25 +77%/Q1'26 +63% 급등이나 "
                 "매출은 +8.4%→+8.2%→+6.2%로 감속. 3년 EPS CAGR -24.8%, "
                 "2025 연간 EPS -61.9%."),
    },
    {
        "ticker": "TRV", "label": "FP",
        "note": ("자연재해손실 $927M→$518M 급감 + 과거 준비금 환입 $578M로 "
                 "GAAP EPS Q1'26 +360%/Q2'26 +57% 급등. 매출은 +5.2%→+3.5%→"
                 "+1.0%→+0.3%로 4분기 연속 감속, 순보험료는 사실상 보합."),
    },
    # TODO: 실제 TP(대박주) 사례를 여기에 추가하세요. 예:
    # {"ticker": "NVDA", "label": "TP", "note": "매출/EPS 동반 고성장 사례"},
]

EXPECTED = {"FP": {"block", "warn"}, "TP": {"pass"}}


def run():
    print("=" * 70)
    print("  펀더멘털 품질 엔진 검증")
    print("=" * 70)

    n_ok = 0
    for c in CASES:
        q = fetch_fundamental_quality(c["ticker"])
        verdict = q["verdict"]
        expected_ok = verdict in EXPECTED.get(c["label"], set())
        mark = "✅" if expected_ok else "❌"
        if expected_ok:
            n_ok += 1

        print(f"\n{mark} {c['ticker']}  (label={c['label']}, verdict={verdict}, reason={q['reason']})")
        print(f"    매출YoY={q['rev_growth']}%  EPS YoY={q['eps_growth']}%  "
              f"괴리={q['gap_pp']}%p")
        print(f"    기저이상치={q['base_anomaly']}  3년EPS CAGR={q['cagr_3y']}%  "
              f"매출추세={q['rev_trend']}(연속감속={q['decel_streak']})")
        print(f"    비고: {c['note']}")

    print("\n" + "-" * 70)
    print(f"  결과: {n_ok}/{len(CASES)} 케이스가 기대대로 분류됨")
    if n_ok < len(CASES):
        print("  ⚠ 임계값(FUND_GAP_PP_HARD/WARN, BASE_ANOMALY_PCT 등)을 "
              "rs_vcp_scanner.py에서 조정 후 재실행하세요.")
    print("-" * 70)


if __name__ == "__main__":
    if "--add" in sys.argv:
        print("CASES 리스트에 다음 형식으로 딕셔너리를 추가하세요:")
        print('  {"ticker": "TICKER", "label": "FP 또는 TP", "note": "설명"}')
    else:
        run()
