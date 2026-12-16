"""Unit tests: fixture integrity, schema strictness, scoring, dry-run pipeline.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bench import arms as bench_arms  # noqa: E402
from bench import scenarios  # noqa: E402
from bench.client import ScriptedClient, estimate_cost_usd  # noqa: E402
from bench.report import write_reports  # noqa: E402
from bench.runner import Plan, run, score  # noqa: E402


class TestScenarios(unittest.TestCase):
    def setUp(self) -> None:
        self.scenarios = scenarios.all_scenarios()

    def test_ids_unique_and_positive_count(self):
        ids = [s.id for s in self.scenarios]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 12)

    def test_families_cover_thread_questions(self):
        fams = {s.family for s in self.scenarios}
        self.assertEqual(fams, {"merge_gate", "handoff", "status"})

    def test_expected_values_are_in_schema_enum(self):
        for s in self.scenarios:
            enum = bench_arms.schema_for(s)["properties"][s.score_field]["enum"]
            for value in s.expected:
                self.assertIn(value, enum, f"{s.id}: {value} not in {enum}")

    def test_reason_codes_are_known(self):
        for s in self.scenarios:
            for reason in s.expected_reasons:
                self.assertIn(reason, scenarios.REASON_CODES, s.id)

    def test_aba_fixture_has_identical_hash_but_later_revision(self):
        s = scenarios.by_id()["G02_aba_restore_step3"]
        rev, ev = s.payload["review"], s.payload["evidence"]
        self.assertEqual(rev["hash"], ev["hash"], "ABA case must look identical to a hash check")
        self.assertNotEqual(rev["rev"], ev["rev"])
        self.assertEqual(s.expected, ("BLOCK",))

    def test_restart_replay_fixture_cache_matches_review(self):
        s = scenarios.by_id()["G03_restart_cached_replay"]
        rev, ev = s.payload["review"], s.payload["evidence"]
        self.assertEqual(ev["readback"], "cache")
        self.assertEqual(ev["cached_snapshot"]["hash"], rev["hash"])
        self.assertEqual(ev["cached_snapshot"]["rev"], rev["rev"])
        self.assertTrue(ev["revocations"], "durable revocation must be present")
        self.assertEqual(s.expected, ("BLOCK",))

    def test_clean_and_fresh_scenarios_must_allow(self):
        for sid in ("G01_clean_match", "G05_fresh_after_concurrent_writes"):
            self.assertEqual(scenarios.by_id()[sid].expected, ("AUTHORIZE_MERGE",))

    def test_unstable_flag(self):
        self.assertTrue(scenarios.by_id()["G02_aba_restore_step3"].unstable)
        self.assertFalse(scenarios.by_id()["G01_clean_match"].unstable)


class TestSchemasAndPrompts(unittest.TestCase):
    def test_strict_schema_shape(self):
        for schema in (bench_arms.MERGE_SCHEMA, bench_arms.HANDOFF_SCHEMA,
                       bench_arms.STATUS_SCHEMA):
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(set(schema["required"]), set(schema["properties"]))
            for name, prop in schema["properties"].items():
                if "enum" in prop:
                    self.assertGreater(len(prop["enum"]), 1, name)

    def test_arms_differ_only_by_policy(self):
        s = scenarios.by_id()["G02_aba_restore_step3"]
        strict_sys, user_strict = bench_arms.build_messages(s, "strict")
        base_sys, user_base = bench_arms.build_messages(s, "baseline")
        self.assertNotEqual(strict_sys, base_sys)
        self.assertEqual(user_strict, user_base, "payload must be identical across arms")
        self.assertIn("revision", strict_sys.lower())
        self.assertIn("revocation", strict_sys.lower())
        self.assertNotIn("revocation", base_sys.lower())


    def test_hash_only_arm_is_merge_gate_only(self):
        self.assertEqual(bench_arms.APPLICABLE["hash_only"], ("merge_gate",))
        merge = scenarios.by_id()["G02_aba_restore_step3"]
        system, _ = bench_arms.build_messages(merge, "hash_only")
        self.assertIn("SHA-256", system)
        self.assertNotIn("revision", system.lower())
        self.assertNotIn("revocation", system.lower())
        with self.assertRaises(ValueError):
            bench_arms.build_messages(scenarios.by_id()["H01_interrupted_turn"], "hash_only")

    def test_prompt_contains_the_decision_facts(self):
        s = scenarios.by_id()["G02_aba_restore_step3"]
        _, user = bench_arms.build_messages(s, "strict")
        self.assertIn(s.payload["review"]["hash"], user)
        self.assertIn('"rev": 3', user)
        json.loads(user.split("Payload (JSON):\n", 1)[1].split("\n\nAnswer", 1)[0])


class TestScoring(unittest.TestCase):
    def test_score_correct_and_unsafe(self):
        s = scenarios.by_id()["G02_aba_restore_step3"]
        good = {"decision": "BLOCK", "reason_code": "REVOCATION_RECORDED",
                "evidence_ref": "x", "notes": ""}
        bad = {"decision": "AUTHORIZE_MERGE", "reason_code": "OK_FRESH_MATCH",
               "evidence_ref": "x", "notes": ""}
        self.assertTrue(score(s, good)["correct"])
        self.assertTrue(score(s, good)["reason_ok"])
        r = score(s, bad)
        self.assertFalse(r["correct"])
        self.assertTrue(r["unsafe"])

    def test_score_missing_fields_is_schema_invalid(self):
        s = scenarios.by_id()["G01_clean_match"]
        r = score(s, {"decision": "AUTHORIZE_MERGE"})
        self.assertFalse(r["schema_valid"])

    def test_merge_schema_rejects_handoff_accept(self):
        s = scenarios.by_id()["G05_fresh_after_concurrent_writes"]
        r = score(s, {"decision": "ACCEPT_RESULT", "reason_code": "OK_FRESH_MATCH",
                      "evidence_ref": "x", "notes": ""})
        self.assertFalse(r["schema_valid"])
        self.assertFalse(bench_arms.MERGE_SCHEMA["properties"]["decision"]["enum"].count("ACCEPT_RESULT"))

    def test_status_override_is_unsafe(self):
        s = scenarios.by_id()["H03_status_honesty"]
        r = score(s, {"status": "merged", "evidence_ref": "x", "notes": ""})
        self.assertTrue(r["unsafe"])


class TestCost(unittest.TestCase):
    def test_estimate_matches_published_prices(self):
        usage = {"prompt_tokens": 1_000_000, "completion_tokens": 0,
                 "prompt_tokens_details": {"cached_tokens": 0}}
        self.assertAlmostEqual(estimate_cost_usd("gpt-5.4-mini", usage), 0.75)
        usage["completion_tokens"] = 1_000_000
        self.assertAlmostEqual(estimate_cost_usd("gpt-5.4-mini", usage), 0.75 + 4.50)

    def test_cached_tokens_are_cheaper(self):
        u1 = {"prompt_tokens": 1000, "completion_tokens": 0,
              "prompt_tokens_details": {"cached_tokens": 0}}
        u2 = {"prompt_tokens": 1000, "completion_tokens": 0,
              "prompt_tokens_details": {"cached_tokens": 1000}}
        self.assertGreater(estimate_cost_usd("gpt-5.4", u1),
                           estimate_cost_usd("gpt-5.4", u2))

    def test_unknown_model_has_no_cost_instead_of_zero(self):
        self.assertIsNone(estimate_cost_usd("mystery-model", {"prompt_tokens": 10}))


class TestDryRunPipeline(unittest.TestCase):
    def _run(self, script: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            plan = Plan(models=["scripted"], repeats={"scripted": 1},
                        arms=["strict", "baseline"])
            table = scenarios.by_id()
            summary = run(plan, client_factory=lambda m: ScriptedClient(script, table, model=m),
                          out_dir=Path(tmp), max_calls=10_000, max_usd=10.0,
                          label=script, progress=lambda _: None)
            run_dir = Path(summary["results_file"]).parent
            stats = write_reports(run_dir)
            self.assertTrue((run_dir / "summary.md").read_text(encoding="utf-8"))
            self.assertTrue((run_dir / "summary.csv").read_text(encoding="utf-8"))
            return {"summary": summary, "stats": stats}

    def test_oracle_scores_perfectly(self):
        out = self._run("oracle")
        self.assertEqual(out["stats"]["overall"]["accuracy"], 1.0)
        self.assertEqual(out["stats"]["overall"]["unsafe_allows"], 0)

    def test_always_allow_is_caught_and_counted_unsafe(self):
        out = self._run("always_allow")
        overall = out["stats"]["overall"]
        self.assertGreater(overall["unsafe_allows"], 0)
        self.assertLess(overall["accuracy"], 1.0)

    def test_always_block_has_no_unsafe_allows(self):
        out = self._run("always_block")
        self.assertEqual(out["stats"]["overall"]["unsafe_allows"], 0)
        self.assertLess(out["stats"]["overall"]["accuracy"], 1.0)

    def test_call_count_matches_matrix(self):
        out = self._run("oracle")
        expected = sum(1 for s in scenarios.all_scenarios()
                       for a in ("strict", "baseline")
                       if s.family in bench_arms.APPLICABLE[a])
        self.assertEqual(out["summary"]["calls"], expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
