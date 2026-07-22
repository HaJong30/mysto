import yfinance as yf
import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
from datetime import datetime
import pandas_ta as ta

# ==================== 설정 ====================
ticker = "MSFT"               # 마이크로소프트 (터틀 트레이딩 적용)
start_date = "2015-01-01"
end_date = datetime.today().strftime('%Y-%m-%d')
initial_capital = 10_000      # 초기 자본금 1만 달러

# ==================== 데이터 불러오기 ====================
print(f"📥 {ticker} 데이터 다운로드 중...")
data = yf.download(ticker, start=start_date, end=end_date, progress=False)

if isinstance(data.columns, pd.MultiIndex):
    data.columns = data.columns.get_level_values(0)

df = data[['Open', 'High', 'Low', 'Close']].copy()

# ==================== 1. 터틀 트레이딩 지표 계산 ====================
# 20일 최고가 (Donchian Channel Upper) -> 매수 기준
df['Donchian_High_20'] = df['High'].rolling(window=20).max().shift(1)

# 10일 최저가 (Donchian Channel Lower) -> 청산 기준
df['Donchian_Low_10'] = df['Low'].rolling(window=10).min().shift(1)

# ATR (20일 평균 변동성) -> 손절폭 계산
df['ATR_20'] = df.ta.atr(length=20)

# 200일선 (대세 상승장 필터링 - 터틀 기본 팁)
df['SMA200'] = df['Close'].rolling(window=200).mean()

df = df.dropna()

# ==================== 2. 실전 백테스트 엔진 ====================
capital = initial_capital
position = 0       
entry_price = 0    
stop_loss = 0

portfolio_history = []
buy_signals = [np.nan] * len(df)
sell_signals = [np.nan] * len(df)

for i in range(len(df)):
    current_price = df['Close'].iloc[i]
    
    if position > 0:
        # 매도 조건 1: 주가가 10일 최저가를 이탈할 때 (추세 꺾임 익절)
        # 매도 조건 2: 주가가 진입가 대비 2*ATR 밑으로 떨어질 때 (탄력적 손절)
        if (current_price < df['Donchian_Low_10'].iloc[i]) or (current_price <= stop_loss):
            capital = position * current_price 
            position = 0
            sell_signals[i] = current_price    
            
    else:
        # 매수 조건: 주가가 20일 최고가를 돌파 & 200일선 위에 있을 때 (확실한 상승 추세장)
        if (current_price > df['Donchian_High_20'].iloc[i]) and (current_price > df['SMA200'].iloc[i]):
            position = capital / current_price 
            entry_price = current_price        
            # 진입 시점에 종목 성격에 맞는 2*ATR 손절선 설정
            stop_loss = entry_price - (2 * df['ATR_20'].iloc[i]) 
            capital = 0
            buy_signals[i] = current_price     

    if position > 0:
        portfolio_history.append(position * current_price)
    else:
        portfolio_history.append(capital)

df['Portfolio'] = portfolio_history
df['Buy_Signal'] = buy_signals
df['Sell_Signal'] = sell_signals
df['BuyHold'] = (initial_capital / df['Close'].iloc[0]) * df['Close']

# ==================== 3. 결과 출력 및 차트 ====================
total_return = df['Portfolio'].iloc[-1] / initial_capital - 1
cagr = (df['Portfolio'].iloc[-1] / initial_capital) ** (1 / (len(df)/252)) - 1
max_dd = (df['Portfolio'] / df['Portfolio'].cummax() - 1).min() * 100

print("\n🐢 마이크로소프트(MSFT) 터틀 트레이딩 백테스트 결과")
print(f"총 수익률       : {total_return:.1%}")
print(f"CAGR            : {cagr:.1%}")
print(f"최대 드로다운     : {max_dd:.1f}%")
print(f"최종 자산        : ${df['Portfolio'].iloc[-1]:,.2f}")

# 차트 그리기
plt.figure(figsize=(14, 10))

plt.subplot(2, 1, 1)
plt.plot(df['Portfolio'], label='Turtle Strategy (터틀 트레이딩)', color='blue', linewidth=2)
plt.plot(df['BuyHold'], label='Buy & Hold (단순 보유)', color='orange', alpha=0.7)
plt.title(f'{ticker} 터틀 트레이딩 백테스트 (20일 돌파 매수 / 10일 이탈 매도 / 2*ATR 손절)')
plt.legend()
plt.grid(True)

plt.subplot(2, 1, 2)
plt.plot(df['Close'], label='Close Price', color='black', alpha=0.6)
plt.plot(df['Donchian_High_20'], label='20-Day High (매수선)', color='red', linestyle=':')
plt.plot(df['Donchian_Low_10'], label='10-Day Low (청산선)', color='blue', linestyle=':')

plt.scatter(df.index, df['Buy_Signal'], marker='^', color='red', s=100, label='BUY (Breakout)')
plt.scatter(df.index, df['Sell_Signal'], marker='v', color='blue', s=100, label='SELL (Exit or Stop)')

plt.legend()
plt.grid(True)

plt.tight_layout()
plt.show()