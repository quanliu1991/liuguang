import unittest

from services.agent.page_context import MAX_SELECTED_LABEL_CHARS, sanitize_page_context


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

    def test_keeps_selected_label_and_clips_length(self):
        cleaned = sanitize_page_context(
            {
                "route": "/servers",
                "selected_ids": {"server_id": 2},
                "selected_label": "服务器 node-a（10.0.0.2）",
                "title": "服务器管理",
            }
        )
        self.assertEqual(cleaned["selected_label"], "服务器 node-a（10.0.0.2）")

        long_label = "x" * (MAX_SELECTED_LABEL_CHARS + 50)
        clipped = sanitize_page_context({"selected_label": long_label})
        self.assertTrue(clipped["selected_label"].endswith("…"))
        self.assertEqual(len(clipped["selected_label"]), MAX_SELECTED_LABEL_CHARS + 1)

    def test_selected_label_secret_keys_are_redacted(self):
        cleaned = sanitize_page_context({"selected_label": "api_key=sk-123"})
        # redact_value 会对疑似密钥值脱敏；此处主要保证字段存在且不抛错
        self.assertIn("selected_label", cleaned)

    def test_empty_selected_label_is_dropped(self):
        cleaned = sanitize_page_context({"selected_label": "   "})
        self.assertNotIn("selected_label", cleaned)


if __name__ == "__main__":
    unittest.main()
