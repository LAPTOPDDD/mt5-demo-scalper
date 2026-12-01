"""Журнал сделок: контекст входа + результат + MAE/MFE в R-единицах.

Собирает данные из trades.json, истории сделок MT5 и текущих позиций.
Результат: journal.json (текущий срез) и journal_history.jsonl (история замеров).
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import MetaTrader5 as mt5

import mt5_data_contract as dc

# Каталог проекта: переменная окружения MT5_BASE или папка самого скрипта.
BASE = Path(os.environ.get("MT5_BASE", Path(__file__).resolve().parent))
MAGIC = 20261130

# контекст, зафиксированный в момент сканирования перед отправкой ордеров (19:13 UTC)
ENTRY_CONTEXT = {
    "USDCHF": dict(d1_vote=3, h1_vote=4, m15_vote=-2, h1_adx=41.1, h1_rsi=64.6,
                   m15_adx=26.6, m15_rsi=47.2, m15_atr=0.00071, spread_pts=4,
                   reason="H1 аптренд ADX>40, откат к EMA20/50 на M15"),
    "USDCAD": dict(d1_vote=4, h1_vote=3, m15_vote=1, h1_adx=14.2, h1_rsi=56.3,
                   m15_adx=14.1, m15_rsi=49.9, m15_atr=0.00085, spread_pts=4,
                   reason="D1 аптренд ADX>30, пробой H1 сопротивления 1.42906"),
}


def main():
    if not mt5.initialize():
        raise SystemExit("MT5 init failed")
    plans = json.loads((BASE / "trades.json").read_text(encoding="utf-8"))
    now = datetime.now(timezone.utc)
    tick0 = mt5.symbol_info_tick("USDCHF")
    offset = timedelta(seconds=tick0.time - int(now.timestamp()))
    broker_now = now + offset  # время терминала: брокерские метки времени опережают UTC
    deals = mt5.history_deals_get(now - timedelta(days=7), now + timedelta(days=1)) or []
    mine = [d for d in deals if d.magic == MAGIC]
    positions = {p.symbol: p for p in (mt5.positions_get() or []) if p.magic == MAGIC}
    orders = {o.symbol: o for o in (mt5.orders_get() or []) if o.magic == MAGIC}

    rows = []
    for p in plans:
        sym = p["symbol"]
        req = p["request"]
        entry = float(req["price"])
        sl, tp = float(p["sl"]), float(p["tp"])
        rdist = abs(entry - sl)
        risk = float(p["risk_usd"])
        ctx = dict(ENTRY_CONTEXT[sym])
        ctx.update(symbol=sym, mode=p["mode"], ticket_order=p.get("order"),
                   ticket_position=p.get("deal"), entry=entry, sl=sl, tp=tp,
                   volume=float(p["volume"]), planned_risk_usd=risk, r_distance=rdist,
                   rr_target=round(abs(tp - entry) / rdist, 2), logged_at=p["time"])
        # Паспорт легаси-данных: часоая автоматизация не должна стирать метки.
        ctx.update(bot_id=dc.LEGACY_BOT_ID, session_id="legacy", config_hash="legacy",
                   magic=MAGIC, data_contract_version="1.0",
                   legacy_note="Ночной бот. Не смешивать со скальпинг-журналом.")

        entry_deals = [d for d in mine if d.symbol == sym and d.type == mt5.DEAL_TYPE_BUY]
        exit_deals = [d for d in mine if d.symbol == sym and d.type == mt5.DEAL_TYPE_SELL]
        if entry_deals:
            t0 = datetime.fromtimestamp(entry_deals[0].time, tz=timezone.utc)
            ctx["filled_at"] = (t0 - offset).isoformat()
            ctx["actual_entry"] = entry_deals[0].price
        else:
            t0 = datetime.fromisoformat(p["time"]) + offset
            ctx["filled_at"] = None

        t1 = datetime.fromtimestamp(exit_deals[-1].time, tz=timezone.utc) if exit_deals else broker_now
        rate = mt5.copy_rates_range(sym, mt5.TIMEFRAME_M1,
                                    t0 - timedelta(minutes=1), t1 + timedelta(minutes=1))
        if rate is None or len(rate) == 0:
            rate = mt5.copy_rates_range(sym, mt5.TIMEFRAME_M5,
                                        t0 - timedelta(minutes=5), t1 + timedelta(minutes=5))
        if rate is not None and len(rate):
            highs = [r["high"] for r in rate]
            lows = [r["low"] for r in rate]
            base = ctx.get("actual_entry", entry)
            ctx["mfe_R"] = round((max(highs) - base) / rdist, 2)
            ctx["mae_R"] = round((min(lows) - base) / rdist, 2)
            ctx["bars_in_profit"] = sum(1 for h in highs if h > base)
            ctx["max_profit_usd"] = round((max(highs) - base) * float(p["volume"])
                                          * mt5.symbol_info(sym).trade_contract_size / base, 2)
            ctx["bars_held_m1"] = len(rate)

        if exit_deals:
            net = sum(d.profit + d.swap + d.commission for d in exit_deals)
            ctx.update(status="closed", exit_at=(t1 - offset).isoformat(), pnl_usd=round(net, 2),
                       r_result=round(net / risk, 2),
                       exit_reason="SL" if exit_deals[-1].price <= sl + rdist * 0.05 else "TP/other")
        elif sym in positions:
            pos = positions[sym]
            ctx.update(status="open", unrealized_usd=round(pos.profit, 2),
                       unrealized_R=round(pos.profit / risk, 2),
                       current_sl=pos.sl, current_tp=pos.tp)
        elif sym in orders:
            ctx.update(status="pending", order_price=orders[sym].price_open)
        else:
            ctx.update(status="unknown")
        rows.append(ctx)

    (BASE / "journal.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    with open(BASE / "journal_history.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(dict(snapshot_at=now.isoformat(), trades=rows), ensure_ascii=False) + "\n")
    for r in rows:
        print(f"{r['symbol']:<7} {r['status']:<8} entry={r['entry']} "
              f"mfeR={r.get('mfe_R')} maeR={r.get('mae_R')} "
              f"pnl={r.get('pnl_usd', r.get('unrealized_usd', 0))} "
              f"R={r.get('r_result', r.get('unrealized_R', 0))}")
    print("journal.json updated")
    mt5.shutdown()


if __name__ == "__main__":
    main()
