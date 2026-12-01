"""Отправка двух демо-ордеров с фиксированным риском. Только демо-счёт."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import MetaTrader5 as mt5

MAGIC = 20261130
PLANS = [
    dict(symbol="USDCHF", mode="market", risk_pct=0.5, sl=0.83920, tp=0.84500,
         expected_ask=(0.8390, 0.8435), comment="mark_mtf_usdchf"),
    dict(symbol="USDCAD", mode="buy_stop", entry=1.42915, risk_pct=0.4,
         sl=1.42500, tp=1.43745, expected_ask=(1.4250, 1.4300), comment="mark_mtf_usdcad"),
]


def filling_mode(info):
    # битовая маска: 1=FOK, 2=IOC, 4=RETURN
    if info.filling_mode & 2:
        return mt5.ORDER_FILLING_IOC
    if info.filling_mode & 1:
        return mt5.ORDER_FILLING_FOK
    return mt5.ORDER_FILLING_RETURN


if not mt5.initialize():
    raise SystemExit("MT5 init failed: %s" % (mt5.last_error(),))
acc = mt5.account_info()
if acc.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
    raise SystemExit("НЕ демо-счёт — отмена")
if mt5.positions_get() or mt5.orders_get():
    raise SystemExit("Уже есть позиции/ордера — отмена, чтобы не мешать")

log = []
for plan in PLANS:
    sym = plan["symbol"]
    info = mt5.symbol_info(sym)
    tick = mt5.symbol_info_tick(sym)
    mt5.symbol_select(sym, True)
    ask, bid = tick.ask, tick.bid
    if not (plan["expected_ask"][0] <= ask <= plan["expected_ask"][1]):
        print(sym, "цена ушла от ожидаемой, пропуск:", ask)
        continue
    if plan["mode"] == "market":
        entry = ask
        action = mt5.TRADE_ACTION_DEAL
        order_type = mt5.ORDER_TYPE_BUY
    else:
        entry = plan["entry"]
        action = mt5.TRADE_ACTION_PENDING
        order_type = mt5.ORDER_TYPE_BUY_STOP
        if entry <= ask + info.trade_stops_level * info.point:
            print(sym, "buy-stop слишком близко к рынку, пропуск")
            continue
    dist = entry - plan["sl"]
    if dist <= 0:
        print(sym, "некорректный стоп, пропуск")
        continue
    risk = acc.balance * plan["risk_pct"] / 100.0
    vol = risk * entry / (info.trade_contract_size * dist)
    vol = max(info.volume_min, round(vol / info.volume_step) * info.volume_step)
    real_risk = vol * info.trade_contract_size * dist / entry
    print(f"\n{plan['mode']} {sym}: ask={ask} entry={entry} sl={plan['sl']} tp={plan['tp']} "
          f"vol={vol:.2f} planned_risk={risk:.2f} calculated_risk={real_risk:.2f} "
          f"filling_mode={info.filling_mode}")

    req = dict(
        action=action,
        symbol=sym,
        volume=vol,
        type=order_type,
        price=entry,
        sl=plan["sl"],
        tp=plan["tp"],
        magic=MAGIC,
        comment=plan["comment"],
        type_time=mt5.ORDER_TIME_GTC,
        type_filling=filling_mode(info),
    )
    res = mt5.order_send(req)
    print("order_send result:", res)
    log.append(dict(time=datetime.now(timezone.utc).isoformat(), symbol=sym,
                    mode=plan["mode"], request={k: str(v) for k, v in req.items()},
                    retcode=res.retcode, comment=res.comment,
                    order=res.order, deal=res.deal, volume=vol,
                    sl=plan["sl"], tp=plan["tp"], risk_usd=real_risk))

TRADES_PATH = Path(os.environ.get("MT5_BASE", Path(__file__).resolve().parent)) / "trades.json"
with open(TRADES_PATH, "w", encoding="utf-8") as f:
    json.dump(log, f, ensure_ascii=False, indent=2)
print("\n=== состояние счёта ===")
print("positions:", mt5.positions_get() or [])
print("orders:", mt5.orders_get() or [])
a = mt5.account_info()
print("balance", a.balance, "equity", a.equity, "margin", a.margin, "free", a.margin_free)
mt5.shutdown()
