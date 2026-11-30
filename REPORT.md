# C support for testquest

`tq lint --engine ast-grep` now scans `.c` and `.h` using ast-grep's built-in
`c` grammar. It discovers `test_*` and `main` definitions, not prototypes or
arbitrarily named helpers. It recognizes `assert`, `REQUIRE`, `CHECK` and
`ASSERT_*`; `TQ_C_ASSERT_MACROS` adds exact names. See [C tests in the README](README.md#c-tests)
for the build/run invocation and comment conventions.

## Rule coverage

| Rule | C behavior |
| --- | --- |
| `absence-no-control` | Checks absence idioms such as `!recorded()`, `count == 0`, and `item == NULL`. A positive assertion must cover the same detector, including its arguments, on every modeled exit path in that test. |
| `const-truth` | Flags true literals, supported constant comparisons and Boolean combinations, and same-identifier equality. It does not equate two calls just because they look alike. |
| `guarded-assert` | Reports tests that can skip all checks, including through optional branches, short-circuiting, possibly empty loops, early returns and unreachable code. An exhaustive pair of branches or a guaranteed first loop trip can supply the check. |
| `no-assert` | Flags discovered test functions without a recognized assertion. |
| Shared diagnostics | C supplies syntax errors and comments to the existing parse-error, suppression and witness machinery. `tq witness --engine ast-grep` can report `missing-witness` for guarded C tests. |

`swallowed-assertion` does not apply: C has no try/catch. The supported
reflexive assertion case is reported as `const-truth` instead of emitting
a second `self-compare` finding. `misordered-expected` does not apply to
single-predicate assertions; there are no positional expected/actual slots.
`implementation-selector` and `unawaited-navigation` are web-specific.
`micro-snapshot`, `no-crash`, `nondistinguishing-literal` and
`self-derived-expected` can have analogues in C, but no C-specific detection
for them was added. Pinned mutants and the single-test slice runner were not
extended to C.

The lint pass is syntactic: it does not expand macros, resolve detector aliases
or types, or follow calls into helpers. Preprocessor branches and jump targets
are handled conservatively. Same-identifier equality assumes ordinary
non-volatile, non-NaN values; use a reasoned suppression if equality is
deliberately checking that assumption.

## Replay

`tq catches --engine ast-grep` uses separate user-supplied `--build-cmd` and
`--cmd` commands for C. It builds in fresh baseline and patched copies,
requires the baseline to pass, and does not count compilation failure as
evidence. Both commands accept `{test}`.

| Named fault | Observed |
| --- | --- |
| Wrong calibration | Caught: the real assertion aborted. |
| Compiler rejects the mutant | Not caught: the mutant failed to build; no test ran. |
| Hollow calibration | Not caught: the same wrong calibration left `assert(1)` green. |
| Hardware check fails | Caught: the executable returned 7. |

## Verification

- Baseline at `50a6b2e`: 416 tests, green with 18 Dart skips (no configured
  grammar) and five inherited expected failures for callable/assertion aliases
  in Java, Kotlin, Python, Rust, and TypeScript.
- Before implementation, the risk cases targeted misidentified assertion nodes,
  another detector's positive control (or one behind a branch), confusing a
  conditional check with a skipped path, and confusing compiler failure with
  runtime evidence. All five new tests failed against the pre-C baseline,
  including when rerun with the final fixtures and expectations.
- Independent flow check: compiled an instrumented C program with 140 generated
  two-statement bodies and ran each with all four Boolean input pairs. The 83
  functions with at least one zero-check execution matched the CLI findings
  exactly.
- Final full suite: 421 tests, green with the same 18 skips and five expected
  failures. All five C tests ran, including the compiler-backed replay.
- `tq lint --engine ast-grep --since HEAD tests/test_tq_ast_grep_c.py tests/fixtures/tq/c`
  passed. Direct lint on those paths passed too. The 19 suppressions mark
  deliberate weak fixture cases, the hollow replay control, the status-only
  check, and the runner dispatcher. There were no unsuppressed findings.
- Ran `tq catches` separately on the calibration fixture and observed the four
  outcomes above. Its exit was 1 because the hollow test left a fault green.
