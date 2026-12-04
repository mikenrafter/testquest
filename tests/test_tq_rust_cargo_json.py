"""Exercise the Rust runner with real Cargo artifacts and stable libtest output."""

import errno
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_tq import ROOT, TqCase

sys.path.insert(0, str(ROOT))
from tq_rules import catches
from tq_rules.rust_cargo_source import build_target
from tq_rules.test_runner import Runner

CARGO = ("cargo", "test", "--quiet", "--offline", "--message-format=json")
OPT_IN = ("env", "TQ_RUST_CARGO_JSON=1")
LIBTEST = ("--exact", "--format", "pretty")


class CargoBuildCacheTests(TqCase):
    def setUp(self):
        super().setUp()
        self.cache = self.scratch / "cache"
        self.cache.mkdir()

    def lease(self, source):
        snapshot = SimpleNamespace(requested=None, root=self.repo, config={},
                                   files={Path("Cargo.toml"): source})
        test = SimpleNamespace(executable=["cargo"], cargo=["--lib"])
        return build_target(self.cache, snapshot, test, {}, None)

    def test_unremovable_residue_blocks_further_builds(self):
        # why: repeated interruption must have a fixed scratch-space bound.
        # catches: leaving failed deletions behind and continuing to allocate.
        # reaches: when rmtree cannot delete a slot, then count it against the limit.
        blocked = []
        with patch("shutil.rmtree", side_effect=PermissionError(errno.EACCES, "fixture denied")):
            for _ in range(8):
                try:
                    with self.lease("same") as (target, _):
                        (target / "partial").touch()
                        raise InterruptedError("force retirement")
                except InterruptedError:
                    pass
                except OSError as error:
                    blocked.append(str(error))
        self.assertEqual(len(list(self.cache.glob("*/**/partial"))), 3)
        self.assertEqual(len(blocked), 5)
        self.assertTrue(all(str(self.cache) in message and "residue" in message for message in blocked),
                        blocked)
        with self.lease("same") as (target, _):
            self.assertEqual(list(target.iterdir()), [])

    def test_enospc_unlisting_warm_slot_preserves_completed_build(self):
        # why: a warm slot must stay untouched if its retirement cannot be recorded.
        # catches: handing out the slot before committing its removal from the index.
        # reaches: when unlisting a completed slot hits ENOSPC, then retry the warm lease.
        with self.lease("same") as (target, _):
            (target / "finished").write_text("completed build")
        index = self.cache / "index.json"
        listed = index.read_bytes()
        with patch("os.replace", side_effect=OSError(errno.ENOSPC, "fixture disk full")) as replace:
            with self.assertRaises(OSError) as stopped:
                with self.lease("same"):
                    self.fail("warm slot granted before its index entry was removed")
        replace.assert_called_once()
        self.assertEqual(stopped.exception.errno, errno.ENOSPC)
        self.assertEqual(index.read_bytes(), listed)
        with self.lease("same") as (warm, _):
            self.assertEqual(warm, target)
            self.assertEqual((warm / "finished").read_text(), "completed build")

    def test_failed_index_replace_never_publishes_slot(self):
        # why: if publishing a completed build fails, the next lease must start clean.
        # catches: reusing slot directories after an index replace fails.
        # reaches: when a build writes output and its index replace hits ENOSPC, then retry.
        with self.assertRaisesRegex(OSError, "fixture disk full"):
            with patch("os.replace", side_effect=OSError(errno.ENOSPC, "fixture disk full")):
                with self.lease("new") as (target, _):
                    (target / "unpublished").touch()
        with self.lease("new") as (target, _):
            self.assertEqual(list(target.iterdir()), [])

    def test_success_relists_slot_and_retains_two_most_recent_builds(self):
        # why: a warm hit moves to the front and cold builds share a two-target disk budget.
        # catches: M-198 dropping the relist, failing to promote a hit, or pruning after allocation.
        # reaches: when a third key starts after a warm hit, then evict the untouched key first.
        index = self.cache / "index.json"
        slots = {}
        during, between = [], []
        for key in ("first", "second", "first", "third", "first"):
            with self.lease(key) as (target, _):
                if key in slots:
                    prior = json.loads(index.read_text()) if index.exists() else {}
                    self.assertNotIn(target.name, prior.values())
                    self.assertEqual(target, slots[key])
                    self.assertEqual((target / key).read_text(), key)
                (target / key).write_text(key)
                slots[key] = target
                during.append(len(list(self.cache.glob("slot-*"))))
            between.append(len(list(self.cache.glob("slot-*"))))
        listed = list(json.loads(index.read_text()).values()) if index.exists() else []
        self.assertEqual(listed, [slots["first"].name, slots["third"].name])
        self.assertEqual(during, [1, 2, 2, 2, 2])
        self.assertEqual(between, [1, 2, 2, 2, 2])

    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() != 0,
                         "requires an unprivileged Unix user to reproduce deletion failure")
    def test_sweep_reclaims_unreadable_output_directories(self):
        # why: permission tests can leave unreadable directories after a failed replay.
        # catches: M-199 omitting permission repair for a directory rmtree cannot open.
        # reaches: when a replay exits with unreadable output, then reclaim it at the next lease.
        for mode in (0o000, 0o300):
            with self.subTest(mode=oct(mode)):
                with self.assertRaises(InterruptedError):
                    with self.lease("interrupted") as (orphan, _):
                        output = orphan / "tmp" / "output"
                        output.mkdir(parents=True)
                        (output / "data").touch()
                        self.addCleanup(lambda path=output: path.chmod(0o700) if path.exists() else None)
                        output.chmod(mode)
                        raise InterruptedError("permission test interrupted")
                self.assertEqual(stat.S_IMODE(output.stat().st_mode), mode)
                with self.lease("next") as (target, _):
                    self.assertEqual(list(self.cache.glob("slot-*")), [target])

    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() != 0,
                         "requires an unprivileged Unix user to reproduce deletion failure")
    def test_sweep_unlinks_symlink_without_chmod_on_target(self):
        # why: repairing a read-only output directory must leave the linked file alone.
        # catches: applying chmod to the failing symlink instead of its containing directory.
        # reaches: when unlinking a symlink from mode 0500 gets EACCES, then retry safely.
        outside = self.write("outside", "keep")
        outside.chmod(0o400)
        fixtures = self.cache / "orphan" / "fixtures"
        fixtures.mkdir(parents=True)
        (fixtures / "link").symlink_to(outside)
        fixtures.chmod(0o500)
        self.addCleanup(lambda: fixtures.chmod(0o700) if fixtures.exists() else None)
        with self.lease("new") as (target, _):
            self.assertEqual(sorted(p.name for p in self.cache.iterdir() if p.is_dir()), [target.name])
        self.assertEqual((outside.read_text(), stat.S_IMODE(outside.stat().st_mode)), ("keep", 0o400))

    def test_garbage_index_does_not_keep_a_finished_slot_alive(self):
        # why: a damaged index cannot vouch for any build, even one previously listed.
        # catches: inferring reuse from a surviving slot when the index cannot be read.
        # reaches: when a completed build loses its index to bad JSON, then sweep and rebuild.
        with self.lease("same") as (old, _):
            (old / "finished").touch()
        (self.cache / "index.json").write_text("{broken")
        with self.lease("same") as (target, _):
            self.assertEqual((old.exists(), list(target.iterdir())), (False, []))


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
            cache = runner._rust_cargo_cache
            interrupted_slots = {p for p in cache.iterdir() if p.is_dir()}
            retry = runner.run(self.repo, source, selector)
        self.assertEqual(retry.outcome, "pass", retry.detail)
        self.assertFalse(active, state)
        self.assertTrue(interrupted_slots)
        self.assertTrue(interrupted_slots.isdisjoint(cache.iterdir()), interrupted_slots)

    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() != 0,
                         "requires an unprivileged Unix user to reproduce deletion failure")
    def test_wrapper_timeout_retries_clean_when_deletion_fails(self):
        # why: a read-only interrupted build must leave a clean target for the retry.
        # catches: reusing an interrupted build or letting its fixtures block the retry.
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
                self.assertEqual(list(cache.rglob("fixtures/interrupted")), [])
            finally:
                for fixtures in cache.rglob("fixtures"):
                    fixtures.chmod(0o700)

    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() != 0,
                         "requires an unprivileged Unix user to reproduce deletion failure")
    def test_read_only_build_output_allows_rotation_and_finalization(self):
        # why: ordinary build.rs fixture permissions must allow eviction and Runner cleanup.
        # catches: deleting directories as-is during rotation or ignoring errors at teardown.
        # reaches: when four source snapshots create mode 0500 fixtures, then rotate and finalize.
        source = self.package()
        self.write("build.rs", """
            use std::os::unix::fs::PermissionsExt;

            fn main() {
                let fixtures = std::path::PathBuf::from(std::env::var_os("OUT_DIR").unwrap())
                    .join("fixtures");
                std::fs::create_dir_all(&fixtures).unwrap();
                std::fs::write(fixtures.join("data"), "fixture").unwrap();
                std::fs::set_permissions(fixtures, std::fs::Permissions::from_mode(0o500)).unwrap();
            }
        """)
        runner = Runner("env TQ_RUST_CARGO_JSON=1 cargo test --quiet --offline --lib {test}")
        outcomes = []
        for trial in range(4):
            source.write_text(f"#[test] fn probe() {{ assert_eq!({trial}, {trial}); }}")
            outcomes.append(runner.run(self.repo, source.relative_to(self.repo), "probe"))
        cache = runner._rust_cargo_cache
        fixtures = list(cache.rglob("fixtures"))
        self.assertTrue(fixtures, outcomes)
        self.assertEqual({stat.S_IMODE(entry.stat().st_mode) for entry in fixtures}, {0o500})
        del runner
        removed = not cache.exists()
        for entry in cache.rglob("fixtures"):
            entry.chmod(0o700)
        if cache.exists():
            shutil.rmtree(cache)
        self.assertEqual([run.outcome for run in outcomes], ["pass"] * 4, outcomes)
        self.assertTrue(removed, cache)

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
