"""R1 连接信息卡测试：含/不含 api_key 的部署序列化输出。"""
import unittest

from database.models import Deployment, Model, Server
from services.connection_card_service import build_connection_card, list_connection_cards


def _make_server(ip="10.20.152.75"):
    return Server(id=6, name="75-A800-8卡", ip=ip, ssh_user="root")


def _make_model(name="DeepSeek-V4-Flash"):
    return Model(id=8, name=name)


def _make_deploy(**kw):
    base = dict(
        id=70,
        service_name="vllm-dsv4f",
        server_id=6,
        model_id=8,
        image="vllm-openai:v0.28.0",
        port=8400,
        gpus="0,1",
        status="running",
        model_name="dsv4f",
        protocol="http",
        api_key="",
    )
    base.update(kw)
    return Deployment(**base)


class BuildConnectionCardTest(unittest.TestCase):
    def test_card_fields_present(self):
        card = build_connection_card(_make_deploy(), _make_server(), _make_model())
        self.assertIn("base_url", card)
        self.assertIn("model_name", card)
        self.assertIn("has_api_key", card)
        self.assertIn("api_key_masked", card)
        self.assertIn("api_key_hint", card)

    def test_base_url_format(self):
        card = build_connection_card(_make_deploy(), _make_server(), _make_model())
        self.assertEqual(card["base_url"], "http://10.20.152.75:8400/v1")
        self.assertEqual(card["model_name"], "dsv4f")  # 登记名兜底
        self.assertFalse(card["has_api_key"])
        self.assertIn("未设置", card["api_key_hint"])

    def test_detected_model_name_wins_over_registered(self):
        deploy = _make_deploy(detected_model_name="deepseek-v4-flash")
        card = build_connection_card(deploy, _make_server(), _make_model())
        self.assertEqual(card["model_name"], "deepseek-v4-flash")

    def test_runtime_overrides(self):
        card = build_connection_card(
            _make_deploy(api_key="stored-key"),
            _make_server(),
            _make_model(),
            effective_port=18400,
            runtime_model_name="rt-model",
            runtime_api_key="rt-key",
        )
        self.assertEqual(card["base_url"], "http://10.20.152.75:18400/v1")
        self.assertEqual(card["model_name"], "rt-model")
        self.assertTrue(card["has_api_key"])
        # 运行时 key 覆盖库内 key；6 字符短 key 全打码（安全边界）
        self.assertEqual(card["api_key_masked"], "***")
        self.assertNotIn("stored", str(card))

    def test_api_key_masked_never_plaintext(self):
        secret = "sk-very-long-secret-key-1234"
        card = build_connection_card(_make_deploy(api_key=secret), _make_server(), _make_model())
        self.assertNotIn(secret, card["api_key_masked"])
        self.assertNotIn(secret, str(card))
        self.assertTrue(card["has_api_key"])

    def test_short_api_key_fully_masked(self):
        card = build_connection_card(_make_deploy(api_key="abc"), _make_server(), _make_model())
        self.assertEqual(card["api_key_masked"], "***")

    def test_https_protocol(self):
        deploy = _make_deploy(protocol="https", port=443)
        card = build_connection_card(deploy, _make_server(), _make_model())
        self.assertEqual(card["base_url"], "https://10.20.152.75:443/v1")


class ListConnectionCardsTest(unittest.TestCase):
    def test_list_skips_broken_rows(self):
        from unittest.mock import MagicMock

        class BoomCard(Deployment):
            @property
            def service_name(self):
                raise RuntimeError("row corrupted")

        boom = BoomCard(id=99)
        db = MagicMock()
        db.query.return_value.join.return_value.outerjoin.return_value.all.return_value = [
            (_make_deploy(), _make_server(), _make_model()),
            (boom, _make_server(), None),
        ]
        cards = list_connection_cards(db)
        # 坏行被跳过，好行仍返回
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["base_url"], "http://10.20.152.75:8400/v1")

    def test_runtime_helper_overrides_db_port_and_model(self):
        from services.connection_card_service import build_connection_card_from_runtime

        card = build_connection_card_from_runtime(
            _make_deploy(port=8400, model_name="db-name"),
            _make_server(),
            _make_model(),
            {"effective_host_port": 18400, "model": "rt-model", "api_key": "rt-secret-key", "protocol": "http"},
        )
        self.assertEqual(card["port"], 18400)
        self.assertEqual(card["model_name"], "rt-model")
        self.assertTrue(card["has_api_key"])
        self.assertNotIn("rt-secret-key", str(card))


if __name__ == "__main__":
    unittest.main()
