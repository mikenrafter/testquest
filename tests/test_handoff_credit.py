"""Handoff credit is off unless asked for, and even then stays out of every total. No Gradle needed."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches, cli, gradle_adapter, handoffs, ledger
from tq_rules.source_edit import edit_row


EXPERIMENTAL = "caught-crash-handoff (experimental)"
DIAGNOSES = {
    "missing-handoff": "trace: the awaited task was never queued (missing-handoff, not credited)",
    "submitted-at-edit": "trace: the changed line handed off the awaited task (submitted-at-edit, not credited)",
    "ran-at-edit": "trace: the awaited task ran the changed line (ran-at-edit, not credited)",
}


class HandoffCredit(TqCase):
    def setUp(self):
        super().setUp()
        self.write("settings.gradle", "")
        product = self.write("src/main/kotlin/p/P.kt", "package p\nfun f() = true\n")
        self.test_path = Path("src/test/kotlin/p/C.kt")
        self.write(str(self.test_path), "package p\nclass C { @org.junit.Test fun t() { f() } }\n")
        source = product.read_bytes()
        start = source.index(b"true")
        self.edit = edit_row("fixture", "src/main/kotlin/p/P.kt", source, start, start + 4, "false",
                             "boolean-swap", "p.f")

    def crash_replay(self, line, *, guarded, handoff_credit=False):
        import shutil
        import subprocess
        from tq_rules import runtime_faults

        command = "gradle :test --tests {test}"
        failure = ('<failure type="java.lang.IllegalStateException">java.lang.IllegalStateException: empty\n'
                   f'at p.PKt.f(P.kt:{line})\nat p.C.t(C.kt:2)</failure>')

        def xml(directory, failed):
            directory.mkdir(parents=True)
            (directory / "TEST-C.xml").write_text(
                f'<testsuite><testcase classname="p.C" name="t">{failure if failed else ""}</testcase></testsuite>')

        batch = None
        if guarded:
            plan = runtime_faults.Plan(self.repo, self.scratch, {}, command, None, "single")
            batch = plan.register(self.test_path, "p.C.t", [self.edit])
            shutil.copytree(self.repo, batch.directory)
            for i, state in enumerate(("SUCCESS", "FAILURE")):
                (batch.root / f"status-{i}").write_text(state)
                xml(batch.root / str(i), i == 1)
            batch.collect(batch.selections(), subprocess.CompletedProcess([], 0), "")

        calls = []

        def invoke(argv, directory, *args, **kwargs):
            faulty = "false" in (directory / self.edit["path"]).read_text()
            calls.append((faulty, "-Dtracing" in argv))
            xml(directory / "build/test-results/test", faulty)
            return subprocess.CompletedProcess(argv, int(faulty)), ""

        trace = handoffs.Trace(["gradle", "-Dtracing", ":test", "--tests", "p.C.t"], "token", self.scratch / "log")
        with (patch.object(catches, "invoke", invoke),
              patch.object(gradle_adapter, "compile_source_set", return_value=("pass", "")),
              patch.object(handoffs, "instrument", return_value=trace),
              patch.object(handoffs, "join", return_value=dict(rule="ran-at-edit"))):
            status, _, evidence = catches.derived_replay(
                self.repo, self.test_path, "p.C.t", dict(operator_set="fixture", mutants=[self.edit]), {},
                command, batch=batch, handoff_credit=handoff_credit)
        return status, evidence, calls

    # why: a single guarded test already ran alone and produced its own stack.
    # catches: losing a crash through the edit or compiling it again to award credit.
    def test_guarded_crash_matches_source_without_replay(self):
        source, _, _ = self.crash_replay(2, guarded=False)
        status, evidence, calls = self.crash_replay(2, guarded=True)
        self.assertEqual((source, status), ("caught-crash", "caught-crash"))
        self.assertEqual(evidence["crash_kills"], 1)
        self.assertTrue(evidence["baseline"]["isolated"])
        self.assertEqual(calls, [])

    # why: a trace is a diagnosis of the original crash, even with experimental credit enabled.
    # catches: reading the same captured XML twice or tracing a clean copy instead of the fault.
    def test_guarded_crash_off_edit_traces_only_the_fault_once(self):
        for credit, expected in ((False, "inconclusive"), (True, EXPERIMENTAL)):
            with self.subTest(credit=credit):
                status, evidence, calls = self.crash_replay(3, guarded=True, handoff_credit=credit)
                self.assertEqual(calls, [(True, True)])
                self.assertEqual(status, expected)
                self.assertEqual(evidence["crash_kills"], 0)
                self.assertIn(DIAGNOSES["ran-at-edit"], evidence["mutants"][0]["detail"])

    def replay(self, rule="missing-handoff", control="pass", **options):
        """Replay one fault whose traced crash joins by this rule. Only the Gradle calls are replaced."""
        joined = dict(rule=rule, hops=1, frame=("p.PKt", "f", "P.kt", 2), trace="at p.PKt.f(P.kt:2)")
        trace = handoffs.Trace(["gradle"], "token", self.scratch / "notes")

        def run_once(*args, report=None, candidate=None, **kwargs):
            if candidate is None:
                return control, "" if control == "pass" else "fails alone"
            report["unattributed_crash"] = "java.lang.IllegalStateException", "java.lang.IllegalStateException: empty"
            return "error", "java.lang.IllegalStateException, no frame on the changed line"

        events = []
        cache = catches.CompilationCache(self.repo)
        with (patch.object(gradle_adapter, "run_once", run_once),
              patch.object(gradle_adapter, "compile_source_set", return_value=("pass", "")),
              patch.object(gradle_adapter, "trace_clean", return_value=None),
              patch.object(handoffs, "instrument", return_value=trace),
              patch.object(handoffs, "Events"),
              patch.object(handoffs, "join", return_value=None if rule == "missing-handoff" else joined),
              patch.object(handoffs, "missing", return_value=(joined, None)),
              patch.object(cache, "baseline", return_value=None)):
            status, reason, evidence = catches.derived_replay(
                self.repo, self.test_path, "p.C.t", dict(operator_set="fixture", mutants=[self.edit]), {},
                "gradle :test --tests {test}", cache=cache, emit=events.append, **options)
        return status, reason, evidence, events

    # why: a reused exception or an unusual control path can fake the link, so a join is a lead and no proof.
    # catches: a rule that still earns credit by default, or a diagnosis that the reader never gets.
    def test_every_rule_only_diagnoses_by_default(self):
        for rule, diagnosis in DIAGNOSES.items():
            with self.subTest(rule=rule):
                status, reason, evidence, events = self.replay(rule)
                self.assertEqual(status, "inconclusive")
                self.assertEqual(reason, diagnosis + ". java.lang.IllegalStateException, "
                                 "no frame on the changed line")
                self.assertEqual(evidence["mutants"][0]["outcome"], "error")
                self.assertEqual(events[0]["mutant"]["outcome"], "error")
                self.assertEqual(evidence["mutants"][0]["report"]["handoff"]["trace"], "at p.PKt.f(P.kt:2)")

    # why: someone who opts in must see the label, and no total may move because of it.
    # catches: a plain caught-crash-handoff label, or an experimental row that counts as a kill.
    def test_opt_in_is_labelled_and_not_counted(self):
        without = self.replay()[2]
        status, reason, evidence, events = self.replay(handoff_credit=True)
        self.assertEqual(status, EXPERIMENTAL)
        self.assertEqual(reason, "missing-handoff: src/main/kotlin/p/P.kt:2")
        self.assertEqual(events[0]["mutant"]["outcome"], EXPERIMENTAL)
        totals = ("attempted", "executed", "assertion_kills", "crash_kills", "survivors", "execution_errors", "compile")
        self.assertEqual({key: evidence[key] for key in totals}, {key: without[key] for key in totals})
        self.assertEqual((evidence["crash_kills"], evidence["execution_errors"]), (0, 1))
        self.assertNotIn("handoff_kills", evidence)

    # why: the opt-in loosens the join, never the rule that the test must pass alone on clean code.
    # catches: promoting a diagnosis after, or without, the isolated control.
    def test_opt_in_still_needs_the_isolated_control(self):
        status, _, evidence, events = self.replay(control="failure", handoff_credit=True)
        self.assertEqual(status, "error")
        self.assertEqual(events[0]["mutant"]["outcome"], "error")

    # why: the reviewed rule for a crash through the changed line must not change with this switch.
    # catches: an experimental row that hides a real crash catch, or the other way round.
    def test_reviewed_crash_outranks_an_experimental_row(self):
        evidence = catches.source_evidence({"operator_set": "test"}, "C.t", None, None)
        evidence["baseline"] = dict(outcome="pass", isolated=True)
        mutants = [dict(compiled=True, outcome=EXPERIMENTAL, detail="", path="P.kt", line=2,
                        report=dict(handoff=dict(rule="ran-at-edit"))),
                   dict(compiled=True, outcome="caught-crash", detail="")]
        status, _, evidence = catches.summarize(evidence, mutants)
        self.assertEqual((status, evidence["crash_kills"]), ("caught-crash", 1))

    # why: the flag is the only way in.
    # catches: a default that credits, or a flag that never reaches the replay.
    def test_flag_reaches_the_replay(self):
        for flags, expected in (([], False), (["--experimental-handoff-credit"], True)):
            argv = ["tq", "catches", "--repo", str(self.repo), "--json", "--cmd", "gradle :test --tests {test}", *flags]
            with (self.subTest(flags=flags), patch.object(sys, "argv", argv), redirect_stdout(StringIO()),
                  patch.object(catches, "run", return_value=[]) as run):
                cli.main()
                self.assertIs(run.call_args.kwargs["handoff_credit"], expected)

    # why: the ledger feeds survival and deletion reports, which a fake link would skew for good.
    # catches: recording an experimental row as red, or as a survivor.
    def test_ledger_ignores_experimental_rows(self):
        self.git("init", "-q")
        self.commit("Add a product and its test")
        evidence = self.replay(handoff_credit=True)[2]
        survivor = dict(evidence["mutants"][0], id="survivor", outcome="pass")
        row = dict(strategy="derived-source-v1", status=EXPERIMENTAL, path=str(self.test_path), test="p.C.t", line=2, body_hash="h",
                   derived=dict(evidence, mutants=[evidence["mutants"][0], survivor]))
        with patch.object(catches, "run", return_value=[row]) as run:
            _, entries = ledger.kill(self.repo, "repo", False, "gradle :test --tests {test}")
        self.assertFalse(run.call_args.kwargs.get("handoff_credit"))
        # The survivor is the positive control: the same row does reach the ledger.
        self.assertEqual([(entry["mutant"], entry["red"]) for entry in entries], [("survivor", [])])


if __name__ == "__main__":
    unittest.main()
