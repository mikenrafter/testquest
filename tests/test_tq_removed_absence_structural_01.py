import test_tq

class EvidenceHoldout(test_tq.TqCase):
    removed_absence_rows = test_tq.LintTests.removed_absence_rows

    def test_base_evidence_respects_source_kind(self):
        self.git("init", "-q")
        self.write(".gitignore", "out/\n")
        self.write("out/current.txt", "generated-menu\n")
        self.git("add", "-f", "out/current.txt")
        self.write("skills/menu/guide.md", "documented-menu\n")
        self.write("NEWS-2026.txt", "archived-menu\n")
        self.write("RELEASES", "archived-menu\n")
        self.commit("Record current and historical menu names")
        self.write("out/current.txt", "new-menu\n")
        self.write("skills/menu/guide.md", "new-menu\n")
        self.write("NEWS-2026.txt", "")
        self.write("RELEASES", "")
        self.write("test_menu.py", """
            def test_archived():
                assert "archived-menu" not in current_menu()

            def test_documented():
                assert "documented-menu" not in current_menu()

            def test_generated():
                assert "generated-menu" not in current_menu()
        """)
        self.commit("Retire current menu names")
        self.assertEqual(self.removed_absence_rows("HEAD^"), [
            ("test_menu.py", 4, "error"),
            ("test_menu.py", 7, "error"),
        ])
