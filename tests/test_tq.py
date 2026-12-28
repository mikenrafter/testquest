"""Black-box tests for the tq CLI. Lint and witness source is parsed only."""
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "tq"
RULES = {
    "missing-why",
    "missing-catches",
    "launch-budget",
    "instrumental-candidate",
    "mis-categorized-test",
    "absence-no-control",
    "const-truth",
    "guarded-assert",
    "implementation-selector",
    "invalid-suppression",
    "let-form-unchecked",
    "micro-snapshot",
    "missing-witness",
    "misordered-expected",
    "no-assert",
    "no-crash",
    "nondistinguishing-literal",
    "parse-error",
    "real-time",
    "removed-absence",
    "self-compare",
    "self-derived-expected",
    "skip-no-reason",
    "source-reading",
    "swallowed-assertion",
    "too-deep",
    "type-only-assert",
    "unawaited-navigation",
}


class TqCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.repo = self.scratch / "repo"
        self.repo.mkdir()

    def write(self, name, source):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
        return path

    def copy(self, source, name=None):
        path = self.repo / (name or source.name)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, path)
        return path

    def tq(self, *args, code=(0,), env=None):
        result = subprocess.run(
            [sys.executable, "-I", str(ROOT / "tq"), *map(str, args)],
            cwd=self.scratch if "--repo" in args else self.repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertIn(result.returncode, code, result.stderr or result.stdout)
        if "--json" in args:
            self.assertTrue(result.stdout.strip(), result.stderr)
        return result.stdout

    def git(self, *args):
        result = subprocess.run(
            ["git", "-c", "user.name=Tq Tests", "-c", "user.email=tq@example.test",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return result.stdout

    def commit(self, subject):
        self.git("add", "-A")
        self.git("commit", "-qm", subject)

    def findings(self, subcommand, *paths):
        rows = json.loads(self.tq(subcommand, *paths, "--json", code=(0, 1)))
        if subcommand == "lint":
            rows = rows["findings"]
        return [
            (Path(row["path"]).name, row["line"], row["rule"], row["message"])
            for row in rows
        ]

    def check_lint(self, source, rule, wanted, name="test_cases.py"):
        path = self.write(name, source)
        self.check_lint_file(path, rule, wanted)

    def check_lint_file(self, path, rule, wanted):
        source = path.read_text(encoding="utf-8").splitlines()
        wanted_lines = [
            number for number, line in enumerate(source, 1)
            if any(marker in line for marker in wanted)
        ]
        self.assertEqual(len(wanted_lines), len(wanted), wanted)
        found = self.findings("lint", path.name)
        self.assertEqual(
            [(name, line) for name, line, found_rule, _ in found if found_rule == rule],
            [(path.name, line) for line in wanted_lines],
            found,
        )


class LintTests(TqCase):
    def test_python_constant_truths(self):
        # WHY: a literal or forced-true operand can hide a broken predicate.
        # catches: recognizing only the boolean literal True
        self.check_lint("""
            def test_expression():
                assert True
                assert 1
                assert ready or True
                assert "ready" == "ready"
                assert ready or False
                assert got == 1
                assert left != right
            """, "const-truth", ("assert True", "assert 1", "or True", '"ready" =='))

    def test_rust_constant_truths(self):
        # WHY: Rust's equality macro can compare two equal literals.
        # catches: checking Rust assert! but ignoring assert_eq!
        self.check_lint("""
            #[test]
            fn numeric_checks() {
                assert!(true);
                assert_eq!(73, 73);
                assert!(score > 12);
                assert_eq!(score, 73);
                assert_ne!(score, 61);
            }
            """, "const-truth", ("assert!(true)", "assert_eq!(73"), "checks.rs")

    def test_python_self_compare(self):
        # WHY: distinct variable names matter even when their accessors match.
        # catches: comparing operand shapes without comparing their bindings
        self.check_lint("""
            def test_result():
                assert result.name == result.name
                assert result.name == expected.name
                assert read_register(0) == read_register(1)
            """, "self-compare", ("result.name == result.name",))

    def test_rust_self_compare_in_nested_macro(self):
        # WHY: commas inside nested delimiters and strings do not split assertion arguments.
        # catches: splitting assert_eq! on the first comma instead of at balanced delimiters
        self.check_lint("""
            #[test]
            fn compare_outputs() {
                assert_eq!(a.len(), a.len());
                assert_eq!(a.len(), b.len());
                assert_eq!(join!(a, [3, 5]), join!(a, [3, 5]), "expected a, b");
                assert_eq!(join!(a, [3, 5]), join!(a, [5, 3]));
            }
            """, "self-compare", ("assert_eq!(a.len(), a.len())", '"expected a, b"'), "checks.rs")

    def test_python_exception_and_helper_checks(self):
        # WHY: raises and assertion helpers can observe outcomes without an assert statement.
        # catches: treating framework exception checks and delegated checks as empty tests
        self.check_lint("""
            def test_bare():
                convert("2")

            def test_raises():
                with pytest.raises(ValueError):
                    convert("bad")

            def test_assert_raises(self):
                with self.assertRaises(OverflowError):
                    scale(500)

            def test_helpers():
                assert_output(convert("2"), 2)

            def test_check():
                check_size("é".encode(), 2)

            def test_expect():
                rules.expect_positive(4)
            """, "no-assert", ("def test_bare",))

    def test_rust_explicit_panic_expectation(self):
        # WHY: should_panic is an assertion, while a similar bare call has no oracle.
        # catches: losing should_panic when it comes after the test attribute
        self.check_lint("""
            #[test]
            fn test_bare() {
                parse("2");
            }

            #[test]
            #[should_panic(expected = "invalid input")]
            fn test_invalid() {
                parse("bad");
            }

            #[tokio::test]
            async fn test_helpers() {
                check_output(parse("2"), 2);
            }
            """, "no-assert", ("fn test_bare",), "checks.rs")

    def test_rust_ignores_assertions_in_literals_and_comments(self):
        # WHY: Rust test bodies contain strings and characters that mimic Rust syntax.
        # catches: recognizing assertion tokens outside actual Rust test code
        path = self.copy(FIXTURES / "rust_tokens.rs")
        found = self.findings("lint", path.name)
        self.assertEqual([(line, rule) for _, line, rule, _ in found], [
            (2, "no-assert"),
            (18, "self-compare"),
        ])

    def test_python_guarded_assertions(self):
        # WHY: a conditional check can be skipped on every run.
        # catches: treating a guarded oracle as unconditional or missing a prior condition check
        self.check_lint("""
            def test_conditional():
                message = parse(raw)
                if message is not None:
                    assert message.topic == "alerts"
                    assert message.priority == 3

            def test_witnessed():
                message = parse(raw)
                assert message is not None
                if message is not None:
                    assert message.priority == 3

            def test_following_assertion():
                if enabled:
                    assert parse(raw).priority == 3
                assert audit.topic == "alerts"
            """, "guarded-assert", ("def test_conditional",))

    def test_rust_if_let_and_match_arms(self):
        # WHY: Rust's if let and match can skip a property while the test still passes.
        # catches: tracking plain if blocks but missing if let and match arms
        self.check_lint("""
            #[test]
            fn test_optional() {
                if let Some(value) = output {
                    assert_eq!(value, 7);
                }
            }

            #[test]
            fn test_branch() {
                match output {
                    Ok(value) => prop_assert_eq!(value, 7),
                    Err(_) => (),
                }
            }

            #[test]
            fn test_output_required() {
                assert!(output.is_some());
                if let Some(value) = output {
                    assert_eq!(value, 7);
                }
            }
            """, "guarded-assert", ("fn test_optional", "fn test_branch"), "checks.rs")

    def test_spy_recorder_without_a_check(self):
        # WHY: the denial test can pass without observing whether its recorder fired.
        # catches: inspecting only negative assertions and missing a write-only recorder
        path = self.copy(FIXTURES / "spy_recorder.py", "test_proxy.py")
        found = [line for _, line, rule, _ in self.findings("lint", path.name)
                 if rule == "absence-no-control"]
        control_line = next(number for number, line in enumerate(path.read_text().splitlines(), 1)
                            if line.startswith("def test_upload_forwarding_control"))
        self.assertEqual(len(found), 1, found)
        self.assertIn(found[0], range(1, control_line))

    def test_python_absence_needs_positive_control_on_same_recorder(self):
        # WHY: an unrelated recorder can fire even if the target is disconnected.
        # catches: accepting any positive list check as control for a negative recorder check
        self.check_lint("""
            def test_wrong_control():
                called = []
                rejected = []
                try_request(called.append, rejected.append)
                assert not called
                assert rejected == ["invalid"]

            def test_controlled():
                called = []
                try_request(called.append, payload="invalid")
                assert called == []
                try_request(called.append, payload="valid")
                assert called == ["accepted"]
            """, "absence-no-control", ("assert not called",))

    def test_rust_recorder_length(self):
        # WHY: zero recorder length proves little until a successful call records something.
        # catches: missing zero-length comparisons or ignoring later positive checks in Rust
        self.check_lint("""
            #[test]
            fn test_unguarded_recorder() {
                let mut calls = Vec::new();
                send(&mut calls, "invalid");
                assert_eq!(calls.len(), 0); // missing control
            }

            #[test]
            fn test_controlled_recorder() {
                let mut calls = Vec::new();
                send(&mut calls, "invalid");
                assert_eq!(calls.len(), 0);
                send(&mut calls, "valid");
                assert_eq!(calls, vec!["accepted"]);
            }
            """, "absence-no-control", ("// missing control",), "checks.rs")

    def removed_absence_rows(self, base, *args):
        output = self.tq("lint", "--since", base, *args, "--json", code=(0, 1))
        return [
            (row["path"], row["line"], row["level"]) for row in json.loads(output)["findings"]
            if row["rule"] == "removed-absence"
        ]

    def test_lint_since_distinguishes_tracked_and_untracked_ignored_evidence(self):
        # WHY: ignored generated files can still be shipped if Git tracks them.
        # catches: M-101 applying ignore rules to tracked evidence, M-102 scanning ignored untracked output
        # reaches: when three live names are removed from the source, then only the one found solely in untracked output flags
        self.git("init", "-q")
        self.write(".gitignore", "dist/\n")
        self.write(".git/info/exclude", "/private.txt\n")
        self.write("dist/manifest.txt", "bundled-panel\n")
        self.write("private.txt", "private-panel\n")
        self.git("add", "-f", "dist/manifest.txt", "private.txt")
        live = self.write("panels.txt", "bundled-panel\nprivate-panel\nscratch-panel\n")
        self.commit("Ship three panel names")

        live.unlink()
        self.write("dist/build-cache.txt", "scratch-panel\n")
        self.write("test_panels.py", """
            from pathlib import Path

            def test_bundled_panel_is_gone():
                assert "bundled-panel" not in Path("current.txt").read_text()

            def test_private_panel_is_gone():
                assert "private-panel" not in Path("current.txt").read_text()

            def test_scratch_panel_is_gone():
                assert "scratch-panel" not in Path("current.txt").read_text()
        """)
        self.commit("Remove the original panel list")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_panels.py", 9, "error")])

    def test_lint_since_excludes_changelogs_from_both_evidence_trees(self):
        # WHY: release notes mention removals and historical names while ordinary Markdown can ship live content.
        # catches: M-103 counting changelogs in base, M-104 counting changelogs in the working tree, M-105 dropping all Markdown
        # reaches: when a live name survives only in release notes, then its absence flags while a name in a skill document stays live
        self.git("init", "-q")
        self.write("CHANGELOG.md", "historical-panel\n")
        self.write("HISTORY.rst", "historical-panel\n")
        live = self.write("panels.txt", "retired-panel\nskill-panel\n")
        self.commit("Publish the panel list and its history")

        live.unlink()
        self.write("CHANGELOG.md", "Removed retired-panel\n")
        self.write("HISTORY.rst", "Removed retired-panel\n")
        self.write("NEWS.txt", "Removed retired-panel\n")
        self.write("RELEASE-notes.md", "Removed retired-panel\n")
        self.write("skills/panel/SKILL.md", "Use skill-panel\n")
        self.write("test_panels.py", """
            from pathlib import Path

            def test_historical_panel_is_gone():
                assert "historical-panel" not in Path("current.txt").read_text()

            def test_retired_panel_is_gone():
                assert "retired-panel" not in Path("current.txt").read_text()

            def test_skill_panel_is_gone():
                assert "skill-panel" not in Path("current.txt").read_text()
        """)
        self.commit("Retire a panel and keep the other in a skill")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_panels.py", 6, "error")])

    def test_lint_since_counts_ignored_base_files_and_new_worktree_evidence(self):
        # WHY: base evidence is tracked, and working-tree evidence can be new or force-staged.
        # catches: M-108 searching tracked files only, M-109 applying working-tree ignores to base
        # reaches: when ignored tracked files lose their unique names, then only names without current evidence flag
        self.git("init", "-q")
        self.write(".gitignore", "dist/\n")
        self.write(".git/info/exclude", "/private.txt\n")
        self.write("dist/manifest.txt", "legacy-bundle\n")
        self.write("private.txt", "legacy-private\n")
        self.git("add", "-f", "dist/manifest.txt", "private.txt")
        source = self.write("panels.txt", "moved-panel\nstaged-panel\n")
        self.commit("Ship the original names")

        self.write("dist/manifest.txt", "")
        self.write("private.txt", "")
        source.unlink()
        self.write("new_panels.py", 'PANELS = ("moved-panel",)\n')
        self.write("dist/new-manifest.txt", "staged-panel\n")
        self.git("add", "-f", "dist/new-manifest.txt")
        self.write("test_panels.py", """
            def test_moved_panel_is_gone():
                assert "moved-panel" not in render()

            def test_staged_panel_is_gone():
                assert "staged-panel" not in render()

            def test_legacy_bundle_is_gone():
                assert "legacy-bundle" not in render()

            def test_legacy_private_is_gone():
                assert "legacy-private" not in render()
        """)

        self.assertEqual(self.removed_absence_rows("HEAD"), [
            ("test_panels.py", 7, "error"),
            ("test_panels.py", 10, "error"),
        ])

    def test_lint_since_recognizes_nested_mixed_case_changelog_names(self):
        # WHY: packages can keep their own release notes under mixed-case filenames.
        # catches: M-110 matching only root paths, M-111 matching uppercase names only
        # reaches: when a removed product name remains in nested release notes, then the notes do not hide the removal
        self.git("init", "-q")
        self.write("docs/changelog.md", "old-note-panel\n")
        source = self.write("panels.txt", "retired-panel\nkeep-doc-panel\n")
        self.commit("Ship the panel list and its history")

        source.unlink()
        self.write("docs/changelog.md", "")
        self.write("packages/ui/ReleaseNotes.md", "Removed retired-panel\n")
        self.write("skills/guide.md", "Use keep-doc-panel\n")
        self.write("test_panels.py", """
            def test_old_note_panel_is_gone():
                assert "old-note-panel" not in render()

            def test_retired_panel_is_gone():
                assert "retired-panel" not in render()

            def test_keep_doc_panel_is_gone():
                assert "keep-doc-panel" not in render()
        """)
        self.commit("Retire one panel and document the other")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_panels.py", 4, "error")])

    def test_lint_since_keeps_product_code_with_changelog_prefix_as_evidence(self):
        # WHY: a history module ships behavior while a changelog records past behavior.
        # catches: M-118 excluding product code by changelog prefix alone
        # reaches: when product history and its changelog both mention retired names, then only the changelog-only name flags
        self.git("init", "-q")
        source = self.write("renderer.py", 'PANELS = ("active-panel", "retired-panel")\n')
        self.commit("Ship two panels")

        source.unlink()
        self.write("tq_rules/history.py", 'EVENTS = ("active-panel",)\n')
        self.write("docs/changelog.md", "Removed retired-panel\n")
        self.write("test_panels.py", """
            def test_active_panel_is_gone():
                assert "active-panel" not in render()

            def test_retired_panel_is_gone():
                assert "retired-panel" not in render()
        """)
        self.commit("Keep active history and record the removal")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_panels.py", 4, "error")])

    def test_lint_since_reads_unstaged_contents_of_ignored_tracked_file(self):
        # WHY: tracked evidence is read from the working tree even when an ignored file has a different index copy.
        # catches: M-125 replacing the tracked working-tree grep with an index grep
        self.git("init", "-q")
        self.write(".gitignore", "dist/\n")
        manifest = self.write("dist/manifest.txt", "retired-entry\n")
        self.git("add", "-f", "dist/manifest.txt")
        source = self.write("entries.txt", "active-entry\n")
        self.commit("Ship a tracked manifest and entries file")

        source.unlink()
        manifest.write_text("active-entry\n")
        self.write("test_entries.py", """
            def test_active_entry_is_gone():
                assert "active-entry" not in entries()

            def test_retired_entry_is_gone():
                assert "retired-entry" not in entries()
        """)

        self.assertEqual(self.removed_absence_rows("HEAD"), [("test_entries.py", 4, "error")])

    def test_lint_since_checks_surviving_text_for_deleted_path_names(self):
        # WHY: deleting a path need not retire the name it shares with an active flag.
        # catches: M-106 deciding from path deletion alone
        # reaches: when two plugin directories disappear, then only the name without surviving text flags
        self.git("init", "-q")
        beta = self.write("plugins/beta/plugin.py", "ACTIVE = False\n")
        old = self.write("plugins/preview/plugin.py", "ACTIVE = True\n")
        self.write("flags.py", 'FLAGS = {"beta": False}\n')
        self.commit("Keep two plugins and a beta flag")

        beta.unlink()
        old.unlink()
        self.write("test_plugins.py", """
            from pathlib import Path

            def test_beta_is_gone():
                assert "beta" not in Path("plugins.txt").read_text()

            def test_preview_is_gone():
                assert "preview" not in Path("plugins.txt").read_text()
        """)
        self.commit("Remove the plugin directories")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_plugins.py", 6, "error")])

    def test_lint_since_excludes_old_path_of_test_renamed_to_test_filename(self):
        # WHY: a test's old path can look like production evidence before its filename is corrected.
        # catches: M-107 checking only current test paths against base evidence
        # reaches: when a tracked check gets a test filename, then its old copy cannot prove a removal
        self.git("init", "-q")
        self.write("tests/panel_checks.ts", """
            import {expect, test} from "vitest";

            test("skips internal markup", () => {
                expect(render()).not.toContain("internal-panel");
            });
        """)
        live = self.write("panels.txt", "retired-panel\n")
        self.commit("Keep a panel and its internal markup check")

        self.git("mv", "tests/panel_checks.ts", "tests/panel.test.ts")
        live.unlink()
        self.write("test_panels.py", """
            from pathlib import Path

            def test_internal_panel_is_gone():
                assert "internal-panel" not in Path("current.txt").read_text()

            def test_retired_panel_is_gone():
                assert "retired-panel" not in Path("current.txt").read_text()
        """)
        self.commit("Rename the TypeScript test and remove the retired panel")
        self.assertIn("R100\ttests/panel_checks.ts\ttests/panel.test.ts",
                      self.git("diff", "-M", "--name-status", "HEAD^", "HEAD").splitlines())

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_panels.py", 6, "error")])

    def test_lint_since_checks_current_text_for_deleted_file_paths(self):
        # WHY: a deleted file's path can remain in a redirect map introduced by the same change.
        # catches: M-112 checking current text only for deleted directories, M-113 checking base text instead of current text
        # reaches: when two file paths disappear, then only the one without a current reference flags
        self.git("init", "-q")
        classic = self.write("assets/classic.css", "body { color: navy; }\n")
        legacy = self.write("assets/legacy.css", "/* assets/legacy.css */\nbody { color: gray; }\n")
        self.commit("Ship both stylesheets")

        classic.unlink()
        legacy.unlink()
        self.write("redirects.py", 'REDIRECTS = {"assets/classic.css": "assets/modern.css"}\n')
        self.write("docs/CHANGELOG.md", "Removed assets/legacy.css\n")
        self.write("test_assets.py", """
            def test_classic_stylesheet_is_gone():
                assert "assets/classic.css" not in render()

            def test_legacy_stylesheet_is_gone():
                assert "assets/legacy.css" not in render()
        """)
        self.commit("Remove both stylesheets and redirect the classic path")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_assets.py", 4, "error")])

    def test_lint_since_distinguishes_edited_test_and_product_renames(self):
        # WHY: edited renames can turn test files into recognized tests while product files still supply base evidence.
        # catches: M-114 requiring exact renames, M-115 reading only committed renames, M-116 excluding only under tests/, M-117 excluding all rename sources
        # reaches: when staged edits rename a test and a product file, then only the product file can prove a removal
        self.git("init", "-q")
        typescript = """
            import {expect, test} from "vitest";
            import {render} from "./panel";
            import {defaultSettings} from "./settings";

            test("skips internal markup", () => {
                const panel = render(defaultSettings);
                expect(panel).not.toContain("internal-panel");
            });
        """
        product = """
            PANELS = [
                "today-overview",
                "account-settings",
                "billing-information",
                "recent-activity",
                "retired-panel",
                "help-and-support",
            ]
        """
        self.write("src/panel_checks.ts", typescript)
        self.write("legacy_panels.py", product)
        self.commit("Ship panels and an internal markup check")

        self.git("mv", "src/panel_checks.ts", "src/panel.test.ts")
        self.git("mv", "legacy_panels.py", "panels.py")
        self.write("src/panel.test.ts", typescript.replace("skips internal markup", "hides private markup"))
        self.write("panels.py", product.replace('    "retired-panel",\n', ""))
        self.git("add", "src/panel.test.ts", "panels.py")
        renames = self.git("diff", "--cached", "-M", "--name-status", "HEAD")
        self.assertRegex(renames, r"(?m)^R0[5-9]\d\tsrc/panel_checks.ts\tsrc/panel.test.ts$")
        self.assertRegex(renames, r"(?m)^R0[5-9]\d\tlegacy_panels.py\tpanels.py$")

        self.write("test_panels.py", """
            def test_internal_panel_is_gone():
                assert "internal-panel" not in render()

            def test_retired_panel_is_gone():
                assert "retired-panel" not in render()
        """)

        self.assertEqual(self.removed_absence_rows("HEAD"), [("test_panels.py", 4, "error")])

    def test_lint_since_excludes_fixture_directories_from_base_and_worktree_evidence(self):
        # WHY: inlined fixtures and retained fixture copies describe test inputs.
        # catches: M-119 missing fixtures/, M-120 missing testdata/, M-121 missing __fixtures__/, M-122 excluding fixture directories only at base
        # reaches: when fixture inputs are inlined and a real product name is removed, then only the product removal flags
        self.git("init", "-q")
        payload = self.write("tests/fixtures/payload.txt", "inline-payload")
        snapshot = self.write("parser/testdata/snapshot.txt", "inline-snapshot")
        example = self.write("client/__fixtures__/example.txt", "inline-example")
        product = self.write("sanitizer.py", 'FILTERS = ("retired-filter",)\n')
        test = self.write("test_sanitizer.py", """
            def test_payload_cleanup():
                assert "inline-payload" not in sanitize(load_payload())
        """)
        self.commit("Check sanitizer against fixture input")

        payload.unlink()
        snapshot.unlink()
        example.unlink()
        product.unlink()
        self.write("tests/fixtures/remaining.txt", "retired-filter")
        test.write_text(test.read_text().replace('load_payload()', '"<tag>inline-payload</tag>"'))
        self.write("test_inputs.py", """
            def test_snapshot_cleanup():
                assert "inline-snapshot" not in sanitize("<tag>inline-snapshot</tag>")

            def test_example_cleanup():
                assert "inline-example" not in sanitize("<tag>inline-example</tag>")

            def test_retired_filter_is_gone():
                assert "retired-filter" not in sanitize(current_filters())
        """)
        self.commit("Inline the inputs and retire the filter")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_inputs.py", 7, "error")])

    def test_lint_since_excludes_django_tests_and_jest_test_directory_evidence(self):
        # WHY: a Django test module and a Jest test directory can both use ordinary filenames.
        # catches: M-123 requiring test_ for Python files, M-124 requiring .test or .spec in __tests__
        # reaches: when framework-specific test files and product text are removed, then only the product text counts as base evidence
        self.git("init", "-q")
        django = self.write("accounts/tests.py", 'SAMPLE = "django-sample"\n')
        jest = self.write("web/__tests__/checkout.js", 'const sample = "jest-sample";\n')
        source = self.write("web/checkout.js", 'const filter = "retired-checkout";\n')
        self.commit("Ship checkout and its framework test inputs")

        django.unlink()
        jest.unlink()
        source.unlink()
        self.write("test_checkout.py", """
            def test_django_sample_is_gone():
                assert "django-sample" not in render()

            def test_jest_sample_is_gone():
                assert "jest-sample" not in render()

            def test_retired_checkout_is_gone():
                assert "retired-checkout" not in render()
        """)
        self.commit("Drop the sample files and retire checkout")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_checkout.py", 7, "error")])

    def test_lint_since_finds_removed_text_with_git_color_always(self):
        # WHY: Git color escapes can turn a historical pathname into an unrecognizable prefix.
        # catches: M-126 allowing Git color configuration in the evidence query
        self.git("init", "-q")
        self.git("config", "color.ui", "always")
        self.git("config", "color.grep", "always")
        product = self.write("renderer.py", 'BANNER = "retired-banner"\n')
        self.commit("Ship the banner")
        product.unlink()
        self.write("test_renderer.py", """
            def test_banner_is_gone():
                assert "retired-banner" not in render()

            def test_never_shipped_banner():
                assert "never-shipped" not in render()
        """)

        self.assertEqual(self.removed_absence_rows("HEAD"), [("test_renderer.py", 1, "error")])

    def test_lint_since_skips_nul_literal_and_still_finds_removed_text(self):
        # WHY: a parsed NUL cannot be passed to Git as a process argument.
        # catches: M-127 forwarding NUL literals to the evidence query
        self.git("init", "-q")
        product = self.write("renderer.py", 'BANNER = "retired-banner"\n')
        self.commit("Ship the banner")
        product.unlink()
        self.write("test_renderer.py", r"""
            def test_skips_nul_marker():
                assert "marker\x00suffix" not in render()

            def test_banner_is_gone():
                assert "retired-banner" not in render()
        """)

        self.assertEqual(self.removed_absence_rows("HEAD"), [("test_renderer.py", 4, "error")])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_since_survives_empty_span_after_file_is_truncated(self):
        # WHY: the file can change between collecting a test span and reading its assertions.
        # catches: M-128 indexing into an empty column-bounded test span
        from tq_rules import ast_grep_lint, history, lint

        self.git("init", "-q")
        product = self.write("markup.txt", "retired-banner\n")
        self.commit("Ship a banner")
        product.unlink()
        truncated = self.write("banner.test.ts", """
            import {expect, test} from "vitest";
            test("first removal", () => {
                expect(render()).not.toContain("retired-banner");
            });
            test("truncated removal", () => {
                expect(render()).not.toContain("retired-banner");
            });
        """)
        stable = self.write("test_banner.py", """
            def test_banner_is_gone():
                assert "retired-banner" not in render()
        """)

        def parse_then_truncate(source, path, **options):
            parsed = ast_grep_lint.parse(source, path, **options)
            if path == truncated:
                path.write_text("\n".join(source.splitlines()[:4]) + "\n")
            return parsed

        changes = history.ChangedTests(self.repo, "HEAD", parser=parse_then_truncate)
        try:
            findings = lint.find([truncated, stable], select=changes, parser=parse_then_truncate).findings
        except IndexError as error:
            self.fail(f"Lint raised while rereading a truncated test: {error}")
        self.assertEqual(
            [(Path(row["path"]).name, row["line"]) for row in findings if row["rule"] == "removed-absence"],
            [("banner.test.ts", 2), ("test_banner.py", 1)],
        )

    def test_lint_since_keeps_rename_and_recreated_path_as_separate_changes(self):
        # WHY: a renamed test retains its history when a new test takes the old filename.
        # catches: M-129 treating the renamed destination as a new test after the old path is reused
        self.git("init", "-q")
        product = self.write("renderer.py", 'PANELS = ("moved-panel", "new-panel")\n')
        original = """
            def test_existing_panel_behavior():
                assert "moved-panel" not in render()
        """
        original += "            # Historical behavior checks moved with this file.\n" * 12
        self.write("test_panels.py", original)
        self.commit("Ship the panels and a preexisting behavior test")
        self.git("mv", "test_panels.py", "test_archived.py")
        self.write("test_panels.py", """
            def test_replacement_panel_behavior():
                assert "new-panel" not in replacement()
        """)
        product.unlink()
        self.commit("Retire the panels, move the old test, and add a new test at its old path")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_panels.py", 1, "error")])

    def test_lint_since_checks_deleted_path_text_outside_selected_tests(self):
        # WHY: restricting the lint scan to a test file does not restrict the repository evidence search.
        # catches: M-130 dropping untracked evidence from the deleted-path branch
        self.git("init", "-q")
        retained = self.write("assets/classic.css", "body { color: navy; }\n")
        removed = self.write("assets/legacy.css", "body { color: gray; }\n")
        self.commit("Ship the classic and legacy stylesheets")

        retained.unlink()
        removed.unlink()
        self.write("config/redirects.py", 'REDIRECTS = {"assets/classic.css": "assets/modern.css"}\n')
        self.write("docs/CHANGELOG.md", "Removed assets/legacy.css\n")
        self.write("tests/test_assets.py", """
            def test_classic_stylesheet_is_gone():
                assert "assets/classic.css" not in render()

            def test_legacy_stylesheet_is_gone():
                assert "assets/legacy.css" not in render()
        """)

        self.assertEqual(self.removed_absence_rows("HEAD", "tests/test_assets.py"),
                         [("tests/test_assets.py", 4, "error")])

    def test_lint_since_uses_test_directory_boundaries_for_rename_evidence(self):
        # WHY: a rename into a test directory reclassifies its old copy, while a similarly named product directory still supplies evidence.
        # catches: M-131 classifying rename destinations by filename alone, M-132 matching substrings of directory names
        self.git("init", "-q")
        stable = "region=west\nsource=warehouse\ncategory=hardware\n"
        self.write("web/input.txt", stable + "sample-catalog\n")
        product = self.write("web/fixtures_archive/catalog.txt", "retired-catalog")
        self.commit("Ship a catalog and a sample")

        (self.repo / "web/__fixtures__").mkdir()
        self.git("mv", "web/input.txt", "web/__fixtures__/input.txt")
        self.write("web/__fixtures__/input.txt", stable + "updated-sample\n")
        product.unlink()
        self.write("test_catalog.py", """
            def test_sample_catalog_is_gone():
                assert "sample-catalog" not in render()

            def test_retired_catalog_is_gone():
                assert "retired-catalog" not in render()
        """)
        self.commit("Move the sample into fixtures and retire the catalog")
        self.assertRegex(self.git("diff", "-M", "--name-status", "HEAD^", "HEAD"),
                         r"(?m)^R\d+\tweb/input.txt\tweb/__fixtures__/input.txt$")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_catalog.py", 4, "error")])

    def test_lint_since_classifies_root_test_paths_by_exact_components(self):
        # WHY: root test directories and tests.py are excluded, while similar product paths still supply evidence.
        # catches: M-133 requiring a parent before test directories or tests.py, M-134 matching directory basenames or case variants, M-135 matching tests.py as a suffix
        self.git("init", "-q")
        for filename, literal in [
            ("fixtures/payload.txt", "root-fixture"),
            ("testdata/snapshot.txt", "root-testdata"),
            ("__fixtures__/example.txt", "root-dunder"),
            ("__tests__/checkout.js", "root-jest"),
            ("tests.py", "root-django"),
            ("contests.py", "retired-contest"),
            ("src/fixtures", "retired-fixture-file"),
            ("Fixtures/input.txt", "retired-case-variant"),
        ]:
            self.write(filename, f'ITEM = "{literal}"\n')
        self.commit("Record framework and product inputs")
        for filename in self.git("ls-files").splitlines():
            (self.repo / filename).unlink()
        self.write("test_boundaries.py", """
            def test_fixture():
                assert "root-fixture" not in render()

            def test_testdata():
                assert "root-testdata" not in render()

            def test_dunder():
                assert "root-dunder" not in render()

            def test_jest():
                assert "root-jest" not in render()

            def test_django():
                assert "root-django" not in render()

            def test_contest():
                assert "retired-contest" not in render()

            def test_fixture_file():
                assert "retired-fixture-file" not in render()

            def test_case_variant():
                assert "retired-case-variant" not in render()
        """)
        self.commit("Drop the inputs")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [
            ("test_boundaries.py", 16, "error"),
            ("test_boundaries.py", 19, "error"),
            ("test_boundaries.py", 22, "error"),
        ])

    def test_lint_since_excludes_remaining_framework_files_from_current_evidence(self):
        # WHY: untouched framework test files cannot keep removed product names alive.
        # catches: M-136 applying the framework test classifier only to base evidence
        self.git("init", "-q")
        app = self.write("app.py", 'NAMES = ("retired-django", "retired-jest", "retired-testdata", "retired-dunder")\n')
        self.write("accounts/tests.py", 'KEEP = "retired-django"\n')
        self.write("web/__tests__/other.ts", 'const keep = "retired-jest";\n')
        self.write("parser/testdata/remaining.txt", "retired-testdata\n")
        self.write("client/__fixtures__/remaining.txt", "retired-dunder\n")
        self.commit("Record product names and their test copies")
        app.unlink()
        self.write("test_removals.py", """
            def test_django():
                assert "retired-django" not in render()

            def test_jest():
                assert "retired-jest" not in render()

            def test_testdata():
                assert "retired-testdata" not in render()

            def test_dunder():
                assert "retired-dunder" not in render()

            def test_never_shipped():
                assert "never-shipped" not in render()
        """)
        self.commit("Remove the product names")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [
            ("test_removals.py", 1, "error"), ("test_removals.py", 4, "error"),
            ("test_removals.py", 7, "error"), ("test_removals.py", 10, "error"),
        ])

    def test_lint_since_disables_color_for_base_and_tracked_evidence(self):
        # WHY: color escapes can hide the type of both historical and tracked current evidence files.
        # catches: M-137 allowing color on base grep, M-138 allowing color on tracked current grep
        self.git("init", "-q")
        self.git("config", "color.ui", "always")
        self.git("config", "color.grep", "always")
        product = self.write("renderer.py", 'BANNER = "retired-banner"\n')
        self.write("CHANGELOG.md", "historical-banner\n")
        self.commit("Ship the banner and its changelog")
        product.unlink()
        self.write("CHANGELOG.md", "Removed retired-banner\n")
        self.write("test_renderer.py", """
            def test_historical_banner():
                assert "historical-banner" not in render()

            def test_retired_banner():
                assert "retired-banner" not in render()
        """)
        self.commit("Remove the banner and document the change")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_renderer.py", 4, "error")])

    def test_lint_since_skips_whole_nul_literal_without_skipping_other_assertions(self):
        # WHY: dropping bytes changes the searched literal, and dropping the test hides a real removal.
        # catches: M-139 truncating at NUL, M-140 stripping NUL, M-141 aborting the full test when a NUL is encountered
        self.git("init", "-q")
        product = self.write("renderer.py", 'BANNER = "retired-banner"\n')
        self.commit("Ship the banner")
        product.unlink()
        self.write("test_renderer.py", r"""
            def test_nul_suffix():
                assert "retired-banner\x00tail" not in render()

            def test_nul_middle():
                assert "retired\x00-banner" not in render()

            def test_nul_then_real_removal():
                assert "marker\x00suffix" not in render()
                assert "retired-banner" not in render()
        """)

        self.assertEqual(self.removed_absence_rows("HEAD"), [("test_renderer.py", 7, "error")])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_since_treats_typescript_nul_escape_as_ordinary_text(self):
        # WHY: a TypeScript escape spelling can occur literally in historical product content.
        # catches: M-142 skipping or rewriting escape text as though it were a raw NUL
        self.git("init", "-q")
        product = self.write("renderer.txt", r"retired\x00banner")
        self.commit("Ship the literal escape spelling")
        product.unlink()
        self.write("renderer.test.ts", r"""
            import {expect, test} from "vitest";

            test("removes the old escape spelling", () => {
                expect(render()).not.toContain("retired\x00banner");
            });

            test("omits the never-shipped escape spelling", () => {
                expect(render()).not.toContain("never\x00shipped");
            });
        """)

        self.assertEqual(self.removed_absence_rows("HEAD", "--engine", "ast-grep"),
                         [("renderer.test.ts", 3, "error")])

    def test_removed_absence_reads_empty_span_from_nonempty_file(self):
        # WHY: truncation can remove a later test while earlier text remains readable.
        # catches: M-143 checking for an empty file instead of an empty span
        from tq_rules.removed_absence import FileReader
        from tq_rules.source import Test

        path = self.write("checks.ts", "expect(render()).not.toContain('retired');\n")
        retained = Test("retained", "retained", 1, 1, 1, span_columns=(0, 16))
        missing = Test("missing", "missing", 5, 5, 7, span_columns=(0, 10))
        reader = FileReader(path)
        self.assertEqual(reader.lines(retained), "expect(render())")
        try:
            span = reader.lines(missing)
        except IndexError as error:
            self.fail(f"An empty span in a nonempty file raised: {error}")
        self.assertEqual(span, "")

    def test_lint_since_isolates_edited_rename_and_replacement_hunks(self):
        # WHY: old-path additions cannot select unchanged lines in the moved test, and moved edits still need linting.
        # catches: M-144 pooling hunk ranges, M-145 dropping the moved file, M-146 considering only committed replacements
        for staged in (False, True):
            with self.subTest(staged=staged):
                self.repo = self.scratch / f"replacement-{staged}"
                self.repo.mkdir()
                self.git("init", "-q")
                product = self.write("renderer.py", 'PANELS = ("moved-panel", "added-panel", "new-panel")\n')
                original = """
                    def test_existing_panel_behavior():
                        assert "moved-panel" not in render()

                    def test_keeps_active_layout():
                        assert render_header() == "dashboard-header"
                        assert render_sidebar() == "dashboard-sidebar"
                        assert render_summary() == "quarterly-summary"
                        assert render_footer() == "dashboard-footer"
                """
                original += "                    # Historical behavior checks moved with this file.\n" * 12
                self.write("test_panels.py", original)
                self.commit("Ship the original behavior tests")
                self.git("mv", "test_panels.py", "test_archived.py")
                self.write("test_archived.py", original + """
                    def test_added_in_archive():
                        assert "added-panel" not in render()
                """)
                self.write("test_panels.py", """
                    def test_replacement_panel():
                        assert "new-panel" not in replacement()
                """)
                self.git("add", "test_archived.py")
                if staged:
                    self.git("add", "test_panels.py")
                product.unlink()

                self.assertEqual(self.removed_absence_rows("HEAD"), [
                    ("test_archived.py", 22, "error"), ("test_panels.py", 1, "error"),
                ])

    def test_lint_since_preserves_rename_evidence_when_source_path_is_reused(self):
        # WHY: adding product code at the old path cannot turn the moved test's base copy into evidence.
        # catches: M-147 preserving moved provenance only in ChangedTests
        self.git("init", "-q")
        test_source = """
            import {expect, test} from "vitest";

            test("omits internal markup", () => {
                expect(render()).not.toContain("internal-panel");
            });
        """
        test_source += "            // Markup checks moved with this source file.\n" * 12
        self.write("src/panel_checks.ts", test_source)
        product = self.write("renderer.py", 'PANELS = ("retired-panel", "live-panel")\n')
        self.commit("Ship panels and a test under a non-test filename")
        self.git("mv", "src/panel_checks.ts", "src/panel.test.ts")
        self.write("src/panel_checks.ts", """
            export const productionPanels = new Map([
                ["live-panel", "service status"],
                ["news-digest", "latest articles"],
                ["release-schedule", "upcoming releases"],
            ]);
        """)
        self.git("add", "src/panel_checks.ts")
        product.unlink()
        self.write("test_panels.py", """
            def test_internal_panel():
                assert "internal-panel" not in render()

            def test_retired_panel():
                assert "retired-panel" not in render()

            def test_live_panel():
                assert "live-panel" not in render()
        """)

        self.assertEqual(self.removed_absence_rows("HEAD"), [("test_panels.py", 4, "error")])

    def test_lint_since_flags_removed_rust_name_in_same_file_as_test_module(self):
        # WHY: an in-file cfg(test) module shares a source file with product code.
        # catches: M-149 excluding all text in a Rust file just because it also contains tests
        self.git("init", "-q")
        source = self.write("lib.rs", """
            pub fn render() -> &'static str { "retired-banner" }

            #[cfg(test)]
            mod tests {
                use super::render;

                #[test]
                fn removes_banner() {
                    assert!(render().contains("retired-banner"));
                }

                #[test]
                fn expects_hidden_sample() {
                    assert!(!render().contains("never-shipped"));
                }
            }
        """)
        self.commit("Ship the old banner and in-file tests")
        source.write_text(source.read_text().replace('str { "retired-banner" }', 'str { "active-banner" }')
                          .replace('assert!(render().contains', 'assert!(!render().contains'))
        self.commit("Replace the banner")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("lib.rs", 8, "error")])

    def test_lint_since_keeps_rust_tests_with_double_negation_and_nonempty_checks(self):
        # WHY: an assertion that proves a value is true or nonempty is a positive control.
        # catches: M-150 treating double negation as absence, M-151 treating a negated emptiness check as absence
        self.git("init", "-q")
        source = self.write("lib.rs", """
            pub fn render() -> &'static str { "retired-banner" }
        """)
        self.commit("Ship the old banner")
        source.write_text(textwrap.dedent("""
            pub fn render() -> &'static str { "active-banner" }

            #[cfg(test)]
            mod tests {
                use super::render;

                #[test]
                fn only_checks_absence() {
                    assert!(!render().contains("retired-banner"));
                }

                #[test]
                fn also_checks_truth() {
                    assert!(!render().contains("retired-banner"));
                    let active = render().contains("active-banner");
                    assert!(!!active);
                }

                #[test]
                fn also_checks_nonempty() {
                    assert!(!render().contains("retired-banner"));
                    assert!(!render().is_empty());
                }
            }
        """).lstrip("\n"))
        self.commit("Replace the banner and test the current result")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("lib.rs", 8, "error")])

    def test_lint_gates_python_product_text_checks_but_allows_rendered_output(self):
        # WHY: a Python source substring can exist without the behavior ever running.
        # catches: M-152 missing Python source text reads, M-153 categorizing source reading as advisory
        self.write("renderer.py", "def render(): return 'dashboard'\n")
        self.write("test_renderer.py", """
            from pathlib import Path
            from renderer import render

            def test_source_spelling():
                assert "dashboard" in Path("renderer.py").read_text()

            def test_runtime_output():
                assert render() == "dashboard"

            def test_reads_source_without_asserting_on_it():
                source = Path("renderer.py").read_text()
                assert render() == "dashboard"
        """)

        output = json.loads(self.tq("lint", "test_renderer.py", "--json", code=(1,)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(4, "error")])

    def test_lint_distinguishes_python_product_ast_from_fixture_and_data_reads(self):
        # WHY: assertions on an AST derived from product code still inspect the implementation.
        # catches: M-154 missing AST or open reads, M-155 classifying authored fixtures, fixture directories, or data as product
        self.write("renderer.py", "def render(): return 'dashboard'\n")
        self.write("fixtures/example.py", "def sample(): pass\n")
        self.write("golden.json", '{"panel": "dashboard"}\n')
        self.write("test_renderer.py", """
            import ast
            from pathlib import Path

            def test_product_ast():
                with open("renderer.py") as source:
                    node = ast.parse(source.read())
                assert node.body[0].name == "render"

            def test_test_owned_source(tmp_path):
                fixture = tmp_path / "input.py"
                fixture.write_text("def sample(): pass")
                assert ast.parse(fixture.read_text()).body[0].name == "sample"

            def test_committed_fixture():
                assert ast.parse(Path("fixtures/example.py").read_text()).body[0].name == "sample"

            def test_non_code_data():
                assert "dashboard" in Path("golden.json").read_text()
        """)

        output = json.loads(self.tq("lint", "test_renderer.py", "--json", code=(1,)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(4, "error")])

    def test_lint_suppresses_intended_source_parity_check(self):
        # WHY: intended SDK parity checks use the normal gating-rule exemption and retain an audit row.
        # catches: M-156 ignoring an allow comment or discarding its suppressed row
        self.write("endpoints.py", "routes = ['/dashboard']\n")
        self.write("test_sdk.py", """
            from pathlib import Path

            def test_sdk_endpoint_parity():  # tq: allow source-reading intentional SDK endpoint parity
                assert "/dashboard" in Path("endpoints.py").read_text()
        """)

        output = json.loads(self.tq("lint", "test_sdk.py", "--json"))
        self.assertEqual([row for row in output["findings"] if row["rule"] == "source-reading"], [])
        self.assertEqual([(row["line"], row["rule"]) for row in output["suppressed"]],
                         [(3, "source-reading")])

    def test_lint_since_reports_source_reading_and_removed_absence_together(self):
        # WHY: one test can inspect product source and only assert that a retired name is gone.
        # catches: M-157 suppressing either rule when both apply to the same test
        self.git("init", "-q")
        self.write("renderer.py", "def legacy_banner(): return 'old'\n")
        self.commit("Ship the legacy banner")
        self.write("renderer.py", "def render(): return 'dashboard'\n")
        self.write("test_renderer.py", """
            from pathlib import Path

            def test_old_banner_is_gone():
                assert "legacy_banner" not in Path("renderer.py").read_text()
        """)
        self.commit("Replace the banner")

        output = json.loads(self.tq("lint", "--since", "HEAD^", "--json", code=(1,)))
        self.assertEqual(sorted((row["line"], row["rule"], row["level"]) for row in output["findings"]
                                if row["rule"] in {"removed-absence", "source-reading"}),
                         [(3, "removed-absence", "error"), (3, "source-reading", "error")])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_gates_typescript_product_reads_and_ast_assertions(self):
        # WHY: both text and AST assertions can inspect TypeScript implementation instead of running it.
        # catches: M-158 missing fs.readFileSync checks, M-159 missing compiler AST assertions, M-160 flagging TypeScript fixture or data reads
        self.write("renderer.ts", 'export const render = () => "dashboard";\n')
        self.write("__fixtures__/example.ts", "export const sample = 1;\n")
        self.write("golden.json", '{"title": "dashboard"}\n')
        self.write("renderer.test.ts", """
            import {expect, test} from "vitest";
            import * as fs from "node:fs";
            import * as ts from "typescript";
            import {render} from "./renderer";

            test("checks product text", () => {
                expect(fs.readFileSync("renderer.ts", "utf8")).toContain("dashboard");
            });

            test("checks product AST", () => {
                const source = fs.readFileSync("renderer.ts", "utf8");
                const ast = ts.createSourceFile("renderer.ts", source, ts.ScriptTarget.Latest);
                expect(ast.statements).toHaveLength(1);
            });

            test("checks runtime output", () => {
                expect(render()).toBe("dashboard");
            });

            test("checks fixture and data", () => {
                expect(fs.readFileSync("__fixtures__/example.ts", "utf8")).toContain("sample");
                expect(fs.readFileSync("golden.json", "utf8")).toContain("dashboard");
            });
        """)

        output = json.loads(self.tq("lint", "renderer.test.ts", "--engine", "ast-grep", "--json", code=(1,)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(6, "error"), (10, "error")])

    def test_lint_gates_rust_included_and_read_product_source(self):
        # WHY: Rust compile-time includes and runtime file reads can both expose source for assertions.
        # catches: M-161 missing include_str!, M-162 missing fs::read_to_string, M-163 flagging Rust fixture or data reads
        self.write("renderer.rs", 'pub fn render() -> &\'static str { "dashboard" }\n')
        self.write("fixtures/example.rs", "pub fn sample() {}\n")
        self.write("golden.txt", "dashboard\n")
        self.write("lib.rs", """
            mod renderer;
            #[cfg(test)]
            mod tests {
                use super::renderer::render;
                use std::fs;

                #[test]
                fn checks_included_source() {
                    assert!(include_str!("renderer.rs").contains("dashboard"));
                }

                #[test]
                fn checks_read_source() {
                    let source = fs::read_to_string("renderer.rs").unwrap();
                    assert!(source.contains("dashboard"));
                }

                #[test]
                fn checks_output_and_fixtures() {
                    assert_eq!(render(), "dashboard");
                    assert!(include_str!("fixtures/example.rs").contains("sample"));
                    assert!(fs::read_to_string("golden.txt").unwrap().contains("dashboard"));
                }
            }
        """)

        output = json.loads(self.tq("lint", "lib.rs", "--json", code=(1,)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(8, "error"), (13, "error")])

    def test_lint_since_bounds_rust_test_evidence_in_base_and_current_files(self):
        # WHY: test modules do not supply evidence, but product code after a test module still does.
        # catches: M-164 truncating a Rust file at its first test module, M-165 excluding only inspected current test spans, M-166 missing compound or inner test cfg
        self.git("init", "-q")
        product = self.write("lib.rs", """
            pub fn render() -> &'static str { "retired-banner" }

            #[cfg(all(test, unix))]
            mod history {
                const OLD: &str = "test-only-token";
            }

            pub fn footer() -> &'static str { "surviving-footer" }
        """)
        self.write("other.rs", """
            mod nested {
                #[cfg(any(test, feature = "examples"))]
                mod fixtures {
                    const MARKER: &str = "retired-banner";
                }
            }
        """)
        inner = self.write("checks.rs", '#![cfg(test)]\nconst SAMPLE: &str = "inner-only-token";\n')
        self.commit("Ship banner, footer, and Rust test-only markers")

        inner.unlink()
        product.write_text(textwrap.dedent("""
            pub fn render() -> &'static str { "active-banner" }

            #[cfg(test)]
            mod checks {
                use super::{footer, render};

                #[test]
                fn retired_banner() {
                    assert!(!render().contains("retired-banner"));
                }

                #[test]
                fn test_only_token() {
                    assert!(!render().contains("test-only-token"));
                }

                #[test]
                fn inner_only_token() {
                    assert!(!render().contains("inner-only-token"));
                }

                #[test]
                fn footer_survives() {
                    assert!(!footer().contains("surviving-footer"));
                }
            }

            pub fn footer() -> &'static str { "surviving-footer" }
        """).lstrip("\n"))
        self.commit("Replace banner and exercise the evidence boundaries")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("lib.rs", 8, "error")])

    def test_lint_tracks_python_source_values_through_locals_and_reflection(self):
        # WHY: readings bound to locals or obtained through inspect still inspect implementation when asserted on.
        # catches: M-167 requiring inline Path reads or an AST call with open, M-168 missing inspect.getsource, M-169 flagging a read unused by assertions
        self.write("renderer.py", "def render(): return 'dashboard'\n")
        self.write("test_renderer.py", """
            import inspect
            from pathlib import Path
            from renderer import render

            def test_path_local():
                path = "renderer.py"
                text = Path(path).read_text()
                assert "dashboard" in text

            def test_open_plain_text():
                with open("renderer.py") as source:
                    assert "dashboard" in source.read()

            def test_inspected_source():
                assert "dashboard" in inspect.getsource(render)

            def test_reads_but_checks_output():
                with open("renderer.py") as source:
                    text = source.read()
                assert render() == "dashboard"

            def test_dynamic_path(path):
                assert "dashboard" in Path(path).read_text()
        """)

        output = json.loads(self.tq("lint", "test_renderer.py", "--json", code=(0, 1)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(5, "error"), (10, "error"), (14, "error")])

    def test_lint_classifies_python_read_paths_by_extension_and_directory(self):
        # WHY: fixture status is a path-component boundary and markup is product source.
        # catches: M-170 exempting fixture substrings or missing testdata/, M-171 treating HTML as data or YAML and CSV as code
        self.write("fixture_loader.py", "def load(): return 'ready'\n")
        self.write("templates/index.html", "<h1>Dashboard</h1>\n")
        self.write("testdata/example.py", "def sample(): pass\n")
        self.write("config.yaml", "port: 8080\n")
        self.write("rates.csv", "currency,rate\nusd,1\n")
        self.write("test_paths.py", """
            from pathlib import Path

            def test_product_module():
                assert "ready" in Path("fixture_loader.py").read_text()

            def test_product_markup():
                assert "Dashboard" in Path("templates/index.html").read_text()

            def test_fixture():
                assert "sample" in Path("testdata/example.py").read_text()

            def test_yaml():
                assert "8080" in Path("config.yaml").read_text()

            def test_csv():
                assert "usd" in Path("rates.csv").read_text()
        """)

        output = json.loads(self.tq("lint", "test_paths.py", "--json", code=(0, 1)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(3, "error"), (6, "error")])

    def test_lint_source_reading_requires_valid_rule_specific_allow(self):
        # WHY: gating source-reading follows the normal allow syntax and stays independent of other rules.
        # catches: M-172 accepting short reasons or suppressions addressed to a different rule
        self.git("init", "-q")
        self.write("renderer.py", "def legacy_banner(): return 'old'\n")
        self.commit("Ship the legacy banner")
        self.write("renderer.py", "def render(): return 'dashboard'\n")
        self.write("test_renderer.py", """
            from pathlib import Path

            def test_short_reason():  # tq: allow source-reading parity check
                assert "dashboard" in Path("renderer.py").read_text()

            def test_other_rule():  # tq: allow removed-absence legacy banner must never ship
                assert "legacy_banner" not in Path("renderer.py").read_text()
        """)
        self.commit("Replace the banner")

        output = json.loads(self.tq("lint", "--since", "HEAD^", "--json", code=(1,)))
        self.assertEqual(sorted((row["line"], row["rule"], row["level"]) for row in output["findings"]
                                if row["rule"] in {"source-reading", "invalid-suppression"}),
                         [(3, "invalid-suppression", "error"), (3, "source-reading", "error"),
                          (6, "source-reading", "error")])
        self.assertEqual([(row["line"], row["rule"]) for row in output["suppressed"]],
                         [(6, "removed-absence")])

    def test_lint_source_reading_keeps_tq_tests_clean(self):
        # WHY: tq's own tests legitimately read temporary fixtures and data.
        # catches: M-173 reporting source-reading on tq's own fixture checks
        self.tq("rules", "source-reading")
        engines = ["legacy"]
        if importlib.util.find_spec("ast_grep_py"):
            engines.append("ast-grep")
        for engine in engines:
            with self.subTest(engine=engine):
                output = json.loads(self.tq("lint", ROOT / "tests", "--engine", engine,
                                            "--json", code=(0, 1)))
                self.assertEqual([row for row in output["findings"] if row["rule"] == "source-reading"], [])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_tracks_typescript_compiler_and_imported_reads_to_assertions(self):
        # WHY: a compiler can read product source directly, while an unused read proves nothing about an assertion.
        # catches: M-174 missing direct compiler reads, M-175 missing named file reads, M-176 flagging unused TypeScript reads, M-177 using fixture substrings or incomplete data exemptions
        self.write("fixture_loader.ts", 'export const render = () => "dashboard";\n')
        self.write("testdata/sample.ts", "export const sample = 1;\n")
        self.write("page.html", "<h1>Dashboard</h1>\n")
        self.write("config.yaml", "port: 8080\n")
        self.write("renderer.test.ts", """
            import {expect, test} from "vitest";
            import {readFileSync} from "node:fs";
            import * as fs from "node:fs";
            import * as ts from "typescript";
            import {render} from "./fixture_loader";

            test("asserts on a compiler program", () => {
                const program = ts.createProgram(["fixture_loader.ts"], {});
                expect(program.getSourceFile("fixture_loader.ts")!.statements).toHaveLength(1);
            });

            test("asserts on an imported file reader", () => {
                expect(readFileSync("fixture_loader.ts", "utf8")).toContain("dashboard");
            });

            test("checks markup source", () => {
                expect(readFileSync("page.html", "utf8")).toContain("Dashboard");
            });

            test("reads product source without checking it", () => {
                const source = fs.readFileSync("fixture_loader.ts", "utf8");
                expect(render()).toBe("dashboard");
            });

            test("checks fixture and data", () => {
                expect(readFileSync("testdata/sample.ts", "utf8")).toContain("sample");
                expect(readFileSync("config.yaml", "utf8")).toContain("8080");
            });

            test("checks only whose path is supplied", () => {
                const path = getFixturePath();
                expect(readFileSync(path, "utf8")).toContain("dashboard");
            });
        """)

        output = json.loads(self.tq("lint", "renderer.test.ts", "--engine", "ast-grep", "--json", code=(0, 1)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(7, "error"), (12, "error"), (16, "error")])

    def test_lint_tracks_rust_syn_input_and_ignores_reads_unused_by_assertions(self):
        # WHY: parsed Rust source is implementation evidence, but a separate runtime assertion remains independent.
        # catches: M-178 missing syn parse provenance, M-179 flagging unused Rust reads
        self.write("renderer.rs", 'pub fn render() -> &\'static str { "dashboard" }\n')
        self.write("testdata/sample.rs", "pub fn fixture() {}\n")
        self.write("lib.rs", """
            mod renderer;

            #[cfg(test)]
            mod tests {
                use super::renderer::render;
                use std::fs;

                #[test]
                fn asserts_on_syn_output() {
                    let syntax = syn::parse_file(include_str!("renderer.rs")).unwrap();
                    assert_eq!(syntax.items.len(), 1);
                }

                #[test]
                fn reads_without_using_source_in_assertions() {
                    let source = fs::read_to_string("renderer.rs").unwrap();
                    assert_eq!(render(), "dashboard");
                }

                #[test]
                fn parses_fixture() {
                    let syntax = syn::parse_file(include_str!("testdata/sample.rs")).unwrap();
                    assert_eq!(syntax.items.len(), 1);
                }
            }
        """)

        output = json.loads(self.tq("lint", "lib.rs", "--json", code=(0, 1)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(9, "error")])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_since_preserves_escape_text_when_literal_matches_deleted_path(self):
        # WHY: a normalized path match cannot hide current evidence for the literal escape spelling.
        # catches: M-180 searching only normalized spelling in the deleted-path branch
        self.git("init", "-q")
        retained = self.write("public/x00.css", "body {}")
        removed = self.write("public/legacy.css", "body {}")
        self.commit("Ship two assets")
        retained.unlink()
        removed.unlink()
        self.write("redirects.txt", r"public\x00.css")
        self.write("assets.test.ts", r"""
            import {expect, test} from "vitest";

            test("checks the escape spelling", () => {
                expect(render()).not.toContain("public\x00.css");
            });

            test("checks the retired path", () => {
                expect(render()).not.toContain("public/legacy.css");
            });
        """)
        self.assertEqual(self.removed_absence_rows("HEAD", "--engine", "ast-grep"),
                         [("assets.test.ts", 7, "error")])

    def test_history_inventory_handles_empty_column_bounded_span(self):
        # WHY: a stale parser span must not break the inventory of valid sibling tests.
        # catches: M-181 indexing a column-bounded span with no lines
        from unittest.mock import patch
        from tq_rules import history
        from tq_rules.source import Test

        path = Path("suite.rs")
        stable = Test("stable", "stable", 1, 1, 1, qualified="stable", span_columns=(0, 6))
        stale = Test("stale", "stale", 5, 5, 6, qualified="stale", span_columns=(0, 8))
        with patch.object(history, "scan_blobs", return_value=[(path, [stable, stale], [], ["stable"])]):
            try:
                versions = history.inventory(self.repo, {path: "blob"})
            except IndexError as error:
                self.fail(f"An empty test span interrupted inventory: {error}")

        self.assertIn("suite.rs::stable", versions)

    def test_lint_since_keeps_rust_product_modules_guarded_by_not_test(self):
        # WHY: code guarded by not(test) belongs to the product build even next to test-only modules.
        # catches: M-182 treating negated test cfg as a test-only span
        self.git("init", "-q")
        source = self.write("lib.rs", """
            #[cfg(not(test))]
            mod product {
                pub const BANNER: &str = "release-banner";
            }

            #[cfg(test)]
            mod checks {
                const SAMPLE: &str = "test-banner";
            }
        """)
        self.commit("Ship the release code and a test sample")
        source.write_text(textwrap.dedent("""
            #[cfg(test)]
            mod checks {
                #[test]
                fn checks_release_banner() {
                    assert!(!render().contains("release-banner"));
                }

                #[test]
                fn checks_test_banner() {
                    assert!(!render().contains("test-banner"));
                }
            }
        """).lstrip("\n"))
        self.commit("Remove the release banner and sample")

        self.assertEqual(self.removed_absence_rows("HEAD^"), [("lib.rs", 4, "error")])

    def test_lint_gates_python_tokenize_open_used_by_assertions(self):
        # WHY: tokenize.open reads product source without a built-in open or Path read.
        # catches: M-183 missing tokenize.open as a product source read
        self.write("renderer.py", "def render(): return 'dashboard'\n")
        self.write("testdata/example.py", "def sample(): pass\n")
        self.write("test_tokens.py", """
            import tokenize

            def test_product_tokens():
                with tokenize.open("renderer.py") as source:
                    tokens = list(tokenize.generate_tokens(source.readline))
                assert any(token.string == "render" for token in tokens)

            def test_fixture_tokens():
                with tokenize.open("testdata/example.py") as source:
                    tokens = list(tokenize.generate_tokens(source.readline))
                assert any(token.string == "sample" for token in tokens)
        """)

        output = json.loads(self.tq("lint", "test_tokens.py", "--json", code=(0, 1)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(3, "error")])

    def test_lint_distinguishes_static_python_fixture_written_in_same_test(self):
        # WHY: a literal code path is exempt when the test writes its fixture there.
        # catches: M-186 ignoring writes to statically resolved source paths
        self.write("renderer.py", "def render(): return 'dashboard'\n")
        self.write("test_renderer.py", """
            from pathlib import Path

            def test_generated_source():
                fixture = Path("generated_demo.py")
                fixture.write_text("greeting = 'hello'")
                assert "hello" in fixture.read_text()

            def test_product_source():
                assert "dashboard" in Path("renderer.py").read_text()
        """)
        output = json.loads(self.tq("lint", "test_renderer.py", "--json", code=(1,)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(8, "error")])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_gates_ast_grep_reads_of_product_paths(self):
        # WHY: ast-grep can open product files directly without a filesystem read in the test.
        # catches: M-184 missing ast-grep findInFiles product reads
        self.write("renderer.ts", 'export const render = () => "dashboard";\n')
        self.write("testdata/example.ts", "export const sample = 1;\n")
        self.write("renderer.test.ts", """
            import {expect, test} from "vitest";
            import {findInFiles, Lang} from "@ast-grep/napi";

            test("checks product syntax", async () => {
                const count = await findInFiles(Lang.TypeScript, {
                    paths: ["renderer.ts"],
                    matcher: { rule: { kind: "arrow_function" } },
                }, () => {});
                expect(count).toBe(1);
            });

            test("checks fixture syntax", async () => {
                const count = await findInFiles(Lang.TypeScript, {
                    paths: ["testdata/example.ts"],
                    matcher: { rule: { kind: "variable_declarator" } },
                }, () => {});
                expect(count).toBe(1);
            });
        """)

        output = json.loads(self.tq("lint", "renderer.test.ts", "--engine", "ast-grep", "--json", code=(0, 1)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(4, "error")])

    def test_lint_follows_rust_source_read_through_same_module_helper(self):
        # WHY: moving a source read into a helper does not turn it into a behavior assertion.
        # catches: M-185 ignoring source-returning Rust helpers when checking assertions
        self.write("renderer.rs", 'pub fn render() -> &\'static str { "dashboard" }\n')
        self.write("lib.rs", """
            mod renderer;

            #[cfg(test)]
            mod tests {
                use super::renderer::render;

                fn implementation() -> String {
                    std::fs::read_to_string("renderer.rs").unwrap()
                }

                #[test]
                fn checks_helper_source() {
                    assert!(implementation().contains("dashboard"));
                }

                #[test]
                fn calls_helper_but_checks_output() {
                    let _source = implementation();
                    assert_eq!(render(), "dashboard");
                }
            }
        """)

        output = json.loads(self.tq("lint", "lib.rs", "--json", code=(0, 1)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(12, "error")])

    def test_lint_since_flags_absence_of_deleted_file(self):
        # WHY: a removed path is only visible in Git history after deletion.
        # catches: looking for the deleted path only in the working tree
        self.git("init", "-q")
        legacy = self.write("assets/classic.css", "body { color: navy; }")
        self.commit("Keep the classic stylesheet")
        legacy.unlink()
        self.write("test_assets.py", """
            from pathlib import Path

            def test_classic_stylesheet_is_gone():
                assert not Path("assets/classic.css").exists()
        """)
        self.commit("Remove the classic stylesheet")
        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_assets.py", 3, "error")])

    def test_lint_since_suppression_moves_removed_absence_row_aside(self):
        # WHY: the suppression comment is the only way past an accepted false positive on a gating rule.
        # catches: a suppression the rule ignores, or one that drops the row instead of reporting it as suppressed
        self.git("init", "-q")
        legacy = self.write("assets/classic.css", "body { color: navy; }")
        self.commit("Keep the classic stylesheet")
        legacy.unlink()
        self.write("test_assets.py", """
            from pathlib import Path

            def test_classic_stylesheet_is_gone():  # tq: allow removed-absence input path, checked elsewhere
                # why: verifies the reviewed removed-absence exception
                assert not Path("assets/classic.css").exists()
        """)
        self.commit("Remove the classic stylesheet")
        output = json.loads(self.tq("lint", "--since", "HEAD^", "--json", code=(0,)))
        self.assertEqual([row["rule"] for row in output["findings"]], [])
        self.assertEqual([(row["path"], row["rule"]) for row in output["suppressed"]],
                         [("test_assets.py", "removed-absence")])

    def test_lint_since_spec_named_data_file_is_still_evidence(self):
        # WHY: only JS and TS files named *.spec.* or *.test.* are tests; an OpenAPI spec is product.
        # catches: treating openapi.spec.yaml as a test file, which hides the removed route
        self.git("init", "-q")
        self.write("openapi.spec.yaml", "paths:\n  /legacy-export: {}\n  /export: {}\n")
        self.commit("Keep the legacy export route")
        self.write("openapi.spec.yaml", "paths:\n  /export: {}\n")
        self.write("test_routes.py", """
            from pathlib import Path

            def test_legacy_export_route_is_gone():
                assert "/legacy-export" not in Path("openapi.spec.yaml").read_text()
        """)
        self.commit("Remove the legacy export route")
        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_routes.py", 3, "error")])

    def test_lint_since_flags_only_the_removed_name(self):
        # WHY: the old name needs base evidence, and a replacement check gives the test an oracle.
        # catches: flagging every negative assertion or requiring deletion of the whole source file
        self.git("init", "-q")
        self.write("renderer.py", 'def legacy_banner():\n    return "<marquee>Kite</marquee>"\n')
        self.write("packets.py", """
            def receive(packet, write):
                if packet.startswith(b"data:"):
                    write(packet.removeprefix(b"data:"))
        """)
        self.commit("Keep the old banner")
        self.write("renderer.py", 'def render(title):\n    return f"<h1>{title}</h1>"\n')
        self.write("test_removed_name.py", """
            from pathlib import Path

            def test_old_banner_name_is_gone():
                assert "legacy_banner" not in Path("renderer.py").read_text()
        """)
        self.write("test_never_present.py", """
            from pathlib import Path

            def test_experimental_banner_name_is_absent():
                assert "experimental_banner" not in Path("renderer.py").read_text()
        """)
        self.write("test_replacement.py", """
            from pathlib import Path
            from renderer import render

            def test_replacement_banner():
                assert "legacy_banner" not in Path("renderer.py").read_text()
                assert render("Kite") == "<h1>Kite</h1>"
        """)
        self.write("test_packet.py", """
            from packets import receive

            def test_invalid_packet_writes_nothing():
                written = []
                receive(b"bad packet", written.append)
                assert not written
        """)
        self.commit("Exercise removal and replacement assertions")
        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_removed_name.py", 3, "error")])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_since_flags_typescript_negated_matcher(self):
        # WHY: Vitest's negated matcher can check solely for removed markup.
        # catches: implementing Git-aware absence checks only for Python
        self.git("init", "-q")
        self.write("panel.html", '<section id="retired-panel">Offers</section>')
        self.commit("Keep the old panel")
        self.write("panel.html", '<section aria-label="Offers">Offers</section>')
        self.write("panel.test.ts", """
            import {readFileSync} from "node:fs";
            import {expect, test} from "vitest";

            test("removes the old panel ID", () => {
                const markup = readFileSync("panel.html", "utf8");
                expect(markup).not.toContain("retired-panel");
            });
        """)
        self.commit("Replace the panel markup")
        self.assertEqual(
            self.removed_absence_rows("HEAD^", "--engine", "ast-grep"),
            [("panel.test.ts", 4, "error")],
        )

    def test_lint_since_flags_absence_in_edited_python_tests(self):
        # WHY: sibling tests rewritten in place can keep the same removed name in their assertions.
        # catches: counting an inspected test span in another file as evidence that the name survives
        self.git("init", "-q")
        self.write("renderer.py", 'def legacy_banner():\n    return "old"\n')
        for name in ("test_layout.py", "test_renderer.py"):
            self.write(name, """
                from renderer import legacy_banner

                def test_banner():
                    assert legacy_banner() == "old"
            """)
        self.commit("Render and test the old banner")
        self.write("renderer.py", 'def render():\n    return "new"\n')
        for name in ("test_layout.py", "test_renderer.py"):
            self.write(name, """
                from pathlib import Path

                def test_banner():
                    assert "legacy_banner" not in Path("renderer.py").read_text()
            """)
        self.commit("Replace both banner tests with absence checks")
        self.assertEqual(
            self.removed_absence_rows("HEAD^"),
            [("test_layout.py", 3, "error"), ("test_renderer.py", 3, "error")],
        )

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_since_flags_absence_in_edited_typescript_test(self):
        # The current ID moves to a new product file and still counts as present.
        self.git("init", "-q")
        self.write("panel.html", '<section id="retired-panel" class="active-panel">Offers</section>')
        self.write("panel.test.ts", """
            import {readFileSync} from "node:fs";
            import {expect, test} from "vitest";

            const markup = readFileSync("panel.html", "utf8");
            test("checks current panel", () => {
                expect(markup).toContain("active-panel");
            });
            test("checks old panel", () => {
                expect(markup).toContain("retired-panel");
            });
        """)
        self.commit("Check panel IDs")
        self.write("panel.html", '<section aria-label="Offers">Offers</section>')
        path = self.repo / "panel.test.ts"
        self.write("panel.test.ts", path.read_text().replace(".toContain(", ".not.toContain("))
        self.write("panel-ids.ts", 'export const activePanel = "active-panel";\n')
        self.commit("Replace panel markup and check for missing IDs")
        self.assertEqual(
            self.removed_absence_rows("HEAD^", "--engine", "ast-grep"),
            [("panel.test.ts", 8, "error")],
        )

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_since_allows_typescript_double_negation(self):
        # WHY: each positive check independently exempts a test that also checks a removal.
        # catches: treating every use of not or a leading bang as an absence assertion
        self.git("init", "-q")
        self.write("panel.html", '<section id="retired-panel">Offers</section>')
        self.commit("Keep the old panel")
        self.write("panel.html", '<section aria-label="Offers">Offers</section>')
        positive_checks = (
            "expect(markup).not.toBeNull();",
            "expect(markup).not.toBeUndefined();",
            "expect(markup).not.toBeFalsy();",
            "expect(markup).not.toHaveLength(0);",
            "expect(markup).not.toBe(false);",
            "expect(markup).not.toEqual([]);",
            "assert.ok(!!markup);",
            'cy.get("section").should("not.be.empty");',
        )
        source = [
            'import assert from "node:assert/strict";',
            'import {readFileSync} from "node:fs";',
            'import {expect, test} from "vitest";',
            'const markup = readFileSync("panel.html", "utf8");',
        ]
        for number, check in enumerate(("", *positive_checks)):
            source.extend([
                f'test("checks panel {number}", () => {{',
                '    expect(markup).not.toContain("retired-panel");',
                f"    {check}",
                "});",
            ])
        self.write("panel.test.ts", "\n".join(source) + "\n")
        self.commit("Check removal with each positive matcher")
        self.assertEqual(
            self.removed_absence_rows("HEAD^", "--engine", "ast-grep"),
            [("panel.test.ts", 5, "error")],
        )

    def test_lint_since_allows_edited_behavioral_absence_tests(self):
        self.git("init", "-q")
        self.write("renderer.py", "def render(message):\n    return ''\n")
        path = self.write("test_renderer.py", """
            from renderer import render

            def test_hides_debug_output():
                assert "debug-details" not in render("verbose")

            def test_hides_internal_output():
                assert "internal-state" not in render("verbose")
        """)
        self.commit("Test that rendering hides internal output")
        path.write_text(path.read_text().replace('"verbose"', '"quiet"'))
        self.commit("Check quiet rendering")
        self.assertEqual(self.removed_absence_rows("HEAD^"), [])

    def test_lint_since_allows_absence_test_after_deleting_duplicate(self):
        self.git("init", "-q")
        self.write("renderer.py", "def render(message):\n    return ''\n")
        source = """
            from renderer import render

            def test_hides_debug_output():
                assert "debug-details" not in render("verbose")
        """
        path = self.write("test_a.py", source)
        duplicate = self.write("test_b.py", source)
        self.commit("Check rendering in both test files")
        duplicate.unlink()
        path.write_text(path.read_text().replace('"verbose"', '"quiet"'))
        self.commit("Edit the rendering test and drop its duplicate")
        self.assertEqual(self.removed_absence_rows("HEAD^"), [])

    def test_lint_since_allows_absence_test_moved_to_new_file(self):
        self.git("init", "-q")
        self.write("renderer.py", "def render(message):\n    return ''\n")
        old_test = self.write("test_old.py", """
            from renderer import render

            def test_hides_debug_output():
                assert "debug-details" not in render("verbose")
        """)
        self.commit("Test that rendering hides debug output")
        old_test.unlink()
        self.write("test_output.py", """
            import unittest

            from renderer import render

            class RenderTests(unittest.TestCase):
                def test_hides_debug_output(self):
                    self.assertNotIn("debug-details", render("verbose"))
        """)
        self.commit("Move the rendering check into a unittest class")
        self.assertEqual(self.removed_absence_rows("HEAD^"), [])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_since_flags_removed_id_in_typescript_test_title(self):
        self.git("init", "-q")
        self.write("panel.html", '<section id="retired-panel">Offers</section>')
        path = self.write("panel.test.ts", """
            import {readFileSync} from "node:fs";
            import {expect, test} from "vitest";

            const markup = readFileSync("panel.html", "utf8");
            test("renders retired-panel", () => {
                expect(markup).toContain("retired-panel");
            });
        """)
        self.commit("Render the old panel")
        self.write("panel.html", '<section aria-label="Offers">Offers</section>')
        path.write_text(path.read_text().replace("renders", "drops").replace(".toContain", ".not.toContain"))
        self.commit("Drop the panel ID and edit its test")
        self.assertEqual(
            self.removed_absence_rows("HEAD^", "--engine", "ast-grep"),
            [("panel.test.ts", 5, "error")],
        )

    def test_lint_since_flags_removed_name_below_form_feed(self):
        self.git("init", "-q")
        self.write("renderer.py", 'def legacy_banner():\n    return "old"\n')
        path = self.write("test_renderer.py", """
            from pathlib import Path
            \x0c
            def test_banner():
                assert "legacy_banner" in Path("renderer.py").read_text()
        """)
        self.commit("Render and test the old banner")
        self.write("renderer.py", 'def render():\n    return "new"\n')
        path.write_text(path.read_text().replace(" in Path", " not in Path"))
        self.commit("Replace the banner and edit its test")
        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_renderer.py", 3, "error")])

    def test_lint_since_flags_same_removed_name_in_subdirectory_and_repo(self):
        self.git("init", "-q")
        self.write("renderer.py", 'def legacy_banner():\n    return "old"\n')
        source = """
            from pathlib import Path

            def test_banner():
                assert "legacy_banner" in Path("renderer.py").read_text()
        """
        unit = self.write("tests/unit/test_renderer.py", source)
        integration = self.write("tests/integration/test_renderer.py", source)
        self.commit("Render and test the old banner")
        self.write("renderer.py", 'def render():\n    return "new"\n')
        for path in (unit, integration):
            path.write_text(path.read_text().replace(" in Path", " not in Path"))
        self.commit("Replace the banner and edit both tests")
        unit_row = ("tests/unit/test_renderer.py", 3, "error")
        self.assertEqual(
            sorted(self.removed_absence_rows("HEAD^")),
            [("tests/integration/test_renderer.py", 3, "error"), unit_row],
        )
        self.assertEqual(self.removed_absence_rows("HEAD^", "tests/unit"), [unit_row])

    def test_lint_since_flags_literal_that_product_now_builds_dynamically(self):
        # A positive test still exercises the name. The rule trades runtime precision
        # for one evidence check based on literal text in files outside the tests.
        self.git("init", "-q")
        self.write("banner.py", """def render():\n    return '<div class="promo-banner">Sale</div>'\n""")
        self.write("test_banner.py", """
            from banner import render

            def test_promo_banner():
                assert "promo-banner" in render()
        """)
        self.commit("Render and test the fixed promo banner")
        self.write("banner.py", """def render(kind):\n    return f'<div class="{kind}-banner">Sale</div>'\n""")
        self.write("test_banner.py", """
            from banner import render

            def test_promo_banner():
                assert "promo-banner" in render("promo")

            def test_plain_banner_is_not_promo():
                assert "promo-banner" not in render("plain")
        """)
        self.commit("Build banner classes from their kind")
        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_banner.py", 6, "error")])

    def test_lint_since_checks_each_test_for_absence_of_removed_names(self):
        # WHY: a replacement test and current behavior must stay allowed alongside a removal.
        # catches: using base presence alone, grouping assertions by file, or requiring one assertion
        self.git("init", "-q")
        self.write("renderer.py", """
            def render(title):
                return f'<marquee class="legacy-banner">{title}</marquee>'
        """)
        self.write("card.py", """
            def render_card(text):
                return f'<div class="right-fade">{text}</div>' if len(text) > 10 else f"<div>{text}</div>"
        """)
        self.commit("Keep the legacy banner and current card")
        self.write("renderer.py", 'def render(title):\n    return f"<h1>{title}</h1>"\n')
        self.write("test_renderer.py", """
            from pathlib import Path
            from renderer import render

            def test_replacement_banner():
                assert render("Kite") == "<h1>Kite</h1>"

            def test_old_banner_is_gone():
                source = Path("renderer.py").read_text()
                assert "legacy-banner" not in source
                assert "marquee" not in source
        """)
        self.write("test_card.py", """
            from card import render_card

            def test_short_card_has_no_fade():
                assert "right-fade" not in render_card("Kite")
        """)
        self.commit("Replace the banner and test current rendering")
        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_renderer.py", 7, "error")])

    def test_lint_since_flags_absence_of_moved_path(self):
        # WHY: moving a stylesheet removes its old path even though the content survives.
        # catches: collecting only git deletions and dropping the old side of renames
        self.git("init", "-q")
        self.git("config", "diff.renames", "true")
        self.write("assets/classic.css", "body { color: navy; }")
        self.commit("Keep the classic stylesheet")
        self.git("mv", "assets/classic.css", "assets/theme.css")
        self.write("test_assets.py", """
            from pathlib import Path

            def test_classic_stylesheet_is_gone():
                assert not Path("assets/classic.css").exists()
        """)
        self.commit("Move the stylesheet")
        self.assertIn(
            "R100\tassets/classic.css\tassets/theme.css\n",
            self.git("diff", "--name-status", "HEAD^", "HEAD"),
        )
        self.assertEqual(self.removed_absence_rows("HEAD^"), [("test_assets.py", 3, "error")])

    def test_lint_since_recognizes_python_absence_spellings(self):
        # WHY: unittest assertions, negated membership, and zero counts can express the same check.
        # catches: recognizing only the original absence assertion spellings
        self.git("init", "-q")
        self.write("panel.html", '<section id="retired-panel">Offers</section>')
        self.commit("Keep the old panel")
        self.write("panel.html", '<section aria-label="Offers">Offers</section>')
        self.write("test_panel.py", """
            from pathlib import Path
            from unittest import TestCase

            class PanelTests(TestCase):
                def test_assert_not_in(self):
                    self.assertNotIn("retired-panel", Path("panel.html").read_text())

                def test_negated_membership(self):
                    assert not ("retired-panel" in Path("panel.html").read_text())

                def test_zero_count(self):
                    assert Path("panel.html").read_text().count("retired-panel") == 0
        """)
        self.commit("Replace the panel markup")
        self.assertEqual(
            sorted(self.removed_absence_rows("HEAD^")),
            [("test_panel.py", line, "error") for line in (5, 8, 11)],
        )

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_since_limits_typescript_flags_to_removed_absence(self):
        # WHY: the same negated matcher can check current behavior or accompany a replacement check.
        # catches: flagging TypeScript negated matchers without base evidence or despite a positive expect
        self.git("init", "-q")
        self.write("panel.html", '<section id="retired-panel">Offers</section>')
        self.commit("Keep the old panel")
        self.write("panel.html", '<section aria-label="Offers">Offers</section>')
        self.write("panel.test.ts", """
            import {readFileSync} from "node:fs";
            import {expect, test} from "vitest";

            test("omits the experimental panel ID", () => {
                const markup = readFileSync("panel.html", "utf8");
                expect(markup).not.toContain("experimental-panel");
            });

            test("replaces the old panel ID", () => {
                const markup = readFileSync("panel.html", "utf8");
                expect(markup).not.toContain("retired-panel");
                expect(markup).toContain('aria-label="Offers"');
            });

            test("removes the old panel ID", () => {
                const markup = readFileSync("panel.html", "utf8");
                expect(markup).not.toContain("retired-panel");
            });
        """)
        self.commit("Replace the panel markup")
        self.assertEqual(
            self.removed_absence_rows("HEAD^", "--engine", "ast-grep"),
            [("panel.test.ts", 15, "error")],
        )

    def test_python_expected_value_provenance(self):
        # WHY: tracking the source of each operand through locals exposes circular evidence.
        # catches: flagging repeatability or missing distinct same-module calls through locals
        self.check_lint("""
            import codec
            import reference

            def test_identical_source():
                actual = codec.encode(frame)
                expected = codec.encode(reference_frame)
                assert actual == expected  # same function

            def test_shared_source():
                actual = codec.encode(frame)
                expected = codec.expected_bytes(frame)
                assert actual == expected  # same module

            def test_independent():
                actual = codec.encode(frame)
                expected = reference.encode(reference_frame)
                assert actual == expected

            def test_literal():
                actual = codec.encode(frame)
                assert actual == b"\\x03\\x14"
            """, "self-derived-expected", ("# same module",))

    def test_rust_expected_value_provenance(self):
        # WHY: a different module named reference supplies an independent result.
        # catches: treating Rust expected values from the same production module as independent
        self.check_lint("""
            #[test]
            fn test_shared() {
                let actual = codec::encode(input);
                let expected = codec::reference_bytes(input);
                prop_assert_eq!(actual, expected); // coupled oracle
            }

            #[test]
            fn test_independent() {
                let actual = codec::encode(input);
                let expected = reference::encode(input);
                prop_assert_eq!(actual, expected);
            }
            """, "self-derived-expected", ("// coupled oracle",), "checks.rs")

    def test_python_nondistinguishing_literals(self):
        # WHY: symmetry lets a reversed result or swapped argument pass the expected check.
        # catches: missing homogeneous lists or duplicate arguments outside named ordering operations
        self.check_lint("""
            def test_palindrome():
                assert reverse(b"aba") == b"aba"
                assert order("level") == "level"
                assert rotate([3, 5, 3]) == [5, 3, 3]
                assert median([4, 4, 4]) == 4
                assert subtract(6, 6) == 0

            def test_asymmetric():
                assert reverse(b"abc") == b"cba"
                assert order("cba") == "abc"
                assert rotate([3, 5, 7]) == [5, 7, 3]
                assert median([4, 6, 4, 7, 3]) == 4
                assert subtract(7, 3) == 4
            """, "nondistinguishing-literal",
            ('reverse(b"aba")', 'order("level")', "rotate([3, 5, 3])",
             "median([4, 4, 4])", "subtract(6, 6)"))

    def test_rust_nondistinguishing_literals(self):
        # WHY: the same fixture weakness appears in Rust literal inputs to macros.
        # catches: missing Rust palindromes or reporting the already distinguished pair
        self.check_lint("""
            #[test]
            fn test_swaps() {
                assert_eq!(encode(b"aba"), expected);
                assert_eq!(swap([1, 2, 1]), expected);
                assert_eq!(difference(6, 6), 0);
                assert_eq!(encode(b"abc"), expected);
                assert_eq!(swap([1, 2, 3]), expected);
                assert_eq!(difference(6, 2), 4);
            }
            """, "nondistinguishing-literal",
            ('encode(b"aba")', "swap([1, 2, 1])"), "checks.rs")

    def test_local_suppressions_require_a_reason(self):
        # WHY: a reasoned exception covers one occurrence at its point of use.
        # catches: accepting reasonless suppressions or carrying suppressions into later lines
        path = self.write("test_cases.py", """
            def test_symmetry():
                # tq: allow nondistinguishing-literal WHY: a palindrome must be unchanged
                assert reverse("aba") == "aba"
                assert reverse("ada") == "ada"
                assert value == value  # tq: allow self-compare custom equality is reflexive
                assert data == data
                assert True  # tq: allow const-truth
            """)
        findings = self.findings("lint", path.name)
        self.assertIn((path.name, 4, "nondistinguishing-literal"), [row[:3] for row in findings])
        self.assertIn((path.name, 6, "self-compare"), [row[:3] for row in findings])
        self.assertNotIn(3, [row[1] for row in findings])
        self.assertNotIn(5, [row[1] for row in findings])
        self.assertTrue(any(line == 7 and "reason" in message.lower()
                            for _, line, _, message in findings), findings)

    def test_rust_same_line_suppression(self):
        # WHY: a Rust suppression must come from an actual comment.
        # catches: accepting a fake suppression token inside a Rust string
        self.check_lint("""
            #[test]
            fn fixture() {
                assert_eq!(encode(b"aba"), expected); // tq: allow nondistinguishing-literal palindrome is the claim
                assert_eq!(encode(b"aba"), expected, "// tq: allow nondistinguishing-literal misleading text");
            }
            """, "nondistinguishing-literal", ('expected, "//',), "checks.rs")

    def test_lint_text_and_json_order(self):
        # WHY: two rules on the same line and reverse path inputs exercise every sort key.
        # catches: emitting diagnostics in input or rule-discovery order
        self.write("z_test.py", """
            def test_z():
                assert True
            """)
        self.write("a_test.py", """
            def test_a():
                assert 73 == 73
                assert 1
            """)
        findings = self.findings("lint", "z_test.py", "a_test.py")
        self.assertEqual([row[:3] for row in findings], [
            ("a_test.py", 2, "const-truth"),
            ("a_test.py", 2, "self-compare"),
            ("a_test.py", 3, "const-truth"),
            ("z_test.py", 2, "const-truth"),
        ])
        output = self.tq("lint", "z_test.py", "a_test.py", code=(0, 1))
        lines = output.splitlines()
        self.assertEqual(lines[::2], [
            f"{name}:{line} {rule} {message}" for name, line, rule, message in findings
        ])
        for fix, (_, _, rule, _) in zip(lines[1::2], findings, strict=True):
            self.assertTrue(fix.startswith("  fix: "))
            self.assertIn(f"tq rules {rule}", fix)
        for _, _, _, message in findings:
            self.assertTrue(message.strip())

    def test_rules_explain_every_exception(self):
        # WHY: users need to know which legitimate behavior merits a suppression.
        # catches: shipping a rule without allowed-when prose or an actionable message
        output = self.tq("rules")
        starts = list(re.finditer(
            rf"(?m)^\s*({'|'.join(sorted(RULES))})\b[^\n]*", output
        ))
        self.assertCountEqual([start[1] for start in starts], RULES)
        ends = [start.start() for start in starts[1:]] + [len(output)]
        for start, end in zip(starts, ends):
            with self.subTest(rule=start[1]):
                entry = output[start.start():end].strip()
                condition = re.search(r"allowed[ -]when\s*:?\s*(\S[^\n]*)", entry, re.I)
                self.assertIsNotNone(condition, entry)
                self.assertGreaterEqual(len(condition[1].split()), 3)
                description = entry[len(start[1]):condition.start()].strip(" :\n\t")
                self.assertTrue(description, entry)


class CatchesTests(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")

    def fixture_with_fault(self, *, patch=True, observes=True, dirty=False):
        label = "drop the high word"
        comment = f"# catches: {label}" + (" [patch: byte.patch]" if patch else "")
        expected = "self.assertEqual(encode(), 0x1234)" if observes else "self.assertEqual(encode() & 0xff, 0x34)"
        self.write("payload.py", """
            def encode():
                return 0x1234
        """)
        self.write("test_payload.py", f"""
            import json
            import os
            import unittest
            from pathlib import Path
            from payload import encode

            class Payload(unittest.TestCase):
                def test_value(self):
                    {comment}
                    log = Path(os.environ["TQ_REPLAY_LOG"])
                    with log.open("a") as observations:
                        print(json.dumps({{
                            "cwd": str(Path.cwd()),
                            "value": encode(),
                            "untracked": Path("untracked.txt").exists(),
                        }}), file=observations)
                    Path("test-side-effect").write_text("touched by replay")
                    {expected}
        """)
        context = "    # working tree change\n" if dirty else ""
        header = "@@ -1,3 +1,3 @@" if dirty else "@@ -1,2 +1,2 @@"
        body = (
            "--- a/payload.py\n"
            "+++ b/payload.py\n"
            f"{header}\n"
            " def encode():\n"
            f"{' ' + context if context else ''}"
            "-    return 0x1234\n"
            "+    return 0x0034\n"
        )
        self.write("byte.patch", body)
        self.commit("Add encoder and named fault")
        if dirty:
            self.write("payload.py", f"def encode():\n{context}    return 0x1234\n")
        self.write("untracked.txt", "untracked working file")
        self.replay_log = self.scratch / "observations.jsonl"
        self.replay_env = dict(os.environ, TQ_REPLAY_LOG=str(self.replay_log))
        return label

    def replay(self, *, code=(0,), extra=(), command=None):
        return json.loads(self.tq(
            "catches", "--repo", self.repo, "--json", *extra, "--cmd",
            command or f"{shlex.quote(sys.executable)} -m unittest {{test}}",
            code=code, env=self.replay_env,
        ))

    def check_replay(self, rows, description, status):
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["description"], description)
        self.assertEqual(rows[0]["status"], status)

    def observations(self):
        return [json.loads(line) for line in self.replay_log.read_text().splitlines()]

    def test_replays_killed_fault_at_selected_test(self):
        # WHY: only the annotated test should run so an unrelated failure cannot make the replay red.
        # catches: substituting a file or suite for the qualified annotated test id
        label = self.fixture_with_fault()
        tests = self.repo / "test_payload.py"
        with tests.open("a") as file:
            file.write(textwrap.indent(textwrap.dedent("""
                def test_unrelated(self):
                    log = Path(os.environ["TQ_REPLAY_LOG"])
                    with log.open("a") as observations:
                        print(json.dumps({"value": "unrelated"}), file=observations)
                    self.fail("unrelated test ran")
            """), "    "))
        self.commit("Add unrelated test as command-selection control")
        rows = self.replay()
        self.check_replay(rows, label, "red")
        self.assertEqual(rows[0]["test"], "test_payload.Payload.test_value")
        observed_values = [row["value"] for row in self.observations()]
        self.assertIn(0x34, observed_values)
        self.assertNotIn("unrelated", observed_values)

    def test_replay_mutates_and_cleans_only_scratch_copy(self):
        # WHY: a test command can write files, and a successful mutant can leave changes behind.
        # catches: patching the real checkout, including untracked files in HEAD mode, or leaking the copy
        label = self.fixture_with_fault(observes=False)
        before = self.git("status", "--porcelain=v1")
        source = (self.repo / "payload.py").read_bytes()
        rows = self.replay(code=(1,))
        self.check_replay(rows, label, "green")
        observations = self.observations()
        self.assertIn(0x34, [row["value"] for row in observations])
        for row in observations:
            with self.subTest(cwd=row["cwd"]):
                self.assertNotEqual(Path(row["cwd"]), self.repo)
                self.assertFalse(Path(row["cwd"]).exists())
                self.assertFalse(row["untracked"])
        self.assertEqual((self.repo / "payload.py").read_bytes(), source)
        self.assertEqual(self.git("status", "--porcelain=v1"), before)
        self.assertEqual((self.repo / "untracked.txt").read_text(), "untracked working file")

    def test_an_unreadable_file_without_notes_is_advisory(self):
        # why: A committed compile-fail fixture holds no note, so it cannot hide a replay.
        # catches: Refusing every replay because some unrelated file in the snapshot fails to parse.
        label = self.fixture_with_fault()
        self.write("fixtures/bad.py", "def broken(\n")
        self.commit("Add a compile-fail fixture")
        result = subprocess.run(
            [sys.executable, "-I", str(ROOT / "tq"), "catches", "--repo", self.repo, "--json", "--cmd",
             f"{shlex.quote(sys.executable)} -m unittest {{test}}"],
            cwd=self.scratch, env=self.replay_env, capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.check_replay(json.loads(result.stdout), label, "red")
        self.assertIn("advisory: fixtures/bad.py:1: Cannot parse", result.stderr)

    def test_an_unreadable_file_keeps_readable_replay_results(self):
        # why: One lost note must gate without hiding the replay results of readable tests.
        # catches: Stopping at the first unreadable file and discarding successful replays.
        self.fixture_with_fault()
        self.write("test_broken.py", "def test_x(:\n    # catches: lost [patch: byte.patch]\n    pass\n")
        self.commit("Add an unreadable noted test")
        result = subprocess.run(
            [sys.executable, "-I", str(ROOT / "tq"), "catches", "--repo", self.repo, "--json", "--cmd",
             f"{shlex.quote(sys.executable)} -m unittest {{test}}"],
            cwd=self.scratch, env=self.replay_env, capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 3, result.stdout or result.stderr)
        rows = json.loads(result.stdout)
        lost = [row for row in rows if row["path"] == "test_broken.py"]
        self.assertEqual(len(lost), 1)
        self.assertEqual(lost[0]["status"], "inconclusive")
        self.assertIn("Cannot parse", lost[0]["detail"])
        self.assertTrue(any(row["status"] == "red" for row in rows))

    def test_defaults_to_head_and_worktree_uses_tracked_dirty_bytes(self):
        # WHY: the same contextual patch exists only against the locally edited tracked file.
        # catches: always archiving HEAD or applying the patch to the live dirty checkout
        label = self.fixture_with_fault(dirty=True)
        source = (self.repo / "payload.py").read_bytes()
        rows = self.replay(code=(0, 1, 2))
        self.check_replay(rows, label, "patch-failed")
        rows = self.replay(extra=("--worktree",))
        self.check_replay(rows, label, "red")
        self.assertIn(0x34, [row["value"] for row in self.observations()])
        self.assertEqual((self.repo / "payload.py").read_bytes(), source)
        self.assertFalse((self.repo / "test-side-effect").exists())

    def test_reports_command_launch_error(self):
        # WHY: failing to start any test is an execution error, not evidence the fault was detected.
        # catches: labeling a command launch failure as a killed mutation
        label = self.fixture_with_fault()
        impossible = str(self.scratch / "no-such-executable")
        rows = self.replay(code=(0, 1, 2), command=shlex.quote(impossible))
        self.check_replay(rows, label, "error")

    def test_lists_python_and_rust_notes_without_patches(self):
        # WHY: notes still document intended coverage even when they have no replay patch.
        # catches: ignoring Rust catches comments or trying to replay patchless notes
        label = self.fixture_with_fault(patch=False)
        self.write("tests.rs", """
            #[test]
            fn test_missing_ack() {
                // catches: issue an ack before saving the row
                assert_eq!(commit(row), Ack::Persisted);
            }
        """)
        self.commit("Add Rust fault note")
        rows = self.replay(command=shlex.quote(str(self.scratch / "no-such-executable")))
        self.assertCountEqual([(row["description"], row["status"]) for row in rows], [
            (label, "unreplayable"),
            ("issue an ack before saving the row", "unreplayable"),
        ])
        self.assertFalse(self.replay_log.exists())

    def test_removed_workq_lock_survives_the_actual_audited_suite(self):
        # WHY: the audited workq suite uses serial processes, so it cannot detect lost exclusion.
        # catches: missing the real lock-removal survivor or treating it as a killed fault
        for name in ("bin/workq", "bin/workq-hook", "skills/build-loop/scripts/tests/test_workq.py"):
            self.copy(FIXTURES / "workq" / name, name)
        self.copy(FIXTURES / "workq-no-lock.patch")
        self.copy(FIXTURES / "workq_fault.py", "test_fault.py")
        self.commit("Snapshot audited workq and lock deletion")
        self.replay_env = os.environ.copy()
        command = shlex.join([
            sys.executable, "-I", "-m", "unittest", "discover",
            "-s", "skills/build-loop/scripts/tests", "-p", "test_workq.py",
        ])
        rows = self.replay(code=(1,), command=command)
        # The audited suite's own patchless catches notes are reported too (unreplayable, per the
        # brief); pick out the lock fault and check nothing else was replayed.
        replayed = [row for row in rows if row["status"] != "unreplayable"]
        self.check_replay(replayed, "remove the exclusive queue lock", "green")
        self.assertTrue(any(row["status"] == "unreplayable" for row in rows), rows)
        self.assertEqual(self.git("status", "--porcelain=v1"), "")


class WitnessTests(TqCase):
    def check_witness(self, source, wanted, *, name="test_property.py", rule="missing-witness"):
        path = self.write(name, source)
        expected = [(path.name, line, rule) for line in wanted]
        self.assertEqual([row[:3] for row in self.findings("witness", path.name)], expected)

    def test_conditional_property_requires_existing_witness(self):
        # WHY: a typo in reaches leaves the only assertion potentially unreachable.
        # catches: taking any reaches comment as evidence that the antecedent occurred
        self.check_witness("""
            def test_uncovered():
                if item is not None:
                    assert item.ready

            def test_typo():
                # reaches: test_itme
                if item is not None:
                    assert item.ready

            def test_covered():
                # reaches: test_item
                if item is not None:
                    assert item.ready

            def test_item():
                assert select_ready_item() is not None
            """, (1, 5))

    def test_witness_resolves_matching_test_across_scanned_paths(self):
        # WHY: a witness may live next to the example fixtures in another scanned file.
        # catches: validating reaches only against functions in the property's own file
        first = self.write("test_properties.py", """
            def test_supported_input():
                # reaches: test_valid_decoder_input
                if decoded is not None:
                    assert decoded.length == 5

            def test_unsupported_input():
                # reaches: test_helper_only
                if decoded is not None:
                    assert decoded.length == 13
            """)
        second = self.write("test_examples.py", """
            def test_valid_decoder_input():
                assert decode(b"valid") is not None

            def helper_only():
                assert decode(b"other") is not None
            """)
        self.assertEqual([row[:3] for row in self.findings("witness", first.name, second.name)], [
            (first.name, 6, "missing-witness"),
        ])

    def test_hypothesis_assume_filter_and_coverage_events(self):
        # WHY: bare assumptions and filtered strategies restrict the accepted inputs.
        # catches: checking only if statements or ignoring Hypothesis event and target
        self.check_witness("""
            @given(st.integers())
            def test_assumption(n):
                assume(n > 0)
                assert parse(str(n)) == n

            @given(st.integers().filter(lambda n: n > 0))
            def test_filtered(n):
                assert parse(str(n)) == n

            @given(st.integers())
            def test_event(n):
                assume(n > 0)
                event("positive integer")
                assert parse(str(n)) == n

            @given(st.integers().filter(lambda n: n > 0))
            def test_target(n):
                target(float(n), label="positive integer")
                assert parse(str(n)) == n
            """, (2, 7))

    def test_proptest_assume_requires_a_rust_witness_or_counter(self):
        # WHY: a proptest assume can discard every interesting example.
        # catches: skipping tests nested in proptest or ignoring their coverage counters
        self.check_witness("""
            proptest! {
                #[test]
                fn test_property(value in any::<i32>()) {
                    prop_assume!(value > 0);
                    prop_assert_eq!(normalized(value), value);
                }

                #[test]
                fn test_counted(values in prop::collection::vec(any::<i32>(), 8)) {
                    prop_assume!(values.iter().any(|value| *value > 0));
                    let mut reached = 0;
                    for value in values {
                        if value > 0 {
                            reached += 1;
                            prop_assert_eq!(normalized(value), value);
                        }
                    }
                    prop_assert!(reached > 0);
                }
            }
            """, (3,), name="properties.rs")


class RiskTests(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")

    def snapshot(self, *options):
        return json.loads(self.tq("risk", "--repo", self.repo, "--json", *options))

    def test_history_counts_fix_subjects_and_all_changes(self):
        # WHY: fix-subject frequency and churn are different measures of maintenance risk.
        # catches: counting fix commits case-sensitively or counting commits that touch other files
        self.write("scheduler.py", "def minutes(): return 15\n")
        self.write("codec.py", "def version(): return 2\n")
        self.commit("Initial scheduler and codec")
        self.write("scheduler.py", "def minutes(): return 20\n")
        self.commit("Fix midnight rollover")
        self.write("scheduler.py", "def minutes(): return 35\n")
        self.commit("FIX early completion")
        self.write("codec.py", "def version(): return 3\n")
        self.commit("fix encoding version")
        rows = {row["path"]: row for row in self.snapshot()["files"]}
        self.assertEqual((rows["scheduler.py"]["fixes"], rows["scheduler.py"]["churn"]), (2, 3))
        self.assertEqual((rows["codec.py"]["fixes"], rows["codec.py"]["churn"]), (1, 2))
        self.assertGreater(rows["scheduler.py"]["score"], rows["codec.py"]["score"])

    def test_python_risk_counts_importing_packages_and_test_files(self):
        # WHY: duplicate imports and test mentions do not multiply dependent modules or test files.
        # catches: counting mentions or importing files instead of distinct top-level packages
        self.write("ledger.py", "def total(): return 8\n")
        self.write("worker/__init__.py", "")
        self.write("worker/importer.py", "import ledger\nfrom ledger import total\n")
        self.write("worker/checkpoint.py", "from ledger import total\n")
        self.write("service.py", "import ledger as journal\n")
        self.write("tests/test_ledger.py", """
            import ledger
            from ledger import total

            def test_balance():
                assert ledger.total() == 8
        """)
        self.write("tests/test_rollover.py", """
            import ledger

            def test_checkpoint():
                assert ledger.total() >= 5
        """)
        self.write("tests/test_unrelated.py", '"""ledger is mentioned in this comment-like string."""\n')
        self.commit("Add callers of ledger")
        rows = {row["path"]: row for row in self.snapshot()["files"]}
        self.assertEqual(rows["ledger.py"]["importers"], 2)
        self.assertEqual(rows["ledger.py"]["test_refs"], 2)

    def test_rust_risk_counts_use_and_mod_dependencies(self):
        # WHY: crate wiring and modules that use a source file both contribute to its reach.
        # catches: counting Python imports while missing Rust use crate:: and mod paths
        self.write("src/ledger.rs", "pub fn total() -> u32 { 8 }\n")
        self.write("src/lib.rs", "mod ledger;\nmod writer;\nmod reader;\n")
        self.write("src/writer.rs", "use crate::ledger::total;\npub fn next() -> u32 { total() + 1 }\n")
        self.write("src/reader.rs", "pub fn start() -> u32 { 3 }\n")
        self.write("tests/ledger_test.rs", "use example::ledger::total;\n#[test]\nfn sample() { assert_eq!(total(), 8); }\n")
        self.commit("Add ledger and Rust modules")
        rows = {row["path"]: row for row in self.snapshot()["files"]}
        self.assertEqual(rows["src/ledger.rs"]["importers"], 2)
        self.assertEqual(rows["src/ledger.rs"]["test_refs"], 1)
        self.assertEqual(rows["src/reader.rs"]["importers"], 1)
        self.assertEqual(rows["src/reader.rs"]["test_refs"], 0)

    def test_rust_risk_counts_imports_with_colliding_names(self):
        for name in ("alpha", "beta", "unix_ops", "windows_ops"):
            self.write(f"src/{name}.rs", "pub trait Operations {}\n")
        self.write("src/consumer.rs", """
            use crate::{alpha::Operations as _, beta::Operations as _};
            #[cfg(unix)]
            use crate::unix_ops::Operations;
            #[cfg(windows)]
            use crate::windows_ops::Operations;
        """)
        self.commit("Add trait imports")
        result = {row["path"]: row["importers"] for row in self.snapshot()["files"]}
        self.assertEqual({path: count for path, count in result.items() if path != "src/consumer.rs"},
                         {f"src/{name}.rs": 1 for name in ("alpha", "beta", "unix_ops", "windows_ops")})

    def test_risk_ranks_repeatedly_fixed_untested_source_as_a_gap(self):
        # WHY: the risky file has more fixes and callers than a tested quiet file.
        # catches: sorting alphabetically or reporting every source file as a gap
        self.write("alpha.py", "def answer(): return 9\n")
        self.write("zeta.py", "def interval(): return 20\n")
        self.write("report.py", "from zeta import interval\n")
        self.write("notify.py", "from zeta import interval\n")
        self.write("test_alpha.py", "import alpha\n\ndef test_answer():\n    assert alpha.answer() == 9\n")
        self.commit("Add modules and alpha tests")
        for minutes in (30, 40, 55):
            self.write("zeta.py", f"def interval(): return {minutes}\n")
            self.commit(f"Fix interval to {minutes}")
        rows = self.snapshot()["files"]
        self.assertEqual(rows[0]["path"], "zeta.py")
        self.assertIs(rows[0]["gap"], True)
        alpha = next(row for row in rows if row["path"] == "alpha.py")
        self.assertIs(alpha["gap"], False)
        self.assertEqual(rows, sorted(rows, key=lambda row: (-row["score"], row["path"])))

    def test_launch_budget_funds_three_areas_and_favors_high_risk(self):
        # WHY: a sharply skewed rank distinguishes proportional allocation from a flat split.
        # catches: spending all tests on the first file, splitting evenly, or exceeding the budget
        for name in ("quiet", "second", "hot"):
            self.write(f"{name}.py", "def interval(): return 5\n")
        self.commit("Add three modules")
        for minutes in range(6, 14):
            self.write("hot.py", f"def interval(): return {minutes}\n")
            self.commit(f"Fix hot interval to {minutes}")
        self.write("second.py", "def interval(): return 8\n")
        self.commit("Fix second interval")
        default = self.snapshot()
        custom = self.snapshot("--budget", "7")
        for snapshot, ceiling in ((default, 12), (custom, 7)):
            with self.subTest(ceiling=ceiling):
                rows = snapshot["files"]
                self.assertEqual([row["path"] for row in rows[:3]], ["hot.py", "second.py", "quiet.py"])
                counts = [row["tests"] for row in rows]
                self.assertEqual(sum(counts), ceiling)
                self.assertGreaterEqual(min(counts[:3]), 1)
                self.assertGreater(counts[0], counts[1])
                self.assertGreaterEqual(counts[1], counts[2])

    def test_html_is_self_contained_and_snapshot_escapes_markup(self):
        # WHY: a legal filename can look like an HTML tag or terminate a JSON script block.
        # catches: inserting file paths or snapshot JSON as raw HTML, or dropping the theme fallback
        dangerous = "</script>/<!-- details & <tq-probe>.py"
        self.write(dangerous, "def revision(): return 3\n")
        self.commit("Add filename with markup characters")
        expected = self.snapshot()
        self.assertIn(dangerous, [row["path"] for row in expected["files"]])
        destination = self.scratch / "risk.html"
        self.tq("risk", "--repo", self.repo, "--html", destination)
        source = destination.read_text(encoding="utf-8")

        class Page(HTMLParser):
            def __init__(self):
                super().__init__()
                self.tags = []
                self.snapshot = []
                self.inside_snapshot = False

            def handle_starttag(self, tag, attrs):
                attributes = dict(attrs)
                self.tags.append((tag, attributes))
                if tag == "script" and attributes.get("id") == "tq-risk":
                    self.inside_snapshot = True

            def handle_data(self, data):
                if self.inside_snapshot:
                    self.snapshot.append(data)

            def handle_endtag(self, tag):
                if tag == "script":
                    self.inside_snapshot = False

        page = Page()
        page.feed(source)
        self.assertEqual(
            [attrs.get("type") for tag, attrs in page.tags
             if tag == "script" and attrs.get("id") == "tq-risk"],
            ["application/json"],
        )
        raw_snapshot = "".join(page.snapshot)
        self.assertEqual(json.loads(raw_snapshot), expected)
        self.assertNotIn("</", raw_snapshot)
        self.assertNotIn("<!--", raw_snapshot)
        self.assertNotIn("tq-probe", [tag for tag, _ in page.tags])
        self.assertIn("&lt;tq-probe&gt;", source)
        self.assertFalse(any("src" in attrs or "href" in attrs
                             for tag, attrs in page.tags if tag in {"link", "script", "iframe"}))
        self.assertRegex(source, r"var\(\s*--[\w-]+\s*,\s*[^)]+\)")
        self.assertRegex(source, r"(?:padding|margin)(?:-bottom)?\s*:[^;}]*6rem\b")
        self.assertEqual(self.git("status", "--porcelain=v1"), "")


class PropsTests(TqCase):
    def props(self, *options):
        return json.loads(self.tq("props", *options, "--json"))

    def test_family_returns_cited_schema_records(self):
        # WHY: each of four families needs actionable records from the corpus directory.
        # catches: serving inline summaries or loading records from a missing pilot family
        directory = ROOT / "props"
        fields = {
            "id", "schema_version", "family", "variant", "applicability", "kind",
            "law", "input_strategy", "edge_cases", "oracle", "known_wrong_implementations",
            "evidence",
        }
        ids = []
        for family in ("crc", "cobs", "recurring-schedule", "queue-lock"):
            records = self.props(family)
            with self.subTest(family=family):
                self.assertIn(len(records), (2, 3))
                self.assertEqual({record["family"] for record in records}, {family})
                for record in records:
                    self.assertTrue(fields <= record.keys(), record.keys())
                    self.assertTrue(all(record[field] for field in fields), record["id"])
                    self.assertGreaterEqual(record["schema_version"], 1)
                    evidence = record["evidence"]
                    citations = [evidence] if isinstance(evidence, dict) else evidence
                    for citation in citations:
                        self.assertTrue(citation["source"])
                        self.assertTrue(citation.get("section") or citation.get("symbol"))
                        self.assertTrue(citation["revision"])
                        self.assertTrue(citation["license"])
                        self.assertTrue(citation["status"])
                ids.extend(record["id"] for record in records)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertCountEqual(ids, [
            json.loads(path.read_text(encoding="utf-8"))["id"]
            for path in directory.glob("*.json")
        ])

    def test_crc_named_variant_uses_independent_known_answer(self):
        # WHY: the RevEng check value distinguishes a byte sum and omission of the final XOR.
        # catches: storing the wrong variant's CRC or linking a circular runtime oracle
        records = self.props("crc")
        known = [record for record in records
                 if record["kind"] == "known-answer" and "ISO-HDLC" in record["variant"]]
        self.assertEqual(len(known), 1, records)
        record = known[0]
        self.assertIn("123456789", json.dumps(record["input_strategy"]))
        oracle = json.dumps(record["oracle"]).lower()
        self.assertRegex(oracle, r"(?:0xcbf43926|\b3421780262\b)")
        faults = json.dumps(record["known_wrong_implementations"]).lower()
        self.assertRegex(faults, r"byte.{0,15}sum|sum.{0,15}byte")
        self.assertRegex(faults, r"final.{0,15}xor|xor.{0,15}final")
        self.assertIn("reveng.sourceforge.io/crc-catalogue/", json.dumps(record["evidence"]))

    def test_other_families_cover_distinguishing_boundaries(self):
        # WHY: the audit gaps concern block boundaries, calendar transitions and real contention.
        # catches: omitting the requested distinguishing boundary cases from family retrieval
        targets = {
            "cobs": (r"interior.{0,12}zero|embedded.{0,12}zero|zero.{0,12}interior",
                     r"\b253\b", r"\b254\b", r"\b255\b"),
            "recurring-schedule": (r"weekday|byday", r"following week|next week|next monday",
                                   r"dst|daylight", r"gap|nonexistent"),
            "queue-lock": (r"separate.{0,15}process|two.{0,15}process|distinct.{0,15}process",
                           r"overlap|interleav"),
        }
        for family, patterns in targets.items():
            records = self.props(family)
            with self.subTest(family=family):
                text = json.dumps(records).lower()
                for pattern in patterns:
                    self.assertRegex(text, pattern)

    def test_search_matches_variant_beyond_family_name(self):
        # WHY: a reviewer may know the algorithm variant without knowing the corpus family.
        # catches: matching only the family name or doing a case-sensitive search
        rows = self.props("--search", "crc-32/iso-hdlc")
        self.assertTrue(rows)
        self.assertEqual({row["family"] for row in rows}, {"crc"})
        self.assertTrue(any("ISO-HDLC" in row["variant"] for row in rows))
        text = self.tq("props", "--search", "crc-32/iso-hdlc")
        self.assertIn("ISO-HDLC", text)
