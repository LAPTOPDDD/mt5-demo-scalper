"""Финальная проверка перед отправкой ордера: время, котировки, позиции, уровни."""
from datetime import datetime, timezone

import MetaTrader5 as mt5
from mt5_scan import frame, indicators, trend_state

if not mt5.initialize():
    raise SystemExit("MT5 init failed")
print("machine UTC:", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
acc = mt5.account_info()
print("account:", acc.login, acc.server, "balance", acc.balance, "equity", acc.equity,
      "margin_free", acc.margin_free)
print("positions:", mt5.positions_get() or [])
print("orders:", mt5.orders_get() or [])

for sym in ("USDCAD", "USDCHF"):
    tick = mt5.symbol_info_tick(sym)
    info = mt5.symbol_info(sym)
    print(f"\n=== {sym} ===")
    print("tick time( broker epoch as UTC):",
          datetime.fromtimestamp(tick.time, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
          "bid", tick.bid, "ask", tick.ask,
          "spread pts", (tick.ask - tick.bid) / info.point,
          "digits", info.digits, "stops_level", info.trade_stops_level)
    df = frame(sym, mt5.TIMEFRAME_M15, 220)
    ind = indicators(df)
    print("last 6 closed M15 bars (broker time):")
    for i in range(-6, 0):
        r, x = df.iloc[i], ind.iloc[i]
        print(f"  {str(r['time'])[11:16]} O={r['open']:.5f} H={r['high']:.5f} "
              f"L={r['low']:.5f} C={r['close']:.5f} ema20={x['ema20']:.5f} "
              f"ema50={x['ema50']:.5f} rsi={x['rsi']:.1f} atr={x['atr']:.5f}")
    for label, tf in (("D1", mt5.TIMEFRAME_D1), ("H1", mt5.TIMEFRAME_H1)):
        d = frame(sym, tf, 220)
        i = indicators(d)
        v, l = trend_state(i)
        print(f"  {label}: close={l['close']:.5f} ema20={l['ema20']:.5f} ema50={l['ema50']:.5f} "
              f"rsi={l['rsi']:.1f} adx={l['adx']:.1f} vote={v:+d} "
              f"swing_low={d.tail(24)['low'].min():.5f} swing_high={d.tail(24)['high'].max():.5f}")
    last = ind.iloc[-1]
    print("  M15 swing low(24)=", df.tail(24)["low"].min(), " high(24)=", df.tail(24)["high"].max())
    # расчёт объёма при риске 0.5% депозита и стопе 1.5*H1 ATR
    h1i = indicators(frame(sym, mt5.TIMEFRAME_H1, 220))
    h1_atr = h1i.iloc[-1]["atr"]
    sl_dist = max(1.5 * h1_atr, 2.0 * last["atr"])
    risk = acc.balance * 0.005
    vol = risk * tick.ask / (info.trade_contract_size * sl_dist)
    step = info.volume_step
    vol = round(vol / step) * step
    print(f"  HL: H1_ATR={h1_atr:.5f} proposed_stop_dist={sl_dist:.5f} "
          f"risk_usd={risk:.2f} raw_vol={vol:.2f}")
mt5.shutdown()
