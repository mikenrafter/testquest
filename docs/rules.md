# Rules reference

`tq lint` checks Python, Rust, Dart, Kotlin and Java test files by default. The ast-grep engine also scans TypeScript, JavaScript and C. `tq witness` checks that conditional tests reach the case they claim to verify.

Rules have two levels:

- `error` (gating): causes `tq lint` or `tq witness` to exit with status 1.
- `advisory`: prints the finding prefixed with `advisory:` without causing a non-zero exit code on its own.

Run `tq rules` to list the rules and their levels. Each gating finding includes a `fix:` line. Run `tq rules RULE --lang py|rs|ts|dart|java` to get the full recipe, examples for your language, and shortcuts to reject in review.

## Suppressing a finding

Add a suppression comment on the flagged line or on a standalone comment line immediately above it. Use `#` in Python and `//` in Rust or TypeScript.

```python
# tq: allow no-assert verifies parse_port accepts a valid string without raising
def test_parse_port_accepts_valid_input():
    parse_port("8080")
```

```rust
// tq: allow self-compare checks that Clone preserves equality on independently cloned values
assert_eq!(a.clone(), a.clone());
```

For function-level rules such as `no-assert`, `no-crash`, and `guarded-assert`, `tq` reports the finding on the `def` or `fn` line, so place the comment on that line or the line directly above it. Use a supported lint rule and explain the exception in at least three words beyond the rule name. An invalid allow produces an `invalid-suppression` finding. `parse-error` cannot be suppressed.

An allow applies to one matching finding. It moves that row to `suppressed` in the JSON output, alongside the `findings` list. Each suppressed row includes its `reason`. Text output reports the count of suppressed rows. Only gating rows in `findings` affect the exit status.

## Gating rules

### `absence-no-control`

Flags a test that asserts a recorder, collector, or detector stayed empty (or writes to a mock or callback flag without reading it) when no check proves that the recorder can ever report a result.

**Why it can pass on broken code.** If the detector is wired to the wrong hook, never invoked, or silently disabled, the list stays empty and the test still passes.

Bad:

```python
def test_valid_config_reports_no_errors():
    errors = []
    validate({"port": "8080"}, errors)
    assert errors == []
```

Fix:

```python
def test_valid_config_reports_no_errors():
    errors = []
    validate({"port": "nope"}, errors)
    assert errors == ["port: not a number"]
    errors.clear()
    validate({"port": "8080"}, errors)
    assert errors == []
```

**Exemptions.** Exempt when the same test, or another test in the same scan calling the same detector, includes a positive observation showing that the recorder can fire. Suppress with `# tq: allow absence-no-control REASON` when an independent observation establishes that the recorder can fire.

### `removed-absence`

Flags a test whose every check says that a name, path or markup the change removed is gone. It runs with `tq lint --since BASE` and `tq slice check --base BASE`, and reads Python, TypeScript, JavaScript and Rust tests.

**Why it can pass on broken code.** Any implementation that lacks the old thing passes, including one that does nothing. The check says nothing about the replacement.

A literal counts as removed in one of two ways:

- **A path.** It names a path in the base revision that no longer exists, and its text, as a path or exactly as written, survives in no evidence file in the working tree. Deleting `plugins/beta` does not retire the name `beta` while `flags.py` still contains it.
- **Text.** It occurred in an evidence file at base and occurs in no evidence file in the working tree. On a clean working tree, a name still present at HEAD in an evidence file never flags.

Evidence is what proves a name is still in use, and it is the same on both sides:

- Tracked files count even when Git ignores them (a committed `dist/` file, or one matched by `.git/info/exclude`). Untracked ignored files, such as build output, never count. A file force-added to the index counts.
- Test files never count. These are files named `test_*.py`, `*_test.*`, `*_tests.*`, `conftest.py` or `tests.py` (Django); `*.test.*` and `*.spec.*` for JavaScript and TypeScript only, so `openapi.spec.yaml` is still evidence; anything under `fixtures/`, `testdata/`, `__fixtures__/` or `__tests__/`; Rust files under a `tests/` directory (Cargo integration tests); and the tests the scan selected.
- A base file that the change renames to a test name, even with edits, was never product evidence, while a renamed product file stays evidence. A new file at the old path does not change that.
- In a Rust file, items under a test-build `#[cfg(...)]` (`cfg(test)`, `all(test, ..)`, `any(test, ..)`, but not `not(test)`), items with a test attribute such as `#[test]`, and a file-wide inner `#![cfg(test)]` do not count. Product code in the same file still does.
- Changelog-style documents do not count: names starting with `CHANGELOG`, `NEWS`, `HISTORY` or `RELEASE` (any case, any directory) with no extension or `.md`, `.rst`, `.txt` or `.adoc`. Other Markdown counts, and so does product code such as `history.py` or `release.ts`. A document named `newsletter.md` is also skipped, which is a known miss.

A literal under four characters, a literal with a newline or a NUL byte, a name that never existed in the base revision, a check on an input ("an invalid packet writes nothing") and a test that also asserts a value the code computes are not flagged.

Bad:

```python
def test_classic_stylesheet_is_gone():
    assert not Path("assets/classic.css").exists()
```

Fix:

```python
def test_theme_uses_the_modern_stylesheet():
    assert render_theme("dark") == "<link href='assets/modern.css'>"
```

**Exemptions.** Exempt when the absence is the contract itself, such as a file that must not ship. Suppress with `# tq: allow removed-absence REASON`.

### `source-reading`

Flags a test that reads the text of a product source file, or parses it into a syntax tree, and asserts on what it finds. It reads Python (`Path(...).read_text()`, `open(...)`, `tokenize.open`, `io.open`, `inspect.getsource`, `ast.parse` of those), TypeScript and JavaScript (`readFileSync`, `readFile`, `ts.createSourceFile`, `ts.createProgram`, `findInFiles`) and Rust (`include_str!`, `include_bytes!`, `fs::read_to_string`, `fs::read`, also under `tokio::` and `async_std::`, and `syn::parse_file`) tests.

**Why it can pass on broken code.** A spelling in a file says nothing about whether the code runs. An implementation that contains the text but never executes it passes, and a correct rewrite that spells it differently fails.

A read counts when the path is a literal (or a constant of the same test) naming code or markup, such as `.py`, `.ts`, `.rs`, `.html`, `.css`, `.sql` or `.sh`, and an assertion uses the value that was read or a syntax tree built from it. A read the assertions never use does not flag. These do not flag: a file the test writes itself, a file under `fixtures/`, `testdata/` or `__fixtures__/`, data such as JSON, YAML, CSV, TXT or images, and a path the test cannot resolve, such as a parameter or a helper's return value. The one helper that is followed is a Rust function in test code of the same file (under a test `cfg` or a test attribute, or in a test file under the path rules above, judged from the repository root) whose body reads product source: a test that asserts on its result reads source. A product function that embeds a file with `include_str!` is behaviour, not a helper. A read at module scope or in `setUpClass` that a test asserts on is not followed. The finding sits on the test's header line, where `# tq: allow source-reading REASON` goes.

`tq` parses Rust, TypeScript, and JavaScript with ast-grep (`ast-grep-py`) and its Tree-sitter parsers.

Bad:

```python
def test_banner_spelling():
    assert "dashboard" in Path("renderer.py").read_text()
```

Fix:

```python
def test_banner_renders():
    assert render() == "dashboard"
```

**Relation to `removed-absence`.** A test that reads source to assert that a retired name is gone matches both rules, and `tq lint --since` reports both rows on the same line. Fixing the read (calling the code) usually removes both; each rule is suppressed on its own, so an allow for one does not hide the other.

**Exemptions.** Exempt when the source is the contract, such as a parity check between a hand-written SDK and its endpoints, or reflection over types. Suppress with `# tq: allow source-reading REASON` with a reason of at least three words, for example `# tq: allow source-reading SDK methods must match endpoint routes`.

### `const-truth`

Flags an assertion whose predicate always evaluates to true, such as `assert True`, `assert x == 1 or True`, or `assert!(true)`.

**Why it can pass on broken code.** The check cannot fail regardless of what the code under test returns.

Bad:

```python
def test_parse_port():
    result = parse_port("8080")
    assert result == 8080 or True
```

Fix:

```python
def test_parse_port():
    result = parse_port("8080")
    assert result == 8080
```

**Exemptions.** Suppress with `# tq: allow const-truth REASON` only when a deliberately trivial assertion checks test framework plumbing.

### `guarded-assert`

Flags a test where every assertion sits inside a conditional branch or loop that can execute zero times.

**Why it can pass on broken code.** If the production code returns an empty collection or takes the unasserted branch, every check is skipped and the test passes.

Bad:

```python
def test_positive_items():
    items = fetch_items()
    for item in items:
        assert item > 0
```

Fix:

```python
def test_positive_items():
    items = fetch_items()
    assert items
    for item in items:
        assert item > 0
```

**Exemptions.** Exempt when at least one assertion runs unconditionally, or when `tq` can prove the iterable is non-empty (such as a non-empty literal table). Suppress with `# tq: allow guarded-assert REASON` when another scanned test exercises the branch as a witness, or when zero matching items is explicitly a valid case.

### `no-assert`

Flags a test function that contains no assertion, failure helper, or expected-exception check verifying the outcome under test.

**Why it can pass on broken code.** Any wrong return value passes as long as the function does not crash.

Bad:

```python
def test_parse_port():
    parse_port("8080")
```

Fix:

```python
def test_parse_port():
    assert parse_port("8080") == 8080
```

**Exemptions.** Recognizes standard assertions, `pytest.raises` / `assertRaises`, `#[should_panic]`, helpers whose names start with `assert`, `check`, or `expect`, and exact helper names `raises` and `fail`. Suppress with `# tq: allow no-assert REASON` when successful execution is the stated check, such as passing output through a strict parser.

### `self-compare`

Flags an assertion that compares the same expression on both sides, such as `assert port == port` or `assert_eq!(x, x)`.

**Why it can pass on broken code.** Any returned value equals itself, so a broken implementation still passes.

Bad:

```python
def test_parse_port():
    port = parse_port("8080")
    assert port == port
```

Fix:

```python
def test_parse_port():
    port = parse_port("8080")
    assert port == 8080
```

**Exemptions.** Exempt when a Rust equality assertion compares a copy (`.clone()`, `.to_owned()`, `.to_vec()`, or `Clone::clone`) to its original, whether inline or through local bindings. `assert_eq!(value.clone(), value.clone())` still flags. Suppress with `# tq: allow self-compare REASON` when the stated property is reflexivity or repeatability and both operands are evaluated independently (for example, checking a `PartialEq` derive).

### `missing-why`

Flags a test born after the base supplied to `tq lint --since BASE` when it has no nonempty `why:` annotation. Applies to Python, Rust, Dart, Kotlin, Java, TypeScript and JavaScript, including untracked tests. Editing an older test does not make it new.

**Why it can pass on broken code.** A test with no stated contract can keep passing after its original purpose disappears.

Bad:

```python
def test_saved_revision():
    assert save_draft().revision == 37
```

Fix:

```python
# why: saving must retain the draft revision
def test_saved_revision():
    assert save_draft().revision == 37
```

**Exemptions.** Place the rationale in the comment block directly above the definition or decorators, a Python docstring, or the first body lines. Notes above a Dart `group` or a TypeScript or JavaScript `describe` cover the tests inside it. Put notes for `test.each` above the table. Suppress at the test definition with `tq: allow missing-why REASON` when a reviewer can verify the exception.

### `missing-catches`

Flags a surviving Python, Rust, Dart, Kotlin, Java, TypeScript or JavaScript test born in a commit whose last `Test-Phase:` trailer is `red` when its current annotations contain no nonempty `catches:` fault description.

Annotations begin with case-sensitive `catches:` at the start of a comment's text or a Python docstring line. Mid-sentence mentions do not count. `tq catches` reads the same annotations.

For Kotlin `.kt` unit tests, a note without an explicit patch selects deterministic
source faults from resolved production calls in the same module's `src/main`.
The `kotlin-source-v1` operators cover default returns, boolean swaps, comparison
boundaries, condition negation and dropped statement calls. Direct asserted calls
come first, then other direct calls and one-hop helpers. Ambiguous overloads and
unsupported source targets remain visible as gaps. Source faults measure the
named test's sensitivity; they do not verify the fault described in prose.
Each source fault must pass the selected module and variant's complete unit-test
source compilation before the named test runs. A rejected compilation stays in
the evidence and cannot be an assertion kill. Named replay retains fresh XML,
exactly-one-test attribution and written assertion-site checks. Source bytes
are restored after every candidate, including timeout and execution errors.
The initial candidate budget is four per test; `--candidate-budget` changes it.
`--test` selects exact named tests and may be repeated. Custom Gradle tasks
require an explicit `--compile-task` in the same module. Multiple notes on one
test share evidence, and the ledger counts each mutant once. Derived evidence
adds fields to the existing note row, including the operator version, source
and build fingerprints, targets, compile rejects and execution outcomes.
No-kill derived results remain informational until the candidate budget has
been validated. Failed clean baselines remain errors; derived baseline errors
precede explicit patch-survival exit status. Existing patches and inline pins
keep their replay, attribution and exit precedence rules.
Derived notes apply only to Gradle projects. With no command, they use the
module's Gradle default. An explicit command is never replaced; non-Gradle
commands remain inconclusive. A clean baseline gates only when one exact named
test failed or compiler diagnostics reject clean source. Missing tools or
tasks, unsupported options, ambiguous reports, skips and timeouts do not gate.
Compiler rejection counts require compiler diagnostics. Infrastructure failures
remain errors, and prevent a no-kill row from being green. Derived build outputs
stay in their own copy so later explicit replay starts clean. Unmatched `--test`
selectors produce a diagnostic row and exit status 3.

**Why it can pass on broken code.** A test may accept the plausible wrong implementation it was meant to reject.

Bad:

```python
def test_saved_revision():
    # why: saving must retain the draft revision
    assert save_draft().revision == 37
```

Fix:

```python
def test_saved_revision():
    # why: saving must retain the draft revision
    # catches: save returns a stale revision
    assert save_draft().revision == 37
```

**Exemptions.** Tests born in other phases are exempt, even when later edited in red. Repair the annotation at HEAD or suppress at the definition. Untracked tests are listed under `skipped` with reason `not committed`.

### `launch-budget`

Flags each unexplained Python, Rust, Dart, Kotlin, Java, TypeScript or JavaScript red-phase test after the twelfth surviving birth since the base. This is a count of test declarations across the selected history, not test executions or individual parameter values. Set a different positive cap with `--launch-budget N`. Births are ordered by first-parent commit order, then path and definition line. Parametrized tests and test declarations inside loops count once.

**Why it can pass on broken code.** Many similar tests can exhaust review time while leaving the hardest failure paths untested.

Bad, for a test beyond the cap:

```python
def test_partial_save():
    # why: saves partial input
    # catches: incomplete save is acknowledged
    assert save_partial().acknowledged is False
```

Fix:

```python
def test_partial_save():
    # why: exceeds the budget to cover the separate partial-commit risk
    # catches: incomplete save is acknowledged
    assert save_partial().acknowledged is False
```

**Exemptions.** Tests classified as `no-crash` or `source-reading` do not consume the cap, even if those findings are suppressed. Overflow rationale must contain `budget`, case-insensitively, in the why text. Other birth phases are exempt. Untracked tests are listed under `skipped` with reason `not committed`. Suppress at the overflow test's definition.

All three history rules run with `tq lint --since BASE`. Changed tests in other languages produce per-rule `skipped` records with `rule`, `path`, and `reason`; they are not treated as checked. Text output prints `inconclusive: RULE PATH: REASON` for each skipped check, collapsing unsupported languages into one line with a distinct file count. Exit status is 1 for findings, 3 for other inconclusive checks without findings, and 0 when clean or only unsupported languages were skipped. History follows first parents and skips merge commits.


## Advisory rules

### `no-crash`

Flags tests whose only stated check is that a call completes without throwing, panicking, crashing, or hanging. If an earlier bug made that input fail, describe the regression and let the failure reach the test runner. If the contract promises a value or side effect, observe it directly.

`tq lint --since <base>` counts `no-crash` rows in changed tests, including suppressed rows, and asks the reviewer to confirm each belongs. With `--json`, the same count appears at `summary.no_crash` when there are matching rows.

Python:

```python
def test_parse_port_does_not_raise():
    parse_port("8080")

def test_parse_port():
    assert parse_port("8080") == 8080
```

Rust:

```rust
#[test]
fn parse_port_does_not_panic() {
    parse_port("8080");
}

#[test]
fn parses_port() {
    assert_eq!(parse_port("8080"), 8080);
}
```

TypeScript:

```typescript
test("parsing a port does not throw", () => {
  expect(() => parsePort("8080")).not.toThrow();
});

test("parses a port", () => {
  expect(parsePort("8080")).toBe(8080);
});
```

Dart:

```dart
test('parsing a port does not throw', () {
  expect(() => parsePort('8080'), returnsNormally);
});

test('parses a port', () {
  expect(parsePort('8080'), 8080);
});
```

### `micro-snapshot`

**Advisory, ast-grep engine.** Reports the first group of three or more positive
literal substring checks on one output. Reassignment, separate branches and
calls separated by an intervening action can establish separate observations.
Recognized collection membership, diagnostics and source scans are excluded.
Whole equality, a golden or a snapshot covers the output it compares.

A short diff or hook response can qualify when a negative check also describes
the complete output. A joined Python report can qualify with two substring
checks and a count over the same lines. In Rust, a fragment can qualify when it
already occurs in fixture text written to the file the test later reads.

**Rework.** Compare the complete text to one golden reviewed by a person when
the whole text is the contract. When only a property matters, assert it over
every output. Keep a single substring check for one fact that must survive
rewording.

### `nondistinguishing-literal`

Flags fixtures or assertions whose literal inputs cannot distinguish a right implementation from a common wrong one. Examples include palindromic inputs in order or encoding tests, repeated positional arguments that hide swapped parameters, neutral operands (`0`, `1`, `-1`, empty collections) held fixed across calls, and loose bounds when exact values are known.

**Why it can pass on broken code.** A reversed bit order passes on a palindrome (`b"abba"`), swapped arguments pass when both arguments have the same value, and an ignored offset passes when the offset is `0`.

Bad:

```python
def test_encode_order():
    assert encode_order(b"abba") == b"abba"
```

Fix:

```python
def test_encode_order():
    assert encode_order(b"abcd") == b"dcba"
```

**Exemptions.** Exempt when a sibling call in the same test varies the repeated pair, when duplicate values are keyword arguments rather than positional ones, or when the value is a boolean, `None`, or a `--flag` string. Suppress with `# tq: allow nondistinguishing-literal REASON` when the test explains why the symmetric or fixed input is needed (such as equal weights, a zero-write case, or isolating another parameter).

### `self-derived-expected`

Flags an equality check whose expected value comes from production code or its rendered output. The TypeScript check follows a rendered value through local bindings and helpers. A literal or fixture value pinned elsewhere in the same test can supply an independent expected value. A same-test inequality on the captured value can establish that another render produces different output. A loose bound on a rendered number still leaves that number under the application's control.

**Why it can pass on broken code.** If the shared helper has a bug, both sides of the assertion produce the same wrong value and the test passes.

Bad:

```python
from billing import apply_tax, total_cents

def test_total_cents():
    assert total_cents(1000, 0.08) == apply_tax(1000, 0.08)
```

Fix:

```python
from billing import total_cents

def test_total_cents():
    assert total_cents(1000, 0.08) == 1080
```

**Exemptions.** Exempt when the test checks repeatability, a before-and-after observation, inverse codecs (such as `encode` / `decode` or `compress` / `decompress`), or a declared relation between different inputs or entry points. Suppress with `# tq: allow self-derived-expected REASON` when the relation is intentional and not recognized automatically.

### `implementation-selector`

The ast-grep engine flags a TypeScript or JavaScript assertion that relies on a CSS class or class-only selector. Product code that reads the class back, recognized state classes, and nearby role, label, text, or value checks on the same element can establish a contract. For a visible status, use `expect(screen.getByRole("status")).toHaveTextContent("Active")` to pin the text.

Use an allow note when the CSS class itself is a contract, such as a class exposed to consumers of a component library.

### `unawaited-navigation`

The ast-grep engine flags a TypeScript or JavaScript assertion that reads `location.hash` or `history.state` after a click whose handler resolves to native `history.back()` or `history.go()`. The check follows local and imported functions in the scanned tree. Native history traversal can finish after the event handler returns.

Wait for the destination screen, wait for `popstate`, or retry the history assertion with `await waitFor(() => expect(location.hash).toBe("#/home"))`.

### `swallowed-assertion`

The ast-grep engine flags a final assertion or `fail()` in a try block if its failure can be caught and the handler neither throws nor fails. It checks Java and Kotlin handlers for `AssertionError`, `Error` or `Throwable`, Python handlers for `AssertionError`, `Exception` or bare `except`, and TypeScript and JavaScript handlers with no catch binding.

Move the assertion outside the try block so the runner sees its failure. When testing an expected exception, put only the operation under test in the framework's exception assertion.

### `misordered-expected`

The ast-grep engine flags a recognized expected-first equality assertion when the expected slot holds a product result and the actual slot holds a literal. Reversed operands can make a failure report identify the observed output as the intended value.

Pass the literal as the expected value and the observed result as the actual value. Use named arguments where the framework supports them.

### `let-form-unchecked`

The ast-grep engine reports a Rust assertion whose condition starts with `let`, such as assert2's `assert!(let Some(x) = value())` or a chain with `&&`. `tq` does not read the let form. The assertion counts as a check, but nothing says that its condition is complete or that it compiles, so the advisory reads `assert2 let-form not checked`.

Run the compiler on the test. Rework the check into a plain `assert!` or `assert_eq!` when `tq` should read its operands.

**Known gap.** If a let-form assertion sits inside a block passed to another macro, such as `assert_eq!`, `vec!`, or a helper macro, `tq` may report the advisory on the wrong line or omit it. The assertion still counts as a check.

### `real-time`

Flags a test that sleeps for real time, or whose check reads the system clock. Sleeps count when the duration is a positive literal: `time.sleep(0.1)`, `asyncio.sleep`, `Future.delayed`, `Thread.sleep`, `thread::sleep`, `tokio::time::sleep`, C `sleep` and `usleep`, Kotlin `delay`, and `setTimeout(callback, 10)`.

A clock reading counts when a check contains it, or contains a variable assigned directly from it. The readings are `time.time`, `time.monotonic`, `time.perf_counter`, `datetime.now`, `datetime.utcnow`, `DateTime.now`, `Stopwatch`, `Date.now`, `new Date()`, `performance.now`, `SystemTime::now`, `Instant::now`, `Instant.now`, `LocalDateTime.now`, `System.currentTimeMillis`, `System.nanoTime`, and C `time`.

**Why it can pass on broken code.** A bound loose enough for a slow machine also accepts a slow or skipped step, and a sleep long enough today hides a race until the machine is busy.

Bad:

```python
def test_session_expires():
    session = open_session(ttl=0.01)
    time.sleep(0.02)
    assert session.state == "expired"
```

Fix:

```python
def test_session_expires():
    clock = FakeClock(start=100)
    session = open_session(ttl=30, clock=clock)
    clock.advance(31)
    assert session.state == "expired"
```

**Exemptions.** Exempt when the test runs under a fake that covers what it uses:

- Sleeps are covered by `fakeAsync`, `useFakeTimers`, and `testWidgets` without `runAsync`. `runTest` and `runBlockingTest` cover Kotlin `delay`; `tokio::time::pause` and `#[tokio::test(start_paused = true)]` cover Tokio sleeps. These async clocks do not cover blocking sleeps such as `Thread.sleep` or `std::thread::sleep`.
- Readings are covered by `freeze_time`, `time_machine.travel`, and `useFakeTimers`. Dart's `withClock` controls `clock.now()`, which this rule does not read; it does not replace `DateTime.now()`.
- A fake set up for the enclosing suite counts for its tests: `beforeEach`, `setUp`, an autouse fixture, a class decorator, or an activated fake directly in the `describe` block or file. Python file-level setup recognizes `freeze_time(...).start()`; constructing an unstarted freezer or importing a fake library does not count.

**Limits.** Tracking a clock reading stops when its variable is written or deleted, including `n += 1`. It does not merge conditional paths, so a write inside an `if` can hide a reading that still reaches a check on another path. Rust timer imports are recognized by spelling; a local function or variable that shadows an imported Tokio timer is not resolved and can hide a blocking sleep.

A reading passed to the code under test, as in `row = make(now)`, is an input. An exact comparison between that result (or its field) and the reading is exempt; logging the reading, an inequality, or comparing it to an unrelated result is not. A variable duration such as `time.sleep(DELAY)`, a clock value returned by a helper, an injected `clock.now()`, and a `sleep` method on another object are not read. Suppress with `# tq: allow real-time REASON` when the real timer or clock is the contract under test.

### `skip-no-reason`

Flags a skipped test that does not say why.

| Language | Reported | Accepted |
| --- | --- | --- |
| Python | `@skip`, `@unittest.skip()`, `@pytest.mark.skip`, `skipif`, `skipIf` or `xfail` without a reason, `pytest.skip()`, `self.skipTest('')`, `raise SkipTest` | `@pytest.mark.skip(reason="needs the adapter")` |
| Rust | `#[ignore]`, `#[ignore = ""]`, `#[cfg_attr(miri, ignore)]` | `#[ignore = "needs the adapter"]` |
| TypeScript, JavaScript | `test.skip("title", ...)`, `it.skip`, `describe.skip`, `it.skip.each`, `xit`, `{ skip: true }` in a test's options | `{ skip: "needs the adapter" }`, Playwright's `test.skip(condition, "reason")` |
| Dart | `skip: true`, `skip: ''`, `@Skip()` | `skip: 'needs the adapter'` |
| Java, Kotlin | `@Disabled`, `@Ignore`, `@Ignore("")` | `@Disabled("needs the adapter")` |

**Why it can pass on broken code.** A skipped test is green whatever the code does, and without a reason nobody can tell when it should run again.

Bad:

```python
@pytest.mark.skip
def test_port():
    assert read_port() == 8080
```

Fix:

```python
@pytest.mark.skip(reason="needs the USB serial adapter")
def test_port():
    assert read_port() == 8080
```

**Exemptions.** Only a call that declares a test counts, so an iterator's `it.skip(1)` and an unrelated `{ skip: true }` option are exempt. A reason held in a variable is accepted unread. `test.todo` is exempt because its title says what is missing. A titled `test.skip` has no place for a reason, so record it at the site with `// tq: allow skip-no-reason REASON`. With `--since`, a skip on a whole suite or class is reported only when its line falls inside a changed test. C has no skip form that `tq` reads.

### `type-only-assert`

Flags a test whose every check only shows that a value exists, has some type, or is not empty. Examples are `isinstance`, `hasattr`, `is not None`, `len(rows) > 0`, `assertIsNotNone`, `toBeDefined`, `isNotNull`, `isA<T>()`, `is_some()`, `assertNotNull`, and `!= NULL`. Conditions joined with `and` or `&&` count only when every part is one of these.

**Why it can pass on broken code.** Every wrong value of the same shape passes.

Bad:

```python
def test_port():
    assert read_port() is not None
```

Fix:

```python
def test_port():
    assert read_port() == 8080
```

**Exemptions.** One check on a value, an error, or a call (`pytest.raises`, `toThrow`, `verify`) clears the test. A helper named like a check, such as `assert_allclose` or `expectPort`, also clears it, because `tq` does not read what it checks. Python `assert ready()` is exempt because `ready()` may return the boolean under test. Suppress with `# tq: allow type-only-assert REASON` when the choice of type is the behavior under test.

## Witness and diagnostic rules

### `missing-witness`

Reported by `tq witness` (not `tq lint`). Flags a conditional or guarded test that neither measures coverage itself nor names another scanned test with a `# reaches: TEST_NAME` (or `// reaches: TEST_NAME`) comment proving that the condition is reached.

**Why it can pass on broken code.** Without a witness or coverage measurement, a conditional check can stay dormant while the suite stays green.

Bad:

```python
def test_nonzero_items():
    items = fetch_items()
    for item in items:
        assert item > 0
```

Fix:

```python
def test_nonzero_items():
    assert fetch_items() == [3, 7]
```

The expected result checks that the call returned items and pins which items it returned.

**Exemptions.** Exempt when the test measures coverage itself or names a different scanned test in a `reaches:` comment.

### `invalid-suppression`

Flags a `# tq: allow` (or `// tq: allow`) comment that names an unknown rule or lacks a reason of at least three words beyond the rule name.

**Fix.** Name a supported lint rule and explain why the exception is valid.

### `parse-error`

Flags a source file that `tq` could not parse or decode as UTF-8. JVM grammar errors remain gating diagnostics with an inconclusive message, even if the parser recovered some tests.

Test-source files importing io.kotest.core.spec or inheriting a repository class from such a file give one named "not supported yet" result; main source sets keep their existing verdicts, including test findings; configuration-only imports and matcher-only annotated tests keep their usual checks.

**Fix.** Repair the syntax or file encoding before scanning. This diagnostic cannot be suppressed.

## Rust assertion failures in slice replay

Rust replay uses the existing libtest text classifier by default. Opt in to
the Cargo JSON path with `TQ_RUST_CARGO_JSON=1` in the environment or at the
front of a direct command.

```sh
tq slice check 3 --after-green --base BASE \
  --cmd 'env TQ_RUST_CARGO_JSON=1 cargo test --locked -p demo --test smoke {test} -- --include-ignored'
```

Select one Cargo package and one libtest target. tq asks Cargo to build with
JSON output and launch the exact test with pretty libtest output. It checks
the named test, result counts and exit status. An assertion kill requires a
panic at the exact location of a written standard assertion in test code.
A missing or ambiguous record produces a Cargo JSON error.

A shell wrapper can opt in after its setup by invoking tq's Cargo adapter.
Pass `--selector NAME` when the wrapper maps tq's selector to a full libtest
name. The adapter sends its result through the channel supplied by tq.

```sh
exec "$TQ_RUST_CARGO_PYTHON" -I "$TQ_RUST_CARGO_TQ" _rust-cargo-adapter \
  --selector "$name" cargo test --quiet --locked --test smoke -- \
  "$name" --exact --include-ignored
```

A wrapper that syncs into a shared staging directory must hold its workspace
lock from sync until the adapter exits. The workspace must match the replay
input, including tests and fixtures. tq owns its Cargo build directories and
keys reuse by source bytes and build context. An existing nonempty directory
passed via `--target-dir` has no tq provenance. Source paths outside the
snapshot and compiler-remapped locations without a mapping are unsupported.

With libtest capture, tq reads the selected failure block. With
`--nocapture`, `--no-capture` or `RUST_TEST_NOCAPTURE`, it reads panic
headers from stderr. The parser assumes ordinary test output. A payload or
log that prints a complete native-form header for the selected thread at a
qualifying assertion site can be indistinguishable from a real panic header.
A panic that resumes through `resume_unwind` can bypass the hook and leave an
earlier caught panic as the last visible header. tq declines visible hook
changes and hookless paths in the selected test. A helper can conceal such a
path. A harness that reports a trusted terminal panic event with its
location can remove both ambiguities.

tq resolves a subset of Rust macro bindings. Bare standard assertions and
verified `std` or `core` paths can earn credit. Unresolved bindings, including
shadows whose configuration tq cannot settle, remain errors. A doctest or
non-libtest harness needs equivalent build and test evidence.

Cargo's dependency list must contain the requested file, and the selected
libtest name must match one written test in that file. An outer wrapper
timeout cancels the adapter, which stops and reaps Cargo before releasing
the workspace and build leases. tq reuses a build only after its replay
completes, and deletes other builds at the next replay or when the Runner
exits. If three or more old builds cannot be deleted, each new replay
fails with an error that names the cache directory. tq keeps at most two
completed builds. When it holds two, a replay that needs a new build
deletes the older one first, even if the new build then fails.

Known limits of the source and binding checks:

- A local dependency can read a file outside the workspace with `include!`.
  A same-size edit that preserves the file's timestamp can leave Cargo
  reusing a stale dependency.
- A file shared by the product and test targets through `include!` and
  `#[path]` can look test-only to the written module walk.
- Local bindings named with raw identifiers such as `r#assert` and `r#std`
  can shadow standard assertions without being detected.

Additional cases reproduced in `r2-repros/native.py`:

- S4. Conditional declarations and `cfg_attr` can credit a test to the wrong file, while inline-module `#[path]` and raw module names can lose credit.
- S5. An assertion caught by a test can earn credit when `ExitCode::FAILURE` or a custom `Termination` implementation causes the failure.
- S5b. A unit return type alias with an `Error: ` assertion message, or a unit test with the message `note: test did not panic`, can lose assertion credit.
- S8. Two modules that load the same file can have different macro bindings, and a crate-level macro export can shadow a standard assertion. Either can cause false assertion credit.
- S9. A product assertion in a shared file can earn credit when the product reaches the file through an inline module's `#[path]` or a workspace path dependency.

For Kotlin and Java, the outermost `src/<set>` segment is module-relative: the nearest build file establishes the module boundary, including fixture projects under `src/test/resources`. Under Amper, `src/` and `src@*/` are main roots except Maven-like `src/<set>/{kotlin,java}` layouts; `test/` and `test@*/` are test roots.

A Kotest file containing a syntax error receives the generic syntax diagnostic instead of the named unsupported-style row.
