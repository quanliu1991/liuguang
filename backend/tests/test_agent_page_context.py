import unittest

from services.agent.page_context import sanitize_page_context


class PageContextTest(unittest.TestCase):
    def test_keeps_public_fields_and_drops_secrets(self):
        cleaned = sanitize_page_context(
            {
                "route": "/deploy",
                "selected_ids": {"server_id": 1, "ssh_password": "x"},
                "ssh_password": "nope",
                "form_draft": {"api_key": "sk"},
                "title": "创建部署",
            }
        )
        self.assertEqual(cleaned["route"], "/deploy")
        self.assertEqual(cleaned["title"], "创建部署")
        self.assertEqual(cleaned["selected_ids"], {"server_id": 1})
        self.assertNotIn("form_draft", cleaned)
        self.assertNotIn("ssh_password", cleaned)


if __name__ == "__main__":
    unittest.main()
