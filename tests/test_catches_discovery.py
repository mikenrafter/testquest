"""Catches discovery bounds Dart work without changing replay ownership."""
import importlib.util
import os
from pathlib import Path
import shlex
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches
if importlib.util.find_spec("ast_grep_py"):
    from tq_rules.ast_grep_lint import parse


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py") and os.environ.get("TQ_DART_GRAMMAR"),
                     "Dart requires ast-grep-py and TQ_DART_GRAMMAR")
class CatchesDiscovery(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")

    def test_note_free_dart_never_enters_flow(self):
        # why: unrelated test flow and import resolution can consume minutes before any replay.
        # catches: running the complete Dart lint flow on files with no possible note.
        self.write("expensive_test.dart", """
            import 'package:test/test.dart';
            void main() { test('unrelated', () { expect(work(), 7); }); }
        """)
        self.commit("Unrelated Dart test")
        from tq_rules.ast_grep_dart_flow import Flow
        original = Flow.run
        entered = []
        def flow(instance):
            entered.append(str(instance.file.path))
            return original(instance)
        with patch.object(Flow, "run", flow):
            rows = catches.run(self.repo, False, None, parser=parse)
        self.assertEqual(rows, [])
        self.assertEqual(entered, [])
        self.write("noted_test.dart", """
            import 'package:test/test.dart';
            void main() { test('retained', () {
              // catches: positive recorder control
              expect(work(), 7);
            }); }
        """)
        self.commit("Positive flow recorder control")
        with patch.object(Flow, "run", flow):
            retained = catches.run(self.repo, False, None, parser=parse)
        self.assertEqual(entered, ['noted_test.dart'])
        self.assertEqual([(r['test'], r['status']) for r in retained], [('retained', 'unreplayable')])

    def test_imported_callback_owner_and_real_patch_replay(self):
        # why: candidate filtering must retain imported callbacks, qualified selectors and actual replays.
        # catches: skipping note owners or using unrelated failures as mutation evidence.
        self.write("helper.dart", """
            Future<void> Function() withBody(Future<void> Function() body) => () async { await body(); };
        """)
        self.write("selected_test.dart", """
            import 'package:test/test.dart';
            import 'helper.dart';
            void main() {
              test('selected', withBody(() async {
                // catches: wrong value [patch: value.patch]
                expect(work(), 7);
              }));
              test('unrelated', () { throw StateError('must not run'); });
            }
        """)
        self.write("payload.py", "value = 7\n")
        self.write("value.patch", "--- a/payload.py\n+++ b/payload.py\n@@ -1 +1 @@\n-value = 7\n+value = 8\n")
        # This independent command exercises replay selection and assertions; it is not a Dart runtime.
        self.write("runner.py", """
            import sys
            from payload import value
            assert sys.argv[1] == 'selected', sys.argv
            assert value == 7, 'wrong value'
        """)
        self.commit("Selected imported callback and executable mutation")
        command = f"{shlex.quote(sys.executable)} runner.py {{test}}"
        rows = catches.run(self.repo, False, command, parser=parse)
        self.assertEqual([(r['test'], r['description'], r['status']) for r in rows],
                         [('selected', 'wrong value', 'red')])
        self.assertIn('AssertionError: wrong value', rows[0]['detail'])
        self.assertEqual((self.repo / 'payload.py').read_text(), 'value = 7\n')

    def test_invalid_potential_note_is_not_filtered_out(self):
        # why: broken candidate bytes cannot silently hide notes behind the optimization.
        # catches: filtering unreadable candidates or swallowing their parse diagnostics.
        self.write("broken_test.dart", "").write_bytes(b'// catches: hidden\n\xff')
        self.commit("Invalid UTF8 potential note")
        rows = catches.run(self.repo, False, None, parser=parse)
        self.assertEqual([(row["path"], row["status"]) for row in rows],
                         [("broken_test.dart", "inconclusive")])
        self.assertIn("Cannot parse", rows[0]["detail"])
        original = Path.read_bytes
        def denied(path):
            if path.name == 'broken_test.dart':
                raise PermissionError('denied candidate')
            return original(path)
        with patch.object(Path, 'read_bytes', denied):
            self.assertTrue(catches.may_hold_notes(self.repo / 'broken_test.dart'))
            original_text = Path.read_text
            def denied_text(path, *args, **kwargs):
                if path.name == 'broken_test.dart':
                    raise PermissionError('denied candidate')
                return original_text(path, *args, **kwargs)
            with patch.object(Path, 'read_text', denied_text):
                rows = catches.run(self.repo, False, None, parser=parse)
                self.assertEqual([(row["path"], row["status"]) for row in rows],
                                 [("broken_test.dart", "inconclusive")])
                self.assertIn("denied candidate", rows[0]["detail"])

    def test_strings_and_malformed_notes_do_not_create_replays(self):
        # why: the byte filter only selects candidates; AST comments still determine the replay list.
        # catches: promoting string content or malformed annotations into fault replays.
        self.write("strings_test.dart", """
            import 'package:test/test.dart';
            void main() {
              test('strings', () {
                var label = 'catches: fake [patch: fake.patch]';
                // catches:
                expect(work(), label);
              });
            }
        """)
        self.commit("String and malformed comment controls")
        self.assertEqual(catches.run(self.repo, False, None, parser=parse), [])
