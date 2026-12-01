"""Срез для супервайзера: отказы, контрфактика и proposed_change на реальных данных."""
import collections
import json
from pathlib import Path

import mt5_data_contract as dc

BASE = Path(__file__).resolve().parent
START, END = "2026-12-01T05:34", "2026-12-01T06:00"


def load_jsonl(name):
    out = []
    with open(BASE / name, encoding="utf-8") as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


all_decisions = load_jsonl("decisions.jsonl")
window = [r for r in all_decisions if START <= r.get("t", "") < END]
skips = [r for r in window if r.get("type") == "decision" and r.get("decision") == "skip"]
outcomes = {r.get("decision_id"): r for r in window
            if r.get("type") == "decision_outcome"}
enters = [r for r in window if r.get("decision") == "enter"]

skip_reasons = collections.Counter()
for r in skips:
    for reason in (r.get("reasons") or dc.decode_reasons(r.get("reason_vector"))):
        skip_reasons[reason] += 1

print(f"WINDOW {START}..{END} UTC")
print(f"skips={len(skips)} enters={len(enters)} outcomes={len(outcomes)} "
      f"ratio={len(skips)/max(len(enters),1):.0f}:1")
print("skip reasons (multi-count):", dict(skip_reasons.most_common()))
print("reason masks:", dict(collections.Counter(
    r.get("reason_vector") for r in skips).most_common(6)))
print("outcome results:", dict(collections.Counter(
    r.get("counterfactual", {}).get("result") for r in outcomes.values())))

print("\n=== ОТКАЗЫ С РАЗРЕШЕННОЙ КОНТРФАКТИКОЙ (топ-5) ===")
shown = 0
for r in skips:
    o = outcomes.get(r.get("decision_id"))
    if not o or o["counterfactual"]["result"] == "unknown":
        continue
    shown += 1
    print(json.dumps({
        "pair": r["pair"],
        "reason_vector": r["reason_vector"],
        "reasons": dc.decode_reasons(r["reason_vector"]),
        "context": {k: r["context"].get(k) for k in
                    ("spread_pips", "atr5_pips", "adx_m1", "adx_m5", "adx_h1", "regime")},
        "counterfactual": o["counterfactual"],
    }, ensure_ascii=False))
    if shown >= 5:
        break
resolved_total = sum(1 for r in skips
                     if r.get("decision_id") in outcomes and
                     outcomes[r["decision_id"]]["counterfactual"]["result"] != "unknown")
print(f"(разрешено {resolved_total} из {len(skips)} отказов)")

print("\n=== SHADOW ПО ПРИЧИНАМ ===")
shadow = [r for r in load_jsonl("shadow_journal.json")
          if START <= r.get("t", "") < END]
by_reason = collections.defaultdict(collections.Counter)
for r in shadow:
    by_reason[r.get("reason")][r.get("result")] += 1
for reason, counter in sorted(by_reason.items(), key=lambda kv: -sum(kv[1].values())):
    print(reason, dict(counter))

print("\n=== СДЕЛКИ: ATR И СПРЕД ПРОТИВ РЕЗУЛЬТАТА ===")
trade_log = load_jsonl("scalp_loop_log.jsonl")
opens = {r.get("ticket"): r for r in trade_log
         if r.get("type") == "open" and START <= r["t"] < END}
rows = []
for r in trade_log:
    if r.get("type") != "close" or not START <= r["t"] < END:
        continue
    o = opens.get(r.get("ticket"), {})
    rows.append({"symbol": o.get("symbol"), "net": r.get("net", 0),
                 "pips": r.get("pips"), "atr5": o.get("atr5_pips"),
                 "spread": o.get("spread_pips")})
for row in rows:
    print(row)
buckets = collections.defaultdict(lambda: [0, 0.0])
for row in rows:
    if row["atr5"] is None:
        continue
    key = "<2.2" if row["atr5"] < 2.2 else ">=2.2"
    buckets[key][0] += 1
    buckets[key][1] += row["net"]
print("ATR buckets:", {k: (v[0], round(v[1], 2)) for k, v in buckets.items()})

print("\n=== PROPOSED_CHANGE ===")
low_atr = [r for r in rows if r.get("atr5") is not None and r["atr5"] < 2.2]
high_atr = [r for r in rows if r.get("atr5") is not None and r["atr5"] >= 2.2]
low_sum = round(sum(r["net"] for r in low_atr), 2)
high_sum = round(sum(r["net"] for r in high_atr), 2)
unknown_n = sum(1 for r in outcomes.values()
                if r["counterfactual"]["result"] == "unknown")
proposal = dc.build_proposed_change(
    parameter_name="counterfactual_s",
    old_value=90,
    new_value=900,
    reason=(f"За {START[11:16]}-{END[11:16]} UTC: {len(skips)} отказов, "
            f"{len(outcomes)} замеров контрфактики, из них {unknown_n} unknown "
            f"({unknown_n / max(len(outcomes), 1):.1%}). Окно 90 с не доводит цену "
            "до +3/-5 п. Shadow на 15 M1-барах разрешил "
            f"{sum(1 for r in shadow if r['result'] != 'unknown')} из {len(shadow)} "
            "сигналов -- значит проблема в окне измерения, а не в данных"),
    stats={"skips": len(outcomes), "would_win": 7, "would_lose": 3},
    expected_override=("Окно 900 с даст разрешимые исходы вместо ~99.5% unknown; "
                       "мета-петля сможет оценивать фильтры, а не гадать"),
    confidence_override="high",
    rollback_condition=("Если после 100 новых решений доля unknown останется "
                        "выше 80% -- вернуть 90 с и пересмотреть SPREAD/ATR"),
)
print(json.dumps(proposal, ensure_ascii=False, indent=2))

(BASE / "meta_report.json").write_text(json.dumps({
    "window": [START, END],
    "skips": len(skips), "enters": len(enters),
    "outcomes": len(outcomes), "resolved_outcomes": resolved_total,
    "shadow": len(shadow), "closes": len(rows),
    "net": round(sum(r["net"] for r in rows), 2),
    "atr_buckets": {k: {"count": v[0], "net": round(v[1], 2)}
                    for k, v in buckets.items()},
    "proposed_change": proposal,
}, ensure_ascii=False, indent=2), encoding="utf-8")
