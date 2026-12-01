"""Компактный дайджест состояния скальпинг-бота для модели.

Идея: модель НЕ должна читать 8-мегабайтные *.jsonl. Скрипт сам
агрегирует логи инкрементально (по смещениям) и пишет digest.json
размером 2-5 КБ. Модель читает только его.

Запуск:  py -3.10 state_digest.py
Выход:   digest.json + короткая сводка в stdout
"""
import json
import os
import hashlib
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

# Каталог проекта: переменная окружения MT5_BASE или папка самого скрипта.
BASE = Path(os.environ.get("MT5_BASE", Path(__file__).resolve().parent))
STATE = BASE / ".digest_state.json"
OUT = BASE / "digest.json"
LOOP_LOG = BASE / "scalp_loop_log.jsonl"
DEC_LOG = BASE / "decisions.jsonl"
SHADOW = BASE / "shadow_journal.json"
CONFIG = BASE / "scalp_config.json"
STOP_FLAG = BASE / "scalp_stop.flag"

MAX_CLOSES = 12
MAX_POS = 10


def now_utc():
    return datetime.now(timezone.utc)


def load_state():
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_state(st):
    try:
        STATE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def iter_new_lines(path, offset):
    """Читает строки с offset, возвращает (records, new_offset)."""
    if not path.exists():
        return [], offset
    size = path.stat().st_size
    if size < offset:            # файл пересоздан
        offset = 0
    out = []
    with open(path, "rb") as f:
        f.seek(offset)
        chunk = f.read()
    new_offset = offset + len(chunk)
    # обрезаем недописанную последнюю строку
    if chunk and not chunk.endswith(b"\n"):
        cut = chunk.rfind(b"\n")
        if cut == -1:
            return [], offset
        new_offset = offset + cut + 1
        chunk = chunk[: cut + 1]
    for raw in chunk.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            out.append(json.loads(raw))
        except Exception:
            continue
    return out, new_offset


def config_hash(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:12]


def account_block():
    import MetaTrader5 as mt5
    if not mt5.initialize():
        return {"error": "mt5 init failed"}
    try:
        a = mt5.account_info()
        if a is None:
            return {"error": "account_info None"}
        pos = mt5.positions_get() or []
        orders = mt5.orders_get() or []
        tick_now = now_utc()
        positions = []
        for p in pos[:MAX_POS]:
            opened = datetime.fromtimestamp(p.time, timezone.utc)
            positions.append({
                "symbol": p.symbol, "ticket": p.ticket, "magic": p.magic,
                "volume": p.volume, "side": "BUY" if p.type == 0 else "SELL",
                "entry": p.price_open, "sl": p.sl, "tp": p.tp,
                "profit": round(p.profit, 2),
                "age_min": round((tick_now - opened).total_seconds() / 60, 1),
            })
        order_list = [{
            "symbol": o.symbol, "ticket": o.ticket, "magic": o.magic,
            "type": o.type, "price_open": o.price_open,
            "sl": o.sl, "tp": o.tp,
        } for o in orders[:MAX_POS]]
        return {
            "login": a.login, "server": a.server,
            "balance": round(a.balance, 2), "equity": round(a.equity, 2),
            "free_margin": round(a.margin_free, 2),
            "positions": positions, "positions_total": len(pos),
            "orders": order_list, "orders_total": len(orders),
        }
    finally:
        mt5.shutdown()


def summarize_loop(records, prev_realized):
    ev = {}
    closes = []
    realized = prev_realized
    last_ts = None
    session = None
    cfg_hash = None
    mode = None
    for r in records:
        t = r.get("type")
        ev[t] = ev.get(t, 0) + 1
        ts = r.get("t")
        if ts and (last_ts is None or ts > last_ts):
            last_ts = ts
        if r.get("session") or r.get("session_id"):
            session = r.get("session") or r.get("session_id")
        if r.get("config_hash"):
            cfg_hash = r.get("config_hash")
        if t == "start":
            realized = r.get("realized", realized)
        elif t in ("stop", "risk_stop"):
            realized = r.get("realized", realized)
        elif t == "close":
            closes.append({
                "t": (r.get("t") or "")[11:16],
                "symbol": r.get("symbol"), "reason": r.get("reason"),
                "pips": r.get("pips"), "net": r.get("net"),
            })
        elif t == "mode":
            mode = r.get("mode")
    return ev, closes[-MAX_CLOSES:], realized, last_ts, session, cfg_hash, mode


def summarize_decisions(records):
    d = {"skip": 0, "enter": 0, "outcomes": 0,
         "would_win": 0, "would_lose": 0, "unknown": 0}
    by_reason = {}
    for r in records:
        t = r.get("type")
        if t == "decision":
            k = r.get("decision")
            if k in ("skip", "enter"):
                d[k] += 1
        elif t == "decision_outcome":
            d["outcomes"] += 1
            cf = r.get("counterfactual") or {}
            res = cf.get("result")
            if res in ("would_win", "would_lose", "unknown"):
                d[res] += 1
            if res in ("would_win", "would_lose"):
                key = r.get("reason") or "?"
                b = by_reason.setdefault(key, {"win": 0, "lose": 0})
                b["win" if res == "would_win" else "lose"] += 1
    if d["outcomes"]:
        d["unknown_pct"] = round(100.0 * d["unknown"] / d["outcomes"], 1)
    resolved = d["would_win"] + d["would_lose"]
    if resolved:
        d["winrate_resolved_pct"] = round(100.0 * d["would_win"] / resolved, 1)
    return d, by_reason


def summarize_shadow():
    if not SHADOW.exists():
        return {"present": False}
    raw = SHADOW.read_text(encoding="utf-8").strip()
    items = None
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            items = data.get("entries") or data.get("records") or []
        else:
            items = data
    except Exception:
        items = []                      # файл в формате JSONL
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except Exception:
                continue
    if not isinstance(items, list):
        return {"present": True, "note": "unknown structure", "size": len(items)}
    res = {}
    order_sent = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        r = it.get("result") or (it.get("counterfactual") or {}).get("result") or "unknown"
        res[r] = res.get(r, 0) + 1
        if it.get("order_sent"):
            order_sent += 1
    return {"present": True, "count": len(items), "results": res,
            "order_sent": order_sent}


def tail_realized():
    """Последний известный realized по всему логу (start/stop/risk_stop)."""
    if not LOOP_LOG.exists():
        return 0.0
    val = 0.0
    try:
        with open(LOOP_LOG, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if '"realized"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("type") in ("start", "stop", "risk_stop", "heartbeat"):
                    v = r.get("realized")
                    if isinstance(v, (int, float)):
                        val = float(v)
    except Exception:
        pass
    return val


def main():
    st = load_state()
    prev_realized = st.get("realized", tail_realized())

    loop_recs, loop_off = iter_new_lines(LOOP_LOG, st.get("loop_off", 0))
    dec_recs, dec_off = iter_new_lines(DEC_LOG, st.get("dec_off", 0))

    # первый запуск: не считаем историю как «новые события»
    first_run = not st
    if first_run:
        loop_recs, dec_recs = [], []

    ev, closes, realized, last_ts, session, cfg_hash_log, mode = summarize_loop(
        loop_recs, prev_realized)
    dec, by_reason = summarize_decisions(dec_recs)

    cfg = {}
    if CONFIG.exists():
        try:
            cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}

    log_age_s = None
    if LOOP_LOG.exists():
        log_age_s = round(now_utc().timestamp() - LOOP_LOG.stat().st_mtime, 1)

    acc = account_block()
    shadow = summarize_shadow()

    flags = []
    if STOP_FLAG.exists():
        flags.append("scalp_stop.flag присутствует — демон остановлен вручную")
    if log_age_s is not None and log_age_s > 300:
        flags.append(f"лог демона молчит {log_age_s/60:.1f} мин — вероятно, не работает")
    if acc.get("error"):
        flags.append("нет связи с MT5: " + acc["error"])
    if acc.get("positions_total"):
        flags.append(f"открыто позиций: {acc['positions_total']}")
    if ev.get("risk_stop"):
        flags.append("сработал risk_stop — дневной лимит убытка выбран")
    if dec.get("outcomes") and dec.get("unknown_pct", 0) > 80:
        flags.append(f"контрфактика незрелая: unknown {dec['unknown_pct']}%")

    digest = {
        "generated_at": now_utc().isoformat(),
        "first_run": first_run,
        "account": acc,
        "daemon": {
            "log_age_s": log_age_s,
            "last_event": last_ts,
            "session": session,
            "config_hash_in_log": cfg_hash_log,
            "config_hash_now": config_hash(cfg) if cfg else None,
            "realized_cumulative": round(realized, 2),
            "mode": mode,
        },
        "new_events": ev,
        "last_closes": closes,
        "decisions_new": dec,
        "resolved_by_reason": by_reason,
        "shadow": shadow,
        "config": cfg,
        "flags": flags,
    }

    OUT.write_text(json.dumps(digest, ensure_ascii=False, indent=1), encoding="utf-8")

    st.update({
        "loop_off": loop_off, "dec_off": dec_off,
        "realized": realized, "last_run": now_utc().isoformat(),
    })
    save_state(st)

    # короткая сводка в stdout
    print("=== ДАЙДЖЕСТ", digest["generated_at"][:19], "UTC ===")
    if acc.get("error"):
        print("MT5:", acc["error"])
    else:
        print(f"баланс {acc['balance']} equity {acc['equity']} | "
              f"позиций {acc['positions_total']} ордеров {acc['orders_total']}")
        for p in acc["positions"]:
            print(f"  {p['symbol']} {p['side']} {p['volume']} entry {p['entry']} "
                  f"SL {p['sl']} TP {p['tp']} P/L {p['profit']} ({p['age_min']} мин)")
    print(f"демон: лог {log_age_s} с назад, realized {realized:+.2f}, "
          f"hash {cfg_hash_log} / {digest['daemon']['config_hash_now']}")
    print(f"новых событий: {ev or '—'}")
    print(f"решения: skip {dec['skip']}, enter {dec['enter']}, "
          f"исходов {dec['outcomes']}, resolved {dec['would_win']+dec['would_lose']}, "
          f"unknown {dec.get('unknown_pct', 0)}%")
    if closes:
        print("последние закрытия:")
        for c in closes[-5:]:
            print(f"  {c['t']} {c['symbol']} {c['reason']} {c['pips']} pips net {c['net']}")
    print("shadow:", shadow)
    if flags:
        print("ФЛАГИ:")
        for f in flags:
            print("  !", f)
    print(f"→ {OUT.name} ({OUT.stat().st_size} байт)")


if __name__ == "__main__":
    sys.exit(main())
