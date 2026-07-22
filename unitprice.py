def calculate_position_and_units(total_equity, risk_pct, stop_loss_pct, units):
    """
    총 자본금과 리스크 허용 범위를 바탕으로 
    종목당 투입 금액과 1유닛당 금액을 계산하는 함수
    """
    
    # 1. 최대 허용 손실 금액 (총 자본금 * 최대 허용 손실률)
    max_risk_amount = total_equity * (risk_pct / 100)
    
    # 2. 한 종목당 투입 가능 금액 (최대 허용 손실 금액 / 손절률)
    position_size = max_risk_amount / (stop_loss_pct / 100)
    
    # 3. 1유닛당 투입 금액 (종목당 투입 가능 금액 / 분할 유닛 수)
    amount_per_unit = position_size / units
    
    # 결과 출력
    print("=" * 45)
    print(f"총 자본금: {total_equity:,.0f} 원")
    print(f"최대 허용 손실률: {risk_pct}% -> 허용 손실 금액: {max_risk_amount:,.0f} 원")
    print(f"종목당 손절선: -{stop_loss_pct}%")
    print("-" * 45)
    print(f"▶ 한 종목당 투입 가능 금액: {position_size:,.0f} 원")
    print(f"▶ 1유닛당 투입 금액 ({units}유닛 기준): {amount_per_unit:,.0f} 원")
    print("=" * 45)

# ---------------------------------------------------------
# 아래의 변수 값들을 상황에 맞게 조정하여 실행해 보세요.
# ---------------------------------------------------------

RISK_PCT = 2.0           # 총 자본 대비 최대 허용 손실률 (예: 2%)
STOP_LOSS_PCT = 8.0      # 종목당 손절선 (예: 8%)
TOTAL_EQUITY = 10000000  # 총 투자 가능 금액 (예: 1000만원)
UNITS = 5                # 분할 유닛 수 (예: 5유닛)

# 계산기 실행
calculate_position_and_units(TOTAL_EQUITY, RISK_PCT, STOP_LOSS_PCT, UNITS)