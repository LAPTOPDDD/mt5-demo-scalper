"""Контрфактика: что было бы при другом пороге безубытка.

Берёт реальные входы демона из scalp_loop_log.jsonl, поднимает M1-бары за время
жизни сделки и прогоняет одну и ту же сделку при разных breakeven_pips.
Правила как в демоне: цель +3 п., стоп -5 п., таймаут 600 с, при достижении
порога безубытка стоп переносится в entry + 1 п.

Запуск: py -3.10 be_counterfactual.py [session_id]
"""
import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import MetaTrader5 as mt5

# Каталог проекта: переменная окружения MT5_BASE или папка самого скрипта.
BASE = Path(os.environ.get("MT5_BASE", Path(__file__).resolve().parent))
LOG = BASE / "scalp_loop_log.jsonl"
BROKER_SHIFT = timedelta(hours=2)     # брокер UTC+2
TARGET, STOP, TIMEOUT_S = 3.0, 5.0, 600
BE_VARIANTS = (1.0, 2.0, 2.5, 3.0)


def pip_size(symbol):
    return 0.01 if "JPY" in symbol else 0.0001


def load_entries(session):
    opens = {}
    with open(LOG, encoding="utf-8") as f:
        for line in f:
            if session not in line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("type") == "open" and r.get("ticket"):
                opens[int(r["ticket"])] = {
                    "symbol": r["symbol"],
                    "side": r.get("side"),
                    "entry": float(r.get("entry")),
                    "t": datetime.fromisoformat(r["t"]),
                }
    return opens


BARS_CACHE = {}


def bars_for(symbol, t_utc):
    """M1-бары от момента входа. Поле time у баров идёт по времени брокера (UTC+2)."""
    rates = BARS_CACHE.get(symbol)
    if rates is None:
        rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 0, 2000)
        BARS_CACHE[symbol] = rates if rates is not None else []
        rates = BARS_CACHE[symbol]
    if len(rates) == 0:
        return []
    start_epoch = int(t_utc.replace(tzinfo=timezone.utc).timestamp()) + int(BROKER_SHIFT.total_seconds())
    out = [b for b in rates if int(b["time"]) >= start_epoch]
    return out[: TIMEOUT_S // 60 + 4]


def simulate(entry, side, pip, bars, be_pips):
    """Возвращает результат в пунктах (со знаком, в сторону прибыли)."""
    long = side == "BUY"
    sl = entry - STOP * pip if long else entry + STOP * pip
    tp = entry + TARGET * pip if long else entry - TARGET * pip
    be_done = False
    deadline = TIMEOUT_S
    for b in bars:
        elapsed = int(b["time"]) - int(bars[0]["time"])
        hi, lo = float(b["high"]), float(b["low"])
        # 1) взводим безубыток
        if not be_done:
            reached = (hi >= entry + be_pips * pip) if long else (lo <= entry - be_pips * pip)
            if reached:
                sl = entry + pip if long else entry - pip
                be_done = True
        # 2) стоп проверяем раньше цели (консервативно)
        if long:
            if lo <= sl:
                return (sl - entry) / pip
            if hi >= tp:
                return TARGET
        else:
            if hi >= sl:
                return (entry - sl) / pip
            if lo <= tp:
                return TARGET
        if elapsed >= deadline:
            return (float(b["close"]) - entry) / pip * (1 if long else -1)
    if bars:
        return (float(bars[-1]["close"]) - entry) / pip * (1 if long else -1)
    return 0.0


def main():
    session = sys.argv[1] if len(sys.argv) > 1 else "20261201T094211Z"
    entries = load_entries(session)
    if not entries:
        print("нет входов за сессию", session)
        return 1
    if not mt5.initialize():
        print("MT5 init failed")
        return 1
    cache = {}
    rows = []
    try:
        for ticket, e in entries.items():
            key = (e["symbol"], e["t"])
            if key not in cache:
                cache[key] = bars_for(e["symbol"], e["t"])
            bars = cache[key]
            if len(bars) < 2:
                continue
            pip = pip_size(e["symbol"])
            res = {be: simulate(e["entry"], e["side"], pip, bars, be) for be in BE_VARIANTS}
            rows.append((ticket, e["symbol"], res))
    finally:
        mt5.shutdown()

    print(f"сессия {session}: сделок в расчёте {len(rows)}\n")
    print(f"{'BE порог':>10}{'сумма п.':>12}{'среднее п.':>12}{'плюс':>7}{'минус':>7}{'winrate':>9}")
    for be in BE_VARIANTS:
        vals = [r[2][be] for r in rows]
        wins = [v for v in vals if v > 0]
        losses = [v for v in vals if v < 0]
        tot = sum(vals)
        print(f"{be:>10.1f}{tot:>12.1f}{tot/len(vals):>12.2f}"
              f"{len(wins):>7}{len(losses):>7}{100*len(wins)/len(vals):>8.1f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
