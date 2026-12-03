import json
import test_tq

class SliceHoldout(test_tq.TqCase):
    removed_absence_rows = test_tq.LintTests.removed_absence_rows

    def test_python_direct_and_tainted_reads(self):
        self.write("service.py", "def welcome(): return 'hello'")
        self.write("testdata/example.py", "def welcome(): return 'hello'")
        self.write("test_service.py", """
            from pathlib import Path
            from service import welcome

            def test_service_source():
                contents = Path("service.py").read_text()
                assert contents.startswith("def welcome")

            def test_fixture_source():
                assert Path("testdata/example.py").read_text().startswith("def welcome")

            def test_output():
                assert welcome() == "hello"
        """)
        output = json.loads(self.tq("lint", "test_service.py", "--json", code=(0, 1)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(4, "error")])
