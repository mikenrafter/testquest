import json
import test_tq

class SliceHoldout(test_tq.TqCase):
    removed_absence_rows = test_tq.LintTests.removed_absence_rows

    def test_rust_runtime_read_and_noncode_include(self):
        self.write("format.rs", "pub fn label() -> usize { 17 }")
        self.write("sample.json", '{"label": 17}')
        self.write("lib.rs", """
            #[cfg(test)]
            mod checks {
                #[test]
                fn check_implementation() {
                    let contents = std::fs::read_to_string("format.rs").unwrap();
                    assert!(contents.contains("pub fn label"));
                }

                #[test]
                fn check_fixture() {
                    assert!(include_str!("sample.json").contains("label"));
                }
            }
        """)
        output = json.loads(self.tq("lint", "lib.rs", "--json", code=(0, 1)))
        self.assertEqual([(row["line"], row["level"]) for row in output["findings"]
                          if row["rule"] == "source-reading"], [(4, "advisory")])
