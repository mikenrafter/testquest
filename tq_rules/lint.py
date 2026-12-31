from dataclasses import dataclass, field
import json
import os
import shutil
import subprocess
import sys
from itertools import groupby
import re

from . import removed_absence, source_reading
from .assertion_forms import AssertionForms
from .rules import RULES, fix_for
from .source import RUST_PARSER_UNAVAILABLE, CollectionControls, finding, scan_paths
from .test_syntax import SyntaxUnavailable


ORDERED_NAME = re.compile(r"reverse|order|swap|endian|rotate|crc|encode", re.I)
UNKNOWN = object()

WORD_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZİıſK")
LOWER_LETTERS = str.maketrans("İıſK", "iisk")
REPEATABLE = {"determinism", "deterministic", "stable", "stablity", "same", "idempotent", "consistent"}
INPUTS = {"input", "line", "key", "path", "request", "file", "job"}
OUTCOME_CLAIMS = {"returns_none", "rejects", "fails_when", "errors_on", "is_empty",
                  "truncates_before", "truncated_before"}
EFFECT_VERBS = {"prints", "writes", "sends", "truncates", "rejects", "retries", "records",
                "emits", "logs", "deletes", "creates"}
EFFECT_CONTEXTS = ("_after_", "_before_", "_when_", "_while_", "_without_")


from pathlib import Path

def letter_runs(text):
    normalized = text.translate(LOWER_LETTERS).lower()
    return [(letters, "".join(run)) for letters, run in groupby(normalized, WORD_LETTERS.__contains__)]


def suggests_repeatability(text):
    return any(word in REPEATABLE or word.startswith(("repeat", "reproducib"))
               for letters, word in letter_runs(text) if letters)


def describes_distinct_inputs(text):
    runs = letter_runs(text)
    for first, middle, last in zip(runs, runs[1:], runs[2:]):
        if not first[0] or middle[0] or not last[0] or set(middle[1]) - {" ", "_", "-"}:
            continue
        action, subject = first[1], last[1].removesuffix("s")
        if (action in {"both", "two", "different", "distinct"} and subject in INPUTS
                or action in {"different", "distinct"} and subject == "call"):
            return True
    return False


def claims_outcome(name):
    name = name.removesuffix("\n")
    wrapped = f"_{name}_"
    if any(f"_{claim}_" in wrapped for claim in OUTCOME_CLAIMS):
        return True
    words = name.split("_")
    for index, word in enumerate(words):
        if word not in {"print", "prints"}:
            continue
        for end in range(index + 2, len(words) - 1):
            if words[end] == "to" and words[end + 1] in {"stderr", "stdout"}:
                description = "_".join(words[index + 1:end])
                if description and all(char.isalnum() or char == "_" for char in description):
                    return True
    return False


def claims_effect(name):
    name = name.removesuffix("\n")
    end = min((index for context in EFFECT_CONTEXTS if (index := name.find(context)) >= 0),
              default=len(name))
    claim = name[:end]
    words = claim.split("_")
    return (any(word in EFFECT_VERBS for word in words) or words[-1] == "idempotent"
            or words[-2:] == ["request", "format"])


@dataclass(frozen=True)
class SuffixedNumber:
    value: int | float
    suffix: str


def agree_on_paths(paths, merge):
    """Keep only facts that can be proved for a binding on every incoming path."""
    names = paths[0].keys() & paths[-1].keys()
    for path in paths[1:-1]:
        names &= path.keys()
    return {name: merge([path[name] for path in paths]) for name in names}


def literal_key(value, *, keep_suffix=True):
    if isinstance(value, (list, tuple)):
        return type(value), tuple(literal_key(item, keep_suffix=keep_suffix) for item in value)
    if isinstance(value, SuffixedNumber) and not keep_suffix:
        value = value.value
    return type(value), value


def distinguishes_pair(arguments, peer, first, second, repeated):
    left, right = peer.get(first, UNKNOWN), peer.get(second, UNKNOWN)
    if UNKNOWN in (left, right):
        return False
    left, right, repeated = (literal_key(value, keep_suffix=False)
                             for value in (left, right, repeated))
    # A one-slot change isolates the pair only when the rest of the input agrees.
    return left != right and (repeated not in (left, right) or arguments)


def symmetric_input(name, literals, arguments, peers, *, observed):
    """Two keyword duplicates are not a positional mix-up risk."""
    seen = []
    for position, value in literals.items():
        if value is UNKNOWN:
            continue
        identity = (type(value) in {int, float} and value == 0) or value in ("", b"", (), [], {})
        if not identity and value is not None and type(value) is not bool and not (
                isinstance(value, str) and value.startswith("--")):
            key = literal_key(value)
            for earlier, earlier_key in seen:
                if (key == earlier_key and (type(position) is int or type(earlier) is int)
                        and (observed or value not in (1, "0", "1"))
                        and not any(distinguishes_pair(
                            all(arguments.get(slot) == other.get(slot)
                                for slot in arguments.keys() | other.keys() if slot not in (earlier, position)),
                            peer, earlier, position, value,
                        ) for other, peer in peers)):
                    return True
            seen.append((position, key))
        if (observed and isinstance(value, list) and len(value) >= 2
                and all(type(item) is type(value[0]) and item == value[0] for item in value[1:])):
            return True
        if (isinstance(value, (str, bytes, tuple, list)) and len(value) >= 2
                and ORDERED_NAME.search(name) and value == value[::-1]):
            return True
    return False


def numeric_leaves(value):
    if type(value) in {int, float, SuffixedNumber}:
        yield literal_key(value)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from numeric_leaves(child)


def weak_fixed_values(values):
    """Find a neutral literal or equal numeric coordinates in fixed arguments."""
    numbers = set()
    for value in values:
        number = value.value if isinstance(value, SuffixedNumber) else value
        if (type(number) in {int, float} and number in {-1, 0, 1}) or value in ([], (), {}):
            return True
        for number in numeric_leaves(value):
            if number in numbers:
                return True
            numbers.add(number)
    return False


def fixed_operand(value, operators):
    """A neutral arithmetic operand or a coordinate whose role could be swapped."""
    if isinstance(value, SuffixedNumber):
        value = value.value
    if type(value) in {int, float}:
        return ((value == 0 and bool(operators & {"+", "-"}))
                or (value == 1 and bool(operators & {"*", "/"})))
    return isinstance(value, (list, tuple)) and bool(operators)


def unvaried_arguments(calls, relevant):
    """Yield a first call line when checked calls vary a literal and all calls share another."""
    by_callee = {}
    for callee, location, literals, checked in calls:
        by_callee.setdefault(callee, []).append((location, literals, checked))
    for callee, group in by_callee.items():
        checked = [literals for _, literals, checked in group if checked]
        if len(checked) < 2:
            continue

        varies = False
        fixed = {}
        for position in {position for literals in checked for position in literals}:
            samples = [literals.get(position, UNKNOWN) for literals in checked]
            known = [value for value in samples
                     if value is not UNKNOWN and value is not None and type(value) is not bool]
            if not known:
                continue
            first = literal_key(known[0])
            varies |= any(literal_key(sample) != first for sample in known[1:])
            if all(literal_key(literals.get(position, UNKNOWN)) == first for _, literals, _ in group):
                fixed[position] = known[0]
        if varies and weak_fixed_values(fixed.values()):
            line = min(location for location, _, _ in group)[0]
            if weak_fixed_values(relevant(callee, line, fixed)):
                yield line


def argument_claims(test_name):
    words = re.findall(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+", test_name)
    words = [word.lower() for word in words]
    every = any(
        word in {"every", "each", "all", "any"}
        and any(noun in {"input", "inputs", "field", "fields", "argument", "arguments"}
                for noun in words[index + 1:index + 4])
        for index, word in enumerate(words)
    )
    absent = {word[:-4] for word in words if word.endswith("less") and len(word) > 4}
    return every, absent


def named_arguments(calls, claims, parameter_names):
    """Check explicit coverage claims, including absence tied to a named parameter."""
    every, absent = claims
    by_callee = {}
    for callee, location, inputs, observed, feeds_check in calls:
        by_callee.setdefault(callee, []).append((location, inputs, observed, feeds_check))
    for group in by_callee.values():
        checked = [inputs for _, inputs, observed, _ in group if observed]
        fixtures = sum(feeds_check for _, _, _, feeds_check in group)
        samples = [inputs for _, inputs, _, _ in group]
        positions = set().union(*(inputs.keys() for inputs in samples))
        fixed = {position for position in positions
                 if samples[0].get(position, UNKNOWN) is not UNKNOWN
                 and all(literal_key(inputs.get(position, UNKNOWN)) == literal_key(samples[0][position])
                         for inputs in samples)}
        missing_input = every and bool(fixed) and (len(checked) >= 2 or (fixtures >= 2 and positions - fixed))
        if absent and len(checked) >= 2:
            names = parameter_names(callee)
            # CLAIM(tq-named-absence): an exact parameter and variation in a separate empty slot
            # identify which input cases the test claims [test_rust_negative_case_names].
            # ↳ CLAIM(tq-named-absence)
            for position in fixed:
                if names.get(position) not in absent:
                    continue
                value = samples[0][position]
                missing_input |= (not empty_input(value) and any(
                    any(empty_input(inputs.get(other, UNKNOWN)) for inputs in checked)
                    and any(inputs.get(other, UNKNOWN) is not UNKNOWN and
                            not empty_input(inputs[other]) for inputs in checked)
                    for other in positions - fixed))
        if missing_input:
            yield min(location for location, _, _, _ in group)[0]


def empty_input(value):
    if isinstance(value, SuffixedNumber):
        value = value.value
    return value is None or (type(value) is not bool and value in (0, "", b"", [], (), {}))


def loose_bounds(checks):
    by_callee = {}
    for callee, location, inputs, bounded, exempt in checks:
        by_callee.setdefault(callee, []).append((location, inputs, bounded, exempt))
    for group in by_callee.values():
        if all(bounded for _, _, bounded, _ in group):
            exempt_locations = {location for location, _, _, exempt in group if exempt}
            for location, inputs, _, _ in group:
                if location not in exempt_locations and inputs and UNKNOWN not in inputs.values():
                    yield location[0]


def prefix_satisfies(needles, prefix, body):
    """One alternative matches the fixed prefix while another requires the dynamic body."""
    return (any(needle in text for text in prefix for needle in needles)
            and any(any(needle in text for text in body) and not any(needle in text for text in prefix)
                    for needle in needles))


def fixed_boundary(calls):
    """Find a shared nonzero coordinate alongside coincident floating-point endpoints."""
    if len(calls) < 2:
        return False
    first = calls[0]
    positions = {position for position, value in first.items() if type(value) is float}
    fixed = {position for position in positions if first[position] != 0
             and all(literal_key(inputs.get(position, UNKNOWN)) == literal_key(first[position]) for inputs in calls)}
    moving = positions - fixed
    return (bool(fixed) and len(moving) >= 2
            and all(len(numbers := [inputs.get(position, UNKNOWN) for position in moving
                                    if type(inputs.get(position, UNKNOWN)) is float]) > len(set(numbers))
                    for inputs in calls))


FAILURE_WORD = (
    r"throw(?:s|ing)?|crash(?:es|ed|ing)?|panic(?:s|ked|king)?|hang(?:s|ing)?|"
    r"rais(?:e|es|ed|ing)|diverg(?:e|es|ed|ing)|recurse forever|exceptions?"
)
COMPLETION_CLAIM = re.compile(
    rf"\b(?:without|no|never|not) (?:cause |trigger |provoke )?(?:an? )?(?:{FAILURE_WORD})\b"
    r"|\b(?:returns? normally|never fails|would throw|errors? (?:is|are) tolerated|"
    r"(?:can|may) (?:still )?be called (?:multiple times|twice|explicitly))\b"
    r"|\b(?:bad|broken) implementations?\b.*\b(?:diverge|hang)\b"
    r"|\bnot (?:provoke|trigger|cause) (?:an? )?infinite recursion\b"
)
VERIFICATION = re.compile(
    r"\b(?:verif(?:y|ies)|checks?|asserts?)\s+(?:that\s+)?(.+)|"
    r"\bshould have\s+(.+?)\s+without\b", re.I
)
RUST_NO_PANIC = {"assert_no_panic", "assert_does_not_panic", "assert_not_panics"}
PYTHON_NO_RAISE = {"assert_does_not_raise", "assert_no_exception", "assertDoesNotRaise"}


def completion_words(text):
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    text = re.sub(r"\b(does|should|must|will)n['’]t\b", r"\1 not", text, flags=re.I)
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def claims_completion(test, comments, *, description=""):
    """Use the title and owned prose to identify completion as the stated outcome."""
    notes = [comment.text for comment in comments
             if test.owns_inventory_comment(comment) and not comment.text.startswith(("tq:", "catches:"))]
    evidence = " ".join(notes)
    for clause in re.split(r"[.!?]\s+", evidence):
        verified = VERIFICATION.search(clause)
        if verified is not None:
            outcome = verified[1] or verified[2]
            if not COMPLETION_CLAIM.search(completion_words(outcome)):
                return False
    return bool(COMPLETION_CLAIM.search(completion_words(" ".join((test.name, description, evidence)))))


def record_completion(test, missing_check, no_crash):
    if no_crash:
        test.issues.append((test.line, "no-crash"))
    elif missing_check:
        test.issues.append((test.line, "no-assert"))


def assertion(name):
    return name.startswith(("assert", "prop_assert", "debug_assert"))


def helper(name):
    return name.lower().startswith(("assert", "check", "expect")) or name in {"raises", "fail"}


@dataclass
class LintResult:
    findings: list[dict]
    suppressed: list[dict]
    skipped: list[dict] = field(default_factory=list)


def suppression_notes(path, comments, diagnostics):
    allows = {}
    for comment in comments:
        if not comment.text.startswith("tq:"):
            continue
        words = comment.text[3:].split(maxsplit=2)
        if not words or words[0] != "allow":
            continue
        name = words[1] if len(words) > 1 else ""
        reason = words[2] if len(words) > 2 else ""
        if not name:
            message = "Name the lint rule to suppress."
        elif name not in RULES or RULES[name].command != "lint":
            message = f"Unknown lint rule {name}."
        elif not valid_reason(name, reason):
            message = f"Suppression for {name} needs a reason of at least three words beyond the rule name."
        else:
            allows[comment.line, name] = (comment.standalone, reason)
            continue
        diagnostics.append(finding(path, comment.line, "invalid-suppression", message))
    return allows


def valid_reason(name, reason):
    if "\n" in reason:
        return False
    words = " ".join(re.findall(r"[^\W_]+", reason.casefold()))
    name_words = name.replace("-", " ")
    explanation = re.sub(rf"\b{re.escape(name_words)}\b", "", words)
    return sum(any(letter.isalpha() for letter in word) for word in explanation.split()) >= 3


def apply_suppressions(rows, allows):
    for row in rows:
        line, rule = row["line"], row["rule"]
        for key in ((line, rule), (line - 1, rule)):
            allow = allows.get(key)
            if allow is not None and (key[0] == line or allow[0]):
                del allows[key]
                row["reason"] = allow[1]
                break


def python_syntax_results(sources):
    """Compile decoded sources in one Python 3.14 process, or return None if unavailable."""
    if sys.version_info >= (3, 14):
        results = []
        for source in sources:
            try:
                compile(source, "<source>", "exec", dont_inherit=True)
                results.append(None)
            except SyntaxError as error:
                results.append([error.lineno or 1, error.msg])
        return results
    executable = os.environ.get("TQ_PYTHON314") or shutil.which("python3.14")
    if not executable:
        return None
    program = """import json, sys
if sys.version_info < (3, 14):
    sys.exit(2)
results = []
for source in json.load(sys.stdin):
    try:
        compile(source, '<source>', 'exec', dont_inherit=True)
        results.append(None)
    except SyntaxError as error:
        results.append([error.lineno or 1, error.msg])
json.dump(results, sys.stdout)
"""
    try:
        result = subprocess.run([executable, "-I", "-c", program], input=json.dumps(sources),
                                text=True, capture_output=True, timeout=120, check=True)
        rows = json.loads(result.stdout)
        return rows if isinstance(rows, list) and len(rows) == len(sources) else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def find(paths, *, select=None, owners=None, parser=None, launch_budget=12):
    """Scan with one parser and keep suppressed matches alongside visible findings.

    When selecting tests, populate owners for both lists if the caller needs ledger IDs.
    """
    from .ast_grep_languages import ECMASCRIPT_LANGUAGES
    from .quality_history import QualityHistory, RULE_NAMES

    quality = QualityHistory(select, launch_budget) if hasattr(select, "ref") else None
    quality_allows = {}
    rows = []
    # Errors that no test owns: a file tq could not read, or a rule that could not run.
    scan_errors = []
    python_errors = []
    controls = CollectionControls()
    includes_path = getattr(select, "includes_path", None)
    files = list(scan_paths(paths, rows, refine_guards=True, collection_controls=controls,
                            inventory=select is not None, parser=parser,
                            include_dart=includes_path, include_ecmascript=quality is not None))
    if select is not None:
        # Selected rows need an owning test, and scan rows have none. Keep each error in a selected file.
        scan_errors.extend(row for row in rows
                           if (row["level"] == "error" or Path(row["path"]).suffix in {".kt", ".kts", ".java"})
                           and (includes_path is None or includes_path(row["path"])))
        rows.clear()
        scan_errors.extend(finding(
            row["path"], 1, "removed-absence", "Rust removed-absence requires ast-grep-py.",
        ) for row in list(scan_errors)
            if row["message"] == RUST_PARSER_UNAVAILABLE and hasattr(select, "removed_names"))
    controls.finish()
    removed_names = getattr(select, "removed_names", None)
    selected_tests = {}
    removed = None
    if removed_names is not None:
        selected_tests = {path: select(path, tests) for path, tests, _ in files if tests}
        removed = removed_names(selected_tests)
    for path, tests, comments in files:
        from .instrumental import classify

        classify(path, tests, comments)
        issues = {issue for test in tests for issue in test.issues}
        issues.update((test.line, "guarded-assert") for test in tests if test.guarded)
        messages = {}
        for test in tests:
            if test.issue_messages:
                for issue, message in test.issue_messages.items():
                    messages.setdefault(issue, []).append(message)
        try:
            issues.update((line, "source-reading") for line in source_reading.hits(path, tests))
        except SyntaxUnavailable as error:
            scan_errors.append(finding(path, 1, "source-reading", f"Cannot run source-reading: {error}."))
        selected = selected_tests.get(path)
        if removed is not None and selected:
            try:
                for test, gone in removed_absence.hits(removed, path, selected):
                    issues.add((test.line, "removed-absence"))
                    messages.setdefault((test.line, "removed-absence"), []).append(
                        f"{test.name} only asserts that `{gone}` is gone; assert the replacement's behaviour instead.")
            except SyntaxUnavailable as error:
                scan_errors.append(finding(path, next(iter(selected)).line, "removed-absence",
                                                 f"Cannot run removed-absence: {error}."))
        forms = AssertionForms(path)
        try:
            if includes_path is None or includes_path(path):
                issues.update(forms.hits(tests))
        except (RecursionError, MemoryError):
            scan_errors.append(finding(path, 1, "too-deep",
                                       "advisory: Scan skipped after exceeding parser limits.", "advisory"))
            forms = None
        except (SyntaxError, ValueError, UnicodeDecodeError) as error:
            if not any(row["path"] == str(path) and row["rule"] == "parse-error" and row["level"] == "error"
                       for row in rows + scan_errors):
                if Path(path).suffix == ".py" and isinstance(error, SyntaxError):
                    python_errors.append((path, forms.text, error))
                else:
                    scan_errors.append(finding(path, getattr(error, "lineno", None) or 1, "parse-error",
                                               f"Cannot parse: {error}"))
            forms = None
        file_rows = []
        for line, name in sorted(issues):
            rule = RULES[name]
            level = rule.level
            prefix = "advisory: " if level == "advisory" else ""
            for message in messages.get((line, name), (rule.message,)):
                file_rows.append(finding(path, line, name, prefix + message, level))
        if quality is not None:
            file_rows.extend(quality.scan(path, tests, comments, issues))
        allows = suppression_notes(path, comments, file_rows)
        if quality is not None:
            quality_allows[str(path)] = dict(allows)
        if quality is not None and parser is None and path.suffix in ECMASCRIPT_LANGUAGES:
            file_rows = [row for row in file_rows if row["rule"] in RULE_NAMES]
        apply_suppressions(file_rows, allows)
        if select is None:
            rows.extend(file_rows)
        elif file_rows:
            if selected is None:
                selected = select(path, tests)
            # A skip option can sit after the callback, outside the span that selects a test by its body.
            registered = (select(path, forms.with_registrations(tests))
                          if forms is not None and quality is not None
                          and any(row["rule"] == "skip-no-reason" for row in file_rows)
                          else selected)
            for row in file_rows:
                owner = next((test for test in (registered if row["rule"] == "skip-no-reason" else selected)
                              if test.line == row["line"] or test.start <= row["line"] <= test.end), None)
                if owner is not None:
                    rows.append(row)
                    if owners is not None:
                        owners[row["path"], row["line"]] = owner

    if python_errors:
        results = python_syntax_results([source for _, source, _ in python_errors])
        if results is None:
            scan_errors.append(finding(python_errors[0][0], 1, "parse-error",
                                       "advisory: newer-syntax check unavailable.", "advisory"))
        for index, (path, _, error) in enumerate(python_errors):
            verdict = results[index] if results is not None else [error.lineno or 1, error.msg]
            if verdict is None:
                scan_errors.append(finding(path, error.lineno or 1, "parse-error",
                                           f"advisory: Assertion scan skipped: {error}", "advisory"))
            else:
                scan_errors.append(finding(path, verdict[0], "parse-error", f"Cannot parse: {verdict[1]}"))

    if quality is not None:
        for row, owner in quality.finish():
            apply_suppressions([row], quality_allows.get(row["path"], {}))
            rows.append(row)
            if owners is not None:
                owners[row["path"], row["line"]] = owner

    fatal_errors = [row for row in scan_errors if row["level"] != "advisory"
                    and Path(row["path"]).suffix not in {".kt", ".kts", ".java"}]
    if owners is not None and fatal_errors:
        error = fatal_errors[0]
        raise ValueError(f'{error["path"]}:{error["line"]}: {error["message"]}')
    findings, suppressed = [], []
    for row in sorted(rows + scan_errors, key=lambda row: (row["path"], row["line"], row["rule"])):
        row["fix"] = fix_for(row["rule"])
        (suppressed if "reason" in row else findings).append(row)
    return LintResult(findings, suppressed, quality.skipped if quality else [])


def different_callees(actual, expected):
    return (actual and expected and min(len(actual), len(expected)) == 1
            and actual.isdisjoint(expected)
            and len({path[:-1] for path in actual | expected}) == 1)


def inverse_codecs(first, second):
    if not first or not second or first[:-1] != second[:-1]:
        return False
    names = {first[-1], second[-1]}
    return (names in ({"encode", "decode"}, {"compress", "decompress"})
            or any(name.startswith("encode_") and "decode_" + name[7:] in names for name in names))


IMPORT_FIELDS = {"imports", "frameworks_detected"}
IMPORT_TOKEN = re.compile(r"\b(?:import|from|require|use|extern)\b")


def path_directories(segments):
    pieces = tuple(part for segment in segments for part in segment.replace("\\", "/").split("/") if part)
    return pieces[:-1] if pieces and pieces[-1].rpartition(".")[0] else pieces


def pins_path(directories, strings):
    named = [value.replace("\\", "/").split("/") for value in strings]
    return all(any(piece in parts for parts in named) for piece in directories)
