"""Replay selection and incremental evidence contracts."""
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches


class FastCatchesTests(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        for module in ("app", "model", "other"):
            self.write(f"{module}/test_example.py", f"""
                def test_{module}():
                    # catches: wrong {module}
                    assert True
            """)
        self.write("other/Bad.kt", "// catches: unreadable outside scope")
        self.commit("Three modules")

    def test_scope_filters_scan_inputs_and_unions_overlapping_roots(self):
        with patch.object(catches, "scan_paths", wraps=catches.scan_paths) as scan:
            rows = catches.run(self.repo, False, None,
                               paths=["app", "app/test_example.py", "model/test_example.py"])
        self.assertEqual([row["description"] for row in rows], ["wrong app", "wrong model"])
        self.assertEqual(set(scan.call_args.args[0]),
                         {Path("app"), Path("app/test_example.py"), Path("model/test_example.py")})

    def test_scope_rejects_missing_or_escaping_paths(self):
        for path in ["missing", "..", "/", "../other"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                catches.run(self.repo, False, None, paths=[path])

    def test_help_explains_worker_cost_and_removes_runtime_switch(self):
        help_text = " ".join(self.tq("catches", "--help").split())
        self.assertNotIn("--runtime-flags", help_text)
        self.assertIn("slower", help_text)
        self.assertIn("small modules", help_text)
