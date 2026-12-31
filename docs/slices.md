# Slice checks and pinned mutants

A pinned mutant is a named change that reintroduces a plausible bug. A slice
check verifies the tests changed since a base commit. Run it first with the
bug present, then again after the fix to prove the tests catch the pinned
mutants.

Each command reads committed `HEAD` in detached scratch worktrees. Install
`ast-grep-py` in the Python environment that runs `tq`. For Dart, set
`TQ_DART_GRAMMAR` to the tree-sitter Dart grammar library.

## Pin a fault

Put the header and swap directly above the code to replace:

```python
def window(items, n):
    # tq-mutant M-012 boundary assumes=A-07 killed-by=test_window.WindowTest.test_last_item_kept
    # | return items[:n - 1]
    return items[:n]
```

Use `//` for Rust, Go, JavaScript, TypeScript, Dart, Kotlin, and Java. Each
`| ` line supplies one replacement line. tq adds the first replaced line's
indentation to the swap. Keep any extra indentation after `| `. The swap
replaces the same number of lines by default. Set `replaces=N` in the header
for a different count. Separate multiple `killed-by` test names with commas.

In the test or its leading comment, name the pin:

```python
# catches: M-012
# reaches: when n equals the input size, then the window includes the final item
def test_last_item_kept(self):
    self.assertEqual(window(["a", "b"], 2), ["a", "b"])
```

For sidecars, commit `.tq/config` with `mutants = sidecar` and a JSON file
under `.tq/mutants/` per mutant:

```json
{
  "id": "M-012",
  "file": "window.py",
  "anchor": "return items[:n]",
  "swap": "return items[:n - 1]",
  "assumes": "A-07",
  "flip": "boundary",
  "killed_by": ["test_window.WindowTest.test_last_item_kept"]
}
```

A sidecar anchor must match one whole-line span after removing the first
line's indentation. Use newline escapes for a multiline anchor or swap.
The swap uses indentation relative to the first replaced line. An empty
sidecar swap deletes the anchor.

## Run the checks

```sh
tq slice check 1 --feature windows --base BASE --cmd 'python3 -m unittest {test}'
tq slice check 1 --feature windows --base BASE --cmd 'python3 -m unittest {test}' --after-green
tq mutants check --since BASE
tq revert-check test_window.py::WindowTest::test_last_item_kept --mutant M-012 --cmd 'python3 -m unittest {test}'
```

- `slice check` runs the ast-grep lint gate and checks the notes on changed
  tests. A `catches:` note can cite a planned ID before the implementation
  exists. Conditional tests need a `reaches:` note. The red run requires
  every selected test to fail on an assertion. The green run checks that
  each cited pin exists and that its named tests catch it. Each pin
  introduced or changed in the slice must have a citation from a slice test.
- `mutants check` replays each pin in isolation. When given `--since`, it
  selects pins whose definition or replacement span changed since the
  specified commit. It uses unittest by default. `killed` requires every
  named test to pass at HEAD and fail on an assertion with the swap.
  `survived` means the runs failed to prove a kill. `anchor-missing` means the
  replacement span is missing or ambiguous. `unparseable` means the swapped
  code has a syntax error. An inline pin is `stale` when a first-parent
  commit changed its replacement lines and left the block identical.
- `revert-check` tests one mutant or applies `git revert --no-commit` to
  `--revert COMMIT` in a scratch worktree. It runs the restored test in a
  fresh copy of HEAD. It compares the live worktree's porcelain status,
  HEAD, index entries, and all tracked and untracked file hashes between
  runs and at the end, including ignored files. It stops on a difference and
  prints the changed paths. A failed check prints the retained scratch path.
  A successful check removes its scratch worktrees.

Use a `--cmd` with `{test}` and configure the runner to select that one test.
tq splits the command into arguments and substitutes the name without a
shell. Test references can use `path::qualified_name`, the runner name, or
an unambiguous short name. Wrappers should preserve the runner's output and
exit status. Commands run with your permissions. The worktree comparison
detects changes present at a comparison point.

| Runner | Value substituted for `{test}` | Evidence read |
| --- | --- | --- |
| unittest | Dotted test name | Failure and error reports, and the run summary |
| pytest | `path::Class::test` or `path::test` | Assertion and collection, setup, and teardown reports |
| Rust libtest | `module::test` | Assertion panic and test-result summaries |
| Node test, Jest, Vitest | Anchored regular expression for the full title, with literal characters escaped | Assertion diagnostics and test totals |
| Dart package:test | Test name | Expected and actual values, load errors, and expanded summary |
| JUnit | `package.Class.method` for Java and the test or method name for Kotlin | Assertion exceptions, build errors, and test totals |

For TypeScript and JavaScript, add `{file}` to scope the command to the
test's repository-relative path. Without it, tq checks for matching titles
across the repository. See [TypeScript and JavaScript tests](../README.md#typescript-and-javascript-tests).

A successful process with zero tests or missing runner evidence fails the check.
For Java fault patches, put a `// catches: DESCRIPTION [patch: PATH]` comment
inside the test method and run `tq catches --engine ast-grep` with a test
command. Nested Java classes use the JVM name `Outer$Inner`. Gradle accepts
the selector as `--tests {test}`. Configure its
test logging to include full exceptions and emit a summary such as
`1 test completed` on success. For JUnit Platform Console, a wrapper can convert
the last dot in the selector to `#` for `--select-method`. If the wrapper needs
to compile the Java sources first, pass the compiler command in
`--build-cmd`. Each source copy builds and runs independently.

For a custom assertion message, keep the runner's assertion marker in the
output so tq can distinguish it from another error.

## Read the results

Slice checks append a `gate` event with a pass or fail outcome and reasons
to `slices/<feature>/NN.jsonl`. The feature defaults to the main worktree's
directory name. A pass also appends `gate-ok` for a watcher.

Pinned replays append `mutant` events and revert-check appends a `kill`
event to the configured test ledger. Revert-check writes the ledger after
comparing live worktree contents. [Test ledger reference](ledger.md)

Both `slice check` and `mutants check` accept `--json`. The JSON output and
ledger events include each pin's `classification` and `flip_disagreement`.
The `file` and `line` fields point to the replacement span when tq can locate it.

A `reaches:` note takes either form.

- `reaches: when X, then Y` states the condition and effect in its own words.
  tq ignores case and punctuation and compares whole words when it checks
  for a copied test name or identical condition and effect.
- `reaches: <test name>` names another test in the repository at the slice
  commit. Use its exact `it()` or `test()` title, function name, or runner
  selector. Use a repository-relative `file::name` selector for ambiguous
  names or titles shaped like `when X, then Y`. tq rejects unknown names
  and references to the enclosing test, including normalized variants of
  its name.

A swap is `trivial` if it only removes whole statements or JSX elements,
forces a JSX branch off, or empties a body. Empty bodies include an empty
block, Python `pass`, and a body reduced to `return`, `return null`,
`return undefined`, or Python `return None`. A body or statement run that
reduces to effect-free statements is also trivial. These include empty
statements, stand-alone names and scalar literals, member reads, and
`void` applied to those expressions. tq treats member reads as effect-free
even when a getter can run code. A simple `_ = value` in Python, Rust, or
Go, or `let _ = value` in Rust, counts as a discard when evaluating
`value` is effect-free. Python still binds the name `_`. A call in a
discard or a `void` operand keeps the swap non-trivial.

tq compares syntax trees when the source language has a parser. A sidecar for a source language
without a parser uses a narrower check for deletion of simple, standalone
call lines. The test runner still checks whether the swap is killed.
`non-trivial` means the swap falls outside the trivial patterns.
`unknown` means tq could not classify the swap, such as a stale or missing
replacement span.

A trivial swap fails the gate if its declared flip is `boundary`,
`condition`, `constant`, `constant-result`, `off-by-one`, `order`,
`swapped-operands`, `wrong-constant`, or `wrong-fallback`. tq records the
disagreement alongside the replay outcome. A green slice needs at least
one non-trivial swap. When the tests kill every pin, the gate records
`all N killed, K trivial` in `advisories` regardless of the gate outcome.
