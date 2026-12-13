import csv
from datetime import datetime, timedelta

import ccxt
import requests

import paper_wallet
from config import API_KEY, CHAT_ID, PAIRS, SECRET, TELEGRAM_TOKEN
from strategy import check_signal, get_pair_params

FEE_RATE = 0.002  # 0.2% simulated spot trading fee per order
PAIR_COOLDOWN_HOURS = 4
GLOBAL_SL_COOLDOWN_HOURS = 2
MAX_DRAWDOWN_PCT = 8.0
DRAWDOWN_PAUSE_HOURS = 72
MIN_ORDER_IDR = 10000

exchange = ccxt.indodax({
    "apiKey": API_KEY,
    "secret": SECRET,
})


def send_telegram(message):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        requests.post(url, data={"chat_id": CHAT_ID, "text": message}, timeout=10)
    except Exception as exc:
        print("Telegram error:", exc)


def log_trade(action, pair, price, wallet):
    with open("trades.csv", mode="a", newline="") as file:
        writer = csv.writer(file)
        writer.writerow([
            datetime.now().isoformat(),
            pair,
            action,
            price,
            wallet["cash"],
            wallet["holdings"].get(pair, 0),
        ])


def parse_timestamp(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def is_in_cooldown(wallet, pair, now):
    pause_until = parse_timestamp(wallet.get("pause_until"))
    if pause_until and now < pause_until:
        return True, f"Drawdown pause active until {pause_until.strftime('%Y-%m-%d %H:%M')}"

    pair_ts = parse_timestamp(wallet.get("pair_last_trade_time", {}).get(pair))
    if pair_ts and (now - pair_ts) < timedelta(hours=PAIR_COOLDOWN_HOURS):
        return True, f"{pair} cooldown active"

    global_sl_ts = parse_timestamp(wallet.get("last_stop_loss_time"))
    if global_sl_ts and (now - global_sl_ts) < timedelta(hours=GLOBAL_SL_COOLDOWN_HOURS):
        return True, "Global post-stop-loss cooldown active"

    return False, ""


def compute_portfolio_value(wallet, prices):
    total = wallet["cash"]
    for pair, amount in wallet["holdings"].items():
        if amount > 0 and pair in prices:
            total += amount * prices[pair]
    return total


def update_drawdown_guard(wallet, portfolio_value, now):
    """Update peak portfolio equity and trigger a cooldown pause if drawdown >= MAX_DRAWDOWN_PCT."""
    peak = wallet.get("peak_portfolio_value", 0)
    if peak <= 0 or portfolio_value > peak:
        wallet["peak_portfolio_value"] = portfolio_value
        paper_wallet.save_wallet(wallet)
        return 0.0

    drawdown_pct = ((peak - portfolio_value) / peak) * 100
    pause_until = parse_timestamp(wallet.get("pause_until"))

    if drawdown_pct >= MAX_DRAWDOWN_PCT and (not pause_until or now >= pause_until):
        resume_at = now + timedelta(hours=DRAWDOWN_PAUSE_HOURS)
        wallet["pause_until"] = resume_at.isoformat()
        paper_wallet.save_wallet(wallet)
        msg = (
            f"DRAWDOWN GUARD TRIGGERED ({drawdown_pct:.2f}% from peak Rp{peak:,.0f})\n"
            f"Pausing new buys for {DRAWDOWN_PAUSE_HOURS}h."
        )
        print(msg)
        send_telegram(msg)

    return drawdown_pct


def execute_buy(wallet, pair, current_price, portfolio_value, now):
    target_allocation = portfolio_value / max(len(PAIRS), 1)
    buy_cash = min(wallet["cash"], target_allocation)
    if buy_cash < MIN_ORDER_IDR:
        return False

    net_cash = buy_cash * (1 - FEE_RATE)
    amount_coin = net_cash / current_price

    wallet["cash"] -= buy_cash
    wallet["holdings"][pair] = wallet["holdings"].get(pair, 0) + amount_coin
    wallet["last_buy_price"][pair] = current_price
    wallet["highest_price"][pair] = current_price

    now_iso = now.isoformat()
    wallet["last_trade_time"] = now_iso
    wallet.setdefault("pair_last_trade_time", {})[pair] = now_iso

    print(f"SIMULATED BUY {pair} at Rp{current_price:,.0f} (Rp{buy_cash:,.0f})")
    send_telegram(f"BUY SIGNAL\n{pair}\nPrice: Rp{current_price:,.0f}\nSize: Rp{buy_cash:,.0f}")
    log_trade("BUY", pair, current_price, wallet)
    paper_wallet.save_wallet(wallet)
    return True


def execute_sell(wallet, pair, current_price, reason, change_percent, now):
    holding = wallet["holdings"].get(pair, 0)
    if holding <= 0:
        return

    proceeds = holding * current_price * (1 - FEE_RATE)
    wallet["cash"] += proceeds
    wallet["holdings"][pair] = 0
    wallet["highest_price"][pair] = 0

    now_iso = now.isoformat()
    wallet["last_trade_time"] = now_iso
    wallet.setdefault("pair_last_trade_time", {})[pair] = now_iso
    if reason == "STOP_LOSS":
        wallet["last_stop_loss_time"] = now_iso

    wallet["total_trades"] += 1
    net_profitable = change_percent > (FEE_RATE * 2 * 100)
    if net_profitable:
        wallet["winning_trades"] += 1
    else:
        wallet["losing_trades"] += 1

    print(f"{reason} {pair} at Rp{current_price:,.0f} ({change_percent:+.2f}%)")
    send_telegram(f"{reason}\n{pair}\nPrice: Rp{current_price:,.0f}\nP/L: {change_percent:+.2f}%")
    log_trade(reason, pair, current_price, wallet)
    paper_wallet.save_wallet(wallet)


def evaluate_exit(wallet, pair, current_price, analysis, now):
    buy_price = wallet["last_buy_price"].get(pair, 0)
    if buy_price <= 0:
        return

    prev_high = wallet.get("highest_price", {}).get(pair, buy_price)
    highest_price = max(prev_high, current_price)
    if highest_price != prev_high:
        wallet.setdefault("highest_price", {})[pair] = highest_price
        paper_wallet.save_wallet(wallet)

    change_percent = ((current_price - buy_price) / buy_price) * 100
    drawdown_from_high = ((highest_price - current_price) / highest_price) * 100
    max_gain_percent = ((highest_price - buy_price) / buy_price) * 100

    params = get_pair_params(pair)
    stop_loss_pct = max(
        params["sl_min_pct"],
        min(params["sl_max_pct"], analysis["atr_pct"] * params["sl_atr_mult"]),
    )

    print(
        f"Current P/L: {change_percent:+.2f}% | "
        f"Max: {max_gain_percent:+.2f}% | Dynamic SL: -{stop_loss_pct:.2f}%"
    )

    if max_gain_percent >= params["trail_activate_pct"] and drawdown_from_high >= params["trail_drop_pct"]:
        execute_sell(wallet, pair, current_price, "TRAILING_TP", change_percent, now)
        return

    if change_percent <= -stop_loss_pct:
        execute_sell(wallet, pair, current_price, "STOP_LOSS", change_percent, now)
        return

    if analysis.get("trend_broken"):
        execute_sell(wallet, pair, current_price, "TREND_EXIT", change_percent, now)
        return

    if analysis["signal"] == "SELL" and change_percent > 4.0:
        execute_sell(wallet, pair, current_price, "RSI_SELL", change_percent, now)


def run_bot():
    wallet = paper_wallet.load_wallet()
    print("\nChecking market...")
    telegram_report = "Checking market...\n\n"

    try:
        prices = {}
        market_data = {}

        for pair in PAIRS:
            print(f"\nScanning {pair}...")
            ohlcv_1h = exchange.fetch_ohlcv(pair, timeframe="1h", limit=250)
            ohlcv_4h = exchange.fetch_ohlcv(pair, timeframe="4h", limit=250)
            ticker = exchange.fetch_ticker(pair)
            current_price = float(ticker["last"])
            prices[pair] = current_price
            market_data[pair] = check_signal(
                ohlcv_1h, pair=pair, live_price=current_price, ohlcv_4h=ohlcv_4h
            )

        for held_pair, amount in wallet["holdings"].items():
            if amount > 0 and held_pair not in prices:
                prices[held_pair] = float(exchange.fetch_ticker(held_pair)["last"])

        now = datetime.now()
        portfolio_value = compute_portfolio_value(wallet, prices)
        drawdown_pct = update_drawdown_guard(wallet, portfolio_value, now)

        for pair in PAIRS:
            now = datetime.now()
            current_price = prices[pair]
            analysis = market_data[pair]
            signal = analysis["signal"]

            if signal == "BUY":
                blocked, reason = is_in_cooldown(wallet, pair, now)
                if blocked:
                    print(f"{pair}: {reason}, skipping BUY.")
                    signal = "HOLD"

            trend_4h = "BULL" if analysis["htf_bullish"] else "BEAR"
            print(
                f"{pair} | Price={current_price:,.0f} | RSI={analysis['rsi']:.2f} | "
                f"EMA50={analysis['ema50']:,.0f} | EMA200={analysis['ema200']:,.0f} | "
                f"4h={trend_4h} | Vol={analysis['vol_ratio']:.2f}x | "
                f"ATR={analysis['atr_pct']:.2f}% | Signal={signal}"
            )

            telegram_report += (
                f"{pair}\n"
                f"RSI: {analysis['rsi']:.2f} | Vol: {analysis['vol_ratio']:.2f}x\n"
                f"EMA50: {analysis['ema50']:,.0f}\n"
                f"EMA200: {analysis['ema200']:,.0f} | 4h: {trend_4h}\n"
                f"Price: Rp{current_price:,.0f}\n"
                f"Signal: {signal}\n\n"
            )

            holding = wallet["holdings"].get(pair, 0)
            if holding > 0:
                evaluate_exit(wallet, pair, current_price, analysis, now)
            elif signal == "BUY" and wallet["cash"] >= MIN_ORDER_IDR:
                portfolio_value = compute_portfolio_value(wallet, prices)
                execute_buy(wallet, pair, current_price, portfolio_value, now)

            coin_name = pair.split("/")[0]
            telegram_report += (
                f"Cash: Rp{wallet['cash']:,.0f}\n"
                f"{coin_name}: {wallet['holdings'].get(pair, 0):.6f}\n"
                "------------------\n\n"
            )

        portfolio_value = compute_portfolio_value(wallet, prices)
        print(f"\nCash: Rp{wallet['cash']:,.0f}")
        print(f"Portfolio Value: Rp{portfolio_value:,.0f} (Drawdown: {drawdown_pct:.2f}%)")
        print(
            f"Trades: {wallet['total_trades']} | "
            f"Wins: {wallet['winning_trades']} | Losses: {wallet['losing_trades']}"
        )

        telegram_report += (
            f"Portfolio Value: Rp{portfolio_value:,.0f}\n"
            f"Drawdown: {drawdown_pct:.2f}%\n"
            f"Total Trades: {wallet['total_trades']}\n"
            f"Wins: {wallet['winning_trades']}\n"
            f"Losses: {wallet['losing_trades']}\n"
        )
        send_telegram(telegram_report)

    except Exception as exc:
        print("Error:", exc)


if __name__ == "__main__":
    print("Paper trading bot started...")
    send_telegram("Paper trading bot started.")
    run_bot()
