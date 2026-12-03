import test_tq

class RobustnessHoldout(test_tq.TqCase):
    removed_absence_rows = test_tq.LintTests.removed_absence_rows

    def test_reused_name_keeps_untouched_sibling_unselected(self):
        self.git("init", "-q")
        source = self.write("catalog.py", 'NAMES = ("legacy-entry", "spare-entry")')
        old = self.write("tests/test_catalog.py", """
            def test_legacy_entry():
                assert "legacy-entry" not in display()

            def test_positive_control():
                assert display() == "dashboard"
        """)
        old.write_text(old.read_text() + "# Carry the historical checks in the moved source.\n" * 12)
        self.commit("Ship the catalog and checks")
        self.git("mv", "tests/test_catalog.py", "tests/test_catalog_archive.py")
        self.write("tests/test_catalog.py", """
            def test_spare_entry():
                assert "spare-entry" not in display()
        """)
        self.git("add", "tests/test_catalog.py")
        source.unlink()
        self.assertEqual(self.removed_absence_rows("HEAD"), [("tests/test_catalog.py", 1, "error")])
