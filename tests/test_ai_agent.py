import json
import unittest

from ai_agent import AgyError, parse_agy_json_envelope
from formatting import markdown_to_telegram_html, split_telegram_message


class TestAgyAgent(unittest.TestCase):
    def test_parse_valid_envelope_with_structured_output(self) -> None:
        raw = json.dumps(
            {
                "conversation_id": "abc-123",
                "status": "SUCCESS",
                "response": '{"ok": true}',
                "structured_output": {"ok": True},
            }
        )
        res = parse_agy_json_envelope(raw)
        self.assertEqual(res.conversation_id, "abc-123")
        self.assertEqual(res.structured_output, {"ok": True})

    def test_parse_non_success_raises(self) -> None:
        raw = json.dumps({"status": "FAILED", "response": "boom"})
        with self.assertRaises(AgyError):
            parse_agy_json_envelope(raw)

    def test_split_telegram_message_respects_limit(self) -> None:
        long_text = "\n".join([f"riga {i} " + ("x" * 60) for i in range(120)])
        chunks = split_telegram_message(long_text, max_len=4096)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 4096)

    def test_markdown_to_telegram_html(self) -> None:
        raw = "Ciao **Mario**! Usa `/scan` e controlla <tag> & **aperto"
        out = markdown_to_telegram_html(raw)
        self.assertIn("<b>Mario</b>", out)
        self.assertIn("<code>/scan</code>", out)
        self.assertIn("&lt;tag&gt; &amp;", out)
        self.assertNotIn("**", out)


if __name__ == "__main__":
    unittest.main()
