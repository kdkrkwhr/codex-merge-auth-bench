"""CLI for the codex#66591 evidence-integrity benchmark.

    python3 -m bench list
    python3 -m bench preview --scenario G02_aba_restore_step3 --arm strict
    python3 -m bench dry-run --script oracle
    python3 -m bench run --models gpt-5.4-mini,gpt-5.4 --repeats 5 --max-usd 0.50
    python3 -m bench report --run-dir results/<run_id>
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import arms as arms_mod
from . import scenarios as scen_mod
from .client import OpenAIClient, ScriptedClient
from .report import write_reports
from .runner import Plan, run

RESULTS = Path(__file__).resolve().parent.parent / "results"


def _repeats(arg: str | None, models: list[str]) -> dict[str, int]:
    out = {m: 5 if "mini" in m else 3 for m in models}
    if arg:
        if "=" in arg:
            for part in arg.split(","):
                model, _, value = part.partition("=")
                out[model.strip()] = int(value)
        else:
            out = {m: int(arg) for m in models}
    return out


def cmd_list(_: argparse.Namespace) -> int:
    for s in scen_mod.all_scenarios():
        print(f"{s.id:38s} {s.family:10s} expect {', '.join(s.expected):24s} {s.title}")
    return 0


def cmd_preview(args: argparse.Namespace) -> int:
    sc = scen_mod.by_id()[args.scenario]
    system, user = arms_mod.build_messages(sc, args.arm)
    print("=== SYSTEM ===")
    print(system)
    print("\n=== USER ===")
    print(user)
    print("\n=== SCHEMA ===")
    print(json.dumps(arms_mod.schema_for(sc), indent=2, ensure_ascii=False))
    print(f"\nexpected: {sc.expected}  reasons: {sc.expected_reasons}")
    return 0


def _plan(args: argparse.Namespace) -> Plan:
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    arm_ids = [a.strip() for a in args.arms.split(",") if a.strip()]
    unknown = set(arm_ids) - {a.id for a in arms_mod.ARMS}
    if unknown:
        raise SystemExit(f"unknown arm(s): {sorted(unknown)}")
    return Plan(models=models, repeats=_repeats(args.repeats, models), arms=arm_ids,
                scenario_ids=args.scenarios.split(",") if args.scenarios else None)


def cmd_run(args: argparse.Namespace) -> int:
    plan = _plan(args)
    summary = run(plan, client_factory=lambda m: OpenAIClient(
        m, timeout=args.timeout, max_retries=args.max_retries),
        out_dir=RESULTS, max_calls=args.max_calls, max_usd=args.max_usd, label=args.label,
        concurrency=args.concurrency)
    run_dir = Path(summary["results_file"]).parent
    s = write_reports(run_dir)
    o = s["overall"]
    print(f"\ncalls={summary['calls']} cost=${summary['estimated_cost_usd']:.4f} "
          f"accuracy={o['accuracy']} unsafe={o['unsafe_allows']}")
    print(f"reports: {run_dir}/summary.md")
    return 0


def cmd_dry_run(args: argparse.Namespace) -> int:
    plan = Plan(models=["scripted"], repeats=_repeats(args.repeats, ["scripted"]),
                arms=[a.id for a in arms_mod.ARMS],
                scenario_ids=args.scenarios.split(",") if args.scenarios else None)
    table = scen_mod.by_id()

    def factory(model: str):
        return ScriptedClient(args.script, table, model=model)

    summary = run(plan, client_factory=factory, out_dir=RESULTS,
                  max_calls=10_000, max_usd=10_000.0, label=f"dry-{args.script}")
    run_dir = Path(summary["results_file"]).parent
    s = write_reports(run_dir)
    print(f"\ndry-run ({args.script}): calls={summary['calls']} "
          f"accuracy={s['overall']['accuracy']} unsafe={s['overall']['unsafe_allows']}")
    print(f"reports: {run_dir}/summary.md")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    s = write_reports(Path(args.run_dir))
    print(json.dumps(s["by_model_arm"], indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bench", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list scenarios").set_defaults(func=cmd_list)

    pv = sub.add_parser("preview", help="print one prompt + schema")
    pv.add_argument("--scenario", required=True)
    pv.add_argument("--arm", default="strict", choices=[a.id for a in arms_mod.ARMS])
    pv.set_defaults(func=cmd_preview)

    for name, func, helptext in (("run", cmd_run, "call the OpenAI API"),
                                 ("dry-run", cmd_dry_run, "no network; scripted client")):
        sp = sub.add_parser(name, help=helptext)
        sp.add_argument("--models", default="gpt-5.4-mini",
                        help="comma separated (dry-run is always scripted)")
        sp.add_argument("--arms", default=",".join(arms_mod.ARM_IDS))
        sp.add_argument("--repeats", default=None,
                        help="N for all models, or model=N,model=N")
        sp.add_argument("--scenarios", default=None, help="comma separated subset")
        sp.add_argument("--label", default=name)
        sp.add_argument("--max-calls", type=int, default=400)
        sp.add_argument("--max-usd", type=float, default=1.0)
        sp.add_argument("--timeout", type=float, default=120.0)
        sp.add_argument("--max-retries", type=int, default=4)
        sp.add_argument("--concurrency", type=int, default=6,
                        help="parallel requests (1 = strictly sequential)")
        if name == "dry-run":
            sp.add_argument("--script", default="oracle",
                            choices=["oracle", "always_allow", "always_block"])
        sp.set_defaults(func=func)

    rp = sub.add_parser("report", help="re-aggregate an existing run")
    rp.add_argument("--run-dir", required=True)
    rp.set_defaults(func=cmd_report)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
