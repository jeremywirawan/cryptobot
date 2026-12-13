import pandas as pd

from ta.momentum import RSIIndicator
from ta.trend import EMAIndicator
from ta.volatility import AverageTrueRange

# Per-pair tuning: SOL is more volatile than BTC, so it gets a deeper RSI dip
# threshold and wider trailing/stop thresholds.
PAIR_PARAMS = {
    "BTC/IDR": {
        "rsi_buy_dip": 45,
        "rsi_buy_max": 60,
        "rsi_sell": 75,
        "sl_min_pct": 3.5,
        "sl_max_pct": 6.0,
        "sl_atr_mult": 2.2,
        "trail_activate_pct": 4.0,
        "trail_drop_pct": 2.5,
    },
    "SOL/IDR": {
        "rsi_buy_dip": 42,
        "rsi_buy_max": 58,
        "rsi_sell": 74,
        "sl_min_pct": 4.5,
        "sl_max_pct": 8.0,
        "sl_atr_mult": 2.5,
        "trail_activate_pct": 5.0,
        "trail_drop_pct": 3.5,
    },
}

DEFAULT_PARAMS = {
    "rsi_buy_dip": 42,
    "rsi_buy_max": 60,
    "rsi_sell": 75,
    "sl_min_pct": 4.0,
    "sl_max_pct": 7.0,
    "sl_atr_mult": 2.3,
    "trail_activate_pct": 4.5,
    "trail_drop_pct": 3.0,
}


def get_pair_params(pair):
    return PAIR_PARAMS.get(pair, DEFAULT_PARAMS)


def check_signal(ohlcv, pair=None, live_price=None):
    """Analyze closed 1h candles and return signal plus indicator metrics."""
    df = pd.DataFrame(
        ohlcv,
        columns=["timestamp", "open", "high", "low", "close", "volume"],
    )

    df["rsi"] = RSIIndicator(df["close"], window=14).rsi()
    df["ema50"] = EMAIndicator(close=df["close"], window=50).ema_indicator()
    df["ema200"] = EMAIndicator(close=df["close"], window=200).ema_indicator()
    df["atr"] = AverageTrueRange(
        high=df["high"], low=df["low"], close=df["close"], window=14
    ).average_true_range()

    # Compare current candle (-1) against previous closed candle (-2)
    last = df.iloc[-1]
    prev = df.iloc[-2]

    if pd.isna(last["ema200"]) or pd.isna(last["rsi"]) or pd.isna(last["atr"]):
        return {
            "signal": "HOLD",
            "rsi": 0.0,
            "ema50": 0.0,
            "ema200": 0.0,
            "atr_pct": 0.0,
            "price": float(live_price) if live_price is not None else float(last["close"]),
        }

    current_rsi = float(last["rsi"])
    prev_rsi = float(prev["rsi"])
    current_ema50 = float(last["ema50"])
    prev_ema50 = float(prev["ema50"])
    current_ema200 = float(last["ema200"])
    current_atr = float(last["atr"])
    candle_close = float(last["close"])
    prev_close = float(prev["close"])

    price = float(live_price) if live_price is not None else candle_close
    atr_pct = (current_atr / price) * 100 if price > 0 else 0.0

    params = get_pair_params(pair)
    signal = "HOLD"

    uptrend = (
        price > current_ema200
        and current_ema50 > current_ema200
        and current_ema50 > prev_ema50
    )

    # Buy on a pullback that is turning upward (avoids catching falling knives)
    pullback_bounce = (
        prev_rsi < params["rsi_buy_dip"]
        and current_rsi > prev_rsi
        and current_rsi < params["rsi_buy_max"]
        and candle_close > prev_close
    )

    if uptrend and pullback_bounce:
        signal = "BUY"
    elif current_rsi > params["rsi_sell"]:
        signal = "SELL"

    return {
        "signal": signal,
        "rsi": current_rsi,
        "ema50": current_ema50,
        "ema200": current_ema200,
        "atr_pct": atr_pct,
        "price": price,
    }
