import json
import test_tq

class SliceHoldout(test_tq.TqCase):
    removed_absence_rows = test_tq.LintTests.removed_absence_rows

    def test_rust_in_file_evidence_with_a_positive_control(self):
        self.git("init", "-q")
        self.write("catalog.rs", 'pub fn catalog() -> &\'static str { "legacy-entry" }')
        self.commit("Keep old catalog data")
        self.write("catalog.rs", """
            pub fn catalog() -> &'static str { "active-entry" }

            #[cfg(test)]
            mod checks {
                use super::catalog;
                #[test]
                fn old_entry_is_gone() {
                    assert!(!catalog().contains("legacy-entry"));
                }
                #[test]
                fn checks_active_catalog() {
                    assert!(!catalog().contains("legacy-entry"));
                    assert_eq!(catalog(), "active-entry");
                }
            }
        """)
        self.assertEqual(self.removed_absence_rows("HEAD"), [("catalog.rs", 7, "error")])
