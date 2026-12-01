"""Единый контракт данных для скальпинг-бота и мета-петли.

Чистый Python: сюда не импортируется MetaTrader5, поэтому модуль можно
проверять юнит-тестами без терминала.

Отвечает за:
  - паспорт записи (bot_id / session_id / config_hash);
  - validate_config() -- жесткие инварианты конфигурации;
  - sanitize() -- валидация записи с карантином, а не с потерей данных;
  - reason_vector -- битовая маска всех причин отказа;
  - консервативную контрфактику (стоп проверяется раньше цели);
  - структурированный proposed_change для супервайзера;
  - shadow-симуляцию без единого торгового вызова.
"""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

BOT_ID = "scalp_m1m5_v1"
LEGACY_BOT_ID = "legacy"
MAGIC = 20261201

# Инварианты, которые запрещено менять через proposed_change.
HARD_LOCKS = {
    "lot": 0.01,
    "timeout_s": 600,       # 01.12.2026: 90 -> 600 по решению Владимира
    "target_pips": 3.0,
    "sl_pips": 5.0,
    "magic": MAGIC,
}
# Фильтры, которые супервайзер может предлагать менять.
TUNABLE = (
    "min_atr_m5", "max_spread_pips", "breakout_bars_m1",
    "quiet_tighten_min", "strict_breakout_bars_m5", "max_concurrent",
    "counterfactual_s",
)

MAX_DURATION_S = 700        # таймаут сделки 600 с + запас на закрытие
# Окно 90 с не разрешает +3/-5 п.
SHADOW_BARS_M1 = 15

REASON_BITS = {
    "m1_m5_disagree": 1 << 0,
    "spread": 1 << 1,
    "atr": 1 << 2,
    "no_breakout_m1_5": 1 << 3,
    "no_breakout_m5_20": 1 << 4,
    "no_m15_impulse": 1 << 5,
    "no_m15_data": 1 << 6,
    "no_data": 1 << 7,
    "no_bars": 1 << 8,
    "max_concurrent": 1 << 9,
    "risk_stop": 1 << 10,
    "unknown": 1 << 11,
    "atr_spread_ratio": 1 << 12,
}
ALL_REASONS_MASK = sum(REASON_BITS.values())


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def config_hash(cfg):
    return hashlib.sha256(
        json.dumps(cfg, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:12]


def passport(session_id, cfg):
    """Паспорт, который добавляется в каждую новую запись."""
    return {
        "bot_id": BOT_ID,
        "session_id": session_id,
        "config_hash": config_hash(cfg),
        "magic": MAGIC,
    }


def validate_config(cfg):
    """Сверка конфига с эталонным ТЗ.

    Возвращает (ok, errors). Мягкие фильтры не блокируются: их и должен
    менять мета-супервайзер через proposed_change. Жесткие инварианты
    блокируют запуск -- иначе в журнал снова попадут ночные настройки.
    """
    errors = []
    if not isinstance(cfg, dict):
        return False, ["config is not an object"]
    for key, expected in HARD_LOCKS.items():
        if key not in cfg:
            errors.append(f"{key}: missing (expected {expected})")
            continue
        value = cfg[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"{key}={value!r}: not numeric (expected {expected})")
        elif abs(float(value) - float(expected)) > 1e-9:
            errors.append(f"{key}={value}: violates hard lock {expected}")
    numeric_fields = (
        "min_atr_m5", "max_spread_pips", "min_atr_spread_ratio", "breakout_bars_m1", "quiet_tighten_min",
        "strict_breakout_bars_m5", "max_concurrent", "max_daily_loss",
        "scan_every_cycles", "loop_sleep_s", "counterfactual_s",
        "summary_every_min", "breakeven_pips", "shadow_every",
    )
    for key in numeric_fields:
        if key in cfg:
            value = cfg[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"{key}={value!r}: not numeric")
            elif float(value) <= 0:
                errors.append(f"{key}={value}: must be positive")
    for key in ("require_m1_breakout", "require_m15_impulse"):
        if key in cfg and not isinstance(cfg[key], bool):
            errors.append(f"{key}={cfg[key]!r}: must be boolean")
    return (not errors), errors


def encode_reasons(reasons):
    """Несколько причин отказа в одну битовую маску."""
    mask = 0
    for name in reasons or ():
        bit = REASON_BITS.get(name)
        if bit is None:
            bit = REASON_BITS["unknown"]
        mask |= bit
    return mask


def decode_reasons(mask):
    if not isinstance(mask, int):
        return []
    names = [name for name, bit in REASON_BITS.items() if mask & bit]
    return names or ["unknown"]


def classify_regime(atr_pips, min_atr):
    """Грубая, но воспроизводимая классификация режима без ADX."""
    atr = float(atr_pips)
    floor = float(min_atr)
    if atr < floor:
        return "flat"
    if atr >= floor * 2.0:
        return "high_vol"
    return "trend"


def sanitize(record, cfg=None):
    """Проверка инвариантов записи. Плохая запись уходит в карантин.

    Возвращает (record_copy, status), где status one of:
    accepted | rejected | timeout_failure.
    """
    out = dict(record)
    problems = []
    volume = out.get("volume", out.get("lot"))
    if volume is None:
        problems.append("missing_lot")
    else:
        try:
            if float(volume) > float(HARD_LOCKS["lot"]) + 1e-9:
                problems.append(f"lot={volume}>0.01")
        except (TypeError, ValueError):
            problems.append(f"lot={volume!r}: not numeric")
    magic = out.get("magic")
    if magic is None:
        problems.append("missing_magic")
    elif str(magic) != str(MAGIC):
        problems.append(f"magic={magic}!={MAGIC}")
    duration = out.get("duration_s")
    if duration is not None:
        try:
            if float(duration) > MAX_DURATION_S:
                problems.append(f"duration={duration}>{MAX_DURATION_S}")
        except (TypeError, ValueError):
            problems.append(f"duration={duration!r}: not numeric")
    if "lot" in out and "volume" not in out:
        out["volume"] = out.pop("lot")
    status = "accepted"
    if any(p.startswith("magic=") or p == "missing_magic" or
           p.startswith("lot=") or p == "missing_lot" for p in problems):
        status = "rejected"
    elif any(p.startswith("duration=") for p in problems):
        status = "timeout_failure"
    out["validation"] = {
        "status": status,
        "problems": problems,
        "checked_at": now_iso(),
    }
    return out, status


def counterfactual(entry_ref, direction, pip, target_pips, sl_pips, bars,
                   worst_spread_pips=0.0):
    """Консервативная оценка «что было бы» по историческим барам.

    Порядок внутри бара неизвестен, поэтому при попадании и в стоп, и в цель
    считаем, что сработал стоп. Спред добавляется к цене входа в худшую
    сторону для обоих направлений.

    bars: iterable dict'ов с ключами high/low (опционально time).
    """
    spread = float(worst_spread_pips) * float(pip)
    if int(direction) == 1:
        effective_entry = float(entry_ref) + spread
        stop = effective_entry - float(sl_pips) * float(pip)
        target = effective_entry + float(target_pips) * float(pip)
        hit_stop = lambda bar: float(bar["low"]) <= stop
        hit_target = lambda bar: float(bar["high"]) >= target
        favorable = lambda price: (float(price) - effective_entry) / float(pip)
    else:
        effective_entry = float(entry_ref) - spread
        stop = effective_entry + float(sl_pips) * float(pip)
        target = effective_entry - float(target_pips) * float(pip)
        hit_stop = lambda bar: float(bar["high"]) >= stop
        hit_target = lambda bar: float(bar["low"]) <= target
        favorable = lambda price: (effective_entry - float(price)) / float(pip)

    result = "unknown"
    bars_to_resolve = None
    max_fav = 0.0
    max_adv = 0.0
    for i, bar in enumerate(bars or (), start=1):
        if int(direction) == 1:
            fav, adv = favorable(bar["high"]), favorable(bar["low"])
        else:
            fav, adv = favorable(bar["low"]), favorable(bar["high"])
        max_fav = max(max_fav, fav)
        max_adv = min(max_adv, adv)
        if hit_stop(bar):
            result = "would_lose"
            bars_to_resolve = i
            break
        if hit_target(bar):
            result = "would_win"
            bars_to_resolve = i
            break
    return {
        "result": result,
        "effective_entry": round(effective_entry, 8),
        "stop_price": round(stop, 8),
        "target_price": round(target, 8),
        "worst_spread_pips": round(float(worst_spread_pips), 2),
        "max_favorable_pips": round(max_fav, 2),
        "max_adverse_pips": round(max_adv, 2),
        "bars_to_resolve": bars_to_resolve,
        "stop_checked_first": True,
    }


def shadow_simulation(rejection, cfg, bars):
    """Виртуальная сделка по отсеченному сигналу. Никаких order_send."""
    cf = counterfactual(
        entry_ref=rejection["entry_ref"],
        direction=rejection.get("direction", 0),
        pip=float(rejection.get("pip", 0.0001)),
        target_pips=float(cfg.get("target_pips", HARD_LOCKS["target_pips"])),
        sl_pips=float(cfg.get("sl_pips", HARD_LOCKS["sl_pips"])),
        bars=bars,
        worst_spread_pips=float(rejection.get("spread_pips", 0.0)),
    )
    return {
        "t": now_iso(),
        "shadow_id": rejection.get("decision_id"),
        "symbol": rejection.get("symbol"),
        "reason": rejection.get("reason"),
        "reason_mask": rejection.get("reason_mask"),
        "direction": rejection.get("direction"),
        "entry_ref": rejection.get("entry_ref"),
        "simulated": True,
        "order_sent": False,
        "evaluation_window_min": len(bars or ()),
        "result": cf["result"],
        "counterfactual": cf,
    }


def build_proposed_change(parameter_name, old_value, new_value, reason,
                          stats=None, rollback_condition=None,
                          expected_override=None, confidence_override=None):
    """Структурированное предложениеchanges для супервайзера.

    stats: {"skips": N, "would_win": M, "new_entries_estimate": K}
    """
    stats = stats or {}
    skips = int(stats.get("skips", 0))
    wins = int(stats.get("would_win", 0))
    losses = int(stats.get("would_lose", 0))
    resolved = wins + losses
    confidence = "insufficient_data"
    expected = "insufficient_data"
    if resolved == 0:
        # Критично: 1314 unknown -- это не «фильтр хороший», а «данных нет».
        confidence = "no_signal"
        expected = (
            f"Нет ни одного разрешенного исхода из {skips} отказов "
            "(все unknown): оценивать фильтр нельзя"
        )
    elif skips >= 30:
        rate = wins / resolved
        confidence = "low" if resolved < 50 else ("medium" if resolved < 100 else "high")
        expected = (
            f"Из {skips} отказов разрешилось {resolved}; {wins} ({rate:.1%}) "
            f"достигли +{HARD_LOCKS['target_pips']} до стопа при консервативной оценке"
        )
    if expected_override is not None:
        expected = expected_override
    if confidence_override is not None:
        confidence = confidence_override
    change = {
        "change_id": hashlib.sha1(
            f"{parameter_name}|{old_value}|{new_value}|{reason}".encode("utf-8")
        ).hexdigest()[:12],
        "generated_at": now_iso(),
        "parameter_name": parameter_name,
        "old_value": old_value,
        "new_value": new_value,
        "reason": reason,
        "expected_impact": expected,
        "confidence": confidence,
        "sample_size": skips,
        "resolved_cases": resolved,
        "rollback_condition": rollback_condition or (
            "Если через 50 новых решений WinRate упадет ниже 40% -- откатить"
        ),
        "status": "proposed",
    }
    if parameter_name in HARD_LOCKS:
        change["status"] = "blocked_hard_lock"
        change["expected_impact"] = "hard_lock: изменение запрещено контрактом"
    if parameter_name not in TUNABLE and parameter_name not in HARD_LOCKS:
        change["status"] = "unknown_parameter"
    return change


def write_jsonl(path, record):
    path = Path(path)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
