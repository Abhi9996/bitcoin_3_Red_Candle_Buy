from datetime import datetime, timezone
import time
import MetaTrader5 as mt5

SYMBOL = "BTCUSD#"
TERMINAL_PATH = "C:/Program Files/MetaTrader 5/terminal64.exe"
TIMEFRAME = mt5.TIMEFRAME_M1
POLL_SECONDS = 5              # Check candle status & trailing stop every 5 seconds

# Execution & 1:2 Risk-to-Reward Settings (Tuned for BTCUSD#)
LIVE_TRADING = True           # Sends live BUY orders & SL updates to MT5
LOT_SIZE = 0.01               # Fixed 0.01 lot size
SL_POINTS = 15000             # Base Stop Loss distance in points (1R)
RISK_REWARD_RATIO = 2.0       # 1:2 Risk-to-Reward -> TP is always 2x effective SL
TP_POINTS = int(SL_POINTS * RISK_REWARD_RATIO)

# Set None for unlimited BUY trades, or an integer (e.g. 5) to cap concurrent positions
MAX_OPEN_BUYS = None

# 3-Stage Hybrid Trailing Stop Loss Settings (Tuned for BTCUSD#)
ENABLE_TRAILING_SL = True
BREAKEVEN_TRIGGER_PTS = 10000 # Stage 2: At +10,000 pts profit, lock Entry + 2,000 pts
BREAKEVEN_LOCK_PTS = 2000
TRAIL_START_PTS = 15000       # Stage 3: Above +15,000 pts (1R), trail dynamically behind Bid
ATR_PERIOD = 14
ATR_MULTIPLIER = 1.5          # Trail distance = 1.5x M1 ATR(14), clamped to [MIN, MAX] below
MIN_TRAIL_DIST_PTS = 5000
MAX_TRAIL_DIST_PTS = 12000
MIN_SL_STEP_PTS = 1000        # Only modify SL when improvement is >= 1,000 points

MAGIC = 2026112604
DEVIATION = 50

# Symbol filling_mode bitmasks: FOK = 1, IOC = 2
SYMBOL_FILLING_FLAG_FOK = 1
SYMBOL_FILLING_FLAG_IOC = 2


def is_red_candle(bar) -> bool:
    return float(bar["close"]) < float(bar["open"])


def get_bot_buy_positions(symbol: str, magic: int):
    positions = mt5.positions_get(symbol=symbol)
    if not positions:
        return []
    return [p for p in positions if p.type == mt5.POSITION_TYPE_BUY and p.magic == magic]


def resolve_filling_mode(symbol_info) -> int:
    mode = int(getattr(symbol_info, "filling_mode", 0) or 0)
    if mode & SYMBOL_FILLING_FLAG_FOK:
        return mt5.ORDER_FILLING_FOK
    if mode & SYMBOL_FILLING_FLAG_IOC:
        return mt5.ORDER_FILLING_IOC
    return mt5.ORDER_FILLING_RETURN


def get_safe_stop_floor_pts(info, tick) -> int:
    """Compute a broker-safe minimum stop distance in points using stops_level + live spread buffer."""
    point = info.point
    stops_level = int(getattr(info, "trade_stops_level", 0) or 0)
    freeze_level = int(getattr(info, "trade_freeze_level", 0) or 0)
    live_spread_pts = int(round((tick.ask - tick.bid) / point)) if point > 0 else int(getattr(info, "spread", 0) or 0)
    return max(stops_level, freeze_level, live_spread_pts * 2) + 500


def calc_atr_points(closed_bars, point: float, period: int = 14) -> float:
    if len(closed_bars) < period + 1 or point <= 0:
        return float(MAX_TRAIL_DIST_PTS)

    trs = []
    for i in range(1, len(closed_bars)):
        high = float(closed_bars[i]["high"])
        low = float(closed_bars[i]["low"])
        prev_close = float(closed_bars[i - 1]["close"])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)

    recent_trs = trs[-period:]
    atr_price = sum(recent_trs) / len(recent_trs)
    return atr_price / point


def update_trailing_stops(symbol: str, magic: int, closed_bars) -> None:
    if not ENABLE_TRAILING_SL:
        return

    positions = get_bot_buy_positions(symbol, magic)
    if not positions:
        return

    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None or tick.bid <= 0:
        return

    point = info.point
    digits = info.digits
    bid = tick.bid
    broker_floor_pts = get_safe_stop_floor_pts(info, tick)

    atr_pts = calc_atr_points(closed_bars, point, ATR_PERIOD)
    raw_atr_dist = int(round(atr_pts * ATR_MULTIPLIER))
    dynamic_trail_pts = max(MIN_TRAIL_DIST_PTS, min(MAX_TRAIL_DIST_PTS, raw_atr_dist), broker_floor_pts)

    for pos in positions:
        profit_pts = (bid - pos.price_open) / point
        if profit_pts < BREAKEVEN_TRIGGER_PTS:
            continue

        max_allowed_sl = round(bid - broker_floor_pts * point, digits)

        if profit_pts < TRAIL_START_PTS:
            stage_label = "BE-LOCK"
            candidate_sl = round(pos.price_open + BREAKEVEN_LOCK_PTS * point, digits)
            desired_sl = min(candidate_sl, max_allowed_sl)
        else:
            stage_label = f"ATR-TRAIL({dynamic_trail_pts}pts)"
            candidate_sl = round(bid - dynamic_trail_pts * point, digits)
            desired_sl = min(candidate_sl, max_allowed_sl)

        current_sl = round(pos.sl, digits) if pos.sl > 0 else 0.0

        if desired_sl <= current_sl:
            continue
        if (desired_sl - current_sl) < (MIN_SL_STEP_PTS * point):
            continue

        if not LIVE_TRADING:
            print(
                f"   [SIMULATED {stage_label}] Ticket={pos.ticket} | "
                f"SL {current_sl:.{digits}f} -> {desired_sl:.{digits}f} (Bid={bid:.{digits}f}, +{profit_pts:.0f}pts)"
            )
            continue

        req = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": symbol,
            "position": pos.ticket,
            "sl": desired_sl,
            "tp": pos.tp,
        }
        res = mt5.order_send(req)
        if res is not None and res.retcode == mt5.TRADE_RETCODE_DONE:
            print(
                f"   {stage_label} UPDATED: Ticket={pos.ticket} | "
                f"SL {current_sl:.{digits}f} -> {desired_sl:.{digits}f} (Bid={bid:.{digits}f}, +{profit_pts:.0f}pts)"
            )
        else:
            err_msg = f"retcode={res.retcode} ({res.comment})" if res else f"None ({mt5.last_error()})"
            print(f"   {stage_label} ERR: Ticket={pos.ticket} | {err_msg}")


def send_buy_order(symbol: str, lot: float, sl_pts: int, rr_ratio: float, magic: int, deviation: int):
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None or tick.ask <= 0:
        return False, "Missing symbol_info or valid Ask price"

    point = info.point
    digits = info.digits
    ask = tick.ask

    broker_floor_pts = get_safe_stop_floor_pts(info, tick)
    effective_sl_pts = max(sl_pts, broker_floor_pts)
    effective_tp_pts = int(round(effective_sl_pts * rr_ratio))

    sl = round(ask - effective_sl_pts * point, digits)
    tp = round(ask + effective_tp_pts * point, digits)

    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": float(lot),
        "type": mt5.ORDER_TYPE_BUY,
        "price": ask,
        "sl": sl,
        "tp": tp,
        "deviation": deviation,
        "magic": magic,
        "comment": "3_red_5s_1to2_btc",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": resolve_filling_mode(info),
    }

    if not LIVE_TRADING:
        return True, f"[SIMULATED] BUY {lot} {symbol} @ {ask} | SL={sl} | TP={tp}"

    result = mt5.order_send(request)
    if result is None:
        return False, f"order_send returned None, last_error={mt5.last_error()}"
    if result.retcode != mt5.TRADE_RETCODE_DONE:
        return False, (
            f"Rejected retcode={result.retcode} ({result.comment}) | "
            f"ask={ask} sl={sl} tp={tp} sl_pts={effective_sl_pts} floor_pts={broker_floor_pts}"
        )
    return True, (
        f"FILLED ticket={result.order} deal={result.deal} lot={lot} "
        f"price={result.price:.{digits}f} | SL={sl:.{digits}f} (-{effective_sl_pts}pts) | "
        f"TP={tp:.{digits}f} (+{effective_tp_pts}pts, 1:{rr_ratio:g})"
    )


def main() -> None:
    if not mt5.initialize(TERMINAL_PATH, portable=True):
        print("MT5 initialize() failed:", mt5.last_error())
        return

    if not mt5.symbol_select(SYMBOL, True):
        print(f"Failed to select {SYMBOL}:", mt5.last_error())
        mt5.shutdown()
        return

    info = mt5.symbol_info(SYMBOL)
    tick = mt5.symbol_info_tick(SYMBOL)
    digits = info.digits if info else 2
    floor_pts = get_safe_stop_floor_pts(info, tick) if (info and tick) else 0
    acc = mt5.account_info()
    max_label = "UNLIMITED" if MAX_OPEN_BUYS is None else str(MAX_OPEN_BUYS)
    print(
        f"Connected to account={acc.login if acc else 'unknown'} server={acc.server if acc else 'unknown'} | "
        f"Symbol={SYMBOL} (point={info.point if info else '?'}, stops_level={info.trade_stops_level if info else '?'}, safe_floor={floor_pts}pts) | "
        f"Poll={POLL_SECONDS}s | Lot={LOT_SIZE} | RR=1:{RISK_REWARD_RATIO:g} | MaxBuys={max_label} | LIVE={LIVE_TRADING}\n"
    )

    last_triggered_bar_time = None

    try:
        while True:
            rates = mt5.copy_rates_from_pos(SYMBOL, TIMEFRAME, 0, 26)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            if rates is None or len(rates) < 18:
                print(f"[{now_str}] Waiting for candle data... last_error={mt5.last_error()}")
                time.sleep(POLL_SECONDS)
                continue

            closed_bars = rates[:-1]

            # 1. Update trailing stop loss on open BUY positions every 5 seconds
            update_trailing_stops(SYMBOL, MAGIC, closed_bars)

            # 2. Check last 3 closed candles for red confirmation (close < open)
            b1, b2, b3 = rates[-4], rates[-3], rates[-2]
            r1, r2, r3 = is_red_candle(b1), is_red_candle(b2), is_red_candle(b3)
            closed_ts = int(b3["time"])
            closed_utc = datetime.fromtimestamp(closed_ts, tz=timezone.utc).strftime("%H:%M UTC")
            open_buys = get_bot_buy_positions(SYMBOL, MAGIC)

            print(
                f"[{now_str}] Every {POLL_SECONDS}s Check -> "
                f"C-3({b1['open']:.{digits}f}->{b1['close']:.{digits}f}, red={r1}) | "
                f"C-2({b2['open']:.{digits}f}->{b2['close']:.{digits}f}, red={r2}) | "
                f"C-1({closed_utc} {b3['open']:.{digits}f}->{b3['close']:.{digits}f}, red={r3}) | "
                f"OpenBuys={len(open_buys)}"
            )

            if r1 and r2 and r3 and closed_ts != last_triggered_bar_time:
                if MAX_OPEN_BUYS is not None and len(open_buys) >= MAX_OPEN_BUYS:
                    print(f"   3 red candles at {closed_utc}: max open BUY limit ({MAX_OPEN_BUYS}) reached.")
                    last_triggered_bar_time = closed_ts
                else:
                    ok, msg = send_buy_order(SYMBOL, LOT_SIZE, SL_POINTS, RISK_REWARD_RATIO, MAGIC, DEVIATION)
                    last_triggered_bar_time = closed_ts
                    print(f"   {'SUCCESS' if ok else 'ERROR'}: {msg}")

            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        mt5.shutdown()
        print("MT5 session closed.")


if __name__ == "__main__":
    main()
