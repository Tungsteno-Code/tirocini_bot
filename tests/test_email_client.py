import tempfile
import unittest
from pathlib import Path

from config import Settings
from email_client import (
    build_application_email,
    detect_alert_provider,
    email_to_alert_listings,
    is_job_alert_email,
    parse_raw_email,
    send_application_email,
)


class TestEmailClient(unittest.TestCase):
    def test_parse_html_alert_email_indeed_multi_jobs(self) -> None:
        raw = (
            b"From: Indeed <alert@indeed.com>\r\n"
            b"To: mario@example.com\r\n"
            b"Subject: Nuove offerte tirocinio IT Torino\r\n"
            b"Message-ID: <alert-99@indeed.com>\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n"
            b"\r\n"
            b"<html><body>"
            b"<div><a href='https://it.indeed.com/rc/clk?jk=abc123&from=ja'>Stage Python Torino</a> - Acme Srl</div>"
            b"<div><a href='https://it.indeed.com/viewjob?jk=def456&utm_source=email'>Tirocinio Curricolare Java</a> - Beta SpA</div>"
            b"<div><a href='https://it.indeed.com/unsubscribe?id=1'>Disiscriviti</a></div>"
            b"</body></html>"
        )
        parsed = parse_raw_email(raw)
        self.assertEqual(parsed.rfc_message_id, "<alert-99@indeed.com>")
        self.assertEqual(detect_alert_provider(parsed), "indeed")

        settings = Settings(
            telegram_bot_token="x",
            allowed_user_id=1,
            email_alert_senders=("indeed",),
            email_alert_subject_keywords=("tirocinio",),
        )
        self.assertTrue(is_job_alert_email(parsed, settings))
        listings = email_to_alert_listings(parsed)
        self.assertEqual(len(listings), 2)
        self.assertEqual(listings[0].source, "email_indeed")
        self.assertEqual(listings[0].url, "https://it.indeed.com/viewjob?jk=abc123")
        self.assertEqual(listings[0].title, "Stage Python Torino")
        self.assertEqual(listings[1].url, "https://it.indeed.com/viewjob?jk=def456")

    def test_parse_linkedin_job_alert_normalizes_view_url(self) -> None:
        raw = (
            b"From: LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>\r\n"
            b"To: mario@example.com\r\n"
            b"Subject: Stage Software Torino\r\n"
            b"Message-ID: <li-1@linkedin.com>\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n"
            b"\r\n"
            b"<html><body>"
            b"<div><a href='https://www.linkedin.com/comm/jobs/view/4123456789/?trackingId=abc&refId=xyz'>Software Intern - Turin</a></div>"
            b"<div><a href='https://www.linkedin.com/comm/jobs/search'>Vedi tutte</a></div>"
            b"</body></html>"
        )
        parsed = parse_raw_email(raw)
        self.assertEqual(detect_alert_provider(parsed), "linkedin")
        listings = email_to_alert_listings(parsed)
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0].url, "https://www.linkedin.com/jobs/view/4123456789/")
        self.assertEqual(listings[0].title, "Software Intern - Turin")

    def test_parse_almalaurea_and_polito_alerts(self) -> None:
        alma_raw = (
            b"From: AlmaLaurea <servizi@almalaurea.it>\r\n"
            b"Subject: Nuovi annunci di tirocinio\r\n"
            b"Message-ID: <alma-1@almalaurea.it>\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n\r\n"
            b"<html><body><a href='https://www.almalaurea.it/annunci/stage-123'>Tirocinio Curricolare Backend</a></body></html>"
        )
        alma_listings = email_to_alert_listings(parse_raw_email(alma_raw))
        self.assertEqual(len(alma_listings), 1)
        self.assertEqual(alma_listings[0].source, "email_almalaurea")

        polito_raw = (
            b"From: PoliTo Career Hub <career@polito.it>\r\n"
            b"Subject: Nuova offerta di stage\r\n"
            b"Message-ID: <polito-1@polito.it>\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n\r\n"
            b"<html><body><a href='https://www.polito.it/career/offerte/777'>Stage Ingegneria Informatica</a></body></html>"
        )
        polito_listings = email_to_alert_listings(parse_raw_email(polito_raw))
        self.assertEqual(len(polito_listings), 1)
        self.assertEqual(polito_listings[0].source, "email_polito")

    def test_build_and_dry_run_send_with_pdf_attachment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_pdf = Path(tmp) / "cv.pdf"
            fake_pdf.write_bytes(b"%PDF-1.4 fake")
            msg = build_application_email(
                from_name="Mario Rossi",
                from_addr="mario@example.com",
                to_addr="hr@acme.it",
                subject="Tirocinio curricolare",
                body="Salve",
                cv_pdf_path=fake_pdf,
            )
            self.assertIn("@example.com", msg["Message-ID"])
            attachments = list(msg.iter_attachments())
            self.assertEqual(len(attachments), 1)
            self.assertEqual(attachments[0].get_filename(), "cv.pdf")

            settings = Settings(
                telegram_bot_token="x",
                allowed_user_id=1,
                dry_run=True,
                email_enabled=False,
            )
            msg_id, sent = send_application_email(
                settings,
                to_addr="hr@acme.it",
                subject="Test",
                body="Body",
                cv_pdf_path=fake_pdf,
            )
            self.assertFalse(sent)
            self.assertTrue(msg_id.startswith("<"))

    def test_missing_cv_blocks_send(self) -> None:
        settings = Settings(
            telegram_bot_token="x",
            allowed_user_id=1,
            dry_run=True,
            email_enabled=False,
        )
        with self.assertRaises(FileNotFoundError):
            send_application_email(
                settings,
                to_addr="hr@acme.it",
                subject="Test",
                body="Body",
                cv_pdf_path=Path("/nonexistent/missing_cv.pdf"),
            )


if __name__ == "__main__":
    unittest.main()
