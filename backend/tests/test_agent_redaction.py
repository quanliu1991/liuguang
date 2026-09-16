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


if __name__ == "__main__":
    unittest.main()
