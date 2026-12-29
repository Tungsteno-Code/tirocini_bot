import json
import unittest
from pathlib import Path

from validator import find_unverified_claims


PROFILE = json.loads((Path(__file__).resolve().parent.parent / "profile.json").read_text("utf-8"))


class TestValidator(unittest.TestCase):
    def test_clean_draft_with_real_skills_passes(self) -> None:
        hits = find_unverified_claims(
            "Candidatura tirocinio curricolare IT",
            "Sono uno studente del 3° anno con basi in C, Python, Java e SQL, oltre a Git e CLI.",
            PROFILE,
        )
        self.assertEqual(hits, [])

    def test_claimed_forbidden_skill_is_flagged(self) -> None:
        hits = find_unverified_claims(
            "Candidatura Developer",
            "Ho esperienza con React, Docker e AWS su progetti web.",
            PROFILE,
        )
        self.assertIn("react", hits)
        self.assertIn("docker", hits)
        self.assertIn("aws", hits)

    def test_explicit_learning_intent_is_allowed(self) -> None:
        hits = find_unverified_claims(
            "Candidatura tirocinio",
            "Mi piacerebbe imparare Docker e FastAPI durante il tirocinio.",
            PROFILE,
        )
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
