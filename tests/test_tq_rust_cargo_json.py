"""Exercise the Rust runner with real Cargo artifacts and stable libtest output."""

import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_tq import ROOT, TqCase

sys.path.insert(0, str(ROOT))
from tq_rules import catches
from tq_rules.test_runner import Runner

CARGO = ("cargo", "test", "--quiet", "--offline", "--message-format=json")
OPT_IN = ("env", "TQ_RUST_CARGO_JSON=1")
LIBTEST = ("--exact", "--format", "pretty")


@unittest.skipUnless(shutil.which("cargo"), "requires native Cargo and rustc")
class CargoJsonRunnerTests(TqCase):
    def package(self, name="demo", directory=".", source=""):
        self.write(f"{directory}/Cargo.toml", f"""
            [package]
            name = "{name}"
            version = "0.0.0"
            edition = "2021"
        """)
        return self.write(f"{directory}/src/lib.rs", source)

    def run_rust(self, selector, source="src/lib.rs", selection=("--lib",),
                 flags=(), *, structured=True):
        prefix = OPT_IN if structured else ()
        command = shlex.join([*prefix, *CARGO, *selection, "{test}", "--", *LIBTEST, *flags])
        return Runner(command).run(self.repo, Path(source), selector)

    def test_identical_names_need_unique_package_and_target(self):
        # why: one passing summary cannot identify which workspace test earned credit.
        # catches: M-187 accepting a passing summary from an ambiguous workspace run.
        # reaches: when two targets register the same full name, then require target selection.
        self.write("Cargo.toml", """
            [workspace]
            members = ["first", "second"]
            resolver = "2"
        """)
        for name in ("first", "second"):
            self.package(name, name)
            self.write(f"{name}/tests/smoke.rs", """
                mod checks {
                    #[test]
                    fn same() {}
                }
            """)

        selector = "checks::same"
        source = "first/tests/smoke.rs"
        ambiguous = ("--workspace", "--tests")
        selected = ("-p", "first", "--test", "smoke")
        legacy = self.run_rust(selector, source, ambiguous, structured=False)
        unique = self.run_rust(selector, source, selected)
        result = self.run_rust(selector, source, ambiguous)
        self.assertEqual(legacy.outcome, "pass", legacy.detail)
        self.assertEqual(unique.outcome, "pass", unique.detail)
        self.assertEqual(result.outcome, "error", result.detail)

    def cargo_output(self, selector, target):
        return subprocess.run(
            [*CARGO, "--lib", "--target-dir", str(target), selector, "--", *LIBTEST],
            cwd=self.repo, capture_output=True, text=True, timeout=30,
        )

    def test_prebuilt_panic_cannot_borrow_new_source_coordinates(self):
        # why: Cargo freshness alone cannot tie a panic location to current source bytes.
        # catches: M-188 accepting a fresh flag as proof of source identity.
        # reaches: when a backdated edit replaces a panic with an assertion, then deny stale credit.
        selector = "check"
        old = 'std::panic!("assertion failed: original binary")'
        new = 'std::assert!(std::hint::black_box(false), "assertion failed: rebuilt binary")'
        source = self.package(source=f"""
            #[test]
            fn check() {{
                {old.ljust(len(new))};
            }}
        """)
        target = self.scratch / "untrusted-target"
        original = self.cargo_output(selector, target)
        self.assertEqual(original.returncode, 101, original.stderr)
        self.assertIn("assertion failed: original binary", original.stdout)

        stamp = source.stat()
        edited = source.read_text().replace(old.ljust(len(new)), new)
        source.write_text(edited)
        os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

        replay = self.cargo_output(selector, target)
        self.assertEqual(replay.returncode, 101, replay.stderr)
        self.assertIn("assertion failed: original binary", replay.stdout)
        artifacts = [json.loads(line) for line in replay.stdout.splitlines() if line.startswith("{")]
        cached, = [event for event in artifacts if event["reason"] == "compiler-artifact"
                   and event["profile"]["test"] and event["executable"]]
        self.assertTrue(cached["fresh"], cached)

        selection = ("--lib", "--target-dir", str(target))
        legacy = self.run_rust(selector, selection=selection, structured=False)
        result = self.run_rust(selector, selection=selection)
        clean_target = ("--lib", "--target-dir", str(self.scratch / "clean-target"))
        rebuilt = self.run_rust(selector, selection=clean_target)
        self.assertEqual(legacy.outcome, "assertion", legacy.detail)
        self.assertEqual(rebuilt.outcome, "assertion", rebuilt.detail)
        self.assertEqual(result.outcome, "error", result.detail)
        self.assertRegex(result.detail.lower(), r"provenance|stale|source[- ]mismatch")

    def test_terminal_panic_location_distinguishes_assertions_from_errors(self):
        # why: credit belongs to the terminal panic at an exact test assertion span.
        # catches: M-189 trusting payload text, picking the first header, or comparing only lines.
        # reaches: when native libtest reports a failed test, then check its terminal panic site.
        self.package(source=r"""
            fn fail_in_production() {
                std::assert!(std::hint::black_box(false), "assertion failed: production");
            }

            #[cfg(test)]
            mod checks {
                #[test]
                fn printed() {
                    print!("progress without newline");
                    let _ = vec![{ /* é */ std::assert!(
                        std::hint::black_box(1) == 2, "custom message"
                    ); }; 2];
                }

                #[test]
                fn caught_error_then_assertion() {
                    let _ = std::panic::catch_unwind(|| panic!("caught ordinary panic"));
                    std::assert!(std::hint::black_box(false), "terminal assertion");
                }

                #[test]
                fn caught_assertion_then_error() {
                    let _ = std::panic::catch_unwind(|| {
                        std::assert!(std::hint::black_box(false), "assertion failed: caught")
                    });
                    panic!("terminal ordinary panic");
                }

                #[test]
                fn production() {
                    super::fail_in_production();
                }

                #[test]
                fn operand() {
                    std::assert!(std::hint::black_box(false) || panic!("assertion failed: operand"));
                }

                #[test]
                fn hookless_unwind() {
                    let _ = std::panic::catch_unwind(|| {
                        std::assert!(std::hint::black_box(false), "assertion failed: caught")
                    });
                    std::panic::resume_unwind(Box::new("ordinary failure"));
                }
            }
        """)
        cases = (
            ("printed", "error", "assertion"),
            ("caught_error_then_assertion", "error", "assertion"),
            ("caught_assertion_then_error", "assertion", "error"),
            ("production", "assertion", "error"),
            ("operand", "assertion", "error"),
            ("hookless_unwind", "assertion", "error"),
        )
        for flags in ((), ("--nocapture",)):
            for name, legacy_outcome, expected in cases:
                with self.subTest(test=name, libtest=flags):
                    selector = f"checks::{name}"
                    legacy = self.run_rust(selector, flags=flags, structured=False)
                    result = self.run_rust(selector, flags=flags)
                    self.assertEqual(legacy.outcome, legacy_outcome, legacy.detail)
                    self.assertEqual(result.outcome, expected, result.detail)

    def test_assertion_credit_depends_on_active_macro_binding(self):
        # why: the exact test-site spelling can denote either a standard or a local macro.
        # catches: M-190 classifying by the final path segment or counting inactive cfg items.
        # reaches: when a written assertion-shaped macro panics, then check its active binding.
        self.package(source=r"""
            #[cfg(any())]
            macro_rules! assert {
                ($($tokens:tt)*) => { panic!("inactive macro should never expand") };
            }

            mod local {
                macro_rules! crash {
                    () => { panic!("assertion failed: ordinary panic from local macro") };
                }
                pub(crate) use crash as assert;
            }

            #[test]
            fn reexport() {
                local::assert!();
            }

            #[test]
            fn inactive_shadow() {
                assert!(std::hint::black_box(false), "assertion failed: standard with dead shadow");
            }
        """)
        for name, expected in (("reexport", "error"), ("inactive_shadow", "assertion")):
            with self.subTest(test=name):
                legacy = self.run_rust(name, structured=False)
                result = self.run_rust(name)
                self.assertEqual(legacy.outcome, "assertion", legacy.detail)
                self.assertEqual(result.outcome, expected, result.detail)

    def test_selected_artifact_must_own_requested_file(self):
        # why: two targets can register the same test name and produce opposite outcomes.
        # catches: M-191 trusting the libtest summary without checking the requested file.
        # reaches: when Cargo selects the other file's identically named test, then reject its outcome.
        self.package()
        self.write("tests/passes.rs", "#[test]\nfn same() {}\n")
        self.write("tests/fails.rs", '#[test]\nfn same() { assert!(false, "other target"); }\n')
        for target, own_outcome, other in (
                ("passes", "pass", "fails"), ("fails", "assertion", "passes")):
            with self.subTest(target=target):
                choice = ("--test", target)
                own = self.run_rust("same", f"tests/{target}.rs", choice)
                wrong = self.run_rust("same", f"tests/{other}.rs", choice)
                self.assertEqual(own.outcome, own_outcome, own.detail)
                self.assertEqual(wrong.outcome, "error", wrong.detail)

        self.write("tests/modules.rs", """
            #[path = "modules/nested.rs"]
            mod nested;
            #[path = "modules/sibling.rs"]
            mod sibling;
        """)
        self.write("tests/modules/nested.rs", "#[test]\nfn same() {}\n")
        self.write("tests/modules/sibling.rs", "#[test]\nfn same() {}\n")
        wrapper = self.write("../wrapper.sh", """
            exec "$TQ_RUST_CARGO_PYTHON" -I "$TQ_RUST_CARGO_TQ" _rust-cargo-adapter \
                --selector nested::same cargo test --quiet --offline --test modules nested::same
        """)
        mapped = Runner(shlex.join([*OPT_IN, "bash", str(wrapper), "{test}"]))
        result = mapped.run(self.repo, Path("tests/modules/nested.rs"), "wrapper_name")
        wrong_module = mapped.run(self.repo, Path("tests/modules/sibling.rs"), "wrapper_name")
        self.assertEqual(result.outcome, "pass", result.detail)
        self.assertEqual(wrong_module.outcome, "error", wrong_module.detail)

    def test_error_prefix_depends_on_selected_return_type(self):
        # why: a returned Err after a caught assertion differs from a unit test's panic payload.
        # catches: M-192 diagnosing every Error: prefix as a returned Err, and M-195 ignoring actual Err.
        # reaches: when failure text contains an Error: prefix, then consult the selected test signature.
        self.package(source=r"""
            #[test]
            fn custom_message() {
                assert!(false, "Error: a custom assertion message");
            }

            #[test]
            fn explicit_unit() -> () {
                assert!(false, "Error: another assertion message");
            }

            #[test]
            fn returned_error() -> Result<(), &'static str> {
                let _ = std::panic::catch_unwind(|| assert!(false, "caught assertion"));
                Err("terminal returned error")
            }
        """)
        for flags in ((), ("--nocapture",)):
            for selector, expected in (
                    ("custom_message", "assertion"), ("explicit_unit", "assertion"),
                    ("returned_error", "error")):
                with self.subTest(test=selector, libtest=flags):
                    run = self.run_rust(selector, flags=flags)
                    self.assertEqual(run.outcome, expected, run.detail)

    def timeout_runner(self, retry_check=""):
        self.package(source=r"""
            #[test]
            fn probe() {
                let path = std::env::var("PROBE_PIDFILE").unwrap();
                if !std::path::Path::new(&path).exists() {
                    std::fs::write(path, std::process::id().to_string()).unwrap();
                    std::thread::sleep(std::time::Duration::from_secs(30));
                }
                RETRY_CHECK
            }
        """.replace("RETRY_CHECK", retry_check))
        wrapper = self.write("../timeout.sh", """
            exec "$TQ_RUST_CARGO_PYTHON" -I "$TQ_RUST_CARGO_TQ" _rust-cargo-adapter \
                cargo test --quiet --offline --lib "$1"
        """)
        return Runner(shlex.join([*OPT_IN, "bash", str(wrapper), "{test}"]))

    def run_with_short_wrapper_timeout(self, runner):
        invoke = catches.invoke

        def shorten_outer_timeout(command, directory, environment, **options):
            return invoke(command, directory, environment, **{**options, "timeout": 4})

        with patch.object(catches, "invoke", shorten_outer_timeout):
            return runner.run(self.repo, Path("src/lib.rs"), "probe")

    def test_wrapper_timeout_cleans_up_before_retry(self):
        # why: a live native test or an interrupted cache key can interfere with a retry.
        # catches: M-193 killing only the outer wrapper session and skipping adapter cleanup.
        # reaches: when the native probe records its pid and blocks on the first run, then time out.
        pidfile = self.scratch / "native.pid"
        selector, source = "probe", Path("src/lib.rs")
        runner = self.timeout_runner()
        with patch.dict(os.environ, {"PROBE_PIDFILE": str(pidfile)}):
            stopped = self.run_with_short_wrapper_timeout(runner)
            self.assertEqual(stopped.outcome, "error", stopped.detail)
            self.assertTrue(pidfile.is_file(), stopped.detail)
            pid = int(pidfile.read_text())
            state = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=3,
            ).stdout.strip()
            active = bool(state) and not state.startswith("Z")
            if active:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            interrupted_keys = sorted(p.name for p in runner._rust_cargo_cache.iterdir() if p.is_dir())
            retry = runner.run(self.repo, source, selector)
        self.assertEqual(retry.outcome, "pass", retry.detail)
        self.assertEqual((active, interrupted_keys), (False, []))

    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() != 0,
                         "requires an unprivileged Unix user to reproduce deletion failure")
    def test_wrapper_timeout_retries_clean_when_deletion_fails(self):
        # why: a failed cleanup must leave the interrupted build ineligible for reuse [CLAIM(interrupted-target)].
        # catches: M-197 deleting an interrupted build in place and ignoring the deletion error.
        # reaches: when the timed-out build leaves a read-only output behind, then retry.
        runner = self.timeout_runner("""
            let fixtures = std::path::Path::new(env!("OUT_DIR")).join("fixtures");
            assert!(!fixtures.join("interrupted").exists(), "reused interrupted build output");
        """)
        self.write("build.rs", """
            use std::os::unix::fs::PermissionsExt;

            fn main() {
                let output = std::path::PathBuf::from(std::env::var_os("OUT_DIR").unwrap());
                let fixtures = output.join("fixtures");
                std::fs::create_dir_all(&fixtures).unwrap();
                let pidfile = std::env::var_os("PROBE_PIDFILE").unwrap();
                if !std::path::Path::new(&pidfile).exists() {
                    std::fs::write(fixtures.join("interrupted"), "partial").unwrap();
                    std::fs::set_permissions(fixtures, std::fs::Permissions::from_mode(0o500)).unwrap();
                }
            }
        """)
        pidfile = self.scratch / "native.pid"
        with patch.dict(os.environ, {"PROBE_PIDFILE": str(pidfile)}):
            stopped = self.run_with_short_wrapper_timeout(runner)
            cache = runner._rust_cargo_cache
            try:
                self.assertEqual(stopped.outcome, "error", stopped.detail)
                self.assertTrue(pidfile.is_file(), stopped.detail)
                self.assertEqual([p.read_text() for p in cache.rglob("fixtures/interrupted")], ["partial"])
                retry = runner.run(self.repo, Path("src/lib.rs"), "probe")
                self.assertEqual(retry.outcome, "pass", retry.detail)
            finally:
                for fixtures in cache.rglob("fixtures"):
                    fixtures.chmod(0o700)

    def test_wrapper_rejects_wrong_typed_record_fields(self):
        # why: a wrapper can emit valid JSON with fields the private protocol cannot interpret.
        # catches: M-194 testing outcome membership before its type, and M-196 equating bool with version 1.
        # reaches: when a wrapper writes a syntactically valid record, then validate each field.
        wrapper = self.write("../record.py", """
            import json
            import os
            from pathlib import Path
            import sys

            channel = Path(os.environ["TQ_RUST_CARGO_CHANNEL"])
            request = json.loads((channel / "request.json").read_text())
            record = dict(version=1, request=request, selector=sys.argv[1], outcome="pass", detail="")
            record.update(json.loads(sys.argv[2]))
            (channel / "result.json").write_text(json.dumps(record))
        """)
        selector, source = "probe", Path("src/lib.rs")
        for fields, expected in (
                ({}, "pass"), ({"outcome": []}, "error"), ({"detail": []}, "error"),
                ({"selector": []}, "error"), ({"version": True}, "error"),
                ({"request": []}, "error")):
            with self.subTest(fields=fields):
                runner = Runner(shlex.join([
                    *OPT_IN, sys.executable, str(wrapper), "{test}", json.dumps(fields),
                ]))
                try:
                    result = runner.run(self.repo, source, selector)
                except TypeError as error:
                    self.fail(f"Wrong-typed record escaped Runner.run: {error}")
                self.assertEqual(result.outcome, expected, result.detail)
