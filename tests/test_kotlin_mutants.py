"""Source candidate selection is deterministic, bounded and independent of note prose."""
import importlib.util
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import kotlin_mutants


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
class KotlinMutantsTests(TqCase):
    def setUp(self):
        super().setUp()
        self.path = Path("app/src/test/kotlin/example/ValueTest.kt")
        self.production = Path("app/src/main/kotlin/example/Value.kt")
        self.write(str(self.path), """package example
import org.junit.Test
import org.junit.Assert.assertEquals
class ValueTest { @Test fun value() { assertEquals(37, product()) } }
""")

    def plan(self, source, *, budget=20):
        self.write(str(self.production), "package example\n" + source + "\n")
        return kotlin_mutants.plan(self.repo, self.path, "example.ValueTest.value", budget=budget)

    def test_known_return_types_use_typed_defaults(self):
        # why: valid typed defaults avoid wasting the candidate budget on predictable rejects.
        # catches: replacing every return with null or losing expression-bodied functions.
        # reaches: each explicit Kotlin return type selects its corresponding source default.
        for kind, expression, expected in (("Int", "37", "0"), ("Long", "37L", "0L"),
                                           ("Boolean", "true", "false"), ("String", '"value"', '""'),
                                           ("Float", "37f", "0f"), ("Double", "37.0", "0.0"),
                                           ("String?", '"value"', "null")):
            with self.subTest(kind=kind):
                result = self.plan(f"fun product(): {kind} = {expression}")
                self.assertTrue(result["mutants"])
                self.assertEqual(result["mutants"][0]["after"], expected)

    def test_operators_cover_boundaries_conditions_booleans_returns_and_calls(self):
        # why: independent fault shapes exercise more than constant output replacement.
        # catches: generating only return replacements or mutating comments and string literals.
        # reaches: a resolved production function contains each supported mutation site.
        result = self.plan('''fun product(): Int {
    val word = "true >= false" // false < true
    if (ready(37) && true) return 37
    record()
    return 9
}
fun ready(n: Int): Boolean = n >= 37
fun record(): Unit { println("37") }''')
        operators = {mutant["operator"] for mutant in result["mutants"]}
        self.assertEqual(operators, {"default-return", "comparison-boundary", "boolean-swap",
                                     "negate-condition", "drop-call"})
        self.assertFalse(any(mutant["before"] in {'"true >= false"', "false < true"}
                             for mutant in result["mutants"]))

    def test_direct_calls_precede_one_hop_helpers_and_manifests_repeat(self):
        # why: a small budget must spend its first candidates on the asserted function.
        # catches: lexical ordering putting helpers first or unstable IDs across identical runs.
        # reaches: the asserted production function delegates to a lexically earlier helper.
        source = "fun aaa(): Int = 37\nfun product(): Int = aaa()"
        first = self.plan(source, budget=1)
        second = self.plan(source, budget=1)
        self.assertEqual(first, second)
        self.assertEqual([mutant["function"] for mutant in first["mutants"]], ["product"])
        self.assertGreater(first["candidate_count"], 1)

    def test_unknown_return_type_remains_a_compile_checked_candidate(self):
        # why: inferred and user-defined types need the compiler rather than guessed type acceptance.
        # catches: treating source syntax as proof that the mutant compiles.
        # reaches: an unresolved inferred return emits a null fallback with compile-required provenance.
        result = self.plan("fun product() = externalValue()")
        self.assertEqual([(mutant["after"], mutant["type_basis"]) for mutant in result["mutants"]],
                         [("null", "compile-check")])

    def test_ambiguous_targets_do_not_mutate_arbitrary_overloads(self):
        # why: source names alone cannot attribute overloaded declarations safely.
        # catches: selecting the first same-named declaration when overload resolution is unknown.
        # reaches: equal-arity overloads have no argument type evidence to select a target.
        self.write(str(self.path), (self.repo / self.path).read_text().replace("product()", "product(input)"))
        result = self.plan("fun product(x: Int): Int = 37\nfun product(x: String): Int = 37")
        self.assertEqual(result["mutants"], [])
        self.assertTrue(result["gaps"])

    def test_candidate_ids_hash_the_whole_source_blob_and_exact_bytes(self):
        # why: unchanged spans in a changed file must not alias previous source evidence.
        # catches: hashing only a replacement span or corrupting Unicode offsets.
        # reaches: non-ASCII text precedes the mutant and an unrelated source edit changes its ID.
        first = self.plan('// é 🍁\nfun product(): Int = 37')
        second = self.plan('// é 🍁\nfun product(): Int = 37\n// changed context')
        self.assertTrue(first["mutants"])
        self.assertNotEqual(first["mutants"][0]["id"], second["mutants"][0]["id"])
        mutant = first["mutants"][0]
        source = ("package example\n// é 🍁\nfun product(): Int = 37\n").encode()
        self.assertEqual(source[mutant["start"]:mutant["end"]].decode(), mutant["before"])

    def test_targets_stay_in_the_selected_module_and_exclude_tests(self):
        # why: neighboring modules may contain the same package and method.
        # catches: mutating another module or a test helper as production evidence.
        # reaches: two modules have identical production names but only one owns the selected test.
        self.write("other/src/main/kotlin/example/Other.kt", "package example\nfun product(): Int = 9")
        result = self.plan("fun product(): Int = 37")
        self.assertEqual({mutant["path"] for mutant in result["mutants"]}, {str(self.production)})

    def test_budget_bounds_selected_candidates_and_rejects_invalid_values(self):
        # why: compilation cost needs a reproducible explicit bound.
        # catches: applying a budget after replay or silently accepting a zero budget.
        # reaches: a function has more candidate sites than the selected budget.
        result = self.plan("fun product(): Int = if (true) 37 else 9", budget=2)
        self.assertEqual(len(result["mutants"]), 2)
        self.assertGreater(result["candidate_count"], 2)
        with self.assertRaises(ValueError):
            self.plan("fun product(): Int = 37", budget=0)

    def test_generic_type_brackets_are_not_comparison_candidates(self):
        # why: type argument brackets cannot form meaningful comparison faults.
        # catches: spending the candidate budget on listOf<Int> syntax errors.
        # reaches: generic call syntax is ignored while actual comparison expressions still mutate.
        generic = self.plan("fun product(): List<Int> = listOf<Int>(37)")
        self.assertFalse(any(row["operator"] == "comparison-boundary" for row in generic["mutants"]))
        comparison = self.plan("fun product(): Boolean = 37 < 41")
        self.assertTrue(any(row["operator"] == "comparison-boundary" for row in comparison["mutants"]))
