from datetime import datetime, timedelta, timezone

import ccxt

import bot
from config import PAIRS
from strategy import check_signal, get_pair_params

START_CASH = 100_000_000
HOURS_4_MS = 4 * 3600 * 1000


def fetch_history(exchange, pair):
    ohlcv_1h = exchange.fetch_ohlcv(pair, timeframe="1h", limit=1000)
    ohlcv_4h = exchange.fetch_ohlcv(pair, timeframe="4h", limit=500)
    return ohlcv_1h, ohlcv_4h


def run_backtest():
    exchange = ccxt.indodax()
    data_1h = {}
    data_4h = {}

    for pair in PAIRS:
        print(f"Fetching history for {pair}...")
        c1, c4 = fetch_history(exchange, pair)
        data_1h[pair] = c1
        data_4h[pair] = c4

    # Align timelines on common timestamps after warm-up (200 candles)
    min_len = min(len(data_1h[p]) for p in PAIRS)
    if min_len <= 205:
        print("Not enough historical candles to backtest.")
        return

    for p in PAIRS:
        data_1h[p] = data_1h[p][-min_len:]

    wallet = {
        "cash": START_CASH,
        "holdings": {p: 0.0 for p in PAIRS},
        "last_buy_price": {p: 0.0 for p in PAIRS},
        "highest_price": {p: 0.0 for p in PAIRS},
        "pair_last_trade_time": {},
        "last_stop_loss_time": None,
        "pause_until": None,
        "peak_portfolio_value": START_CASH,
        "total_trades": 0,
        "winning_trades": 0,
        "losing_trades": 0,
    }

    max_drawdown = 0.0
    first_ts = data_1h[PAIRS[0]][200][0]
    last_ts = data_1h[PAIRS[0]][-1][0]

    for i in range(200, min_len):
        prices = {p: float(data_1h[p][i][4]) for p in PAIRS}
        bar_ts_ms = data_1h[PAIRS[0]][i][0]
        now = datetime.fromtimestamp(bar_ts_ms / 1000, tz=timezone.utc)

        # Drawdown tracking
        equity = wallet["cash"] + sum(wallet["holdings"][p] * prices[p] for p in PAIRS)
        if equity > wallet["peak_portfolio_value"]:
            wallet["peak_portfolio_value"] = equity
        dd = ((wallet["peak_portfolio_value"] - equity) / wallet["peak_portfolio_value"]) * 100
        max_drawdown = max(max_drawdown, dd)

        if dd >= bot.MAX_DRAWDOWN_PCT and (
            wallet["pause_until"] is None or now >= wallet["pause_until"]
        ):
            wallet["pause_until"] = now + timedelta(hours=bot.DRAWDOWN_PAUSE_HOURS)

        for pair in PAIRS:
            price = prices[pair]
            window_1h = data_1h[pair][max(0, i - 250) : i + 1]
            # Only closed 4h bars up to the current 1h bar timestamp (no lookahead)
            closed_4h = [c for c in data_4h[pair] if c[0] + HOURS_4_MS <= bar_ts_ms]
            analysis = check_signal(
                window_1h, pair=pair, live_price=price, ohlcv_4h=closed_4h[-250:]
            )

            holding = wallet["holdings"][pair]
            if holding > 0:
                buy_price = wallet["last_buy_price"][pair]
                wallet["highest_price"][pair] = max(wallet["highest_price"][pair], price)
                high = wallet["highest_price"][pair]

                change_pct = ((price - buy_price) / buy_price) * 100
                drawdown_from_high = ((high - price) / high) * 100
                max_gain_pct = ((high - buy_price) / buy_price) * 100

                params = get_pair_params(pair)
                sl_pct = max(
                    params["sl_min_pct"],
                    min(params["sl_max_pct"], analysis["atr_pct"] * params["sl_atr_mult"]),
                )

                sell_reason = None
                if (
                    max_gain_pct >= params["trail_activate_pct"]
                    and drawdown_from_high >= params["trail_drop_pct"]
                ):
                    sell_reason = "TRAILING_TP"
                elif change_pct <= -sl_pct:
                    sell_reason = "STOP_LOSS"
                elif analysis.get("trend_broken"):
                    sell_reason = "TREND_EXIT"
                elif analysis["signal"] == "SELL" and change_pct > 4.0:
                    sell_reason = "RSI_SELL"

                if sell_reason:
                    wallet["cash"] += holding * price * (1 - bot.FEE_RATE)
                    wallet["holdings"][pair] = 0.0
                    wallet["highest_price"][pair] = 0.0
                    wallet["pair_last_trade_time"][pair] = now
                    if sell_reason == "STOP_LOSS":
                        wallet["last_stop_loss_time"] = now
                    wallet["total_trades"] += 1
                    if change_pct > (bot.FEE_RATE * 2 * 100):
                        wallet["winning_trades"] += 1
                    else:
                        wallet["losing_trades"] += 1

            elif analysis["signal"] == "BUY":
                in_pause = wallet["pause_until"] is not None and now < wallet["pause_until"]
                pair_ts = wallet["pair_last_trade_time"].get(pair)
                in_pair_cd = pair_ts is not None and (now - pair_ts) < timedelta(
                    hours=bot.PAIR_COOLDOWN_HOURS
                )
                sl_ts = wallet["last_stop_loss_time"]
                in_sl_cd = sl_ts is not None and (now - sl_ts) < timedelta(
                    hours=bot.GLOBAL_SL_COOLDOWN_HOURS
                )

                if not (in_pause or in_pair_cd or in_sl_cd):
                    equity = wallet["cash"] + sum(
                        wallet["holdings"][p] * prices[p] for p in PAIRS
                    )
                    buy_cash = min(wallet["cash"], equity / len(PAIRS))
                    if buy_cash >= bot.MIN_ORDER_IDR:
                        wallet["cash"] -= buy_cash
                        wallet["holdings"][pair] = (buy_cash * (1 - bot.FEE_RATE)) / price
                        wallet["last_buy_price"][pair] = price
                        wallet["highest_price"][pair] = price
                        wallet["pair_last_trade_time"][pair] = now

    final_prices = {p: float(data_1h[p][-1][4]) for p in PAIRS}
    final_equity = wallet["cash"] + sum(
        wallet["holdings"][p] * final_prices[p] for p in PAIRS
    )
    strat_ret = ((final_equity - START_CASH) / START_CASH) * 100

    bh_returns = [
        ((float(data_1h[p][-1][4]) - float(data_1h[p][200][4])) / float(data_1h[p][200][4])) * 100
        for p in PAIRS
    ]
    bh_avg = sum(bh_returns) / len(bh_returns)

    win_rate = (
        (wallet["winning_trades"] / wallet["total_trades"]) * 100
        if wallet["total_trades"] > 0
        else 0.0
    )

    start_dt = datetime.fromtimestamp(first_ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    end_dt = datetime.fromtimestamp(last_ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

    print("\n=== BACKTEST SUMMARY ===")
    print(f"Period: {start_dt} to {end_dt} ({min_len - 200} 1h bars)")
    print(f"Start Equity:    Rp{START_CASH:,.0f}")
    print(f"Final Equity:    Rp{final_equity:,.0f} ({strat_ret:+.2f}%)")
    print(f"50/50 Buy&Hold:  {bh_avg:+.2f}%")
    print(f"Max Drawdown:    {max_drawdown:.2f}%")
    print(
        f"Total Trades:    {wallet['total_trades']} "
        f"(Wins: {wallet['winning_trades']}, Losses: {wallet['losing_trades']}, "
        f"Win Rate: {win_rate:.1f}%)"
    )


if __name__ == "__main__":
    run_backtest()
