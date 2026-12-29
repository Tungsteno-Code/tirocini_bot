import tempfile
import unittest
from pathlib import Path

from storage import Storage, canonicalize_url, extract_domain, normalize_company_name


class TestStorage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.storage = Storage(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_url_and_domain_normalization(self) -> None:
        url1 = "https://Acme.it/jobs/intern/?utm_source=indeed&id=42"
        url2 = "https://acme.it/jobs/intern?id=42&fbclid=xyz"
        self.assertEqual(canonicalize_url(url1), canonicalize_url(url2))
        self.assertEqual(extract_domain("HR <hr@acme.it>"), "acme.it")
        self.assertIsNone(extract_domain("mario@gmail.com"))
        self.assertEqual(normalize_company_name("Acme Italia S.r.l."), "acme")

    def test_dedup_opportunity_and_company_domain(self) -> None:
        opp1, new1 = self.storage.save_opportunity(
            source="test",
            title="Stage Python",
            company_name="Acme S.r.l.",
            url="https://acme.it/jobs/1?utm_medium=email",
            contact_email="hr@acme.it",
        )
        opp2, new2 = self.storage.save_opportunity(
            source="test",
            title="Stage Python",
            company_name="ACME",
            url="https://acme.it/jobs/1",
            contact_email="jobs@acme.it",
        )
        self.assertTrue(new1)
        self.assertFalse(new2)
        self.assertEqual(opp1, opp2)

        row1 = self.storage.get_opportunity(opp1)
        self.assertEqual(row1["company_domain"], "acme.it")

    def test_application_atomic_transitions_and_reply_match(self) -> None:
        opp_id, _ = self.storage.save_opportunity(
            source="test",
            title="Tirocinio Curricolare IT",
            company_name="TorinoTech Srl",
            url="https://torinotech.it/stage",
            contact_email="tirocini@torinotech.it",
        )
        row = self.storage.get_opportunity(opp_id)
        app_id, created = self.storage.create_application_draft(
            opportunity_id=opp_id,
            company_id=row["company_id"],
            tone="ai_disclosed",
            cv_lang="it",
            cv_version="cv_it.pdf",
            to_email="tirocini@torinotech.it",
            draft_subject="Candidatura",
            draft_body="Salve...",
        )
        self.assertTrue(created)
        _, created_dup = self.storage.create_application_draft(
            opportunity_id=opp_id,
            company_id=row["company_id"],
            tone="classic",
            cv_lang="it",
            cv_version="cv_it.pdf",
            to_email="tirocini@torinotech.it",
            draft_subject="Dup",
            draft_body="Dup",
        )
        self.assertFalse(created_dup)

        self.assertTrue(
            self.storage.transition_application_status(
                app_id, expected_from=("draft",), new_status="sending", source="bot_tap"
            )
        )
        # Double send lock must reject second transition from draft.
        self.assertFalse(
            self.storage.transition_application_status(
                app_id, expected_from=("draft",), new_status="sending", source="bot_tap"
            )
        )
        self.assertTrue(
            self.storage.transition_application_status(
                app_id,
                expected_from=("sending",),
                new_status="sent",
                source="smtp",
                follow_up_days=12,
                mark_sent=True,
                cooldown_days=30,
            )
        )
        on_cd, _ = self.storage.is_company_on_cooldown(row["company_id"])
        self.assertTrue(on_cd)

        self.assertTrue(
            self.storage.record_message(
                application_id=app_id,
                direction="out",
                rfc_message_id="<msg-1@gmail.com>",
                from_addr="mario@example.com",
                to_addr="tirocini@torinotech.it",
                subject="Candidatura",
                body_text="Salve",
            )
        )
        # Duplicate RFC message ID rejected.
        self.assertFalse(
            self.storage.record_message(
                application_id=app_id,
                direction="out",
                rfc_message_id="<msg-1@gmail.com>",
                from_addr="mario@example.com",
                to_addr="tirocini@torinotech.it",
                subject="Candidatura",
                body_text="Salve",
            )
        )
        # Match by In-Reply-To header
        self.assertEqual(
            self.storage.match_reply_to_application(
                in_reply_to="<msg-1@gmail.com>",
                references=None,
                from_addr="other@external.org",
            ),
            app_id,
        )
        # Match fallback by company domain
        self.assertEqual(
            self.storage.match_reply_to_application(
                in_reply_to=None,
                references=None,
                from_addr="Recruiter <laura@torinotech.it>",
            ),
            app_id,
        )

        # CSV export
        csv_path = self.storage.export_csv(Path(self.tmp.name) / "out.csv")
        self.assertTrue(csv_path.exists())
        self.assertIn("TorinoTech Srl", csv_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
