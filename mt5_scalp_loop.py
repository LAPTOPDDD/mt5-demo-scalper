"""Непрерывный скальпер на демо-счёте MT5. Журнал решений, не журнал сделок.

Принципы:
  - тишина — результат, а не повод ослаблять фильтры;
  - каждое «нет» пишется в decision_log с одной причиной и результатом через 90 секунд;
  - параметры читаются из scalp_config.json каждый цикл, без перезапуска;
  - перезапуск только при изменении кода;
  - после долгой тишины фильтры не слабеют, а ужесточаются (пробой M5/20 + M15).
"""
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import MetaTrader5 as mt5

import mt5_data_contract as dc

# Каталог проекта: переменная окружения MT5_BASE или папка самого скрипта.
BASE = Path(os.environ.get("MT5_BASE", Path(__file__).resolve().parent))
TRADE_LOG = BASE / "scalp_loop_log.jsonl"
DECISION_LOG = BASE / "scalp_decision_log.jsonl"
DECISIONS_CANONICAL = BASE / "decisions.jsonl"
DECISIONS_SNAPSHOT = BASE / "decisions.json"
SHADOW_LOG = BASE / "shadow_journal.json"
QUARANTINE_LOG = BASE / "quarantine.jsonl"
CONFIG_PATH = BASE / "scalp_config.json"
STOP_FLAG = BASE / "scalp_stop.flag"
PID_FILE = BASE / "scalp_daemon.pid"
HEARTBEAT = BASE / "daemon_heartbeat.json"

MAGIC = dc.MAGIC
# Пары можно менять из scalp_config.json (ключ "symbols") без перезапуска.
# Отбор — по стоимости спреда: при цели 3 пункта вход дороже 0.4 пункта
# съедает преимущество целиком.
DEFAULT_SYMBOLS = (
    "EURUSD", "GBPUSD", "USDJPY", "EURJPY", "GBPJPY", "AUDUSD",
    "USDCAD", "USDCHF", "NZDUSD", "AUDJPY", "EURAUD", "GBPAUD",
)
SYMBOLS = list(DEFAULT_SYMBOLS)
SESSION = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

DEFAULT_CONFIG = {
    "lot": 0.01,
    "magic": MAGIC,
    "target_pips": 3.0,
    "breakeven_pips": 1.0,
    "sl_pips": 5.0,
    "timeout_s": 600,
    "min_atr_m5": 1.5,
    "max_spread_pips": 0.6,
    "min_atr_spread_ratio": 12.0,
    "require_m1_breakout": True,
    "breakout_bars_m1": 5,
    "quiet_tighten_min": 15,
    "strict_breakout_bars_m5": 20,
    "require_m15_impulse": True,
    "max_concurrent": 3,
    "max_daily_loss": 3.0,
    "scan_every_cycles": 3,
    "loop_sleep_s": 2,
    "counterfactual_s": 90,
    "summary_every_min": 10,
    "shadow_every": 10,
}

PRINT_TYPES = {
    "connected", "start", "config_change", "open", "open_failed",
    "breakeven", "close", "position_gone", "risk_stop", "stop",
    "decision_summary",
}
TRADE_EVENT_TYPES = {"open", "close", "position_gone", "breakeven", "open_failed"}
_PASSPORT = dc.passport(SESSION, DEFAULT_CONFIG)
_CANONICAL = []
_SHADOW_COUNTER = 0


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def set_passport(cfg):
    global _PASSPORT
    _PASSPORT = dc.passport(SESSION, cfg)


def write_event(path, event, print_it=False):
    record = {"t": now_iso(), "session": SESSION, **_PASSPORT, **event}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    if print_it or event.get("type") in PRINT_TYPES:
        print(json.dumps(record, ensure_ascii=False), flush=True)
    return record


def log_trade(**event):
    if event.get("type") in TRADE_EVENT_TYPES:
        candidate = dict(event)
        candidate.setdefault("volume", 0.01)
        candidate.setdefault("magic", MAGIC)
        candidate, status = dc.sanitize(candidate)
        if status != "accepted":
            dc.write_jsonl(QUARANTINE_LOG, {"t": now_iso(), **candidate})
            print(f"QUARANTINE {status}: {candidate['validation']['problems']}", flush=True)
        event = candidate
    return write_event(TRADE_LOG, event, print_it=True)


def log_decision(**event):
    write_event(DECISION_LOG, event, print_it=False)


def log_canonical(record):
    """Канонический поток решений для мета-петли."""
    record = {"t": now_iso(), **_PASSPORT, **record}
    dc.write_jsonl(DECISIONS_CANONICAL, record)
    _CANONICAL.append(record)
    return record


def load_config():
    if not CONFIG_PATH.exists():
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
    with open(CONFIG_PATH, encoding="utf-8") as f:
        raw = json.load(f)
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(raw)
    digest = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:12]
    return cfg, digest


def load_state(day=None):
    """Состояние демона. realized считается ТОЛЬКО за текущие сутки.

    Раньше суммировались все close-записи файла за всё время, из-за чего
    дневной лимит убытка выбирался один раз и больше не сбрасывался.
    """
    realized = 0.0
    opened = {}
    max_seq = 0
    last_open_epoch = 0.0
    day = day or datetime.now().strftime("%Y-%m-%d")
    if not TRADE_LOG.exists():
        return realized, opened, max_seq, last_open_epoch
    with open(TRADE_LOG, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                continue
            seq = r.get("seq")
            if isinstance(seq, int):
                max_seq = max(max_seq, seq)
            kind = r.get("type")
            if kind == "open":
                try:
                    epoch = datetime.fromisoformat(r["t"]).timestamp()
                except Exception:
                    epoch = time.time()
                last_open_epoch = max(last_open_epoch, epoch)
                opened[int(r["ticket"])] = {
                    "epoch": epoch,
                    "symbol": r.get("symbol"),
                    "seq": seq or 0,
                    "be_done": False,
                }
            elif kind in ("close", "position_gone"):
                opened.pop(int(r.get("ticket", 0)), None)
                if isinstance(r.get("net"), (int, float)) and str(r.get("t", "")).startswith(day):
                    realized += float(r["net"])
    return round(realized, 2), opened, max_seq, last_open_epoch


def acquire_lock():
    """Один экземпляр демона. Возвращает True, если можно стартовать."""
    if PID_FILE.exists():
        try:
            old = int(PID_FILE.read_text(encoding="utf-8").strip() or 0)
        except Exception:
            old = 0
        if old and old != os.getpid():
            try:
                os.kill(old, 0)          # проверка существования процесса
                return False
            except OSError:
                pass                     # процесс мёртв — берём лок
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    return True


def release_lock():
    try:
        if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            PID_FILE.unlink()
    except Exception:
        pass


def write_heartbeat(cycle, realized, cfg_hash):
    try:
        HEARTBEAT.write_text(json.dumps({
            "ts": datetime.now(timezone.utc).isoformat(),
            "pid": os.getpid(),
            "cycle": cycle,
            "realized_today": round(realized, 2),
            "config_hash": cfg_hash,
            "session": SESSION,
        }, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def pip_size(symbol):
    return 0.01 if "JPY" in symbol else 0.0001


def connect():
    while True:
        if STOP_FLAG.exists():
            return None
        if mt5.initialize():
            acc = mt5.account_info()
            if acc and acc.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO and acc.trade_allowed:
                log_trade(type="connected", account=acc.login, server=acc.server,
                          balance=acc.balance, equity=acc.equity)
                return acc
            mt5.shutdown()
        log_trade(type="connect_error", last_error=str(mt5.last_error()))
        time.sleep(5)


def calc(symbol, tf, bars=60):
    rates = mt5.copy_rates_from_pos(symbol, tf, 0, bars)
    if rates is None or len(rates) < bars:
        return None
    df = pd.DataFrame(rates).iloc[:-1]
    c = df["close"]
    e7 = c.ewm(span=7, adjust=False).mean().iloc[-1]
    e21 = c.ewm(span=21, adjust=False).mean().iloc[-1]
    tr = pd.concat([df.high - df.low, (df.high - c.shift()).abs(),
                    (df.low - c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / 14, min_periods=14).mean().iloc[-1]
    up, down = df.high.diff(), -df.low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    atr_safe = float(atr) if float(atr) > 0 else 1e-12
    pdi = 100 * plus_dm.ewm(alpha=1 / 14).mean() / atr_safe
    mdi = 100 * minus_dm.ewm(alpha=1 / 14).mean() / atr_safe
    denom = (pdi + mdi).replace(0, float("nan"))
    dx = 100 * (pdi - mdi).abs() / denom
    adx_value = dx.ewm(alpha=1 / 14).mean().iloc[-1]
    adx = float(adx_value) if pd.notna(adx_value) else 0.0
    return {"dir": 1 if e7 > e21 else -1, "atr": atr, "adx": adx, "df": df}


def scan_symbols(cfg, exclude, quiet_min):
    """Возвращает лучший сигнал и все причины «нет» по каждому символу.

    Причины больше не однопозиционные: на одной итерации цена, спред и ATR
    могут отказать одновременно. Для мета-петли это-critical: одна причина
    ломает статистику.
    """
    best = None
    skips = []
    strict = quiet_min >= float(cfg["quiet_tighten_min"])
    for symbol in SYMBOLS:
        if symbol in exclude:
            continue
        info = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol)
        if info is None or tick is None:
            skips.append(dict(symbol=symbol, direction=0, entry_ref=None,
                              reasons=["no_data"], reason="no_data"))
            continue
        pip = pip_size(symbol)
        spread = (tick.ask - tick.bid) / pip
        m1 = calc(symbol, mt5.TIMEFRAME_M1, 60)
        m5 = calc(symbol, mt5.TIMEFRAME_M5, 60)
        if m1 is None or m5 is None:
            skips.append(dict(symbol=symbol, direction=0, entry_ref=None,
                              reasons=["no_bars"], reason="no_bars"))
            continue
        direction = m1["dir"]
        reasons = []
        atr_pips = m5["atr"] / pip
        if m5["dir"] != direction:
            reasons.append("m1_m5_disagree")
        if spread > float(cfg["max_spread_pips"]):
            reasons.append("spread")
        if atr_pips < float(cfg["min_atr_m5"]):
            reasons.append("atr")
        ratio_min = float(cfg.get("min_atr_spread_ratio", 0.0) or 0.0)
        if ratio_min > 0 and spread > 0 and atr_pips / spread < ratio_min:
            reasons.append("atr_spread_ratio")
        if strict:
            look_m5 = int(cfg["strict_breakout_bars_m5"])
            ref5 = m5["df"].iloc[-look_m5:]
            last_close = float(m1["df"].iloc[-1]["close"])
            ok = (last_close > ref5.high.max()) if direction == 1 else (last_close < ref5.low.min())
            if not ok:
                reasons.append("no_breakout_m5_20")
            if cfg["require_m15_impulse"]:
                m15 = calc(symbol, mt5.TIMEFRAME_M15, 60)
                if m15 is None:
                    reasons.append("no_m15_data")
                else:
                    ref15 = m15["df"].iloc[-20:-1]
                    c15 = float(m15["df"].iloc[-1]["close"])
                    ok15 = (c15 > ref15.high.max()) if direction == 1 else (c15 < ref15.low.min())
                    if not ok15:
                        reasons.append("no_m15_impulse")
        elif cfg["require_m1_breakout"]:
            look1 = int(cfg["breakout_bars_m1"])
            ref1 = m1["df"].iloc[-look1 - 1:-1]
            last_close = float(m1["df"].iloc[-1]["close"])
            ok = (last_close > ref1.high.max()) if direction == 1 else (last_close < ref1.low.min())
            if not ok:
                reasons.append("no_breakout_m1_5")
        context = dict(
            spread_pips=round(spread, 2),
            atr5_pips=round(atr_pips, 2),
            adx_m1=round(float(m1["adx"]), 1),
            adx_m5=round(float(m5["adx"]), 1),
            regime=dc.classify_regime(atr_pips, cfg["min_atr_m5"]),
        )
        if reasons:
            entry_ref = tick.ask if direction == 1 else tick.bid
            skips.append(dict(symbol=symbol, direction=direction, entry_ref=entry_ref,
                              reasons=reasons, reason=reasons[0], **context))
            continue
        score = atr_pips / max(spread, 0.1)
        signal = {
            "symbol": symbol,
            "direction": direction,
            "score": round(score, 2),
            "spread_pips": round(spread, 2),
            "atr5_pips": round(atr_pips, 2),
            "adx_m1": round(float(m1["adx"]), 1),
            "adx_m5": round(float(m5["adx"]), 1),
            "regime": context["regime"],
            "strict": strict,
        }
        if best is None or score > best["score"]:
            best = signal
    return best, skips, strict


def open_trade(signal, seq, decision_id, cfg):
    symbol = signal["symbol"]
    pip = pip_size(symbol)
    tick = mt5.symbol_info_tick(symbol)
    buy = signal["direction"] == 1
    entry = tick.ask if buy else tick.bid
    sl = round(entry - float(cfg["sl_pips"]) * pip, 5) if buy \
        else round(entry + float(cfg["sl_pips"]) * pip, 5)
    request = dict(
        action=mt5.TRADE_ACTION_DEAL,
        symbol=symbol,
        volume=float(cfg["lot"]),
        type=mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL,
        price=entry,
        sl=sl,
        tp=0.0,
        magic=MAGIC,
        comment=f"scalp_{seq}",
        type_time=mt5.ORDER_TIME_GTC,
        type_filling=mt5.ORDER_FILLING_FOK,
    )
    result = mt5.order_send(request)
    if result is None or result.retcode != 10009:
        log_trade(type="open_failed", seq=seq, decision_id=decision_id,
                  symbol=symbol, retcode=getattr(result, "retcode", None),
                  comment=getattr(result, "comment", None))
        return None
    log_trade(type="open", seq=seq, decision_id=decision_id, ticket=result.order,
              deal=result.deal, symbol=symbol, side="BUY" if buy else "SELL",
              entry=entry, sl=sl, spread_pips=signal["spread_pips"],
              atr5_pips=signal["atr5_pips"], strict=signal["strict"])
    return result.order


def net_of(ticket):
    deals = mt5.history_deals_get(position=ticket) or []
    return round(sum(float(d.profit) for d in deals), 2)


def evaluate_positions(positions, opened, realized, cfg):
    target = float(cfg["target_pips"])
    be_pips = float(cfg["breakeven_pips"])
    timeout = float(cfg["timeout_s"])
    for p in positions:
        ticket = p.ticket
        meta = opened.get(ticket)
        if meta is None:
            meta = {"epoch": time.time(), "symbol": p.symbol, "seq": 0,
                    "be_done": False}
            opened[ticket] = meta
        elapsed = time.time() - meta["epoch"]
        tick = mt5.symbol_info_tick(p.symbol)
        if tick is None:
            continue
        pip = pip_size(p.symbol)
        buy = p.type == mt5.POSITION_TYPE_BUY
        pips = (tick.bid - p.price_open) / pip if buy else (p.price_open - tick.ask) / pip
        close_type = mt5.ORDER_TYPE_SELL if buy else mt5.ORDER_TYPE_BUY
        price = tick.bid if buy else tick.ask
        if (not meta.get("be_done")) and pips >= be_pips:
            new_sl = round(p.price_open + pip, 5) if buy else round(p.price_open - pip, 5)
            sl_ok = (p.sl < new_sl) if buy else (p.sl > new_sl)
            if sl_ok:
                res = mt5.order_send(dict(action=mt5.TRADE_ACTION_SLTP,
                                          position=p.ticket, symbol=p.symbol,
                                          sl=new_sl, tp=p.tp))
                meta["be_done"] = True
                log_trade(type="breakeven", seq=meta["seq"], ticket=ticket,
                          new_sl=new_sl, retcode=getattr(res, "retcode", None))
        if pips >= target or elapsed >= timeout:
            reason = "target" if pips >= target else "timeout"
            res = mt5.order_send(dict(
                action=mt5.TRADE_ACTION_DEAL, symbol=p.symbol, volume=p.volume,
                type=close_type, position=p.ticket, price=price, magic=MAGIC,
                comment=f"scalp_close_{reason}", type_time=mt5.ORDER_TIME_GTC,
                type_filling=mt5.ORDER_FILLING_FOK))
            net = net_of(ticket)
            log_trade(type="close", seq=meta["seq"], ticket=ticket, reason=reason,
                      pips=round(pips, 2), price=price, net=net,
                      duration_s=round(elapsed, 1),
                      retcode=getattr(res, "retcode", None))
            realized = round(realized + net, 2)
            opened.pop(ticket, None)
    return realized


def register_pending(pending, skips, cfg, now):
    global _SHADOW_COUNTER
    for skip in skips:
        symbol = skip["symbol"]
        direction = skip.get("direction", 0)
        entry_ref = skip.get("entry_ref")
        reasons = skip.get("reasons", [skip.get("reason", "unknown")])
        reason = skip.get("reason", reasons[0])
        mask = dc.encode_reasons(reasons)
        did = f"{int(now * 1000)}_{symbol}"
        due = now + float(cfg["counterfactual_s"])
        h1 = calc(symbol, mt5.TIMEFRAME_H1, 60)
        context = dict(skip)
        context.setdefault("spread_pips", None)
        context["adx_h1"] = round(float(h1["adx"]), 1) if h1 else None
        log_decision(type="decision", decision="skip", decision_id=did,
                     symbol=symbol, reason=reason, reasons=reasons,
                     reason_mask=mask, direction=direction,
                     entry_ref=entry_ref, target=cfg["target_pips"],
                     sl=cfg["sl_pips"],
                     cf_due=datetime.fromtimestamp(due, timezone.utc).isoformat())
        log_canonical(dict(
            type="decision", decision="skip", decision_id=did,
            pair=symbol, timestamp=now_iso(),
            context=context,
            votes={"M1": direction, "M5": direction if "m1_m5_disagree" not in reasons else -direction,
                   "M15": 0, "D1": 0, "H1": 0},
            votes_note="D1/H1 не участвуют в скальпере; M15 только в strict-режиме",
            reason_vector=mask,
            reasons=reasons,
            regime=skip.get("regime", "unknown"),
            counterfactual={"status": "pending",
                            "due": datetime.fromtimestamp(due, timezone.utc).isoformat()},
            entry_ref=entry_ref,
        ))
        if entry_ref is None or reason in ("no_data", "no_bars"):
            continue
        _SHADOW_COUNTER += 1
        shadow = (_SHADOW_COUNTER % int(cfg.get("shadow_every", 10)) == 0)
        pending[did] = {
            "symbol": symbol,
            "direction": direction,
            "entry_ref": entry_ref,
            "reason": reason,
            "reasons": reasons,
            "reason_mask": mask,
            "spread_pips": skip.get("spread_pips", 0.0),
            "pip": pip_size(symbol),
            "t_epoch": now,
            "due": due,
            "max_fav": -1e9,
            "max_adv": 1e9,
            "result": None,
            "shadow": shadow,
        }


def update_counterfactual(pending, cfg):
    """Контрфактика: стоп проверяется РАНЬШЕ цели, спред -- в худшую сторону."""
    now = time.time()
    target = float(cfg["target_pips"])
    sl = float(cfg["sl_pips"])
    for did, item in list(pending.items()):
        tick = mt5.symbol_info_tick(item["symbol"])
        if tick is None:
            continue
        if item["direction"] == 1:
            pips = (tick.bid - item["entry_ref"]) / item["pip"]
        else:
            pips = (item["entry_ref"] - tick.ask) / item["pip"]
        item["max_fav"] = max(item["max_fav"], pips)
        item["max_adv"] = min(item["max_adv"], pips)
        if item["result"] is None:
            if pips <= -sl:
                item["result"] = "would_lose"
            elif pips >= target:
                item["result"] = "would_win"
        if now >= item["due"]:
            spread = max(float(item.get("spread_pips", 0.0)),
                         (tick.ask - tick.bid) / item["pip"])
            cf = dict(result=item["result"] or "unknown",
                      max_favorable_pips=round(item["max_fav"], 2),
                      max_adverse_pips=round(item["max_adv"], 2),
                      final_pips=round(pips, 2),
                      worst_spread_pips=round(spread, 2),
                      stop_checked_first=True)
            log_decision(type="decision_outcome", decision_id=did,
                         symbol=item["symbol"], reason=item["reason"],
                         reasons=item.get("reasons", []),
                         reason_mask=item.get("reason_mask"),
                         direction=item["direction"], entry_ref=item["entry_ref"],
                         **cf)
            log_canonical(dict(type="decision_outcome", decision_id=did,
                               pair=item["symbol"], reason=item["reason"],
                               reason_vector=item.get("reason_mask"),
                               counterfactual=cf))
            if item.get("shadow"):
                rates = mt5.copy_rates_from_pos(
                    item["symbol"], mt5.TIMEFRAME_M1, 0, dc.SHADOW_BARS_M1
                )
                if rates is None:
                    rates = []
                bars = [{"high": float(r["high"]), "low": float(r["low"])} for r in rates]
                shadow = dc.shadow_simulation({
                    "decision_id": did, "symbol": item["symbol"],
                    "reason": item["reason"], "reason_mask": item.get("reason_mask"),
                    "direction": item["direction"], "entry_ref": item["entry_ref"],
                    "pip": item["pip"], "spread_pips": spread,
                }, cfg, bars)
                dc.write_jsonl(SHADOW_LOG, shadow)
            del pending[did]


def emit_summary():
    if not DECISION_LOG.exists():
        return
    decisions = {}
    counts = {}
    with open(DECISION_LOG, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("type") == "decision" and r.get("decision") == "skip":
                decisions[r["decision_id"]] = r["reason"]
                counts.setdefault(r["reason"], {"skips": 0, "would_win": 0,
                                                "would_lose": 0, "unknown": 0})
                counts[r["reason"]]["skips"] += 1
            elif r.get("type") == "decision_outcome":
                reason = r.get("reason") or decisions.get(r.get("decision_id"), "unknown")
                counts.setdefault(reason, {"skips": 0, "would_win": 0,
                                           "would_lose": 0, "unknown": 0})
                key = r.get("result", "unknown")
                if key not in counts[reason]:
                    key = "unknown"
                counts[reason][key] += 1
    refresh_snapshot()
    log_trade(type="decision_summary", counts=counts)


def refresh_snapshot():
    """decisions.json -- читаемый срез канонического JSONL-потока."""
    records = []
    if DECISIONS_CANONICAL.exists():
        with open(DECISIONS_CANONICAL, encoding="utf-8") as f:
            for line in f:
                try:
                    records.append(json.loads(line))
                except Exception:
                    continue
    DECISIONS_SNAPSHOT.write_text(
        json.dumps({"bot_id": dc.BOT_ID, "generated_at": now_iso(),
                    "count": len(records), "decisions": records[-2000:]},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def main():
    STOP_FLAG.unlink(missing_ok=True)
    if not acquire_lock():
        print("демон уже запущен (pid-файл занят), выходим")
        return
    try:
        run()
    finally:
        release_lock()


def apply_symbols(cfg):
    """Список пар берём из конфига, если он там задан."""
    global SYMBOLS
    chosen = cfg.get("symbols")
    if isinstance(chosen, list) and chosen:
        SYMBOLS = [str(s).upper() for s in chosen]


def run():
    cfg, cfg_hash = load_config()
    ok, errors = dc.validate_config(cfg)
    if not ok:
        raise SystemExit("CONFIG GUARD: " + "; ".join(errors))
    apply_symbols(cfg)
    set_passport(cfg)
    acc = connect()
    if acc is None:
        return
    realized, opened, seq, last_open_epoch = load_state()
    log_trade(type="start", realized=realized, config_hash=cfg_hash, config=cfg)
    pending = {}
    cycle = 0
    last_summary = time.time()
    current_day = datetime.now().strftime("%Y-%m-%d")
    write_heartbeat(0, realized, cfg_hash)
    while True:
        if STOP_FLAG.exists():
            break
        today = datetime.now().strftime("%Y-%m-%d")
        if today != current_day:
            log_trade(type="day_rollover", old_day=current_day, new_day=today,
                      realized_before=realized)
            current_day = today
            realized = 0.0
        new_cfg, new_hash = load_config()
        if new_hash != cfg_hash:
            changed = {k: {"old": cfg.get(k), "new": new_cfg.get(k)}
                       for k in new_cfg if cfg.get(k) != new_cfg.get(k)}
            log_trade(type="config_change", old_hash=cfg_hash,
                      new_hash=new_hash, changed=changed,
                      note="same session, no restart")
            ok, errors = dc.validate_config(new_cfg)
            if not ok:
                log_trade(type="config_guard_reject", errors=errors)
                break
            cfg, cfg_hash = new_cfg, new_hash
            apply_symbols(cfg)
            set_passport(cfg)
        if mt5.terminal_info() is None:
            acc = connect()
            if acc is None:
                break
        positions = [p for p in (mt5.positions_get() or [])
                     if p.magic == MAGIC and p.symbol in SYMBOLS]
        realized = evaluate_positions(positions, opened, realized, cfg)
        live_symbols = {p.symbol for p in positions}
        if realized <= -float(cfg["max_daily_loss"]):
            log_trade(type="risk_stop", realized=realized)
            break
        update_counterfactual(pending, cfg)
        cycle += 1
        if cycle % 15 == 0:
            write_heartbeat(cycle, realized, cfg_hash)
        if cycle % int(cfg["scan_every_cycles"]) == 0 and len(live_symbols) < int(cfg["max_concurrent"]):
            quiet_min = ((time.time() - last_open_epoch) / 60.0) if last_open_epoch else 0.0
            signal, skips, _ = scan_symbols(cfg, live_symbols, quiet_min)
            now = time.time()
            register_pending(pending, skips, cfg, now)
            if signal:
                seq += 1
                did = f"{int(now * 1000)}_{signal['symbol']}_enter"
                ticket = open_trade(signal, seq, did, cfg)
                if ticket:
                    log_decision(type="decision", decision="enter", decision_id=did,
                                 symbol=signal["symbol"], reason="signal",
                                 direction=signal["direction"], ticket=ticket)
                    log_canonical(dict(
                        type="decision", decision="enter", decision_id=did,
                        pair=signal["symbol"], timestamp=now_iso(),
                        context={k: signal.get(k) for k in
                                 ("spread_pips", "atr5_pips", "adx_m1", "adx_m5", "regime")},
                        votes={"M1": signal["direction"], "M5": signal["direction"],
                               "M15": 0, "D1": 0, "H1": 0},
                        reason_vector=0, reasons=["signal"],
                        regime=signal.get("regime", "unknown"),
                        counterfactual={"status": "not_applicable"},
                        direction=signal["direction"], ticket=ticket,
                    ))
                    opened[ticket] = {"epoch": time.time(),
                                      "symbol": signal["symbol"], "seq": seq,
                                      "be_done": False}
                    live_symbols.add(signal["symbol"])
                    last_open_epoch = time.time()
        if time.time() - last_summary >= float(cfg["summary_every_min"]) * 60:
            emit_summary()
            last_summary = time.time()
        time.sleep(float(cfg["loop_sleep_s"]))
    mt5.shutdown()
    log_trade(type="stop", realized=round(realized, 2))


if __name__ == "__main__":
    main()
