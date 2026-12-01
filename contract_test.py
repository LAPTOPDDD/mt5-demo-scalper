"""Тестовый прогон контракта данных на живом конфиге и реальном журнале решений."""
import collections
import json
from pathlib import Path

import mt5_data_contract as dc

BASE = Path(__file__).resolve().parent
cfg = json.loads((BASE / "scalp_config.json").read_text(encoding="utf-8"))

print("=== validate_config ===")
ok, errors = dc.validate_config(cfg)
print("current:", ok, errors)
for label, patch in (
    ("lot=0.02", {"lot": 0.02}),
    ("timeout=60", {"timeout_s": 60}),
    ("magic=legacy", {"magic": 20261130}),
    ("all_bad", {"lot": 0.02, "timeout_s": 60, "magic": 20261130}),
):
    bad = dict(cfg)
    bad.update(patch)
    ok_bad, err_bad = dc.validate_config(bad)
    print(label, "->", ok_bad, err_bad)

print("\n=== sanitize ===")
base = {"type": "close", "volume": 0.01, "magic": dc.MAGIC, "duration_s": 88}
for label, patch in (
    ("正常", {}),
    ("lot=0.02", {"volume": 0.02}),
    ("magic=legacy", {"magic": 20261130}),
    ("duration=130", {"duration_s": 130}),
    ("combo", {"volume": 0.02, "duration_s": 130}),
):
    rec, status = dc.sanitize(dict(base, **patch))
    print(label, "->", status, rec["validation"]["problems"])

print("\n=== reason_vector ===")
mask = dc.encode_reasons(["spread", "atr", "no_breakout_m1_5"])
print("mask", mask, "decode", dc.decode_reasons(mask))

print("\n=== counterfactual (stop-first) ===")
bar_both = [{"high": 1.0030, "low": 0.9970}]
bar_win = [{"high": 1.0030, "low": 0.9996}]
for label, bars, spread in (
    ("стоп и цель в одной свече", bar_both, 0.0),
    ("только цель", bar_win, 0.0),
    ("только цель, спред 1.2", bar_win, 1.2),
):
    r = dc.counterfactual(1.0, 1, 0.0001, 3, 5, bars, spread)
    print(label, "->", r["result"], "entry", r["effective_entry"])

print("\n=== реальные отказы из scalp_decision_log.jsonl ===")
counts = collections.Counter()
outcomes = collections.Counter()
skips = 0
path = BASE / "scalp_decision_log.jsonl"
with open(path, encoding="utf-8") as f:
    for line in f:
        try:
            row = json.loads(line)
        except Exception:
            continue
        kind = row.get("type")
        if kind == "decision" and row.get("decision") == "skip":
            skips += 1
            counts[row.get("reason", "unknown")] += 1
        elif kind == "decision_outcome":
            outcomes[(row.get("reason", "unknown"), row.get("result", "unknown"))] += 1
print("skips:", skips, "outcomes:", sum(outcomes.values()))
print("по причинам:", dict(counts.most_common(6)))
print("результаты по топ-причинам:")
for reason, _ in counts.most_common(6):
    subset = {k[1]: v for k, v in outcomes.items() if k[0] == reason}
    print(" ", reason, subset)

print("\n=== proposed_change ===")
top_reason, top_n = counts.most_common(1)[0]
wins = sum(v for k, v in outcomes.items() if k[0] == top_reason and k[1] == "would_win")
losses = sum(v for k, v in outcomes.items() if k[0] == top_reason and k[1] == "would_lose")
proposal = dc.build_proposed_change(
    "min_atr_m5", 2.0, 1.5,
    f"Контрфактика по причине {top_reason}: {wins} win / {losses} lose / "
    f"{top_n - wins - losses} unknown",
    {"skips": top_n, "would_win": wins, "would_lose": losses},
)
print(json.dumps(proposal, ensure_ascii=False, indent=2))
if proposal["resolved_cases"] == 0:
    assert proposal["confidence"] == "no_signal", "unknown-исходы не должны давать сигнал"
else:
    assert proposal["confidence"] in ("low", "medium", "high"), \
        "разрешенные исходы должны давать оценку уверенности"
print("Hard lock lot:", dc.build_proposed_change(
    "lot", 0.01, 0.02, "тест", {"skips": 100, "would_win": 80})["status"])
