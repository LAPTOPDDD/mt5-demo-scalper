"""Сканер технических сигналов на базе котировок MetaTrader 5.

Только читает данные: подключение к терминалу, котировки M15/H1/D1,
индикаторы EMA/RSI/ADX/ATR/Bollinger и согласование таймфреймов.
"""
import numpy as np
import pandas as pd
import MetaTrader5 as mt5
from datetime import datetime, timezone

from indicators import compute_rsi, compute_adx, compute_bollinger

SYMBOLS = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF",
           "EURJPY", "GBPJPY", "NZDUSD", "XAUUSD", "XAGUSD"]
TFS = [("D1", mt5.TIMEFRAME_D1), ("H1", mt5.TIMEFRAME_H1), ("M15", mt5.TIMEFRAME_M15)]


def frame(symbol, tf, count=220):
    rates = mt5.copy_rates_from_pos(symbol, tf, 0, count)
    if rates is None or len(rates) < 60:
        return None
    df = pd.DataFrame(rates)
    df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
    # последняя бара ещё формируется — сигналы считаем по закрытым
    return df.iloc[:-1].reset_index(drop=True)


def indicators(df):
    c, h, l = df["close"], df["high"], df["low"]
    ema20 = c.ewm(span=20, adjust=False).mean()
    ema50 = c.ewm(span=50, adjust=False).mean()
    rsi = compute_rsi(c, 14)
    adx_df = compute_adx(h, l, c, 14)
    bb = compute_bollinger(c, 20, 2.0)
    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / 14, min_periods=14).mean()
    return pd.DataFrame({
        "close": c, "ema20": ema20, "ema50": ema50, "rsi": rsi,
        "adx": adx_df["adx"], "plus_di": adx_df["plus_di"], "minus_di": adx_df["minus_di"],
        "bb_mid": bb["bb_mid"], "bb_up": bb["bb_upper"], "bb_low": bb["bb_lower"],
        "atr": atr, "high": h, "low": l,
    })


def trend_state(ind):
    last = ind.iloc[-1]
    votes = 0
    if last["close"] > last["ema20"]:
        votes += 1
    else:
        votes -= 1
    if last["ema20"] > last["ema50"]:
        votes += 1
    else:
        votes -= 1
    if last["plus_di"] > last["minus_di"] and last["adx"] > 20:
        votes += 1
    elif last["minus_di"] > last["plus_di"] and last["adx"] > 20:
        votes -= 1
    if last["close"] > last["bb_mid"]:
        votes += 1
    else:
        votes -= 1
    return votes, last


def main():
    if not mt5.initialize():
        print("MT5 INIT FAILED", mt5.last_error())
        return
    print("scan time UTC:", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    acc = mt5.account_info()
    print("account:", acc.login, acc.server, "balance", acc.balance,
          "equity", acc.equity, "trade_allowed", acc.trade_allowed)
    print()
    header = f"{'SYMBOL':<8} {'spread':>8} {'D1':>4} {'H1':>4} {'M15':>4} {'H1_ADX':>7} {'H1_RSI':>7} {'M15_RSI':>8} {'M15_ATR':>9} {'SUM':>4}"
    print(header)
    print("-" * len(header))
    results = []
    for sym in SYMBOLS:
        info = mt5.symbol_info(sym)
        tick = mt5.symbol_info_tick(sym)
        if info is None or tick is None:
            print(f"{sym:<8} нет данных")
            continue
        mt5.symbol_select(sym, True)
        spread = (tick.ask - tick.bid) / info.point if info.point else 0
        votes = {}
        last_by_tf = {}
        for label, tf in TFS:
            df = frame(sym, tf)
            if df is None:
                votes[label] = None
                continue
            ind = indicators(df)
            v, last = trend_state(ind)
            votes[label] = v
            last_by_tf[label] = (last, df.iloc[-1])
        if any(v is None for v in votes.values()):
            print(f"{sym:<8} недостаточно баров")
            continue
        h1 = last_by_tf["H1"][0]
        m15 = last_by_tf["M15"][0]
        total = votes["D1"] + votes["H1"] + votes["M15"]
        print(f"{sym:<8} {spread:>8.1f} {votes['D1']:>4} {votes['H1']:>4} {votes['M15']:>4} "
              f"{h1['adx']:>7.1f} {h1['rsi']:>7.1f} {m15['rsi']:>8.1f} {m15['atr']:>9.5f} {total:>4}")
        results.append((sym, votes, last_by_tf, spread, info, tick))
    print()
    print("Подробности по лидерам (значения на последней ЗАКРЫТОЙ свече):")
    ranked = sorted(results, key=lambda x: -abs(x[1]["D1"] + x[1]["H1"] + x[1]["M15"]))
    for sym, votes, last_by_tf, spread, info, tick in ranked[:6]:
        print(f"\n=== {sym} === bid={tick.bid} ask={tick.ask} spread={spread:.1f} pts "
              f"contract={info.trade_contract_size} vol_min={info.volume_min} step={info.volume_step}")
        for label in ("D1", "H1", "M15"):
            last, bar = last_by_tf[label]
            print(f"  {label:<3} time={bar['time']} close={last['close']:.5f} "
                  f"ema20={last['ema20']:.5f} ema50={last['ema50']:.5f} "
                  f"rsi={last['rsi']:.1f} adx={last['adx']:.1f} "
                  f"+DI={last['plus_di']:.1f} -DI={last['minus_di']:.1f} "
                  f"atr={last['atr']:.5f} vote={votes[label]:+d}")
    mt5.shutdown()


if __name__ == "__main__":
    main()
