"""Sealed holdouts, slice 01 (source-reading on ast-grep). Drop into tests/ to run."""
import unittest

from test_tq_source_reading_ast_grep import ENGINES, HAS_AST_GREP, TS_ENGINES, SourceReadingCase


@unittest.skipUnless(HAS_AST_GREP, "ast-grep-py is optional")
class HoldoutSourceReading01(SourceReadingCase):
    def test_escaped_quotes_in_an_ordinary_string_are_not_a_read(self):
        # WHY: holdout. An ordinary string with \" escapes that spells a read is data, not a call.
        # catches: an escaped quote taken as the end of the string, exposing the call text as code.
        path = self.write("src/lib.rs", r'''
            #[cfg(test)]
            mod tests {
                #[test]
                fn formats_escaped() {
                    let snippet = "assert!(include_str!(\"render.rs\").contains(\"x\"));";
                    assert_eq!(super::format(snippet), "ok");
                }

                #[test]
                fn reads_renderer() {
                    assert!(include_str!("render.rs").contains("x"));
                }
            }
        ''')
        self.assert_flagged(path, [10])

    def test_joined_path_split_over_lines_is_a_read(self):
        # WHY: holdout. Path::new(..).join(..) resolves to a product path even when rustfmt splits it.
        # catches: path resolution that only follows a join chain on one line.
        path = self.write("src/lib.rs", '''
            #[cfg(test)]
            mod tests {
                use std::path::Path;

                #[test]
                fn reads_joined() {
                    let text = std::fs::read_to_string(
                        Path::new("src")
                            .join("render.rs"),
                    )
                    .unwrap();
                    assert!(text.contains("fn render"));
                }
            }
        ''')
        self.assert_flagged(path, [6])

    def test_byte_quote_and_hashed_raw_string_before_tests_do_not_hide_reads(self):
        # WHY: holdout. b'"' and r##"..."#..."## are quote traps for a hand-written masker.
        # catches: b'"' opening a string that swallows the module; a raw string ended at "#.
        path = self.write("src/quote.rs", '''
            pub const QUOTE: u8 = b'"';
            pub const SAMPLE: &str = r##"say "#hi"# and include_str!("render.rs")"##;

            #[cfg(test)]
            mod tests {
                #[test]
                fn reads_source() {
                    assert!(include_str!("render.rs").contains("QUOTE"));
                }

                #[test]
                fn quote_is_ascii() {
                    assert_eq!(super::QUOTE, 34);
                }
            }
        ''')
        self.assert_flagged(path, [7])

    def test_binding_inside_nested_block_comment_does_not_taint(self):
        # WHY: holdout. A rebinding inside a nested block comment is not code; text stays format()'s output.
        # catches: a nested comment ended at its first */, so the commented-out read taints `text`.
        path = self.write("src/lib.rs", '''
            #[cfg(test)]
            mod tests {
                #[test]
                fn formats() {
                    let text = super::format("a"); /* was /* old */ let text = include_str!("render.rs"); */
                    assert!(text.contains("x"));
                }

                #[test]
                fn reads_renderer() {
                    let text = include_str!("render.rs");
                    assert!(text.contains("x"));
                }
            }
        ''')
        self.assert_flagged(path, [10])

    def test_typescript_regex_literal_spelling_a_read_is_not_a_read(self):
        # WHY: holdout. A regex literal is data; only the call on line 7 reads source.
        # catches: regex literal contents scanned as code, or a `/` in it read as a comment start.
        path = self.write("src/scan.test.ts", '''
            import { readFileSync } from "fs";

            test("matches read calls", () => {
              expect(/readFileSync\\("src\\/a.ts"\\)/.test("x")).toBe(false);
            });

            test("reads the source", () => {
              expect(readFileSync("src/a.ts", "utf8")).toContain("scan");
            });
        ''')
        self.assert_flagged(path, [7], engines=TS_ENGINES)


if __name__ == "__main__":
    unittest.main()
