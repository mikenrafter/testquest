"""Regression fixtures for recorder controls and comparisons through aliases."""
from rust_golden import load_golden
from test_tq import TqCase


class GatingRules(TqCase):
    def check_rows(self, filename, source, rule):
        path = self.write(filename, source)
        expected = [i for i, line in enumerate(path.read_text().splitlines(), 1)
                    if line.endswith("flag here")]
        actual = [line for _, line, code, _ in self.findings("lint", path.name) if code == rule]
        self.assertEqual(actual, expected)

    def test_python_recorder_controls(self):
        # WHY: only a positive check on the same callback slot proves it can record.
        # catches: keeping controlled absences or accepting unrelated positive checks
        self.check_rows("test_recorders.py", """
            def test_writes_on_acceptance():
                rejected = []
                unrelated = []
                subscribe(rejected.append, accepted=False)
                report(unrelated.append)
                assert unrelated == ["message"]
                assert not rejected  # flag here

            def test_producer_with_control():
                rejected = []
                accepted = []
                subscribe(rejected.append, accepted=False)
                subscribe(accepted.append, accepted=True)
                assert accepted == ["message"]
                assert not rejected

            def test_direct_write_is_not_producer_evidence():
                rejected = []
                accepted = []
                accepted.append("message")
                subscribe(accepted.append, accepted=True)
                subscribe(rejected.append, accepted=False)
                assert accepted == ["message"]
                assert not rejected  # flag here

            def test_literal_cases():
                failures = []
                for raw, want in [("one", 1), ("two", 2)]:
                    if parse(raw) != want:
                        failures.append(raw)
                assert failures == []

            def test_detector():
                failures = []
                for bug in detect_all():
                    failures.append(bug)
                assert failures == []  # flag here
            """, "absence-no-control")

    def test_rust_recorder_controls(self):
        # WHY: a fresh vector can serve as a control when the same producer fills it.
        # catches: ignoring nonempty iterator checks or confusing different producer methods
        self.check_rows("checks.rs", """
            #[test]
            fn controlled() {
                let mut accepted = Vec::new();
                let mut rejected = Vec::new();
                server.send(&mut accepted, true);
                assert!(accepted.iter().any(|msg| msg.valid()));
                server.send(&mut rejected, false);
                assert!(rejected.is_empty());
            }

            #[test]
            fn unrelated() {
                let mut accepted = Vec::new();
                let mut rejected = Vec::new();
                server.send(&mut accepted, true);
                assert_eq!(accepted.len(), 2);
                another.send(&mut rejected, false);
                assert!(rejected.is_empty()); // flag here
            }

            #[test]
            fn literal_cases() {
                let mut failures = Vec::new();
                for (raw, want) in [("one", 1), ("two", 2)] {
                    if parse(raw) != want {
                        failures.push(raw);
                    }
                }
                assert!(failures.is_empty());
            }

            #[test]
            fn detector() {
                let mut failures = Vec::new();
                for bug in detect_all() {
                    failures.push(bug);
                }
                assert!(failures.is_empty()); // flag here
            }
            """, "absence-no-control")

    def test_python_unobserved_callbacks(self):
        # WHY: a test can pass without checking a callback flag or count.
        # catches: restricting write-only recorders to lists or ignoring a read
        self.check_rows("test_callbacks.py", """
            def test_unread_flag():
                called = False
                def forward():
                    nonlocal called
                    called = True  # flag here
                assert reject(forward)

            def test_unread_count():
                count = 0
                def forward():
                    nonlocal count
                    count += 1  # flag here
                assert reject(forward)

            def test_read_callback_count():
                count = 0
                def forward():
                    nonlocal count
                    count += 1
                accept(forward)
                assert count == 1

            def test_unread_list():
                called = []
                assert reject(lambda: called.append(True))  # flag here

            def test_local_flag():
                called = False
                def forward():
                    called = True
                    return called
                assert accept(forward)
            """, "absence-no-control")

    def test_rust_unobserved_callbacks(self):
        # WHY: a test can pass without checking writes through a closure or Cell.
        # catches: treating an assignment as a read or treating Cell::get as a write
        self.check_rows("checks.rs", """
            #[test]
            fn unread_flag() {
                let mut called = false;
                let result = reject(|| { called = true; }); // flag here
                assert!(result);
            }

            #[test]
            fn unread_cell() {
                let called = Cell::new(0);
                let result = reject(|| called.set(1)); // flag here
                assert!(result);
            }

            #[test]
            fn unread_cell_increment() {
                let count = std::cell::Cell::new(0);
                let result = reject(|| count.set(count.get() + 1)); // flag here
                assert!(result);
            }

            #[test]
            fn read_cell() {
                let called = Cell::new(false);
                accept(|| called.set(true));
                assert!(called.get());
            }

            #[test]
            fn unread_count() {
                let mut count = 0;
                let result = reject(|| { count += 1; }); // flag here
                assert!(result);
            }

            #[test]
            fn unread_vec() {
                let mut calls = vec![];
                assert!(reject(|| calls.push(true))); // flag here
            }

            #[test]
            fn ordinary_counter() {
                let mut count = 0;
                count += 1;
                assert!(reject());
            }
            """, "absence-no-control")

    def test_rust_callback_writes_need_an_outside_observation(self):
        self.check_rows("checks.rs", """
            #[test]
            fn unchecked_count() {
                let mut calls = 0usize;
                let response = dispatch(|bytes| { // flag here
                    calls += bytes;
                });
                assert!(response.accepted());
            }

            #[test]
            fn checked_log() {
                let log = RefCell::new(Vec::new());
                let response = dispatch(|bytes| {
                    log.borrow_mut().push(bytes);
                });
                assert!(response.accepted());
                assert_eq!(log.borrow().as_slice(), &[4]);
            }

            #[test]
            fn local_count() {
                let calls = 4usize;
                let response = dispatch(|mut calls| {
                    calls += 1;
                    calls
                });
                assert!(response.accepted());
            }
            """, "absence-no-control")

    def test_rust_callback_recorders_respect_closure_scope(self):
        self.check_rows("checks.rs", """
            #[test]
            fn sums_rows() {
                let rows = vec![vec![1, 2], vec![3, 4]];
                let sums: Vec<i32> = rows.iter().map(|row| {
                    let mut total = 0;
                    for &x in row {
                        total += x;
                    }
                    total
                }).collect();
                assert_eq!(sums, vec![3, 7]);
            }

            #[test]
            fn filters_with_local_flag() {
                let items = vec![1, 2, 3];
                let out: Vec<_> = items.into_iter().filter(|&x| {
                    let mut keep = false;
                    if x > 1 {
                        keep = true;
                    }
                    keep
                }).collect();
                assert_eq!(out, vec![2, 3]);
            }

            #[test]
            fn local_vec_in_closure() {
                let groups = vec![vec![1, 2]];
                let out: Vec<Vec<i32>> = groups.into_iter().map(|g| {
                    let mut acc = Vec::new();
                    for x in g {
                        acc.push(x * 2);
                    }
                    acc
                }).collect();
                assert_eq!(out, vec![vec![2, 4]]);
            }

            #[test]
            fn shadowed_param_zero() {
                let calls = 0usize;
                let response = dispatch(|mut calls| {
                    calls += 1;
                    calls
                });
                assert!(response.accepted());
            }

            #[test]
            fn unread_vec_multiline() {
                let mut calls = Vec::new();
                let ok = reject(|| { // flag here
                    calls.push(true);
                });
                assert!(ok);
            }
            """, "absence-no-control")

    def test_rust_nested_callbacks_respect_the_recorders_declaring_block(self):
        self.check_rows("nested.rs", """
            #[test]
            fn unchecked_scope_callback() {
                std::thread::scope(|scope| {
                    let mut calls = 0;
                    run(|| calls += 1); // flag here
                    assert!(scope.ok());
                });
            }

            #[test]
            fn observed_callback_result() {
                let counts: Vec<_> = rows.iter().map(|row| {
                    let mut calls = 0;
                    row.run(|| calls += 1);
                    calls
                }).collect();
                assert_eq!(counts, vec![1]);
            }

            #[test]
            fn observed_callback_local() {
                with_server(|server| {
                    let mut calls = 0;
                    server.run(|| calls += 1);
                    let observed = calls;
                    assert_eq!(observed, 1);
                });
            }

            #[test]
            fn async_is_not_a_callback() {
                with_server(|server| {
                    let mut calls = 0;
                    let work = async move { calls += 1; };
                    assert!(server.start(work));
                });
            }
            """, "absence-no-control")

    def test_rust_sibling_increment_is_not_a_read(self):
        # WHY: S6 (review round 3). A counter that callbacks only bump is never observed; another `+=` on it, in a
        #      second callback or in the block, writes it again and reads nothing. Rows are base 0cd97c3's regex
        #      reader (golden table r3/s6), so they survive a regenerated golden file.
        # catches: counting the left side of a compound assignment as a read (2d4277b reports only the `=` twin).
        self.check_rows("nested.rs", """
            #[test]
            fn two_callbacks_bump_one_counter() {
                with_fixture(|fixture| {
                    let mut seen = 0;
                    fixture.users().for_each(|_| seen += 1); // flag here
                    fixture.admins().for_each(|_| seen += 1);
                    assert!(fixture.ok());
                });
            }

            #[test]
            fn callback_and_block_bump_one_counter() {
                with_server(|server| {
                    let mut hits = 0;
                    server.on(|_| hits += 1); // flag here
                    hits += 1;
                    assert!(server.ok());
                });
            }

            #[test]
            fn two_callbacks_assign_one_flag() {
                with_fixture(|fixture| {
                    let mut state = 0;
                    fixture.users().for_each(|_| state = 1); // flag here
                    fixture.admins().for_each(|_| state = 2);
                    assert!(fixture.ok());
                });
            }
            """, "absence-no-control")

    def test_rust_check_inside_the_writing_callback_observes_the_recorder(self):
        # WHY: S7 (review round 3). An assertion inside the callback that writes the recorder observes it, wherever
        #      the recorder is declared; the top-level and closure-declared forms must agree. Base 0cd97c3's regex
        #      reader leaves all four clean (golden table r3/s7).
        # catches: the nested-recorder path ignoring every read inside the writing closure (2d4277b flags the two
        #          closure-declared forms while the top-level twins stay clean).
        self.check_rows("nested.rs", """
            #[test]
            fn nested_dedupe_check_in_callback() {
                with_db(|db| {
                    let mut seen = Vec::new();
                    db.each(|row| {
                        assert!(!seen.contains(&row.id));
                        seen.push(row.id);
                    });
                });
            }

            #[test]
            fn top_level_dedupe_check_in_callback() {
                let mut seen = Vec::new();
                db.each(|row| {
                    assert!(!seen.contains(&row.id));
                    seen.push(row.id);
                });
            }

            #[test]
            fn top_level_bound_check_in_callback() {
                let mut calls = 0;
                server.run(|| {
                    calls += 1;
                    assert!(calls <= 3);
                });
            }

            #[test]
            fn nested_bound_check_in_callback() {
                with_server(|server| {
                    let mut calls = 0;
                    server.run(|| {
                        calls += 1;
                        assert!(calls <= 3);
                    });
                });
            }
            """, "absence-no-control")

    def test_rust_read_outside_the_writing_callback_counts_without_a_check(self):
        # WHY: S8 (review round 3) and the decided wide read rule: a read anywhere outside the writing closure
        #      observes the recorder, whether or not it reaches an assertion macro. Base 0cd97c3's regex reader
        #      leaves all three clean (golden table r3/s8).
        # catches: requiring the read to sit inside an assertion (2d4277b flags the copy, the helper argument and
        #          the block's tail value).
        self.check_rows("observed.rs", """
            #[test]
            fn local_copy_is_asserted() {
                let mut calls = 0;
                run(|| calls += 1);
                let observed = calls;
                assert_eq!(observed, 1);
            }

            #[test]
            fn helper_asserts_on_the_log() {
                let mut log = Vec::new();
                run(|x| log.push(x));
                verify(&log);
            }

            #[test]
            fn block_returns_the_counter() {
                let total = {
                    let mut calls = 0;
                    run(|| calls += 1);
                    calls
                };
                assert_eq!(total, 1);
            }
            """, "absence-no-control")

    def test_rust_mutable_arguments_can_observe_callback_recorders(self):
        # WHY: a drain reads the old recorder contents, and an asserting helper checks them inside or outside a callback.
        # catches: treating mutable arguments as write-only or ignoring arguments to non-macro check helpers
        source = load_golden()["cases"]["p1/mut_ref"]["source"]
        self.check_rows("mut_ref.rs", source, "absence-no-control")

    def test_rust_macro_tokens_can_observe_callback_recorders(self):
        # WHY: Rust macro syntax can contain a recorder read even when the arguments cannot parse as expressions.
        # catches: dropping pattern guards, struct patterns, or imported JSON macro arguments
        source = load_golden()["cases"]["p1/macro_tokens"]["source"]
        self.check_rows("macro_tokens.rs", source, "absence-no-control")

    def test_rust_callback_state_is_read_in_another_statement(self):
        # WHY: a callback uses carried state even when nothing outside the callback reads it.
        # catches: requiring read-before-write or a specific assignment or recording form
        cases = load_golden()["cases"]
        self.check_rows("overwrite.rs", cases["p2/read-before-overwrite"]["source"], "absence-no-control")
        self.check_rows("accumulate.rs", cases["p2/read-before-update"]["source"], "absence-no-control")
        self.check_rows("read_after.rs", cases["p2/read-after-write"]["source"], "absence-no-control")
        self.check_rows("expression_level.rs", cases["p3/expression-level-state"]["source"], "absence-no-control")

    def test_rust_callback_writes_still_need_a_separate_read(self):
        # WHY: a write and a read implied by the same operation do not prove a recorder is observed.
        # catches: treating assignment RHS reads or consumed mutable arguments as separate statements
        source = load_golden()["cases"]["p2/bare-writes"]["source"]
        self.check_rows("bare_writes.rs", source, "absence-no-control")

    def test_python_self_compare(self):
        # WHY: aliases add no independent expected value, while deliberate repeat calls can.
        # catches: resolving distinct calls as aliases or ignoring rebinding and field writes
        self.check_rows("test_comparisons.py", """
            def test_alias_and_fields(self):
                actual = read()
                expected = actual
                alias = expected
                self.assertEqual(actual, alias)  # flag here
                self.assertEqual(actual, actual)  # flag here
                assert actual.name == actual.name  # flag here
                assert actual.name != actual.label

            def test_changes(self):
                actual = read()
                expected = actual
                actual = read()
                self.assertEqual(actual, expected)

            def test_field_changes():
                actual = read()
                expected = actual.name
                actual.name = "other"
                assert actual.name != expected

            def test_repeats_names():
                assert render("a") == render("a")

            def test_companion(self):
                assert render("a").name == render("a").name
                self.assertNotEqual(render("b").name, render("a").name)
                assert decode() == decode()
                assert decode() == ["x", "y"]
                assert parse("a") == parse("a")  # flag here
                assert parse("b") != parse("c")

            def test_comment():
                assert render("a") == render("a")  # Stable output.
                assert value == value  # Consistent result, flag here
            """, "self-compare")

    def test_rust_self_compare(self):
        # WHY: same-binding comparisons survive spelling changes but clones can diverge.
        # catches: flagging checked repeatability or equating a modified clone with its source
        self.check_rows("checks.rs", """
            #[test]
            fn aliases_and_fields() {
                let actual = read();
                let expected = actual.clone();
                let alias = expected;
                assert_eq!(alias, actual);
                assert!(actual.name == actual.name); // flag here
                assert_ne!(actual.name, actual.label);
            }

            #[test]
            fn changes() {
                let mut actual = read();
                let expected = actual.clone();
                actual.name = "other";
                assert_ne!(actual, expected);
                let mut names = load();
                let previous = names.clone();
                names.push("more");
                assert_ne!(previous, names);
                let mut frames = load();
                let snapshot = frames.clone();
                frames[0] = 10;
                assert_ne!(snapshot, frames);
            }

            #[test]
            fn stable_output() {
                assert_eq!(render(), render());
            }

            #[test]
            fn companion() {
                assert_eq!(render("a").name, render("a").name);
                assert_ne!(render("b").name, render("a").name);
                assert_eq!(decode(), decode());
                assert_eq!(decode(), ["x", "y"]);
                assert_eq!(parse("a"), parse("a")); // flag here
                assert_ne!(parse("b"), parse("c"));
            }

            #[test]
            fn comment() {
                assert_eq!(render(), render()); // Reproducible output.
                assert_eq!(value, value); // Identical value, flag here
            }
            """, "self-compare")

    def test_rust_clone_equality_uses_the_compared_values(self):
        # WHY: clone equality checks the copy operation only when one operand is a copy of the other.
        # catches: using the test name, overlooking swapped operands or bindings, or exempting two clones.
        path = self.write("checks.rs", """
            #[test]
            fn clone_equal() {
                let value = build();
                let alias = &value;
                assert_eq!(alias, &value);
            }

            #[test]
            fn direct() {
                let value = build();
                assert_eq!(value.clone(), value);
                assert_eq!(value, value.clone());
            }

            #[test]
            fn borrowed_snapshot() {
                let value = build();
                let snapshot = value.clone();
                let alias = &snapshot;
                assert!(alias == &value);
            }

            #[test]
            fn trait_call() {
                let value = build();
                let copy = Clone::clone(&value);
                assert!(value == copy);
            }

            #[test]
            fn clone_equality() {
                let value = build();
                assert_eq!(value.clone(), value.clone());
            }
            """)
        rows = self.findings("lint", path.name)
        self.assertEqual(
            [(line, rule) for _, line, rule, _ in rows if rule in {"self-compare", "self-derived-expected"}],
            [(5, "self-compare"), (33, "self-compare")],
        )
