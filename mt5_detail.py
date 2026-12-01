"""Проверка свежести данных и детальный разбор кандидатов."""
import importlib.util
from datetime import datetime, timezone

import MetaTrader5 as mt5
from mt5_scan import frame, indicators, trend_state

if not mt5.initialize():
    raise SystemExit("MT5 init failed: %s" % (mt5.last_error(),))

syms = ["EURUSD", "GBPUSD", "USDJPY", "USDCAD", "USDCHF", "XAUUSD", "EURJPY"]
print("=== Последние ЗАКРЫТЫЕ бары (UTC) ===")
for s in syms:
    parts = []
    for label, tf in (("D1", mt5.TIMEFRAME_D1), ("H1", mt5.TIMEFRAME_H1), ("M15", mt5.TIMEFRAME_M15)):
        df = frame(s, tf, 60)
        parts.append(f"{label}={df.iloc[-1]['time'] if df is not None else 'NONE'}")
    print(f"{s:<8} " + "  ".join(parts))

print("\n=== lightgbm ===")
print("installed:", bool(importlib.util.find_spec("lightgbm")))

print("\n=== USDCHF: последние 24 закрытые M15-свечи ===")
df = frame("USDCHF", mt5.TIMEFRAME_M15, 220)
ind = indicators(df)
tail = df.tail(24).reset_index(drop=True)
itail = ind.tail(24).reset_index(drop=True)
for i in range(len(tail)):
    r, x = tail.iloc[i], itail.iloc[i]
    print(f"{str(r['time'])[11:16]} O={r['open']:.5f} H={r['high']:.5f} L={r['low']:.5f} C={r['close']:.5f} "
          f"ema20={x['ema20']:.5f} ema50={x['ema50']:.5f} rsi={x['rsi']:.1f} atr={x['atr']:.5f}")

last = ind.iloc[-1]
print("\nUSDCHF M15 last:", "close", last["close"], "ema20", last["ema20"],
      "ema50", last["ema50"], "rsi", last["rsi"], "adx", last["adx"],
      "atr", last["atr"])
for n in (20, 50, 96):
    win = df.tail(n)
    print(f"  low{min(n)}={win['low'].min():.5f} high{max(n)}={win['high'].max():.5f}")

for label, tf in (("H1", mt5.TIMEFRAME_H1), ("D1", mt5.TIMEFRAME_D1)):
    d = frame("USDCHF", tf, 220)
    i = indicators(d)
    v, l = trend_state(i)
    print(f"USDCHF {label}: close={l['close']:.5f} ema20={l['ema20']:.5f} ema50={l['ema50']:.5f} "
          f"rsi={l['rsi']:.1f} adx={l['adx']:.1f} +DI={l['plus_di']:.1f} -DI={l['minus_di']:.1f} vote={v:+d}")
    print(f"  swing low20={d.tail(20)['low'].min():.5f} high20={d.tail(20)['high'].max():.5f}")

info = mt5.symbol_info("USDCHF")
tick = mt5.symbol_info_tick("USDCHF")
print("\nUSDCHF spec:", "point", info.point, "digits", info.digits,
      "contract", info.trade_contract_size, "vol_min", info.volume_min,
      "vol_step", info.volume_step, "bid", tick.bid, "ask", tick.ask,
      "stops_level", info.trade_stops_level)
mt5.shutdown()
