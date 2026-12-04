"""Exercise the Rust runner with real Cargo artifacts and stable libtest output."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import unittest

from test_tq import ROOT, TqCase

sys.path.insert(0, str(ROOT))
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
