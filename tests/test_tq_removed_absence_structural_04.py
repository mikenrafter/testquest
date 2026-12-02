import test_tq

class RobustnessHoldout(test_tq.TqCase):
    removed_absence_rows = test_tq.LintTests.removed_absence_rows

    def test_nul_membership_has_no_effect_on_deleted_path(self):
        self.git("init", "-q")
        artifact = self.write("data/catalog.csv", "active\n")
        self.commit("Ship the catalog")
        artifact.unlink()
        self.write("test_catalog.py", """
            def test_literal():
                assert 'prefix\\x00marker' not in load_catalog()

            def test_catalog():
                assert not Path("data/catalog.csv").exists()
        """)
        self.assertEqual(self.removed_absence_rows("HEAD"), [("test_catalog.py", 4, "error")])
