import unittest

from services.agent.redaction import redact_value


class AgentRedactionTest(unittest.TestCase):
    def test_redacts_nested_secret_keys(self):
        payload = {
            "server_id": 1,
            "api_key": "sk-live-secret",
            "nested": {
                "ssh_password": "hunter2",
                "ssh_key": "-----BEGIN PRIVATE KEY-----",
                "consul_token": "auto-generated-token",
            },
            "items": [{"password": "abc", "name": "ok"}],
        }

        redacted = redact_value(payload)

        self.assertEqual(redacted["server_id"], 1)
        self.assertEqual(redacted["api_key"], "[REDACTED]")
        self.assertEqual(redacted["nested"]["ssh_password"], "[REDACTED]")
        self.assertEqual(redacted["nested"]["ssh_key"], "[REDACTED]")
        self.assertEqual(redacted["nested"]["consul_token"], "[REDACTED]")
        self.assertEqual(redacted["items"][0]["password"], "[REDACTED]")
        self.assertEqual(redacted["items"][0]["name"], "ok")

    def test_redacts_secret_substrings_in_text(self):
        text = "use api_key=sk-abc and Authorization: Bearer xyz"
        redacted = redact_value(text)
        self.assertNotIn("sk-abc", redacted)
        self.assertNotIn("xyz", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_does_not_mutate_original(self):
        payload = {"api_key": "secret"}
        redact_value(payload)
        self.assertEqual(payload["api_key"], "secret")

    def test_redacts_compound_secret_keys(self):
        """组合前缀键（全等匹配时代的穿透路径）：VLLM_API_KEY / X-API-Key 等。"""
        payload = {
            "extra_env": {
                "VLLM_API_KEY": "sk-123",
                "X-API-Key": "sk-456",
                "SFTP_PASSWORD": "pw",
            },
            "note": "keep",
        }
        redacted = redact_value(payload)
        self.assertEqual(redacted["extra_env"]["VLLM_API_KEY"], "[REDACTED]")
        self.assertEqual(redacted["extra_env"]["X-API-Key"], "[REDACTED]")
        self.assertEqual(redacted["extra_env"]["SFTP_PASSWORD"], "[REDACTED]")
        self.assertEqual(redacted["note"], "keep")

    def test_redacts_pem_private_key_block(self):
        """PEM 私钥块（多行）整体脱敏。"""
        pem = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEpAIBAAKCAQEA7x9k_fake_key_body\n"
            "-----END RSA PRIVATE KEY-----"
        )
        redacted = redact_value({"yaml_content": pem})
        self.assertNotIn("MIIEpA", redacted["yaml_content"])
        self.assertIn("[REDACTED PEM PRIVATE KEY]", redacted["yaml_content"])

    def test_confirm_token_allowlisted(self):
        """confirm_token 是一次性确认凭据，必须原样发给前端，不得脱敏。"""
        payload = {
            "id": 1,
            "confirm_token": "raw-one-time-token",
            "params_hash": "abc123",
            "token_expires_at": "2026-09-18T00:00:00Z",
        }
        redacted = redact_value(payload)
        self.assertEqual(redacted["confirm_token"], "raw-one-time-token")
        self.assertEqual(redacted["params_hash"], "abc123")
        self.assertEqual(redacted["token_expires_at"], "2026-09-18T00:00:00Z")

    def test_connection_card_key_status_fields_are_not_redacted(self):
        payload = {
            "has_api_key": True,
            "api_key_masked": "sk-l***34",
            "api_key_hint": "已设置（请求需带 Authorization: Bearer）",
            "api_key": "sk-live-secret",
        }
        redacted = redact_value(payload)
        self.assertTrue(redacted["has_api_key"])
        self.assertEqual(redacted["api_key_masked"], "sk-l***34")
        self.assertIn("已设置", redacted["api_key_hint"])
        self.assertEqual(redacted["api_key"], "[REDACTED]")


if __name__ == "__main__":
    unittest.main()
