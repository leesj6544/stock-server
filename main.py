from fastapi import FastAPI
from pydantic import BaseModel
import yfinance as yf
import FinanceDataReader as fdr
from typing import List
from datetime import datetime
import math

app = FastAPI()

class AnalyzeRequest(BaseModel):
    leader_ticker: str
    competitor_tickers: List[str]

class StockInfoRequest(BaseModel):
    ticker: str

class HistoryRequest(BaseModel):
    leader: str
    comp: str
    period_type: str 

_exchange_rates_cache = {}
_krx_name_cache = {} # 한국 주식명 캐싱용 딕셔너리

def get_korean_name(ticker_symbol: str, default_name: str) -> str:
    """한국 주식(.KS, .KQ)인 경우, FDR을 통해 정확한 한국어 기업명을 가져옵니다."""
    if not (ticker_symbol.endswith('.KS') or ticker_symbol.endswith('.KQ')):
        return default_name
    
    code = ticker_symbol.split('.')[0]
    global _krx_name_cache
    
    if not _krx_name_cache:
        try:
            # 최초 1회만 전체 상장사 목록을 불러와 메모리에 저장합니다.
            df = fdr.StockListing('KRX')
            for _, row in df.iterrows():
                _krx_name_cache[row['Code']] = row['Name']
        except Exception as e:
            print(f"[KRX 명칭 파싱 에러]: {e}")
            
    return _krx_name_cache.get(code, default_name)

def get_usd_rate(currency: str) -> float:
    currency = currency.upper()
    if currency == 'USD': return 1.0
    if currency in _exchange_rates_cache: return _exchange_rates_cache[currency]
    try:
        ticker = f"{currency}=X"
        hist = yf.Ticker(ticker).history(period="1d")
        if not hist.empty:
            rate = 1.0 / float(hist['Close'].iloc[-1])
            _exchange_rates_cache[currency] = rate
            return rate
    except Exception as e:
        print(f"[환율 조회 에러] {currency}: {e}")
    return 1.0

def get_accurate_price(ticker_symbol: str, yf_price: float):
    try:
        if ticker_symbol.endswith('.KS') or ticker_symbol.endswith('.KQ'):
            fdr_ticker = ticker_symbol.split('.')[0]
            df = fdr.DataReader(fdr_ticker)
            if not df.empty: return float(df['Close'].iloc[-1])
    except: pass
    return yf_price

def get_financial_data(ticker_symbol: str):
    stock = yf.Ticker(ticker_symbol)
    info = stock.info
    
    hist = stock.history(period="1d")
    date_str = "N/A"
    if not hist.empty:
        date_str = hist.index[-1].strftime('%y/%m/%d')
        
    trading_currency = info.get('currency', 'USD')
    financial_currency = info.get('financialCurrency', trading_currency)
    
    rate_trading_to_usd = get_usd_rate(trading_currency)
    rate_financial_to_usd = get_usd_rate(financial_currency)

    yf_price = info.get('previousClose', info.get('currentPrice', info.get('regularMarketPrice')))
    validated_price = get_accurate_price(ticker_symbol, yf_price)
    
    shares = info.get('sharesOutstanding')
    yf_market_cap = info.get('marketCap')
    if not shares and yf_market_cap and yf_price:
        shares = yf_market_cap / yf_price
        
    true_market_cap = validated_price * shares if validated_price and shares else None
    market_cap_usd = true_market_cap * rate_trading_to_usd if true_market_cap else None

    net_income_raw = info.get('netIncomeToCommon')
    net_income_usd = None
    eps_type = "확정 실적(Net Income)"
    
    if net_income_raw:
        net_income_usd = net_income_raw * rate_financial_to_usd
    
    if not net_income_usd and shares:
        eps = info.get('trailingEps')
        eps_type = "직전 실적(Trailing EPS) 역산"
        if eps is None:
            eps = info.get('forwardEps')
            eps_type = "예상 실적(Forward EPS) 역산" if eps else "데이터 없음"
        if eps:
            net_income_usd = (eps * shares) * rate_trading_to_usd

    implied_per = market_cap_usd / net_income_usd if market_cap_usd and net_income_usd and net_income_usd > 0 else None

    display_net_income = net_income_raw
    if not display_net_income and net_income_usd:
        display_net_income = net_income_usd / rate_trading_to_usd

    # [수정] 한국 주식명 파싱 적용
    raw_name = info.get('shortName', ticker_symbol)
    parsed_name = get_korean_name(ticker_symbol, raw_name)

    return {
        'symbol': ticker_symbol,
        'name': parsed_name,
        'market_cap_usd': market_cap_usd,
        'net_income_usd': net_income_usd,
        'display_net_income': display_net_income,
        'shares': shares,
        'price': validated_price,
        'per': implied_per,
        'eps_type': eps_type,
        'trading_currency': trading_currency,
        'date': date_str
    }

@app.post("/api/stock_info")
def get_stock_info(request: StockInfoRequest):
    data = get_financial_data(request.ticker)
    if not data['price']: return {"error": f"{request.ticker} 데이터 없음"}
    return {
        "name": data['name'],
        "price": data['price'],
        "currency": data['trading_currency'],
        "per": data['per'],
        "date": data['date'],
        "net_income": data['display_net_income']
    }

@app.post("/api/analyze")
def analyze_stocks(request: AnalyzeRequest):
    leader = get_financial_data(request.leader_ticker)
    if not leader['market_cap_usd'] or not leader['net_income_usd']:
        return {"error": "기준주식 재무 에러"}

    results = []
    for comp_ticker in request.competitor_tickers:
        comp = get_financial_data(comp_ticker)
        if not comp['net_income_usd']:
            results.append({"error": f"{comp_ticker} 실적 에러"})
            continue

        ni_ratio = comp['net_income_usd'] / leader['net_income_usd']
        target_mcap_usd_100 = leader['market_cap_usd'] * ni_ratio
        target_price_usd_100 = target_mcap_usd_100 / comp['shares']
        
        rate_trading_to_usd = get_usd_rate(comp['trading_currency'])
        target_price_local_100 = target_price_usd_100 / rate_trading_to_usd
        
        step_prices = {f"{p}%": round(target_price_local_100 * (p / 100), 2) for p in range(100, 0, -10)}
        results.append({
            "competitor_name": comp['name'], "current_price": comp['price'],
            "currency": comp['trading_currency'], "eps_type": comp['eps_type'],
            "target_prices": step_prices
        })
        
    return {
        "leader": leader['name'], "leader_per": round(leader['per'], 2) if leader['per'] else 0,
        "leader_eps_type": leader['eps_type'], "analysis": results
    }

@app.post("/api/history")
def get_history(request: HistoryRequest):
    period_map = {'day': ('1y', '1d'), 'month': ('5y', '1mo'), 'year': ('max', '3mo')}
    period, interval = period_map.get(request.period_type, ('1y', '1d'))
    
    def fetch_series(ticker):
        stock = yf.Ticker(ticker)
        hist = stock.history(period=period, interval=interval)
        hist = hist.dropna(subset=['Close'])
        if hist.empty: return {"pts": [], "base_date": "", "base_price": 0.0, "currency": ""}
        
        pts = []
        base_val = None
        base_date_str = ""
        base_price_local = 0.0
        currency = stock.info.get('currency', 'USD')
        
        for date, row in hist.iterrows():
            close_val = float(row['Close'])
            if math.isnan(close_val) or math.isinf(close_val):
                continue
            
            # [수정] 0%의 기준이 되는 날짜와 당시 가격을 추출
            if base_val is None:
                base_val = close_val
                base_date_str = date.strftime('%Y/%m/%d')
                base_price_local = close_val
                
            ms = int(date.timestamp() * 1000)
            if base_val == 0: continue
            pct_change = ((close_val - base_val) / base_val) * 100
            pts.append({"x": ms, "y": round(pct_change, 2)})
            
        return {"pts": pts, "base_date": base_date_str, "base_price": base_price_local, "currency": currency}

    return {
        "leader_data": fetch_series(request.leader),
        "comp_data": fetch_series(request.comp)
    }