import test_tq

class EvidenceHoldout(test_tq.TqCase):
    removed_absence_rows = test_tq.LintTests.removed_absence_rows

    def test_worktree_evidence_for_deleted_path_and_renamed_test(self):
        self.git("init", "-q")
        feature = self.write("features/sunset/implementation.js", "export const enabled = true;")
        genuine = self.write("features/nightly/implementation.js", "export const enabled = true;")
        self.write("drills/markup_checks.js", """
            test("renders internal markup", () => {
                expect(render()).not.toContain("internal-footer");
            });
        """)
        self.commit("Ship the features and their check")
        self.git("mv", "drills/markup_checks.js", "drills/markup.spec.js")
        feature.unlink()
        genuine.unlink()
        self.write("test_features.py", """
            def test_sunset():
                assert "sunset" not in active_features()

            def test_nightly():
                assert "nightly" not in active_features()

            def test_footer():
                assert "internal-footer" not in active_features()
        """)
        self.write("feature_flags.json", '{"sunset": false}')
        self.assertEqual(self.removed_absence_rows("HEAD"), [("test_features.py", 4, "error")])
