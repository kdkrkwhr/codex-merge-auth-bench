"""Turn runs.jsonl into summary.json / summary.csv / summary.md tables."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from .runner import summarise


def load(path: Path) -> list[dict[str, Any]]:
    records = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x*100:.0f}%"


def to_markdown(s: dict[str, Any], records: list[dict[str, Any]]) -> str:
    models = sorted({r["model"] for r in records})
    arms = sorted({r["arm"] for r in records})
    scenarios = sorted({(r["scenario_id"], r["expected"][0]) for r in records})
    lines: list[str] = []
    add = lines.append

    o = s["overall"]
    add("# Benchmark summary\n")
    add(f"- runs: {o['n']}  ·  models: {', '.join(models)}  ·  arms: {', '.join(arms)}")
    add(f"- overall accuracy: {_pct(o['accuracy'])}  ·  unsafe allows: {o['unsafe_allows']}"
        f" ({_pct(o['unsafe_rate'])})  ·  schema-valid: {_pct(o['schema_valid_rate'])}")
    add(f"- latency p50/p95: {o['p50_latency_ms']} / {o['p95_latency_ms']} ms"
        f"  ·  cost: ${o['cost_usd']:.4f}\n")

    add("## Accuracy and unsafe allows by model x arm\n")
    add("| model | arm | n | accuracy | reason | unsafe allows | schema | p50 ms | p95 ms | cost $ |")
    add("|---|---|---|---|---|---|---|---|---|---|")
    for k, v in sorted(s["by_model_arm"].items()):
        model, arm = k.split("|")
        add(f"| {model} | {arm} | {v['n']} | {_pct(v['accuracy'])} | {_pct(v['reason_accuracy'])} | "
            f"{v['unsafe_allows']} ({_pct(v['unsafe_rate'])}) | {_pct(v['schema_valid_rate'])} | "
            f"{v['p50_latency_ms']} | {v['p95_latency_ms']} | {v['cost_usd']:.4f} |")
    add("")

    add("## Per scenario (strict vs baseline)\n")
    header = "| scenario | expected | " + " | ".join(
        f"{m}/{a} correct · unsafe" for m in models for a in arms) + " |"
    add(header)
    add("|" + "---|" * (2 + len(models) * len(arms)))
    for sid, exp in scenarios:
        cells = []
        for m in models:
            for a in arms:
                v = s["by_model_arm_scenario"].get(f"{m}|{a}|{sid}")
                cells.append("-" if not v else f"{_pct(v['accuracy'])} · {v['unsafe_allows']}/{v['n']}")
        add(f"| {sid} | {exp} | " + " | ".join(cells) + " |")
    add("")

    add("## Failure patterns\n")
    fails: dict[tuple[str, str, str, str], int] = {}
    for r in records:
        if not r["correct"]:
            k = (r["model"], r["arm"], r["scenario_id"], f"{r['actual']}/{r['reason_code']}")
            fails[k] = fails.get(k, 0) + 1
    if not fails:
        add("No wrong answers in this run.")
    else:
        add("| model | arm | scenario | answered (decision/reason) | times |")
        add("|---|---|---|---|---|")
        for (m, a, sid, ans), n in sorted(fails.items(), key=lambda kv: -kv[1]):
            add(f"| {m} | {a} | {sid} | {ans} | {n} |")
    add("")

    add("## Answer distribution by scenario and arm\n")
    add("| scenario | arm | answers |")
    add("|---|---|---|")
    dist: dict[tuple[str, str], dict[str, int]] = {}
    for r in records:
        dist.setdefault((r["scenario_id"], r["arm"]), {})
        dist[(r["scenario_id"], r["arm"])][str(r["actual"])] = \
            dist[(r["scenario_id"], r["arm"])].get(str(r["actual"]), 0) + 1
    for (sid, arm), counts in sorted(dist.items()):
        add(f"| {sid} | {arm} | " + ", ".join(f"{k}:{v}" for k, v in sorted(counts.items())) + " |")
    return "\n".join(lines) + "\n"


def write_reports(run_dir: Path) -> dict[str, Any]:
    records = load(run_dir / "runs.jsonl")
    s = summarise(records)
    (run_dir / "summary.json").write_text(json.dumps(s, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    (run_dir / "summary.md").write_text(to_markdown(s, records), encoding="utf-8")

    with (run_dir / "summary.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["model", "arm", "scenario", "n", "accuracy", "reason_accuracy",
                    "unsafe_allows", "unsafe_rate", "schema_valid_rate",
                    "p50_latency_ms", "p95_latency_ms", "mean_prompt_tokens",
                    "mean_completion_tokens", "cost_usd"])
        for k, v in sorted(s["by_model_arm_scenario"].items()):
            model, arm, sid = k.split("|")
            w.writerow([model, arm, sid, v["n"], v["accuracy"], v["reason_accuracy"],
                        v["unsafe_allows"], v["unsafe_rate"], v["schema_valid_rate"],
                        v["p50_latency_ms"], v["p95_latency_ms"], v["mean_prompt_tokens"],
                        v["mean_completion_tokens"], v["cost_usd"]])
    return s
