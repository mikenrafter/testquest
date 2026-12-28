"""Descriptions, rework recipes, and examples for findings."""

from dataclasses import dataclass
from textwrap import dedent


@dataclass(frozen=True)
class Recipe:
    rework: tuple[str, ...]
    gaming: str
    examples: dict[str, tuple[str, str]]


@dataclass(frozen=True)
class Rule:
    message: str
    allowed_when: str
    recipe: Recipe | None = None
    command: str | None = None
    level: str = "error"


RULES = {
    "missing-why": Rule(
        "New test has no why: rationale.",
        "The test purpose is recorded in a reviewed contract cited by the suppression.",
        Recipe(
            ("Describe the contract or regression this test protects in a why: annotation.",
             "Keep the rationale with the declaration, its comments, or its docstring."),
            "Reject rationale that merely repeats the test name.",
            {
                "py": ("def test_result():\n    # catches: save returns a stale revision\n    assert result() == 37",
                       "def test_result():\n    # why: saving retains the stored revision\n    # catches: save returns a stale revision\n    assert result() == 37"),
                "dart": ("import 'package:test/test.dart';\nvoid main() {\n  test('revision', () {\n    // catches: save returns a stale revision\n    expect(result(), 37);\n  });\n}",
                       "import 'package:test/test.dart';\nvoid main() {\n  test('revision', () {\n    // why: saving retains the stored revision\n    // catches: save returns a stale revision\n    expect(result(), 37);\n  });\n}"),
            },
        ),
        command="lint",
    ),
    "missing-catches": Rule(
        "Red-phase test does not name a fault in catches:.",
        "A reviewer can verify the deliberately omitted fault from the local explanation.",
        Recipe(
            ("Name a plausible wrong implementation in a nonempty catches: annotation.",
             "Choose an input and oracle that fail when that fault is present."),
            "Reject an empty catches line or a description that names no fault.",
            {
                "py": ("def test_result():\n    # why: saving retains the stored revision\n    assert result() == 37",
                       "def test_result():\n    # why: saving retains the stored revision\n    # catches: save returns a stale revision\n    assert result() == 37"),
                "dart": ("import 'package:test/test.dart';\nvoid main() {\n  test('revision', () {\n    // why: saving retains the stored revision\n    expect(result(), 37);\n  });\n}",
                       "import 'package:test/test.dart';\nvoid main() {\n  test('revision', () {\n    // why: saving retains the stored revision\n    // catches: save returns a stale revision\n    expect(result(), 37);\n  });\n}"),
            },
        ),
        command="lint",
    ),
    "launch-budget": Rule(
        "Red-phase test exceeds the launch budget without a budget rationale.",
        "The overflow test covers a distinct risk explained in its why annotation.",
        Recipe(
            ("Explain in the why: annotation why this test warrants exceeding the budget, or reduce the launch scope.",
             "Tie the extra test to a distinct risk within this red-phase launch.",
             "Use lint --since BASE to select one pilot scope: the default cap is 12 new red-phase test declarations across files and commits, not 12 per file.",
             "Python, Dart and Rust are checked; other languages are reported as unsupported, not checked.",
             "Existing tests and green births do not count. No-crash and source-reading tests are exempt; table-driven invocations count once per declaration when they share one oracle and fault.",
             "State each overflow reason in why: using the word budget. A structural round may set --launch-budget N in its brief.",
             "Review per-area allocations and shared oracles manually: lint cannot verify the risk map or the quality of an overflow reason."),
            "Reject a budget mention outside why or a reason that applies to every test.",
            {
                "rs": ("#[test]\nfn partial_save() {\n    // why: saves partial input\n    // catches: partial commit is acknowledged\n    assert!(!save_partial().acknowledged);\n}",
                       "#[test]\nfn partial_save() {\n    // why: exceeds budget for the separate partial-commit risk\n    // catches: partial commit is acknowledged\n    assert!(!save_partial().acknowledged);\n}"),
                "py": ("def test_partial_save():\n    # why: saves partial input\n    # catches: partial commit is acknowledged\n    assert save_partial().acknowledged is False",
                       "def test_partial_save():\n    # why: exceeds budget for the separate partial-commit risk\n    # catches: partial commit is acknowledged\n    assert save_partial().acknowledged is False"),
                "dart": ("import 'package:test/test.dart';\nvoid main() {\n  test('revision', () {\n    // why: saves partial input\n    // catches: partial commit is acknowledged\n    expect(savePartial().acknowledged, false);\n  });\n}",
                       "import 'package:test/test.dart';\nvoid main() {\n  test('revision', () {\n    // why: exceeds budget for the separate partial-commit risk\n    // catches: partial commit is acknowledged\n    expect(savePartial().acknowledged, false);\n  });\n}"),
            },
        ),
        command="lint",
    ),
    "instrumental-candidate": Rule(
        "This assertion observes presentation. If it pins a temporary pilot transition, "
        "move it to test/instrumental/<pilot>/ and describe from:, to:, and golden: or golden-by: "
        "in a tq: instrumental marker. Split mixed tests; keep durable behavioral contracts.",
        "A permanent golden, accessibility label or visible state is a reviewed long-term contract.",
        Recipe(
            (
                "Review the assertion's purpose: a temporary transition or a durable contract.",
                "Move temporary transitions to test/instrumental/<pilot>/ with from:, to:, and golden: or golden-by: metadata; split mixed tests.",
                "Keep lasting goldens, accessibility, layout stability and behavior checks; explain deliberate presentation observations locally.",
            ),
            "Reject bulk relocation of widget tests or a marker that hides other lint errors.",
            {"dart": (
                "import 'package:flutter_test/flutter_test.dart';\nvoid main() { test('footer', () { expect(find.text('Save'), findsOneWidget); }); }",
                "import 'package:flutter_test/flutter_test.dart';\nvoid main() { test('save', () { expect(saveDraft().saved, isTrue); }); }",
            )},
        ),
        command="lint",
        level="advisory",
    ),
    "mis-categorized-test": Rule(
        "mis-categorized test: instrumental tests need a designated location and valid transition metadata.",
        "Correct the location or metadata instead of suppressing the classification error.",
        Recipe(
            (
                "Put temporary presentation tests in test/instrumental/<pilot>/ and describe distinct from: and to: states.",
                "Link an existing repository-relative golden: file, or defer with golden-by: tomorrow through fourteen days out.",
                "Remove the marker only when the test is a durable behavioral contract, not a temporary presentation transition.",
            ),
            "Reject a dangling golden, an expired deadline or a file-wide label on mixed test purposes.",
            {"py": (
                "# tq: instrumental · from: old footer · to: new footer · golden-by: 2000-01-01\ndef test_save():\n    assert save_draft().saved",
                "def test_save():\n    assert save_draft().saved",
            )},
        ),
        command="lint",
    ),
    "no-assert": Rule(
        "Test has no check that verifies the outcome under test.",
        "The stated check is successful execution, such as passing output through a strict parser.",
        Recipe(
            (
                "Assert the result or side effect promised by the test.",
                "Observe it through the production entry point and use the contract to set the expected outcome.",
                "Use an input for which a wrong result would fail the assertion.",
            ),
            "Reject `assert True`, checks on setup data, and helpers that never fail.",
            {
                "py": ("""
                    def test_parse_port():
                        parse_port("8080")
                    """, """
                    def test_parse_port():
                        assert parse_port("8080") == 8080
                    """),
                "rs": ("""
                    #[test]
                    fn parses_port() {
                        let _ = parse_port("8080");
                    }
                    """, """
                    #[test]
                    fn parses_port() {
                        assert_eq!(parse_port("8080"), 8080);
                    }
                    """),
                "ts": ("""
                    test("parses a port", () => {
                      parsePort("8080");
                    });
                    """, """
                    test("parses a port", () => {
                      expect(parsePort("8080")).toBe(8080);
                    });
                    """),
            },
        ),
        command="lint",
    ),
    "no-crash": Rule(
        "This test checks that the call completes without throwing, crashing, or hanging. "
        "Would checking the result serve better?",
        "Completion is the regression you need to catch.",
        Recipe(
            (
                "Check the result or side effect if the test promises one.",
                "If completion is the contract, say why this input used to fail and let that failure reach the runner.",
            ),
            "Reject checks that swallow errors or assert an unrelated value.",
            {
                "py": ("""
                    def test_parse_port_does_not_raise():
                        parse_port("8080")
                    """, """
                    def test_parse_port():
                        assert parse_port("8080") == 8080
                    """),
                "rs": ("""
                    #[test]
                    fn parse_port_does_not_panic() {
                        parse_port("8080");
                    }
                    """, """
                    #[test]
                    fn parses_port() {
                        assert_eq!(parse_port("8080"), 8080);
                    }
                    """),
                "ts": ("""
                    test("parsing a port does not throw", () => {
                      expect(() => parsePort("8080")).not.toThrow();
                    });
                    """, """
                    test("parses a port", () => {
                      expect(parsePort("8080")).toBe(8080);
                    });
                    """),
                "dart": ("""
                    import 'package:test/test.dart';

                    void main() {
                      test('parsing a port does not throw', () {
                        expect(() => parsePort('8080'), returnsNormally);
                      });
                    }
                    """, """
                    import 'package:test/test.dart';

                    void main() {
                      test('parses a port', () {
                        expect(parsePort('8080'), 8080);
                      });
                    }
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "guarded-assert": Rule(
        "Every check is conditional and the test can skip them all.",
        "The branch is exercised by a named witness, or zero matching items is explicitly a valid case.",
        Recipe(
            (
                "Arrange an input that must reach the checked case.",
                "Assert that the case was reached, or compare the complete result to the expected result.",
                "Test the empty or alternate case separately if the contract permits it.",
            ),
            "Reject an unrelated assertion outside the guard, or an early return that skips the check.",
            {
                "py": ("""
                    def test_fetch_items():
                        for item in fetch_items("in stock"):
                            assert item > 0
                    """, """
                    def test_fetch_items():
                        assert fetch_items("in stock") == [3, 7]
                    """),
                "rs": ("""
                    #[test]
                    fn fetches_items() {
                        for item in fetch_items("in stock") {
                            assert!(item > 0);
                        }
                    }
                    """, """
                    #[test]
                    fn fetches_items() {
                        assert_eq!(fetch_items("in stock"), vec![3, 7]);
                    }
                    """),
                "ts": ("""
                    test("fetches items", () => {
                      for (const item of fetchItems("in stock")) {
                        expect(item).toBeGreaterThan(0);
                      }
                    });
                    """, """
                    test("fetches items", () => {
                      expect(fetchItems("in stock")).toEqual([3, 7]);
                    });
                    """),
            },
        ),
        command="lint",
    ),
    "self-compare": Rule(
        "Assertion compares the same expression on both sides.",
        "The stated property is reflexivity or repeatability, and both operands are independently evaluated.",
        Recipe(
            (
                "Keep the observed result on one side of the comparison.",
                "Put the outcome required by the contract on the other side.",
                "If the claim is repeatability, run the operation independently and pin a known result too.",
            ),
            "Reject a renamed alias, a copy of the observed value, or a comparison hidden inside a helper.",
            {
                "py": ("""
                    def test_parse_port():
                        port = parse_port("8080")
                        assert port == port
                    """, """
                    def test_parse_port():
                        port = parse_port("8080")
                        assert port == 8080
                    """),
                "rs": ("""
                    #[test]
                    fn parses_port() {
                        let port = parse_port("8080");
                        assert_eq!(port, port);
                    }
                    """, """
                    #[test]
                    fn parses_port() {
                        let port = parse_port("8080");
                        assert_eq!(port, 8080);
                    }
                    """),
                "ts": ("""
                    test("parses a port", () => {
                      const port = parsePort("8080");
                      expect(port).toBe(port);
                    });
                    """, """
                    test("parses a port", () => {
                      const port = parsePort("8080");
                      expect(port).toBe(8080);
                    });
                    """),
            },
        ),
        command="lint",
    ),
    "const-truth": Rule(
        "Assertion contains a predicate that is always true.",
        "A deliberately trivial assertion checks framework plumbing.",
        Recipe(
            (
                "Remove the condition that makes the assertion pass for every outcome.",
                "Check the actual result against a requirement that broken code can violate.",
            ),
            "Reject a constant hidden behind a variable or helper, or a guard that only runs the assertion when it would pass.",
            {
                "py": ("""
                    def test_parse_port():
                        assert parse_port("8080") == 8080 or True
                    """, """
                    def test_parse_port():
                        assert parse_port("8080") == 8080
                    """),
                "rs": ("""
                    #[test]
                    fn parses_port() {
                        assert!(parse_port("8080") == 8080 || true);
                    }
                    """, """
                    #[test]
                    fn parses_port() {
                        assert_eq!(parse_port("8080"), 8080);
                    }
                    """),
                "ts": ("""
                    test("parses a port", () => {
                      assert(parsePort("8080") === 8080 || true);
                    });
                    """, """
                    test("parses a port", () => {
                      assert(parsePort("8080") === 8080);
                    });
                    """),
            },
        ),
        command="lint",
    ),
    "absence-no-control": Rule(
        "No check shows that the recorder or detector can report a result.",
        "An independent observation establishes that the recorder can fire.",
        Recipe(
            (
                "Drive an input that must produce a result through the same recorder in the same test.",
                "Assert what the recorder captured.",
                "Clear the recorder, exercise the absence case, and assert that it stays empty.",
            ),
            "Reject checking a different recorder, filling the recorder by hand, or putting the positive control behind a guard.",
            {
                "py": ("""
                    def test_valid_port_reports_no_errors():
                        errors = []
                        validate_port("8080", errors)
                        assert errors == []
                    """, """
                    def test_valid_port_reports_no_errors():
                        errors = []
                        validate_port("not a port", errors)
                        assert errors == ["port: not a number"]
                        errors.clear()
                        validate_port("8080", errors)
                        assert errors == []
                    """),
                "rs": ("""
                    #[test]
                    fn valid_port_reports_no_errors() {
                        let mut errors = Vec::new();
                        validate_port("8080", &mut errors);
                        assert!(errors.is_empty());
                    }
                    """, """
                    #[test]
                    fn valid_port_reports_no_errors() {
                        let mut errors = Vec::new();
                        validate_port("not a port", &mut errors);
                        assert_eq!(errors, vec!["port: not a number"]);
                        errors.clear();
                        validate_port("8080", &mut errors);
                        assert!(errors.is_empty());
                    }
                    """),
                "ts": ("""
                    test("valid port reports no errors", () => {
                      const report = vi.fn();
                      validatePort("8080", report);
                      expect(report).not.toHaveBeenCalled();
                    });
                    """, """
                    test("valid port reports no errors", () => {
                      const report = vi.fn();
                      validatePort("not a port", report);
                      expect(report).toHaveBeenCalledWith("port: not a number");
                      report.mockClear();
                      validatePort("8080", report);
                      expect(report).not.toHaveBeenCalled();
                    });
                    """),
            },
        ),
        command="lint",
    ),
    "removed-absence": Rule(
        "Every check asserts that something the change removed is gone.",
        "The absence is the contract itself, such as a file that must not ship, and the replacement is tested elsewhere.",
        Recipe(
            (
                "Run the replacement through the production entry point.",
                "Assert the value or behaviour the replacement computes, so an implementation that merely lacks the old thing fails.",
                "Keep an absence check only beside that positive assertion, or drop it when deleting the old code is the whole change.",
            ),
            "Reject a positive check on setup data, or an absence check on a fresh name that never existed in the base revision.",
            {
                "py": ("""
                    def test_classic_stylesheet_is_gone():
                        assert not Path("assets/classic.css").exists()
                    """, """
                    def test_theme_uses_the_modern_stylesheet():
                        assert render_theme("dark") == "<link href='assets/modern.css'>"
                    """),
                "ts": ("""
                    test("removes the old panel ID", () => {
                      expect(readFileSync("panel.html", "utf8")).not.toContain("retired-panel");
                    });
                    """, """
                    test("labels the offers panel", () => {
                      const panel = render(<Panel />);
                      expect(panel.getByRole("region", { name: "Offers" })).toBeInTheDocument();
                    });
                    """),
            },
        ),
        command="lint",
    ),
    "source-reading": Rule(
        "The test reads a product source file and asserts on its text or syntax tree.",
        "The source is the contract itself, such as a parity check between a hand-written SDK and its endpoints, "
        "or reflection over types, and a call of the code cannot show it.",
        Recipe(
            (
                "Call the code through its production entry point and assert on what it returns or does.",
                "Assert the behaviour the source spelling was standing in for, so an implementation that merely contains the text fails.",
                "Keep a source read only when the source is the contract, and say so with an allow comment.",
            ),
            "Reject moving the read into a helper, a fixture-named path or a variable the assertion still depends on.",
            {
                "py": ("""
                    def test_banner_spelling():
                        assert "dashboard" in Path("renderer.py").read_text()
                    """, """
                    def test_banner_renders():
                        assert render() == "dashboard"
                    """),
                "rs": ("""
                    #[test]
                    fn banner_spelling() {
                        assert!(include_str!("renderer.rs").contains("dashboard"));
                    }
                    """, """
                    #[test]
                    fn banner_renders() {
                        assert_eq!(render(), "dashboard");
                    }
                    """),
                "ts": ("""
                    test("banner spelling", () => {
                      expect(readFileSync("renderer.ts", "utf8")).toContain("dashboard");
                    });
                    """, """
                    test("banner renders", () => {
                      expect(render()).toBe("dashboard");
                    });
                    """),
            },
        ),
        command="lint",
    ),
    "micro-snapshot": Rule(
        "Several literal substring checks pin only parts of the same output.",
        "The fragments are independent facts that must survive rewording.",
        Recipe(
            (
                "When the whole text is the contract, compare it to one golden reviewed by a person.",
                "When only a property matters, assert it over every output.",
                "Keep a single substring check for one fact that must survive rewording.",
            ),
            "Reject moving the same hand-picked fragments into a helper or a table when the whole text is the contract.",
            {
                "py": ("""
                    def test_report():
                        output = render_report()
                        assert "Build complete" in output
                        assert "Passed: 3" in output
                        assert "Failed: 0" in output
                    """, """
                    def test_report():
                        assert render_report() == Path("goldens/build-report.txt").read_text()
                    """),
                "rs": ("""
                    #[test]
                    fn reports_build_results() {
                        let output = render_report();
                        assert!(output.contains("Build complete"));
                        assert!(output.contains("Passed: 3"));
                        assert!(output.contains("Failed: 0"));
                    }
                    """, """
                    #[test]
                    fn reports_build_results() {
                        assert_eq!(render_report(), include_str!("goldens/build-report.txt"));
                    }
                    """),
                "ts": ("""
                    test("reports build results", () => {
                      const output = renderReport();
                      expect(output).toContain("Build complete");
                      expect(output).toContain("Passed: 3");
                      expect(output).toContain("Failed: 0");
                    });
                    """, """
                    test("reports build results", () => {
                      expect(renderReport()).toBe(readFileSync("goldens/build-report.txt", "utf8"));
                    });
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "nondistinguishing-literal": Rule(
        "The fixture or assertion can let a wrong implementation pass.",
        "The test's WHY explains the symmetric or fixed input. Examples include equal weights, a zero-write case, or a test that isolates another parameter.",
        Recipe(
            (
                "Name a plausible mistake that gives the same answer on the current input.",
                "Choose inputs that separate the required behavior from that mistake.",
                "Assert the exact outcome from the contract. Keep a symmetric or neutral case if it covers a separate requirement.",
            ),
            "Reject hiding the same literal behind a name, changing only its spelling, or widening the expected range.",
            {
                "py": ("""
                    def test_reverse_order():
                        assert reverse("abba") == "abba"
                    """, """
                    def test_reverse_order():
                        assert reverse("abcd") == "dcba"
                    """),
                "rs": ("""
                    #[test]
                    fn reverses_order() {
                        assert_eq!(reverse(b"abba"), b"abba");
                    }
                    """, """
                    #[test]
                    fn reverses_order() {
                        assert_eq!(reverse(b"abcd"), b"dcba");
                    }
                    """),
                "ts": ("""
                    test("reverses order", () => {
                      expect(reverse("abba")).toBe("abba");
                    });
                    """, """
                    test("reverses order", () => {
                      expect(reverse("abcd")).toBe("dcba");
                    });
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "swallowed-assertion": Rule(
        "A catch can absorb the failure from this final assertion.",
        "The handler observes the failure and the test checks that observation.",
        Recipe(
            (
                "Move the assertion outside the try block so its failure reaches the test runner.",
                "For an expected exception, wrap only the operation in the framework's exception assertion.",
                "Check the returned exception outside that assertion if its details matter.",
            ),
            "Reject catch handlers that only log the failed assertion.",
            {
                "py": ("""
                    def test_decode():
                        try:
                            assert decode("3") == 3
                        except Exception:
                            pass
                    """, """
                    def test_decode():
                        assert decode("3") == 3
                    """),
                "ts": ("""
                    test("decodes an integer", () => {
                      const result = decode("3");
                      try {
                        expect(result.count).toBe(3);
                      } catch {}
                      expect(result.kind).toBe("integer");
                    });
                    """, """
                    test("decodes an integer", () => {
                      const result = decode("3");
                      expect(result.count).toBe(3);
                      expect(result.kind).toBe("integer");
                    });
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "misordered-expected": Rule(
        "The equality check puts the product result in the expected slot and a literal in the actual slot.",
        "The framework signature assigns the operands different roles from the recognized signature.",
        Recipe(
            (
                "Look up the equality assertion's operand order.",
                "Pass the literal to the expected slot and the product result to the actual slot.",
                "Use named arguments when the framework supports them.",
            ),
            "Reject changing the expected value or selecting a different check just to silence the finding.",
            {
                "java": ("""
                    import org.junit.jupiter.api.Test;
                    import static org.junit.jupiter.api.Assertions.assertEquals;

                    class DecodeTest {
                        @Test void decodesCount() {
                            assertEquals(parser.decode("3"), 3);
                        }
                    }
                    """, """
                    import org.junit.jupiter.api.Test;
                    import static org.junit.jupiter.api.Assertions.assertEquals;

                    class DecodeTest {
                        @Test void decodesCount() {
                            assertEquals(3, parser.decode("3"));
                        }
                    }
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "self-derived-expected": Rule(
        "The expected value comes from production code or an observation of its output.",
        "The test pins a compared value independently or checks a declared relation between inputs, entry points, or observations.",
        Recipe(
            (
                "Work out the expected value from the specification, a trusted fixture, or an independent calculation.",
                "Compare the observed result to that value.",
                "If the test checks an inverse or another relation, also pin a known result that shared code could get wrong.",
            ),
            "Reject moving the production calculation into a test helper or copying its formula verbatim.",
            {
                "py": ("""
                    import billing

                    def test_total_cents():
                        assert billing.total_cents(1000, 8) == billing.apply_tax(1000, 8)
                    """, """
                    import billing

                    def test_total_cents():
                        # Eight percent of 1000 cents is 80 cents.
                        assert billing.total_cents(1000, 8) == 1080
                    """),
                "rs": ("""
                    #[test]
                    fn computes_total_cents() {
                        assert_eq!(billing::total_cents(1000, 8), billing::apply_tax(1000, 8));
                    }
                    """, """
                    #[test]
                    fn computes_total_cents() {
                        // Eight percent of 1000 cents is 80 cents.
                        assert_eq!(billing::total_cents(1000, 8), 1080);
                    }
                    """),
                "ts": ("""
                    import * as billing from "./billing";

                    test("computes total cents", () => {
                      expect(billing.totalCents(1000, 8)).toBe(billing.applyTax(1000, 8));
                    });
                    """, """
                    import * as billing from "./billing";

                    test("computes total cents", () => {
                      // Eight percent of 1000 cents is 80 cents.
                      expect(billing.totalCents(1000, 8)).toBe(1080);
                    });
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "implementation-selector": Rule(
        "The check observes a CSS class without a role, label, or visible-text check on the same element.",
        "The CSS class is an explicit contract, or the test also checks what the user sees on that element.",
        Recipe(
            ("Find the element by its role, accessible name, or visible text.",
             "Assert the behavior or content a user can observe."),
            "Reject changing the selector while leaving the element's behavior unchecked.",
            {
                "ts": ("""
                    test("shows the active status", () => {
                      mountStatus();
                      expect(document.querySelector(".status-chip")).toBeTruthy();
                    });
                    """, """
                    import { screen } from "@testing-library/react";

                    test("shows the active status", () => {
                      mountStatus();
                      expect(screen.getByRole("status")).toHaveTextContent("Active");
                    });
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "unawaited-navigation": Rule(
        "The check reads location or history immediately after an event that can start native history traversal.",
        "The test waits for the resulting screen, state, or popstate before reading location or history.",
        Recipe(
            ("Trigger the event that starts navigation.",
             "Wait for the rendered destination or retry the history assertion with waitFor."),
            "Reject an unrelated await that leaves native Back pending.",
            {
                "ts": ("""
                    import { fireEvent } from "@testing-library/react";

                    test("Back returns home", () => {
                      const back = document.createElement("button");
                      back.onclick = () => window.history.back();
                      fireEvent.click(back);
                      expect(window.location.hash).toBe("#/home");
                    });
                    """, """
                    import { fireEvent, waitFor } from "@testing-library/react";

                    test("Back returns home", async () => {
                      const back = document.createElement("button");
                      back.onclick = () => window.history.back();
                      fireEvent.click(back);
                      await waitFor(() => expect(window.location.hash).toBe("#/home"));
                    });
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "real-time": Rule(
        "The test waits on real time or asserts against a wall-clock reading; use a controlled clock.",
        "A real timer or system clock is the integration contract under test.",
        Recipe(
            (
                "Give the code an injected clock, or run the test under the framework's fake timers.",
                "Advance that clock by a chosen amount and check the resulting behavior.",
            ),
            "Reject a shorter sleep or a wider elapsed-time bound as the fix.",
            {
                "py": ("""
                    import time

                    def test_session_expires():
                        session = open_session(ttl=0.01)
                        time.sleep(0.02)
                        assert session.state == "expired"
                    """, """
                    def test_session_expires():
                        clock = FakeClock(start=100)
                        session = open_session(ttl=30, clock=clock)
                        clock.advance(31)
                        assert session.state == "expired"
                    """),
                "rs": ("""
                    #[test]
                    fn session_expires() {
                        let session = open_session(Duration::from_millis(10));
                        std::thread::sleep(Duration::from_millis(20));
                        assert_eq!(session.state(), State::Expired);
                    }
                    """, """
                    #[test]
                    fn session_expires() {
                        let clock = FakeClock::at(100);
                        let session = open_session(30, &clock);
                        clock.advance(31);
                        assert_eq!(session.state(), State::Expired);
                    }
                    """),
                "ts": ("""
                    test("session expires", async () => {
                      const session = openSession({ ttl: 10 });
                      await new Promise((resolve) => setTimeout(resolve, 20));
                      expect(session.state).toBe("expired");
                    });
                    """, """
                    test("session expires", () => {
                      vi.useFakeTimers();
                      const session = openSession({ ttl: 10 });
                      vi.advanceTimersByTime(20);
                      expect(session.state).toBe("expired");
                    });
                    """),
                "dart": ("""
                    import 'package:test/test.dart';

                    void main() {
                      test('session expires', () async {
                        final session = openSession(ttl: const Duration(milliseconds: 10));
                        await Future<void>.delayed(const Duration(milliseconds: 20));
                        expect(session.state, 'expired');
                      });
                    }
                    """, """
                    import 'package:fake_async/fake_async.dart';
                    import 'package:test/test.dart';

                    void main() {
                      test('session expires', () {
                        fakeAsync((async) {
                          final session = openSession(ttl: const Duration(milliseconds: 10));
                          async.elapse(const Duration(milliseconds: 20));
                          expect(session.state, 'expired');
                        });
                      });
                    }
                    """),
                "java": ("""
                    import org.junit.jupiter.api.Test;
                    import static org.junit.jupiter.api.Assertions.assertEquals;

                    class SessionTest {
                      @Test void sessionExpires() throws Exception {
                        Session session = Session.open(10);
                        Thread.sleep(20);
                        assertEquals("expired", session.state());
                      }
                    }
                    """, """
                    import org.junit.jupiter.api.Test;
                    import static org.junit.jupiter.api.Assertions.assertEquals;

                    class SessionTest {
                      @Test void sessionExpires() {
                        FakeClock clock = new FakeClock(100);
                        Session session = Session.open(30, clock);
                        clock.advance(31);
                        assertEquals("expired", session.state());
                      }
                    }
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "skip-no-reason": Rule(
        "The test is skipped, or marked as an expected failure, without a reason.",
        "The reason is recorded where the skip cannot carry it, such as a tracked issue the suppression names.",
        Recipe(
            (
                "Restore the test, or say at the skip what has to change before it can run.",
                "Keep its outcome check, so the restored test still has something to prove.",
            ),
            "Reject a reason that repeats the word skip, such as \"disabled\" or \"flaky\".",
            {
                "py": ("""
                    import pytest

                    @pytest.mark.skip
                    def test_port():
                        assert read_port() == 8080
                    """, """
                    import pytest

                    @pytest.mark.skip(reason="needs the USB serial adapter")
                    def test_port():
                        assert read_port() == 8080
                    """),
                "rs": ("""
                    #[test]
                    #[ignore]
                    fn port() {
                        assert_eq!(read_port(), 8080);
                    }
                    """, """
                    #[test]
                    #[ignore = "needs the USB serial adapter"]
                    fn port() {
                        assert_eq!(read_port(), 8080);
                    }
                    """),
                "ts": ("""
                    test.skip("port", () => {
                      expect(readPort()).toBe(8080);
                    });
                    """, """
                    // tq: allow skip-no-reason needs the USB serial adapter
                    test.skip("port", () => {
                      expect(readPort()).toBe(8080);
                    });
                    """),
                "dart": ("""
                    import 'package:test/test.dart';

                    void main() {
                      test('port', () {
                        expect(readPort(), 8080);
                      }, skip: true);
                    }
                    """, """
                    import 'package:test/test.dart';

                    void main() {
                      test('port', () {
                        expect(readPort(), 8080);
                      }, skip: 'needs the USB serial adapter');
                    }
                    """),
                "java": ("""
                    import org.junit.jupiter.api.Disabled;
                    import org.junit.jupiter.api.Test;
                    import static org.junit.jupiter.api.Assertions.assertEquals;

                    class PortTest {
                      @Disabled
                      @Test void port() { assertEquals(8080, readPort()); }
                    }
                    """, """
                    import org.junit.jupiter.api.Disabled;
                    import org.junit.jupiter.api.Test;
                    import static org.junit.jupiter.api.Assertions.assertEquals;

                    class PortTest {
                      @Disabled("needs the USB serial adapter")
                      @Test void port() { assertEquals(8080, readPort()); }
                    }
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "type-only-assert": Rule(
        "The test only checks existence, type or a non-empty bound; check an outcome value.",
        "Existence or the selected concrete type is the behavior under test.",
        Recipe(
            (
                "Check the promised outcome against a known value.",
                "Keep a type-only check when choosing that type is the behavior under test, and say so in an allow note.",
            ),
            "Reject a second existence check presented as stronger evidence.",
            {
                "py": ("""
                    def test_port():
                        assert read_port() is not None
                    """, """
                    def test_port():
                        assert read_port() == 8080
                    """),
                "rs": ("""
                    #[test]
                    fn port() {
                        assert!(read_port().is_some());
                    }
                    """, """
                    #[test]
                    fn port() {
                        assert_eq!(read_port(), Some(8080));
                    }
                    """),
                "ts": ("""
                    test("port", () => {
                      expect(readPort()).toBeDefined();
                    });
                    """, """
                    test("port", () => {
                      expect(readPort()).toBe(8080);
                    });
                    """),
                "dart": ("""
                    import 'package:test/test.dart';

                    void main() {
                      test('port', () {
                        expect(readPort(), isNotNull);
                      });
                    }
                    """, """
                    import 'package:test/test.dart';

                    void main() {
                      test('port', () {
                        expect(readPort(), 8080);
                      });
                    }
                    """),
                "java": ("""
                    import org.junit.jupiter.api.Test;
                    import static org.junit.jupiter.api.Assertions.assertNotNull;

                    class PortTest {
                      @Test void port() { assertNotNull(readPort()); }
                    }
                    """, """
                    import org.junit.jupiter.api.Test;
                    import static org.junit.jupiter.api.Assertions.assertEquals;

                    class PortTest {
                      @Test void port() { assertEquals(8080, readPort()); }
                    }
                    """),
            },
        ),
        command="lint",
        level="advisory",
    ),
    "missing-witness": Rule(
        "A conditional test has no evidence that its condition is reached.",
        "Name another scanned test that reaches the condition, or measure coverage in this test.",
        Recipe(
            (
                "Drive the production path with an input that must reach the condition.",
                "Assert the evidence that it reached the condition and check the required outcome.",
                "For generated inputs, count qualifying cases and fail when none reach the condition.",
            ),
            "Reject an unrelated reaches note, a counter incremented before the condition, or fewer qualifying inputs.",
            {
                "py": ("""
                    def test_retry_sends_again():
                        attempts = send_with_retry()
                        if len(attempts) > 1:
                            assert attempts[-1] == "sent"
                    """, """
                    def test_retry_sends_again():
                        attempts = send_with_retry(fail_first=True)
                        assert attempts == ["timeout", "sent"]
                    """),
                "rs": ("""
                    #[test]
                    fn retry_sends_again() {
                        let attempts = send_with_retry(&mut transport());
                        if attempts.len() > 1 {
                            assert_eq!(attempts.last(), Some(&"sent"));
                        }
                    }
                    """, """
                    #[test]
                    fn retry_sends_again() {
                        let attempts = send_with_retry(&mut transport_that_times_out_once());
                        assert_eq!(attempts, vec!["timeout", "sent"]);
                    }
                    """),
                "ts": ("""
                    test("retry sends again", () => {
                      const attempts = sendWithRetry(transport());
                      if (attempts.length > 1) {
                        expect(attempts.at(-1)).toBe("sent");
                      }
                    });
                    """, """
                    test("retry sends again", () => {
                      const attempts = sendWithRetry(transportThatTimesOutOnce());
                      expect(attempts).toEqual(["timeout", "sent"]);
                    });
                    """),
            },
        ),
        command="witness",
    ),
    "invalid-suppression": Rule(
        "A lint suppression names an unknown rule or lacks a meaningful reason.",
        "Name a supported lint rule and explain the exception in at least three words.",
    ),
    "let-form-unchecked": Rule(
        "assert2 let-form not checked",
        "This advisory diagnostic does not require a suppression.",
        level="advisory",
    ),
    "too-deep": Rule(
        "The scan skipped a source file after exceeding parser limits.",
        "This advisory diagnostic does not require a suppression.",
        level="advisory",
    ),
    "parse-error": Rule(
        "A source file could not be parsed.",
        "Fix the source or its encoding before scanning. This diagnostic cannot be suppressed.",
    ),
}

LANGUAGES = {"py": "Python", "rs": "Rust", "ts": "TypeScript", "dart": "Dart", "java": "Java"}


def fix_for(name):
    rule = RULES[name]
    step = rule.recipe.rework[0] if rule.recipe else rule.allowed_when
    return f"{step} See `tq rules {name}`."


def summary(name):
    rule = RULES[name]
    return f"{name}  {rule.message}\n  level: {rule.level}\n  allowed-when: {rule.allowed_when}"


def describe(name=None, language=None):
    if name is None:
        return "\n".join(map(summary, sorted(RULES)))
    recipe = RULES[name].recipe
    if recipe is None:
        return summary(name)
    steps = "\n".join(f"  {index}. {step}" for index, step in enumerate(recipe.rework, 1))
    sections = [summary(name), f"Rework\n{steps}", f"Review\n  {recipe.gaming}"]
    examples = (language,) if language else recipe.examples
    for lang in examples:
        if lang not in recipe.examples:
            continue
        bad, good = recipe.examples[lang]
        sections.append(f"{LANGUAGES[lang]}\nBad example\n{dedent(bad).strip()}\n\n"
                        f"Reworked example\n{dedent(good).strip()}")
    return "\n\n".join(sections)
