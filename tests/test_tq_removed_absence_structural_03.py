import test_tq

class TestEvidenceHoldout(test_tq.TqCase):
    removed_absence_rows = test_tq.LintTests.removed_absence_rows

    def test_fixture_component_boundary(self):
        self.git("init", "-q")
        artificial = self.write("sdk/spec/testdata/deep/response.json", '{"name": "generated-row"}')
        product = self.write("sdk/fixtures_archive/adapter.py", 'ADAPTER = "legacy-adapter"')
        self.commit("Record an adapter and an input example")
        artificial.unlink()
        product.unlink()
        self.write("test_adapter.py", """
            def test_generated_row():
                assert "generated-row" not in adapter()

            def test_legacy_adapter():
                assert "legacy-adapter" not in adapter()
        """)
        self.assertEqual(self.removed_absence_rows("HEAD"), [("test_adapter.py", 4, "error")])
