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
