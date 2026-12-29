import unittest
from types import SimpleNamespace

from bot import is_authorized_update


class TestSecurity(unittest.TestCase):
    def test_only_allowed_private_user_is_authorized(self) -> None:
        ok_update = SimpleNamespace(
            effective_user=SimpleNamespace(id=12345),
            effective_chat=SimpleNamespace(type="private"),
        )
        wrong_user = SimpleNamespace(
            effective_user=SimpleNamespace(id=99999),
            effective_chat=SimpleNamespace(type="private"),
        )
        group_chat = SimpleNamespace(
            effective_user=SimpleNamespace(id=12345),
            effective_chat=SimpleNamespace(type="group"),
        )
        self.assertTrue(is_authorized_update(ok_update, 12345))
        self.assertFalse(is_authorized_update(wrong_user, 12345))
        self.assertFalse(is_authorized_update(group_chat, 12345))
        self.assertFalse(is_authorized_update(None, 12345))


if __name__ == "__main__":
    unittest.main()
