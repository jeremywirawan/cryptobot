import pandas as pd

from ta.momentum import RSIIndicator
from ta.trend import EMAIndicator
from ta.volatility import AverageTrueRange

# Tuned from multi-regime backtests (Indodax bear + Bull + Chop + CrashRecovery):
# Ride strong aligned 4h+1h uptrends with wider trailing stops and exit on trend break.
PAIR_PARAMS = {
    "BTC/IDR": {
        "rsi_buy_max": 68,
        "rsi_sell": 78,
        "sl_min_pct": 4.0,
        "sl_max_pct": 7.0,
        "sl_atr_mult": 2.5,
        "trail_activate_pct": 10.0,
        "trail_drop_pct": 4.5,
        "vol_mult": 1.0,
    },
    "SOL/IDR": {
        "rsi_buy_max": 68,
        "rsi_sell": 78,
        "sl_min_pct": 4.5,
        "sl_max_pct": 8.0,
        "sl_atr_mult": 2.5,
        "trail_activate_pct": 12.0,
        "trail_drop_pct": 5.0,
        "vol_mult": 1.0,
    },
}

DEFAULT_PARAMS = {
    "rsi_buy_max": 68,
    "rsi_sell": 78,
    "sl_min_pct": 4.0,
    "sl_max_pct": 7.0,
    "sl_atr_mult": 2.5,
    "trail_activate_pct": 10.0,
    "trail_drop_pct": 4.5,
    "vol_mult": 1.0,
}


def get_pair_params(pair):
    return PAIR_PARAMS.get(pair, DEFAULT_PARAMS)


def _to_dataframe(ohlcv):
    return pd.DataFrame(
        ohlcv,
        columns=["timestamp", "open", "high", "low", "close", "volume"],
    )


def check_higher_timeframe(ohlcv_4h, price):
    """Return (htf_bullish, ema20_4h, ema50_4h, ema200_4h) using 4h candles."""
    if not ohlcv_4h or len(ohlcv_4h) < 200:
        return True, 0.0, 0.0, 0.0

    df4 = _to_dataframe(ohlcv_4h)
    df4["ema20"] = EMAIndicator(close=df4["close"], window=20).ema_indicator()
    df4["ema50"] = EMAIndicator(close=df4["close"], window=50).ema_indicator()
    df4["ema200"] = EMAIndicator(close=df4["close"], window=200).ema_indicator()

    last4 = df4.iloc[-1]
    if pd.isna(last4["ema20"]) or pd.isna(last4["ema50"]) or pd.isna(last4["ema200"]):
        return True, 0.0, 0.0, 0.0

    ema20_4h = float(last4["ema20"])
    ema50_4h = float(last4["ema50"])
    ema200_4h = float(last4["ema200"])
    htf_bullish = price > ema200_4h and ema20_4h > ema50_4h
    return htf_bullish, ema20_4h, ema50_4h, ema200_4h


def check_signal(ohlcv, pair=None, live_price=None, ohlcv_4h=None):
    """Analyze 1h (+ optional 4h) candles and return signal plus indicator metrics."""
    df = _to_dataframe(ohlcv)

    df["rsi"] = RSIIndicator(df["close"], window=14).rsi()
    df["ema20"] = EMAIndicator(close=df["close"], window=20).ema_indicator()
    df["ema50"] = EMAIndicator(close=df["close"], window=50).ema_indicator()
    df["ema200"] = EMAIndicator(close=df["close"], window=200).ema_indicator()
    df["atr"] = AverageTrueRange(
        high=df["high"], low=df["low"], close=df["close"], window=14
    ).average_true_range()
    df["vol_ma20"] = df["volume"].rolling(20).mean()

    last = df.iloc[-1]
    prev = df.iloc[-2]
    fallback_price = float(live_price) if live_price is not None else float(last["close"])

    if pd.isna(last["ema200"]) or pd.isna(last["rsi"]) or pd.isna(last["atr"]):
        return {
            "signal": "HOLD",
            "trend_broken": False,
            "rsi": 0.0,
            "ema20": 0.0,
            "ema50": 0.0,
            "ema200": 0.0,
            "ema200_4h": 0.0,
            "htf_bullish": True,
            "vol_ratio": 0.0,
            "atr_pct": 0.0,
            "price": fallback_price,
        }

    current_rsi = float(last["rsi"])
    current_ema20 = float(last["ema20"])
    current_ema50 = float(last["ema50"])
    current_ema200 = float(last["ema200"])
    current_atr = float(last["atr"])
    candle_close = float(last["close"])

    price = float(live_price) if live_price is not None else candle_close
    atr_pct = (current_atr / price) * 100 if price > 0 else 0.0

    params = get_pair_params(pair)

    prev_vol_ma = float(prev["vol_ma20"]) if not pd.isna(prev["vol_ma20"]) else 0.0
    last_vol_ma = float(last["vol_ma20"]) if not pd.isna(last["vol_ma20"]) else 0.0
    prev_ratio = float(prev["volume"]) / prev_vol_ma if prev_vol_ma > 0 else 1.0
    last_ratio = float(last["volume"]) / last_vol_ma if last_vol_ma > 0 else 1.0
    vol_ratio = max(prev_ratio, last_ratio)
    volume_ok = vol_ratio >= params["vol_mult"]

    htf_bullish, _, _, ema200_4h = check_higher_timeframe(ohlcv_4h, price)

    uptrend_aligned = (
        htf_bullish
        and price > current_ema200
        and current_ema20 > current_ema50
        and current_ema50 > current_ema200
    )
    trend_broken = current_ema20 < current_ema50 and price < current_ema50

    signal = "HOLD"
    if uptrend_aligned and current_rsi < params["rsi_buy_max"] and volume_ok:
        signal = "BUY"
    elif current_rsi > params["rsi_sell"]:
        signal = "SELL"

    return {
        "signal": signal,
        "trend_broken": trend_broken,
        "rsi": current_rsi,
        "ema20": current_ema20,
        "ema50": current_ema50,
        "ema200": current_ema200,
        "ema200_4h": ema200_4h,
        "htf_bullish": htf_bullish,
        "vol_ratio": vol_ratio,
        "atr_pct": atr_pct,
        "price": price,
    }
