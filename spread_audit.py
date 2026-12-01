"""Сколько стоила торговля в спреде — отдельно от качества сигнала.

Для каждой закрытой позиции считает:
  - валовой результат в пунктах с учётом направления (что дал рынок);
  - цену пункта в USD по контракту и курсу валюты котировки;
  - стоимость спреда в USD (спред на входе x цена пункта);
  - результат до спреда = факт + стоимость спреда.

Запуск: py -3.10 spread_audit.py [часы_назад]
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import MetaTrader5 as mt5

# Каталог проекта: переменная окружения MT5_BASE или папка самого скрипта.
BASE = Path(os.environ.get("MT5_BASE", Path(__file__).resolve().parent))
DECISIONS = BASE / "decisions.jsonl"
MAGIC = 20261201
BROKER_SHIFT = timedelta(hours=2)


def pip_size(symbol):
    return 0.01 if "JPY" in symbol else 0.0001


def usd_rate(quote):
    """Сколько USD стоит одна единица валюты котировки."""
    if quote == "USD":
        return 1.0
    for cand, invert in ((quote + "USD", False), ("USD" + quote, True)):
        t = mt5.symbol_info_tick(cand)
        if t and t.bid:
            return (1.0 / t.bid) if invert else t.bid
    return None


def pip_value_usd(symbol, volume, cache):
    """Стоимость одного пункта в USD для заданного объёма."""
    quote = symbol[3:6]
    if quote not in cache:
        cache[quote] = usd_rate(quote)
    rate = cache[quote]
    if not rate:
        return None
    return volume * 100000.0 * pip_size(symbol) * rate


def load_spreads():
    """ticket -> спред на входе (пункты) из журнала решений."""
    out = {}
    if not DECISIONS.exists():
        return out
    with open(DECISIONS, encoding="utf-8") as f:
        for line in f:
            if '"enter"' not in line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("decision") != "enter":
                continue
            ticket = r.get("ticket")
            ctx = r.get("context") or {}
            sp = ctx.get("spread_pips")
            if ticket and sp is not None:
                out[int(ticket)] = float(sp)
    return out


def collect(hours_back):
    end = datetime.now() + BROKER_SHIFT
    start = end - timedelta(hours=hours_back)
    deals = mt5.history_deals_get(start, end) or []
    deals = [d for d in deals if d.magic == MAGIC]

    pos = {}
    for d in deals:
        p = pos.setdefault(d.position_id, {"symbol": d.symbol, "volume": 0.0,
                                           "ticket": d.position_id})
        if d.entry == 0:
            p["in_price"] = d.price
            p["volume"] = d.volume
            p["open_time"] = d.time
            p["side"] = "BUY" if d.type == 0 else "SELL"
        elif d.entry == 1:
            p["out_price"] = d.price
            p["profit"] = d.profit
            p["close_time"] = d.time
    return [p for p in pos.values() if "in_price" in p and "out_price" in p]


def main():
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
    if not mt5.initialize():
        print("MT5 init failed")
        return 1
    try:
        trades = collect(hours)
    finally:
        mt5.shutdown()

    spreads = load_spreads()
    rows = []
    rate_cache = {}
    for t in trades:
        pip = pip_size(t["symbol"])
        raw = (t["out_price"] - t["in_price"]) / pip
        gross = raw if t.get("side") == "BUY" else -raw
        pv = pip_value_usd(t["symbol"], t["volume"], rate_cache) or 0.10
        sp = spreads.get(t.get("ticket")) if t.get("ticket") else None
        if sp is None:
            sp = 0.0
        rows.append({
            "symbol": t["symbol"],
            "net": t.get("profit", 0.0),
            "gross_pips": gross,
            "spread_pips": sp,
            "usd_per_pip": pv,
            "spread_usd": sp * pv,
        })

    if not rows:
        print("нет закрытых сделок за период")
        return 0

    net = sum(r["net"] for r in rows)
    sp_cost = sum(r["spread_usd"] for r in rows)
    gross_usd = net + sp_cost
    n = len(rows)
    covered = sum(1 for r in rows if r["spread_pips"] > 0)

    print(f"Период: последние {hours:g} ч | закрытых позиций: {n}")
    print(f"Спред известен по {covered} из {n} сделок\n")
    print(f"{'Факт (после спреда)':<28}{net:>10.2f} USD   {net/n:>+8.3f} на сделку")
    print(f"{'Стоимость спреда':<28}{-sp_cost:>10.2f} USD   {-sp_cost/n:>+8.3f} на сделку")
    print(f"{'До спреда (валовой)':<28}{gross_usd:>10.2f} USD   {gross_usd/n:>+8.3f} на сделку")
    print()
    print(f"Средний спред на входе: {sum(r['spread_pips'] for r in rows)/n:.2f} п.")
    print(f"Средний валовой ход:    {sum(r['gross_pips'] for r in rows)/n:+.2f} п.")

    by_sym = {}
    for r in rows:
        b = by_sym.setdefault(r["symbol"], {"n": 0, "net": 0.0, "sp": 0.0})
        b["n"] += 1
        b["net"] += r["net"]
        b["sp"] += r["spread_usd"]
    print("\nПо парам (факт / спред):")
    for s, b in sorted(by_sym.items(), key=lambda kv: kv[1]["net"]):
        print(f"  {s:<8}{b['n']:>3} сд.   {b['net']:>+7.2f} USD   спред {-b['sp']:>+6.2f} USD")

    print("\nПо величине спреда на входе:")
    buckets = [("<= 0.3 п.", lambda x: x <= 0.3),
               ("0.3-0.6 п.", lambda x: 0.3 < x <= 0.6),
               ("> 0.6 п.", lambda x: x > 0.6)]
    for name, cond in buckets:
        sub = [r for r in rows if cond(r["spread_pips"])]
        if not sub:
            continue
        n_b = len(sub)
        net_b = sum(r["net"] for r in sub)
        sp_b = sum(r["spread_usd"] for r in sub)
        print(f"  {name:<11}{n_b:>3} сд.   факт {net_b:>+7.2f} USD   "
              f"до спреда {net_b + sp_b:>+6.2f} USD   на сделку {net_b/n_b:>+.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
