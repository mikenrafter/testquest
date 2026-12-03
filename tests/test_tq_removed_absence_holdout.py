import json
import unittest
from importlib.util import find_spec

from test_tq import TqCase


class RemovedAbsenceHoldout(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")

    def removed_paths(self, *args):
        output = self.tq("lint", "--since", "HEAD^", *args, "--json", code=(0, 1))
        return [(row["path"], row["level"]) for row in json.loads(output)["findings"]
                if row["rule"] == "removed-absence"]

    def test_deleted_blob_supplies_evidence_for_unittest_membership_assertion(self):
        # WHY: removing a view leaves its old markup available only in the base.
        # catches: reading changed files but skipping deleted source blobs
        panel = self.write("web/picker.html", '<button data-action="pick-freight">Pick</button>')
        self.commit("Keep the freight picker")
        panel.unlink()
        self.write("web/browse.html", "<main><p>Your shipments</p></main>")
        self.write("test_browse.py", """
            import unittest
            from pathlib import Path

            class BrowseTest(unittest.TestCase):
                def test_old_action_is_gone(self):
                    markup = Path("web/browse.html").read_text()
                    self.assertNotIn("pick-freight", markup)
        """)
        self.commit("Replace the picker with the browse page")
        self.assertEqual(self.removed_paths(), [("test_browse.py", "error")])

    @unittest.skipUnless(find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_falsy_matcher_distinguishes_removed_and_never_present_paths(self):
        # WHY: a false exists result carries no history by itself.
        # catches: treating all falsy file checks as evidence of a deletion
        path = self.write("data/phonebook.csv", "name,region")
        self.commit("Store the phonebook as CSV")
        path.unlink()
        self.write("phonebook.test.ts", """
            import {existsSync} from "node:fs";
            import {expect, test} from "vitest";

            test("drops the csv", () => {
                expect(existsSync("data/phonebook.csv")).toBeFalsy();
            });
        """)
        self.write("addresses.test.ts", """
            import {existsSync} from "node:fs";
            import {expect, test} from "vitest";

            test("leaves no address draft", () => {
                expect(existsSync("data/address-draft.csv")).toBeFalsy();
            });
        """)
        self.commit("Delete the CSV store")
        self.assertEqual(self.removed_paths("--engine", "ast-grep"), [("phonebook.test.ts", "error")])
