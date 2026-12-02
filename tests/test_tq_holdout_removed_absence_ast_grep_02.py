"""Sealed holdouts, slice 02 (removed-absence on ast-grep). Drop into tests/ to run."""
import unittest

from test_tq_removed_absence_ast_grep import BANNER, TS_AFTER, TS_BANNER, RemovedAbsenceCase
from test_tq_source_reading_ast_grep import HAS_AST_GREP, TS_ENGINES


@unittest.skipUnless(HAS_AST_GREP, "ast-grep-py is optional")
class HoldoutRemovedAbsence02(RemovedAbsenceCase):
    def test_raw_byte_string_ending_in_backslash_does_not_hide_the_test_module(self):
        # WHY: holdout. br"\" is a one-byte raw string; read as an escape, the string runs on and hides cfg(test).
        # catches: raw byte strings without hashes read as ordinary strings with escapes.
        self.change(BANNER, {"src/lib.rs": """
            pub const SLASH: &[u8] = br"\\";

            pub fn render() -> &'static str { "active-banner" }
            pub fn footer() -> &'static str { "new-footer" }

            #[cfg(test)]
            mod tests {
                use super::*;

                #[test]
                fn banner_is_gone() {
                    assert!(!render().contains("retired-banner"));
                }
            }
        """})
        self.assert_removed([("src/lib.rs", 11)])

    def test_apostrophe_in_a_regex_literal_does_not_hide_the_literal(self):
        # WHY: holdout. /'/g is a regex literal; its apostrophe is not a string opener.
        # catches: single quotes inside regex literals opening a string that swallows "old-footer".
        self.change(TS_BANNER, {"src/banner.ts": TS_AFTER, "src/banner.test.ts": """
            import { render } from "./banner";

            test("footer is gone", () => {
              expect(render().replace(/'/g, "")).not.toContain("old-footer");
            });
        """})
        self.assert_removed([("src/banner.test.ts", 3)], engines=TS_ENGINES)

    def test_apostrophe_in_jsx_text_does_not_hide_the_next_check(self):
        # WHY: holdout. JSX text is not a string; Don't must not open one.
        # catches: .tsx read without JSX awareness, so the apostrophe masks the expect that follows.
        self.change(TS_BANNER, {"src/banner.ts": TS_AFTER, "src/banner.test.tsx": """
            import { render } from "./banner";

            test("banner is gone", () => {
              const view = render(<p>Don't show it</p>);
              expect(view.text).not.toContain("retired-banner");
            });
        """})
        self.assert_removed([("src/banner.test.tsx", 3)], engines=TS_ENGINES)


if __name__ == "__main__":
    unittest.main()
