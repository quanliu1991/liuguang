"""R5 消息凭据脱敏测试（含消息 98 的真实形态）。"""
import unittest

from services.agent.redaction import redact_value


class BareSecretRedactionTest(unittest.TestCase):
    def test_message98_exact_form(self):
        """线上消息 98 的原样形态：IP 行 + root 行 + 裸密码行。"""
        raw = "添加服务器10.20.152.134\nroot\n6@58_SUIVZXrRNev"
        out = redact_value(raw)
        self.assertNotIn("6@58_SUIVZXrRNev", out)
        self.assertIn("[REDACTED]", out)
        # 上下文保留（IP 与用户名不误伤）
        self.assertIn("10.20.152.134", out)
        self.assertIn("root", out)

    def test_password_kv_still_redacted(self):
        out = redact_value("我的password: abc123XYZ!@#")
        self.assertNotIn("abc123XYZ!@#", out)

    def test_normal_text_untouched(self):
        """普通中文句子、代码、URL 不受影响。"""
        for text in (
            "哪台服务器还有空闲显卡",
            "部署 qwen3.6-35b-a3b 到 63 服务器",
            "curl http://10.20.152.75:8400/v1/models",
            "Post http://x:8400 connect refused",
        ):
            self.assertEqual(redact_value(text), text)

    def test_root_line_with_weak_next_line_untouched(self):
        """root 行后跟普通内容（非强口令）不打码。"""
        raw = "root\n帮我部署个模型"
        self.assertEqual(redact_value(raw), raw)

    def test_admin_user_also_guarded(self):
        raw = "admin\nSup3rS3cret!Pass"
        out = redact_value(raw)
        self.assertNotIn("Sup3rS3cret!Pass", out)

    def test_pem_block(self):
        pem = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----"
        out = redact_value(pem)
        self.assertNotIn("abc", out)

    def test_short_secret_line_not_mangled(self):
        """短行（<10 字符）不满足强口令特征，原样保留。"""
        raw = "root\nabc"
        self.assertEqual(redact_value(raw), raw)


if __name__ == "__main__":
    unittest.main()
