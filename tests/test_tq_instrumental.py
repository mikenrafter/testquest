"""Classify temporary presentation observations without erasing behavioral checks."""

from datetime import date, timedelta
import importlib.util
import json
import os
import subprocess
import sys
import unittest

from test_tq import ROOT, TqCase


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py") and os.environ.get("TQ_DART_GRAMMAR"),
                     "Dart requires ast-grep-py and TQ_DART_GRAMMAR")
class InstrumentalTests(TqCase):
    def rows(self, source, name="test/screen_test.dart"):
        path = self.write(name, source)
        result = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", path, code=(0, 1)))
        return [(r["line"], r["rule"], r["level"]) for r in result["findings"]
                if r["rule"] in {"instrumental-candidate", "mis-categorized-test"}]

    def test_edge_copy_and_geometry_are_assertion_candidates(self):
        # WHY: Edge's locked-shop copy and top-right control positions pin a pilot presentation.
        # catches: deleting presentation detection [patch: tests/fixtures/tq/instrumental/without-candidates.patch]
        self.assertEqual(self.rows("""
            import 'package:flutter_test/flutter_test.dart';
            void main() {
              testWidgets('shop and controls', (t) async {
                await t.tap(find.text('Shop'));
                expect(find.text('Your tufts keep piling up until then.'), findsOneWidget);
                final close = t.getRect(find.byKey(const ValueKey('sunrise-preview-close')));
                expect(close.right, greaterThan(387));
                expect(wallet.balance, 12);
              });
            }
        """), [(5, "instrumental-candidate", "advisory"), (7, "instrumental-candidate", "advisory")])

    def test_literal_protocol_and_state_contracts_are_not_presentation(self):
        # WHY: literal oracles are necessary for serialization, numeric and behavioral contracts.
        # catches: classifying every literal, selector or widget test as instrumental [patch: tests/fixtures/tq/instrumental/every-literal.patch]
        self.assertEqual(self.rows("""
            import 'package:flutter_test/flutter_test.dart';
            void main() {
              testWidgets('contracts', (t) async {
                await t.tap(find.text('Save'));
                expect(encodeFrame(3), [0x03, 0x10, 0x7f]);
                expect(decodeFrame(frame).kind, 'history_end');
                expect(readiness(day), 62);
                expect(wallet.balance, 12);
                expect(settings.enabled, isTrue);
                expect(t.widget<IconButton>(find.byKey(const ValueKey('rewind'))).onPressed, isNull);
              });
            }
        """), [])

    def test_golden_is_candidate_but_keeps_other_quality_findings(self):
        # WHY: a golden classifies presentation but does not make a separate tautology valid.
        # catches: ignoring all quality rules for an instrumentally classified file [patch: tests/fixtures/tq/instrumental/erase-other-rules.patch]
        self.write("test/instrumental/goldens/screen.png", "fixture")
        path = self.write("test/instrumental/screen_test.dart", """
            // tq: instrumental · from: footer clipped · to: footer visible · golden: test/instrumental/goldens/screen.png
            import 'package:flutter_test/flutter_test.dart';
            void main() {
              testWidgets('footer', (t) async {
                await expectLater(find.byType(MaterialApp), matchesGoldenFile('goldens/screen.png'));
                expect(true, isTrue);
              });
            }
        """)
        rows = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", path, code=(1,)))["findings"]
        self.assertEqual([(r["line"], r["rule"]) for r in rows], [(6, "const-truth")])

    def test_designated_location_requires_owned_complete_marker(self):
        # WHY: an ignored directory, nearby prose or another test's marker cannot classify a test.
        # catches: accepting unmarked directory tests [patch: tests/fixtures/tq/instrumental/without-directory-check.patch]
        self.assertEqual(self.rows("""
            import 'package:flutter_test/flutter_test.dart';
            void main() {
              test('state', () { expect(wallet.balance, 12); });
            }
        """, "test/instrumental/state_test.dart"), [(3, "mis-categorized-test", "error")])
        self.assertEqual(self.rows("""
            // tq: instrumental · from: old footer · golden-by: 2099-01-01
            import 'package:flutter_test/flutter_test.dart';
            void main() { test('state', () { expect(wallet.balance, 12); }); }
        """, "test/instrumental/state_test.dart"), [(3, "mis-categorized-test", "error")])

    def test_golden_deferral_boundaries(self):
        # WHY: the owner allows tomorrow through fourteen days, excluding today and day fifteen.
        # catches: accepting any golden deadline [patch: tests/fixtures/tq/instrumental/without-deadline-boundary.patch]
        for days, expected in [(0, True), (1, False), (14, False), (15, True)]:
            with self.subTest(days=days):
                deadline = date.today() + timedelta(days=days)
                rows = self.rows(f"""
                    // tq: instrumental · from: old copy · to: revised copy · golden-by: {deadline}
                    import 'package:flutter_test/flutter_test.dart';
                    void main() {{ test('copy', () {{ expect(find.text('Save'), findsOneWidget); }}); }}
                """, "test/instrumental/copy_test.dart")
                self.assertEqual(rows, [(3, "mis-categorized-test", "error")] if expected else [])

    def test_golden_link_must_exist_and_marker_stays_in_designated_directory(self):
        # WHY: a dangling golden cannot replace the temporary test when the pilot hardens.
        # catches: accepting any nonempty golden path or a marker outside its designated home [patch: tests/fixtures/tq/instrumental/allow-dangling-goldens.patch]
        source = """
            // tq: instrumental · from: old copy · to: revised copy · golden: test/goldens/copy.png
            import 'package:flutter_test/flutter_test.dart';
            void main() { test('copy', () { expect(find.text('Save'), findsOneWidget); }); }
        """
        self.assertEqual(self.rows(source, "test/instrumental/copy_test.dart"),
                         [(3, "mis-categorized-test", "error")])
        self.write("test/goldens/copy.png", "fixture")
        self.assertEqual(self.rows(source, "test/instrumental/copy_test.dart"), [])
        self.assertEqual(self.rows(source), [(3, "instrumental-candidate", "advisory"),
                                             (3, "mis-categorized-test", "error")])

    def test_suppression_is_local_and_reasoned(self):
        # WHY: durable semantics may use displayed text, but one decision cannot hide neighboring observations.
        # catches: treating a behavioral exception as a file-wide escape hatch [patch: tests/fixtures/tq/instrumental/ignore-annotations.patch]
        source = """
            import 'package:flutter_test/flutter_test.dart';
            void main() {
              testWidgets('status', (t) async {
                // tq: allow instrumental-candidate Accessibility status is a durable semantic contract
                expect(find.text('Bluetooth is off'), findsOneWidget);
                expect(find.text('Save and exit'), findsOneWidget);
              });
            }
        """
        self.assertEqual(self.rows(source), [(6, "instrumental-candidate", "advisory")])

    def test_marker_ownership_and_string_lookalikes(self):
        # WHY: metadata describes a test, not any neighboring test or source-string fixture.
        # catches: applying the first test's marker to every later test in a file [patch: tests/fixtures/tq/instrumental/file-wide-marker.patch]
        deadline = date.today() + timedelta(days=3)
        self.assertEqual(self.rows(f"""
            import 'package:flutter_test/flutter_test.dart';
            void main() {{
              // tq: instrumental · from: old footer · to: visible footer · golden-by: {deadline}
              test('footer', () {{ expect(find.text('Save'), findsOneWidget); }});
              test('other', () {{ expect(wallet.balance, 12); }});
            }}
        """, "test/instrumental/footer_test.dart"), [(5, "mis-categorized-test", "error")])
        self.assertEqual(self.rows(f"""
            import 'package:flutter_test/flutter_test.dart';
            void main() {{
              test('other', () {{
                final prose = '// tq: instrumental · from: old · to: new · golden-by: {deadline}';
                expect(wallet.balance, 12);
              }});
            }}
        """, "test/instrumental/footer_test.dart"), [(3, "mis-categorized-test", "error")])

    def test_qualified_finders_and_shadowed_lookalikes(self):
        # WHY: imported Flutter observations are distinct from a product method with the same spelling.
        # catches: accepting any receiver named find or losing qualified Flutter imports [patch: tests/fixtures/tq/instrumental/shadowed-finder.patch]
        self.assertEqual(self.rows("""
            import 'package:flutter_test/flutter_test.dart' as ft;
            void main() {
              ft.testWidgets('screen', (t) async {
                ft.expect(ft.find.text('Save'), ft.findsOneWidget);
              });
            }
        """), [(4, "instrumental-candidate", "advisory")])
        self.assertEqual(self.rows("""
            import 'package:flutter_test/flutter_test.dart';
            void main() {
              test('decoder', () {
                final find = PacketDecoder();
                expect(find.text('0x03'), 'history_end');
              });
            }
        """), [])

    @unittest.skipUnless(os.environ.get("TQ_RUST_GRAMMAR"), "Rust needs its configured grammar")
    def test_mixed_dart_and_rust_scans_in_either_order(self):
        # WHY: enabling the packaged Dart grammar must preserve existing Rust lint in a mixed tree.
        # catches: registering Dart alone before Rust in ast-grep's process-wide registry [patch: tests/fixtures/tq/instrumental/dart-only-registry.patch]
        for first in ("dart", "rs"):
            with self.subTest(first=first):
                folder = f"test/{first}"
                dart = self.write(f"{folder}/{'a' if first == 'dart' else 'z'}_test.dart", """
                    import 'package:flutter_test/flutter_test.dart';
                    void main() { test('footer', () { expect(find.text('Save'), findsOneWidget); }); }
                """)
                rust = self.write(f"{folder}/{'z' if first == 'dart' else 'a'}_test.rs", """
                    #[test]
                    fn port() { assert_eq!(parse_port("8080"), 8080); }
                """)
                rows = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", dart.parent))["findings"]
                self.assertEqual([(r["path"], r["rule"]) for r in rows],
                                 [(str(dart), "instrumental-candidate")])

    def test_plain_lint_and_ledger_lint_discover_changed_dart(self):
        # WHY: the routine tq lint --since gate must detect Dart without an explicit engine flag.
        # catches: excluding Dart from default discovery [patch: tests/fixtures/tq/instrumental/default-ignores-dart.patch]
        # catches: dropping committed Dart from changed-test selection [patch: tests/fixtures/tq/instrumental/since-ignores-dart.patch]
        self.git("init", "-q")
        self.write("README", "fixture")
        self.commit("Base")
        base = self.git("rev-parse", "HEAD").strip()
        self.write("test/copy_test.dart", """
            import 'package:flutter_test/flutter_test.dart';
            void main() { test('footer', () { /* why: footer presents the pilot save label */ expect(find.text('Save'), findsOneWidget); }); }
        """)
        self.commit("Add presentation fixture")
        for args in (("lint", "--json", "test"), ("lint", "--since", base, "--json"),
                     ("log", "lint", "--since", base, "--json")):
            with self.subTest(args=args):
                rows = json.loads(self.tq(*args))["findings"]
                self.assertEqual([(r["line"], r["rule"], r["level"]) for r in rows],
                                 [(2, "instrumental-candidate", "advisory")])

    def test_since_does_not_parse_unchanged_dart(self):
        # WHY: a routine changed-test gate must not analyze the entire Dart project.
        # catches: filtering Dart findings only after parsing unchanged files [patch: tests/fixtures/tq/instrumental/parse-unchanged-dart.patch]
        self.git("init", "-q")
        self.write("test/unchanged_test.dart", """
            import 'package:flutter_test/flutter_test.dart';
            void main() { test('old footer', () { expect(find.text('Old'), findsOneWidget); }); }
        """)
        self.commit("Base")
        base = self.git("rev-parse", "HEAD").strip()
        self.write("test/changed_test.dart", """
            import 'package:flutter_test/flutter_test.dart';
            void main() { test('new footer', () { /* why: footer presents the pilot save label */ expect(find.text('Save'), findsOneWidget); }); }
        """)
        self.commit("Add changed fixture")
        observer = self.scratch / "observe.py"
        observer.write_text(f"""
import json
from pathlib import Path
import sys
sys.path.insert(0, {str(ROOT)!r})
from tq_rules import history, lint
from tq_rules.ast_grep_lint import parse
parsed = []
def observed(source, path, **kwargs):
    parsed.append(str(path))
    return parse(source, path, **kwargs)
selection = history.ChangedTests(Path.cwd(), sys.argv[1], parser=observed)
rows = lint.find(['test'], select=selection, parser=observed).findings
print(json.dumps({{'parsed': parsed, 'rules': [row['rule'] for row in rows]}}))
""", encoding="utf-8")
        result = subprocess.run([sys.executable, str(observer), base], cwd=self.repo,
                                capture_output=True, text=True, timeout=45, check=True)
        self.assertEqual(json.loads(result.stdout),
                         {"parsed": ["test/changed_test.dart"], "rules": ["instrumental-candidate"]})
