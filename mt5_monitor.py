"""Сопровождение демо-позиций MetaTrader 5 с жёсткими правилами выхода.

Запуск: python mt5_monitor.py
Правила:
  - SL/TP выставлены брокером при открытии; скрипт их не снимает.
  - profit >= 1.0R  -> SL в безубыток + 5 пунктов.
  - profit >= 1.5R  -> SL на entry + 0.8R.
  - H1 развернулся вниз (голос <= -2) и позиция в минусе -> закрыть.
  - M15 закрылся ниже EMA50 с RSI < 35 и убыток > 0.5R -> закрыть.
  - Отложенный buy-stop отменяется, если H1 стал медвежим.
  - Разворот позиции НЕ делается автоматически: только после выхода и нового сигнала.
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import MetaTrader5 as mt5
from mt5_scan import frame, indicators, trend_state

# Каталог проекта: переменная окружения MT5_BASE или папка самого скрипта.
BASE = Path(os.environ.get("MT5_BASE", Path(__file__).resolve().parent))
MAGIC = 20261130
LOG = BASE / "monitor_log.jsonl"


def load_plan():
    with open(BASE / "trades.json", encoding="utf-8") as f:
        data = json.load(f)
    return {d["symbol"]: d for d in data if d.get("retcode") == 10009}


def fill(info):
    if info.filling_mode & 2:
        return mt5.ORDER_FILLING_IOC
    if info.filling_mode & 1:
        return mt5.ORDER_FILLING_FOK
    return mt5.ORDER_FILLING_RETURN


def act_modify(pos, sl):
    return mt5.order_send(dict(action=mt5.TRADE_ACTION_SLTP, position=pos.ticket,
                               symbol=pos.symbol, sl=sl, tp=pos.tp))


def act_close(pos, tick, reason):
    info = mt5.symbol_info(pos.symbol)
    typ = mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
    price = tick.bid if pos.type == mt5.POSITION_TYPE_BUY else tick.ask
    return mt5.order_send(dict(action=mt5.TRADE_ACTION_DEAL, symbol=pos.symbol,
                               volume=pos.volume, type=typ, position=pos.ticket,
                               price=price, type_filling=fill(info),
                               comment=f"mark_exit_{reason}"))


def act_remove(order):
    return mt5.order_send(dict(action=mt5.TRADE_ACTION_REMOVE, order=order.ticket))


def main():
    if not mt5.initialize():
        raise SystemExit("MT5 init failed")
    plan = load_plan()
    events = []
    positions = [p for p in (mt5.positions_get() or []) if p.magic == MAGIC]
    orders = [o for o in (mt5.orders_get() or []) if o.magic == MAGIC]
    a = mt5.account_info()
    print("time UTC:", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
          "balance", a.balance, "equity", a.equity)

    for p in positions:
        pl = plan.get(p.symbol, {})
        risk = float(pl.get("risk_usd", 1.0))
        # восстанавливаем цену входа из лога заявки
        req = pl.get("request", {})
        entry0 = float(req.get("price", p.price_open))
        sl0 = float(pl.get("sl", p.sl))
        rdist = abs(entry0 - sl0) or 1e-9
        rnow = p.profit / risk if risk else 0
        h1 = indicators(frame(p.symbol, mt5.TIMEFRAME_H1, 220))
        hv, _ = trend_state(h1)
        m15df = frame(p.symbol, mt5.TIMEFRAME_M15, 220)
        m15 = indicators(m15df)
        mv, _ = trend_state(m15)
        tick = mt5.symbol_info_tick(p.symbol)
        action = "hold"
        reason = ""
        if hv <= -2 and p.profit < 0:
            res = act_close(p, tick, "h1_reversal")
            action, reason = "close", "H1 развернулся вниз, позиция в минусе"
        elif mv <= -2 and m15.iloc[-1]["rsi"] < 35 and rnow < -0.5:
            res = act_close(p, tick, "m15_breakdown")
            action, reason = "close", "M15 сломал EMA50, RSI<35"
        elif rnow >= 1.5 and p.sl < entry0 + 0.8 * rdist:
            new_sl = round(entry0 + 0.8 * rdist, mt5.symbol_info(p.symbol).digits)
            res = act_modify(p, new_sl)
            action, reason = "trail", f"SL -> {new_sl} (1.5R)"
        elif rnow >= 1.0 and p.sl < entry0 + 0.00005:
            new_sl = round(entry0 + 0.00005, mt5.symbol_info(p.symbol).digits)
            res = act_modify(p, new_sl)
            action, reason = "breakeven", f"SL -> {new_sl}"
        else:
            res = None
        if res is not None:
            print(f"  {p.symbol} ACTION {action}: {reason}; result:", res.retcode, res.comment)
        else:
            print(f"  {p.symbol} hold: profit={p.profit:.2f} R={rnow:.2f} H1vote={hv:+d} M15vote={mv:+d} "
                  f"sl={p.sl} tp={p.tp}")
        events.append(dict(t=datetime.now(timezone.utc).isoformat(), symbol=p.symbol,
                           action=action, reason=reason, profit=p.profit, r=round(rnow, 2),
                           h1_vote=hv, m15_vote=mv, retcode=getattr(res, "retcode", None)))

    for o in orders:
        h1 = indicators(frame(o.symbol, mt5.TIMEFRAME_H1, 220))
        hv, _ = trend_state(h1)
        action, reason, res = "hold", "", None
        if hv <= -2:
            res = act_remove(o)
            action, reason = "cancel", "H1 развернулся вниз"
        print(f"  order {o.symbol} {action}: price={o.price_open} H1vote={hv:+d} "
              f"retcode={getattr(res, 'retcode', None)} reason={reason}")
        events.append(dict(t=datetime.now(timezone.utc).isoformat(), symbol=o.symbol,
                           action=action, reason=reason, retcode=getattr(res, "retcode", None)))

    with open(LOG, "a", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    a = mt5.account_info()
    print("final: balance", a.balance, "equity", a.equity)
    mt5.shutdown()


if __name__ == "__main__":
    main()
