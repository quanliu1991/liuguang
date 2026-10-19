"""R4 监控配置化测试：目标从 deployments 派生 + 热加载 + 例外合并。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from services.code_audit_monitor_service import (
    _load_config,
    resolve_services_from_deployments,
)


def _make_db_rows(pairs):
    """pairs: [(deploy_port, service_name, proto, ip), ...] → 模拟 join 结果。"""
    rows = []
    for port, name, proto, ip in pairs:
        deploy = MagicMock()
        deploy.port = port
        deploy.service_name = name
        deploy.protocol = proto
        server = MagicMock()
        server.ip = ip
        rows.append((deploy, server))
    db = MagicMock()
    chain = db.query.return_value.join.return_value
    chain.filter.return_value.filter.return_value.all.return_value = rows
    return db


class ResolveServicesTest(unittest.TestCase):
    def test_derived_from_running_deployments(self):
        db = _make_db_rows([
            (8400, "vllm-dsv4f", "http", "10.20.152.75"),
            (34001, "qwen36", "http", "10.50.80.63"),
        ])
        config = {"extra_targets": [], "exclude_urls": []}
        targets = resolve_services_from_deployments(db, config)
        urls = [t["url"] for t in targets]
        self.assertIn("http://10.20.152.75:8400", urls)
        self.assertIn("http://10.50.80.63:34001", urls)
        self.assertEqual(len(targets), 2)

    def test_extra_targets_merged_dedup(self):
        db = _make_db_rows([(8400, "dsv4f", "http", "10.20.152.75")])
        config = {
            "extra_targets": [
                "http://10.20.152.50:34004",  # 平台外例外
                "http://10.20.152.75:8400",   # 与派生重复 → 去重
            ],
        }
        targets = resolve_services_from_deployments(db, config)
        urls = [t["url"] for t in targets]
        self.assertEqual(len(urls), len(set(urls)))
        self.assertIn("http://10.20.152.50:34004", urls)
        self.assertEqual(urls.count("http://10.20.152.75:8400"), 1)

    def test_exclude_urls_respected(self):
        db = _make_db_rows([(8400, "a", "http", "1.1.1.1"), (8401, "b", "http", "1.1.1.1")])
        config = {"exclude_urls": ["http://1.1.1.1:8400"]}
        targets = resolve_services_from_deployments(db, config)
        urls = [t["url"] for t in targets]
        self.assertNotIn("http://1.1.1.1:8400", urls)
        self.assertIn("http://1.1.1.1:8401", urls)

    def test_https_protocol_deploy(self):
        db = _make_db_rows([(443, "s", "https", "2.2.2.2")])
        targets = resolve_services_from_deployments(db, {})
        self.assertEqual(targets[0]["url"], "https://2.2.2.2:443")

    def test_legacy_services_key_still_works(self):
        """老配置（只有 services 键）兼容：无部署时也返回配置目标。"""
        db = _make_db_rows([])
        config = {"services": ["http://3.3.3.3:9000"]}
        targets = resolve_services_from_deployments(db, config)
        self.assertEqual(targets[0]["url"], "http://3.3.3.3:9000")

    def test_name_taken_from_service_name(self):
        db = _make_db_rows([(8400, "vllm-dsv4f", "http", "1.1.1.1")])
        targets = resolve_services_from_deployments(db, {})
        self.assertEqual(targets[0]["name"], "vllm-dsv4f")


class HotReloadTest(unittest.TestCase):
    def test_config_reload_on_mtime_change(self):
        import os
        import services.code_audit_monitor_service as svc
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"grafana_url_template": "v1"}, f)
            path = Path(f.name)
        old_cache = dict(svc._config_cache)
        old_mtime = svc._config_mtime
        try:
            with patch.object(svc, "CONFIG_PATH", path):
                cfg1 = _load_config()
                self.assertEqual(cfg1["grafana_url_template"], "v1")
                # 修改文件并强制推进 mtime（同 ns 内写入时 mtime 可能不变）
                path.write_text(json.dumps({"grafana_url_template": "v2"}), encoding="utf-8")
                os.utime(path, ns=(0, 1_000_000))
                cfg2 = _load_config()
                self.assertEqual(cfg2["grafana_url_template"], "v2")
        finally:
            os.unlink(path)
            svc._config_cache = old_cache
            svc._config_mtime = old_mtime


if __name__ == "__main__":
    unittest.main()
