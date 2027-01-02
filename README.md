# testquest

`tq` finds weak tests, replays the fault each test says it catches, and keeps a ledger of what the suite catches over time. History quality checks cover Python, Rust, Dart, Kotlin, Java, TypeScript and JavaScript.

> Early. The rules were tuned on one corpus of 13 repositories. `tq log` does not yet record test runs, escaped bugs, or cost. Python fault replay defaults to `python3 -m unittest`; JVM pins and derived Kotlin notes use Gradle.

## Why

A green suite can hide tests that check nothing. A test may omit assertions, or hide its only check inside a branch or empty loop. It may compare a value with itself, compute the expected value with the helper it tests, or use a palindrome that passes even when byte order is reversed. Each one passes on broken code, so the bug ships with a green build. `tq` flags these patterns, and `tq catches` proves a test fails when you break the code it names.

Rule accuracy was measured on 13 Python and Rust repositories frozen on 2026-11-26. A model judge labelled every hit from every tuning round (1,003 in all) as real, intended, or false. The table shows the final rules. Strict accuracy is real hits divided by all hits, so intended hits count against the rule.

| Rule | Hits | Real | Strict accuracy | Seen blind by a model |
| --- | ---: | ---: | ---: | ---: |
| `guarded-assert` | 80 | 71 | 88.8% | 8/10 |
| `nondistinguishing-literal` | 54 | 28 | 51.9% | 1/10 |
| `no-assert` | 50 | 21 | 42.0% | 9/10 |
| `absence-no-control` | 15 | 5 | 33.3% | 0/3 |
| `self-derived-expected` | 24 | 8 | 33.3% | 1/4 |
| `self-compare` | 7 | 1 | 14.3% | 0/1 |

`const-truth` had 0 hits on that corpus. Each rule had to reach 15% strict accuracy. `self-compare` measured 14.3%, under the 15% bar: the corpus held one real case, and six hits were deliberate `Clone` or `PartialEq` checks. It stays gating because a self-comparison means the test cannot fail. Mark derive checks with `# tq: allow self-compare REASON`.

A separate blind test on 2026-11-26 showed a model 78 shuffled tests (38 real hits, 40 unflagged tests from the same files) with source and no `tq` hint. It caught most tests with no check or a skippable one, missed most subtler defects, and flagged 2 of 40 clean tests.

## Install

With Nix:

```sh
nix run github:mikenrafter/testquest -- lint tests/ # scan tests/
```

Flake input:

```nix
{
  inputs.testquest.url = "github:mikenrafter/testquest";
  # package: inputs.testquest.packages.<system>.tq
}
```

For quick local builds on x86_64 Linux, `nix develop` and `nix build .#tq-dev` compile the Python binding with [Ohm](https://github.com/astral-experiments/ohm), a Rust fork whose README warns that its optimizations "may be unsound". Install or ship only `tq`, which uses the normal Rust compiler.

Without Nix, use Python 3.11.4 or later, `git`, and `ast-grep-py`.

```sh
git clone https://github.com/mikenrafter/testquest.git
python3 -m venv testquest/.venv
testquest/.venv/bin/python -m pip install ast-grep-py
alias tq="\"$PWD/testquest/.venv/bin/python\" -I \"$PWD/testquest/tq\""
tq --help
```

Without `ast-grep-py`, Python-only repositories still work under the default engine, while Rust analysis fails: `tq lint` and `tq witness` report gating errors, and `tq catches`, `tq risk`, `tq log lint`, `tq log record`, and `tq log kill` stop with an error. Commands run with `--engine ast-grep`, as well as `tq slice check`, `tq mutants check`, and `tq revert-check`, require `ast-grep-py` at startup.

## Usage

| Command | What it does |
| --- | --- |
| `tq lint [--since REF] [paths ...]` | Scan supported tests for weak checks and fixtures |
| `tq witness paths ...` | Find conditional checks without a witness test or coverage check |
| `tq rules` | Print every rule, its level, and when suppression is allowed |
| `tq catches [--repo PATH] [--worktree] [--cmd CMD]` | Apply each `# catches:` or `// catches:` fault patch to a temporary copy of `HEAD` (`--worktree`: working tree) and run its test. TypeScript and JavaScript tests run with the project's vitest unless `--cmd` names another runner |
| `tq mutants check [--since BASE] [--cmd CMD]` | Replay pinned faults and record whether their named tests catch them |
| `tq slice check N [--feature NAME] --base BASE --cmd CMD [--after-green]` | Gate changed tests on lint, test notes, and assertion failures or mutant kills |
| `tq revert-check TEST (--mutant ID \| --revert COMMIT) --cmd CMD` | Verify one test fails with a fault and passes with HEAD restored |
| `tq risk [--repo PATH] [--html FILE] [--budget N]` | Rank source files by churn, fixes, importers, and test references |
| `tq props [family \| --search TEXT]` | Look up cited test properties in `props/` |
| `tq log <subcommand>` | Record test history, lint rows, verdicts, and fault kills; print a report |

`lint`, `witness`, `catches`, `risk`, `props`, `log lint`, and `log report` accept `--json`.

The slice commands require `ast-grep-py`. [Slice checks and pinned mutants](docs/slices.md)

### Replay part of a repository

To replay the notes in a Gradle module and keep each verdict as it arrives, run

```sh
tq catches --path model --jsonl --cmd './gradlew :model:test --tests {test}' > verdicts.jsonl
```

Repeat `--path` to select more files or directories relative to the repository
root. This limits note discovery. The build still sees the whole snapshot.
`--jsonl` writes a `fault` event for each derived fault and a `note` event for
each completed note. If you interrupt the run, you can read the completed lines.

Start with the default `--jobs 1`. Each parallel worker needs its own build
copy. Extra Gradle daemons and repeated builds can make `--jobs 3` slower
on small modules. With multiple workers, events arrive in completion order.
Use `--json` for a single array in the usual serial order after replay finishes.

### TypeScript and JavaScript tests

For TypeScript and JavaScript, `tq lint --since` checks `why:`, `catches:`
and the launch budget. Add `--engine ast-grep` for the full set of rules.
Put notes just above `test`, `it` or `test.each`, or inside the callback.
Notes above `describe` apply to all tests in that group.

For replay, add `[patch: PATH]` to the end of a `// catches:` note. Install
Vitest in the project first. `tq catches` copies the repository's
`node_modules` into each temporary test directory and runs the named test
in its file. tq checks Vitest's JSON report on both copies. At least one
case must run, and every case that ran must point to the test that owns the
note. A missing location or a second matching test means no verdict.

With `--cmd`, pass `{test}` to the runner's regular expression filter.
It matches the entire title, including group names. tq escapes literal
characters and expands table placeholders. Use `{file}` for the test's
repository-relative path, as in `--cmd 'node_modules/.bin/vitest run {file} -t {test}'`.
tq checks for other matching titles in every file the command can select.
For example, `total %s` can also match `total with tax`. If tq cannot read
or parse another selected TypeScript or JavaScript file, it gives no verdict.
Without `{file}`, that check covers the whole repository.

Both modes need a literal title. A `${...}` substitution or a run that
skips every test gives no verdict.

### C tests

Install `ast-grep-py` in the Python environment that runs `tq`, then use
`tq lint --engine ast-grep` on `.c` and `.h` files. The scanner treats
`test_*` and `main` function definitions as tests. It recognizes direct
calls to `assert`, `REQUIRE`, `CHECK`, and `ASSERT_*` as checks of their
first argument. Add exact macro names with `TQ_C_ASSERT_MACROS` (comma or
whitespace separated), for example:

```sh
TQ_C_ASSERT_MACROS=VERIFY,EXPECT tq lint --engine ast-grep --since HEAD
```

Lint checks for always-true assertions, missing positive controls for
absence checks, and tests that can skip all their checks. It analyzes source
without preprocessing or following calls into helper functions. A dispatcher
with no direct checks can use `// tq: allow no-assert runner dispatches named tests`.

For fault replay, put `// catches: DESCRIPTION [patch: PATH]` just above or
inside the test function (a single-line block comment works too). Commit
the patch with the test, or stage both and use `--worktree`. Supply separate
build and run commands; both accept `{test}`, the C function name. For a
standalone `main` test:

```sh
tq catches --engine ast-grep \
  --build-cmd 'cc -std=c11 test_calibration.c calibration.c -o calibration-test' \
  --cmd './calibration-test'
```

The build must leave assertions enabled (don't define `NDEBUG` when using
`assert.h`). The baseline must build and exit zero. A successfully built
mutant that exits nonzero or terminates with `SIGABRT` counts as caught; a
build failure, launch failure, timeout, or other signal does not. Run the
test executable directly, or use a runner that reserves nonzero exits for
test failures. C replay is supported by `tq catches`, not the slice runner.

### Kotlin and Java tests

The default scanner checks JUnit 4, JUnit 5 and `kotlin.test` tests in `.kt`,
`.kts` and `.java` files for weak checks and fixtures.
Test-source files importing io.kotest.core.spec or inheriting a repository class from such a file give one named "not supported yet" result; main source sets keep their existing verdicts, including test findings; configuration-only imports and matcher-only annotated tests keep their usual checks.
With `--since`, it also checks changed tests for `missing-why`, `missing-catches`
and `launch-budget`. Put `// why:` and `// catches:` above the first annotation
or registration, in a KDoc block above it, or inside the test body.

Tests the scanner cannot inventory produce a gating `parse-error` that names
the declaration. Unreadable test syntax also gates. Unreadable production files
under `src/main` or another main source set, without test imports, produce an
advisory finding.

`tq catches --json` lists those notes. Kotlin `.kt` descriptions without a
`[patch: PATH]` select bounded source faults with the versioned `kotlin-source-v1`
operator set. Direct asserted calls precede other calls and one-hop helpers;
ambiguous or unsupported targets are reported. Candidates replace returns with
typed defaults, flip booleans, change comparison boundaries, negate conditions,
or remove statement calls. Exact source bytes and changes determine their IDs.
This measures sensitivity to generated faults; the note's prose relationship
remains unverified. Java and Kotlin script notes without patches remain
`unreplayable`. An unreadable file needed for a note or pin produces a
named `inconclusive` row while readable files still return their rows. These
rows gate with exit status 3 unless another result requires status 1 or 2.
Production files unrelated to any replay are omitted. JVM patches and inline
`// tq-mutant` pins run the named
test through Gradle. For `app/src/test/kotlin/example/ValueTest.kt`, the default
command is:

```sh
./gradlew :app:testDebugUnitTest --no-daemon --max-workers=2 --tests example.ValueTest.value
```

Use `TQ_GRADLE_TASK=:app:test` for a different task, or pass a direct Gradle
command with `--cmd './gradlew :app:test --tests {test}'`. Each invocation
gets 600 seconds by default. In a shared build, each generated test task
gets its own 600 seconds. Set `TQ_GRADLE_TIMEOUT` to change this limit.

#### JVM fault sets

`tq catches` compiles compatible Kotlin and Java edits together per Gradle
test task. Before running tests, it compares the compiler output with the
shared clean build. It compares class names, nesting, enclosing methods,
superclasses and interfaces. It checks member names and descriptors,
access flags, generic signatures, annotations and each `invokedynamic`
bootstrap method and its arguments, including repeated call sites.

If a guard changes the inventory or the compiler reports an error in a
guarded file, the edits in that file get separate source builds. The
remaining guards get one retry. If the retry fails or tq cannot identify
the affected files, all remaining edits get separate builds.
`guarded_compiles` counts attempts for the batch, excluding the clean build
and separate source builds.

The inventory does not compare method bodies, line tables or Kotlin
metadata, including source line mappings. Multi-line replacements can
shift later line numbers. Classpath scanners can see the extra `TqFlags`
class for each guarded file. If `--compile-task` omits guarded sources,
every batch reports an inventory mismatch.

Each selected test runs alone with every fault off.
The control must pass before any fault earns credit. Each execution starts
a fresh test JVM and writes its own JUnit XML.

```sh
tq catches --path model --cmd './gradlew :model:test --tests {test}' --fault-sets pairs --json
```

- `single` runs each fault alone. This is the default.
- `pairs` also runs each pair of faults in the same file against the tests
  that selected either fault.
- `all` also runs every selected test with all compatible faults on.
- `source` builds each edit separately. Use it for a custom Gradle test
  task with extra actions that the generated test tasks cannot reproduce.

Each generated test task writes an empty file, a comma-separated list of
fault IDs or `all` before it starts. Child JVMs read the same file.
The generated code reads it once per class loader and stores a boolean
per fault. When an edit replaces an entire expression, edits inside that
expression have no effect while the replacement is active.

Each `fault_sets` entry reports the active IDs, the test, its outcome and
`failed_tests`. Derived notes store these entries under `derived`.
Single faults run before combinations and are the only results that count
in the ledger. If a test worker exits or times out, its set is `crashed`.
Sets that never started are `not-run`. tq uses Gradle's `--continue` to
run later tasks after a failure. If the batch cannot confirm a single
fault, tq replays it from source. If it cannot confirm a control, tq runs
that control and its single faults from source. Completed results for
other tests still count.

Constants, static initializers, edits in Kotlin inline functions and edits
that could change smart casts or type inference may need their own builds.
The single-fault result gives the reason in `fallback`. To make the edit
switchable, change one expression inside a method and preserve its type.
Separate builds stay out of combinations.

#### Separate source builds

Explicit patches and pins force tasks to rerun with the build cache disabled.
Derived source replays compile the selected unit-test source set first.
The task is `:app:compileDebugUnitTestSources` for Android debug or
`:app:testClasses` for a JVM `:app:test` task. Other Android variants keep
their module and variant.

For derived faults, `tq` compiles the unmodified source once per Gradle
compile command in each run. When the only placeholder is the value of
`--tests`, compatible controls share a clean test run with one `--tests`
filter per selector. The controls can share JVM state. The batch must pass
and report each requested method exactly once, with no skips or extra cases.
Otherwise `tq` retries each control separately. A template that uses
`{test}` elsewhere also runs its controls individually.

A passing batch lets replay start. Before crediting an assertion failure
or crash, `tq` runs that selector alone on the clean build
and reuses its result for the rest of the run. This catches tests that
depend on state left by a sibling in the batch. If the isolated control
fails, the note reports a baseline error and the ledger excludes the
selector. Missing or ambiguous evidence remains inconclusive.
`derived.baseline.isolated` records whether the control ran alone.

Each edit runs in a separate copy from the controls. One Gradle invocation
requests the compile task followed by the named test. With an explicit
`--compile-task` or Gradle's `--continue`, `tq` runs the compile task
separately so it can stop before an independent test task. Each test run
clears the old JUnit XML reports. A combined invocation must identify a
failed compiler task in the selected module and a source diagnostic before
`tq` can reuse a rejection.

If the compiler rejects an edit, `tq` skips the test for that edit. Other
selectors with the same edit ID and compile command reuse the rejection.
Their JSON records `reused_compile: true`. Each selector still runs against
every edit that compiles. Build infrastructure errors are never cached.
Start a new run if you change dependencies or toolchains.

`--candidate-budget N` bounds derived candidates per test (initial default: 4).
Use repeatable `--test example.ValueTest.value` selectors to replay only those
tests' notes. An unmatched selector produces a named inconclusive row and exit
status 3. A custom unit-test task requires `--compile-task :app:compileContractSources`;
the compile task must belong to the selected module.

Derived JSON keeps one row per note and adds `strategy: derived-source-v1`,
`note_relation: unverified`, and a `derived` object containing the source and
build fingerprints, selected targets, baseline, counts and exact candidate
outcomes. Several notes on one test share that object.

- `red` means a compiled fault failed at the named test's written assertion.
- `caught-crash` means the named test crashed through the changed line.
  The JSON counts `crash_kills` and `assertion_kills` separately. If different
  edits trigger both kinds of failure, the note is `red`.
- `green` means at least one fault ran, every executed fault survived, and
  no source, build or test error left a result unresolved.
- `inconclusive` means no fault was caught and either none ran or some
  evidence is missing. For example, if one edit survives and another cannot
  be applied because its source bytes changed, the note is `inconclusive`.

Compiler rejections alone do not count as errors or catches. Derived `green`
and `inconclusive` rows add no failing exit status.
A clean baseline is an error only when exactly the named test failed, or
compilation failed with compiler diagnostics. Missing wrappers or tasks,
unsupported Gradle options, ambiguous or skipped JUnit results and timeouts
remain informational inconclusive results. Derived baseline errors take
precedence over surviving explicit patches; existing explicit replay exit
precedence stays unchanged. `tq log kill` records assertion catches and
survivors once per derived mutant per run. Crash catches appear in replay
reports only.

For a crash to count, the same stack must show the named test and the
edited file and line. TestQuest resolves a Kotlin frame by package, class
or file facade, and source filename. If two paths fit, or an inline call
moves the frame to a different line, the crash stays inconclusive. A timeout
needs a thread dump in the named test's JUnit failure. A runner timeout
without that evidence reports `timeout, no frame on the changed line`.

An assertion catch requires a written assertion in the named test. Kotlin `runTest`
continuation frames count when their owner names the selected method and their
file and line identify its written assertion. For explicit patches and pins,
compilation failures, skipped tests, missing reports, product crashes and
assertions in product code produce errors. Derived replay retains compiler
rejects separately and reports uncertain no-kill results as inconclusive.
Daemon failures, signals, lock timeouts and dependency failures are build errors,
not compiler rejects; a no-kill row with any such error stays inconclusive.
Standard `module/src/...` layouts and
`module/build/test-results/TASK/TEST-*.xml` reports are supported. Custom build
directories, parameterized or dynamic display names, indirect assertion sites
and arbitrary wrappers can remain inconclusive. The replay copies restore
mutated source even when verification fails; the original checkout is never
mutated. Derived build outputs use a separate copy, so explicit patches keep
their clean input tree. A read-only target remains inconclusive without losing
other note rows; a failed restoration after writing still aborts the command.

`tq log kill` records JVM kills too. JVM inline pins use the Gradle default when
`--cmd` names another language's runner, including the default Python command.
A direct Gradle `--cmd` overrides it. Patch-based replay still uses the supplied
command. Derived Kotlin notes require a Gradle project. They use the module default
only when no command was supplied; an explicit `--cmd` is preserved, and a
non-Gradle command produces an informational inconclusive row.

#### Handoff traces (diagnosis only)

Credit for task handoffs is off by default. When a Kotlin fault crashes without
the changed line on its stack, `tq` runs the test again with a Java agent that
records where tasks were handed off. The result stays `inconclusive`, and the
reason says what the trace found, so that you can check it by hand:

    trace: the awaited task was never queued (missing-handoff, not credited)

The trace cannot prove that the wait caused the crash. An exception object that
the code reuses can carry the mark of an earlier wait, and a path through an
exception handler can reach the same throw without the empty wait. Either one
would make an unrelated crash look caught.

The trace reports one of three findings:

- `submitted-at-edit`: the changed line is on the stack that submitted the
  awaited task, or on the stack that submitted one of its parents.
- `ran-at-edit`: the awaited task itself ran the changed line.
- `missing-handoff`: in the clean run, the code that the fault replaced queued
  the awaited work, and the faulty run never queued it. `tq` also traces the
  clean test for this, once for all its faults.

The agent covers `Thread.start`, `Executor.execute`, `ExecutorService.submit`,
`ScheduledExecutorService.schedule`, the `CompletableFuture` async calls and
coroutine dispatch. It follows waits in `Future.get`, `CompletableFuture.join`,
`BlockingQueue.poll` and `take`. Without a finding, the reason says where the
changed line ran and which check failed. For a guarded fault, `tq` first checks
the stack in that fault's own test report. If the stack shows the changed
line, no rebuild is needed. Otherwise, `tq` builds the edit separately for
the trace. Tracing needs Java 17 or later and a JDK that still contains
`jdk.internal.org.objectweb.asm`.

`--experimental-handoff-credit` labels these rows
`caught-crash-handoff (experimental)`. The isolated clean run must still pass.
Experimental rows count in no kill total, and the ledger never records them.

### Replay inside Boat

Run `tq` and Gradle in the same sandbox. The direct command lets `tq`
compile its edited copy and read the JUnit XML from that copy.
Use a sandbox created with `--no-env` and a clean Git checkout of the app.
The example assumes Reverb in `~/rv`, TestQuest in `~/testquest`, JDK 21,
an Android SDK in `~/sdk`, and a populated Gradle cache in `~/.gradle`.
Run these commands inside the sandbox.

```sh
export JAVA_HOME=/usr/lib/jvm/java-21-openjdk-amd64
export ANDROID_HOME="$HOME/sdk" ANDROID_SDK_ROOT="$HOME/sdk"
export PATH="$JAVA_HOME/bin:$PATH"
uv venv ~/tqenv
uv pip install --python ~/tqenv/bin/python ast-grep-py
. ~/tqenv/bin/activate
cd ~/rv
timeout -k 3s 590s ~/testquest/tq catches --path capture --jsonl \
  --test app.reverb.sources.HolderRecoveryTest.retriesTheRefusedHandleBeforeTheWriterCanUseIt \
  --cmd './gradlew --offline --max-workers=4 --console=plain :capture:testDebugUnitTest --tests {test}'
```

Repeat `--test` to select more methods. Use `--path build-logic` with
`:build-logic:test` for the build checks. JUnit can print an injected
parameter as `method(File)`. Keep the selector as `package.Class.method`.
TestQuest checks the parameter type against the Kotlin declaration.

The planner reads literal `main` source directories in `build.gradle.kts`
and can omit one Kotlin or Java glob from a Gradle source check. Tests that
name a component and its `AndroidManifest.xml` can exercise a missing
component, a changed export flag or a missing process attribute. For delivery
callbacks, edits can lose a send, drop retry bookkeeping or suppress a refusal.

### Replay a Python script without a file extension

With the default unittest command or `--cmd 'python3 -m pytest {test}'`,
`tq catches --path scripts` follows
`proof = runpy.run_path(str(Path(__file__).with_name("proof")))` when
the sibling script starts with a Python shebang. A literal lookup such as
`proof["check"]` in the test or a helper method selects the function.
TestQuest changes comparisons or skips branches. Each edit runs in a fresh
copy with one selected test. TestQuest reads the Python traceback to match
the script's full path and edited line. A failure during setup or teardown
earns no credit.

### Walk-through

Lint tests changed since `HEAD`:

```sh
tq lint --since HEAD # check tests touched in the working tree
```

```text
tests/test_codec.py:9 guarded-assert Every check is conditional and the test can skip them all.
```

Fix the guarded assertion, then write a fault patch (a unified diff relative to the repository root) breaking `codec.py` (`value.to_bytes(2, "big")`) and name it in a `# catches:` comment above the test:

```python
    # catches: byte order swapped to little-endian [patch: patches/swap-endian.patch]
    def test_encode_order(self):
        self.assertEqual(encode_u16(0x1234), b"\x12\x34")
```

Save the fault patch, commit with a `Test-Phase:` trailer, and replay the fault on `HEAD`:

```sh
mkdir -p patches
sed 's/"big"/"little"/' codec.py > /tmp/codec.py
diff -u codec.py /tmp/codec.py --label a/codec.py --label b/codec.py > patches/swap-endian.patch
git add -A && git commit -m "Add byte-order test" -m "Test-Phase: red"
tq lint --since HEAD~1 # confirm the changed test is clean
tq catches             # replay the fault patch on HEAD
```

```text
tests/test_codec.py:9 red tests.test_codec.CodecTest.test_encode_order byte order swapped to little-endian
...
FAILED (failures=1)
```

Record history and fault kills in the ledger, `.tq/ledger.jsonl` in the main worktree, then report. A config file can move it or add a global ledger across repositories ([docs/ledger.md](docs/ledger.md)).

```sh
tq log record --since HEAD~1 # record born, changed, and died tests
tq log kill                  # replay fault patches and log kills
tq log report                # print survival, precision, and kills
```

```text
Phase              Born  Died  Survived
red                   1     0         1

Rule  Version  Real  Intended  False  Unjudged  Strict  Loose

Kills  Unique  Test
    1       1  tests/test_codec.py::CodecTest::test_encode_order

Deletion candidates
```

See [docs/ledger.md](docs/ledger.md) for the ledger format and `tq log` subcommands.

## Rules

Gating rules (`error`) exit 1; advisory rules (`advisory`) print without failing the command.

| Rule | Level | What it flags |
| --- | --- | --- |
| `absence-no-control` | error | Absence check with no proof the detector can fire |
| `const-truth` | error | Assertion predicate that is always true |
| `guarded-assert` | error | Every check is conditional and can be skipped |
| `no-assert` | error | Test has no check verifying the outcome |
| `removed-absence` | error | Every check asserts that something the change removed is gone (with `--since` or `slice check`) |
| `self-compare` | error | Assertion compares the same expression on both sides |
| `source-reading` | error | Test reads product source text or syntax and asserts on it instead of running the code |
| `nondistinguishing-literal` | advisory | Fixture or assertion can let broken code pass |
| `real-time` | advisory | Test sleeps for real time, or a check reads the system clock |
| `self-derived-expected` | advisory | Expected value reuses production code under test |
| `skip-no-reason` | advisory | Skipped test does not say why |
| `type-only-assert` | advisory | Every check only shows existence, type, or a non-empty value |

`tq` also reports `missing-witness` (`tq witness`), `invalid-suppression`, and `parse-error`. See [docs/rules.md](docs/rules.md) for examples, exemptions, and `# tq: allow RULE REASON`.

## Limits

- Language coverage varies by rule. JVM history quality checks and direct Gradle replay are supported as described above.
- Static checks can miss dynamic assertions behind indirect calls and can flag intended patterns until suppressed with `# tq: allow`.
- Tuned on one corpus (13 repositories, frozen 2026-11-26, model-judged). `self-compare` is below the 15% bar (one real case), `const-truth` had no hits so its accuracy is unmeasured, and the blind perception samples for `absence-no-control` (3), `self-compare` (1), and `self-derived-expected` (4) are small.
- `real-time`, `skip-no-reason`, and `type-only-assert` were sampled separately, on 1,164 test files from a Dart app and a Python tool repository. In small model-judged samples of their first version, 1 of 10 `type-only-assert` findings and 6 of 10 `real-time` findings called for a change, so `type-only-assert` is below the 15% bar. `skip-no-reason` had no hits there, so its accuracy is unmeasured. All three stay advisory.
- `tq log` does not yet record `run`, `escape`, or `cost` events.
- `tq catches` and `tq log` require a `git` repository.

## For agents and contributors

```sh
python3 -I -m unittest discover -s tests # run all unit tests
```

| Path | Contents |
| --- | --- |
| `tq` | Executable entry point |
| `tq_rules/` | CLI, parsers, rules, witness, fault replay, risk ranking, ledger |
| `props/` | Cited test properties for `tq props` |
| `tests/` | Unit tests and fixtures |
| `docs/` | [docs/rules.md](docs/rules.md) and [docs/ledger.md](docs/ledger.md) |

## Credits

Built on Dan Luu's [study of how coding agents test](https://danluu.com/agentic-testing/) and [notes on software testing](https://danluu.com/testing/), which documented the failure modes (including palindromic inputs hiding reversed bit order) behind these rules.

`real-time`, `skip-no-reason`, and `type-only-assert` draw on the MIT-licensed [agent-skills test-slop rules](https://github.com/AsyrafHussin/agent-skills/tree/32be4a4af7dffd7d72fca365578d44a0d6b4e5f5/skills/test-slop). The implementation and wording here are independent.

## License

MIT; see LICENSE.
