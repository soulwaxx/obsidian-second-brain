#!/usr/bin/env python3
"""Contract for shared path identity and new-name validation."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/wiki/scripts/okf_mw"))
import okf_paths


class PathIdentityTests(unittest.TestCase):
    def test_identity_normalizes_before_casefolding(self):
        identity = okf_paths.path_identity
        self.assertEqual(identity("Café/Straße.md"), identity("CAFE\u0301/STRASSE.MD"))
        self.assertEqual(identity("ǰ"), "j\u030c")  # Casefold can produce NFD.
        self.assertNotEqual(identity("cafe.md"), identity("café.md"))

    def test_new_names_must_be_nfc_without_control_characters(self):
        valid = okf_paths.is_valid_new_name
        for name in ("Café.md", "ordinary space 🧭.md", "a\u200db"):
            with self.subTest(name=name):
                self.assertTrue(valid(name))
        for name in ("Cafe\u0301.md", "a\x00b", "a\nb", "a\x7fb", "a\u0085b"):
            with self.subTest(name=name):
                self.assertFalse(valid(name))

    def test_reserved_membership_remains_case_insensitive(self):
        self.assertTrue(okf_paths.in_set("INDEX.MD", okf_paths.RESERVED_WIKI_FILES))
        self.assertTrue(okf_paths.in_set("Log.Md", okf_paths.RESERVED_WIKI_FILES))
        self.assertFalse(okf_paths.in_set("toc.md", okf_paths.RESERVED_WIKI_FILES))
        self.assertFalse(okf_paths.in_set("Cafe\u0301.md", {"Café.md"}))


if __name__ == "__main__":
    unittest.main()
