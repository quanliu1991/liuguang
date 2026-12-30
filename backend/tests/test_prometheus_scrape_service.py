"""prometheus_scrape_service 单测：按协议插入目标、去重、缺 job 不改文件。

写文件和 docker restart 都被替换，不碰真实 Prometheus 配置和容器。
"""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.prometheus_scrape_service import (  # noqa: E402
    _persist_config,
    _restart_prometheus,
    register_model_target,
)


SAMPLE = """\
scrape_configs:
  - job_name: 'HengNao_model'
    scheme: https
    static_configs:
      - targets:
          - "hn-chat-v4:34001"
          - "10.20.152.55:34006"
    tls_config:
      insecure_skip_verify: true

  - job_name: 'HengNao_model_http'
    scheme: http
    static_configs:
      - targets:
          - '10.20.152.55:34001'
    tls_config:
      insecure_skip_verify: true

  - job_name: 'dcgm_exporter'
    static_configs:
      - targets: ['hn-dcgm-exporter:9400']
"""


class RegisterTargetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False)
        self.tmp.write(SAMPLE)
        self.tmp.close()
        self.addCleanup(lambda: os.path.exists(self.tmp.name) and os.unlink(self.tmp.name))
        self.env = patch.dict(os.environ, {"LIUGUANG_PROMETHEUS_CONFIG": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)

        def write_direct(path, text):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)

        self.persist = patch(
            "services.prometheus_scrape_service._persist_config", side_effect=write_direct
        )
        self.persist_mock = self.persist.start()
        self.addCleanup(self.persist.stop)
        self.restart = patch("services.prometheus_scrape_service._restart_prometheus")
        self.restart_mock = self.restart.start()
        self.addCleanup(self.restart.stop)

    def _text(self) -> str:
        with open(self.tmp.name, encoding="utf-8") as fh:
            return fh.read()

    def test_https_appends_to_https_job_only(self):
        changed = register_model_target("10.1.2.3", 34009, "https")
        self.assertTrue(changed)
        text = self._text()
        parts = text.split("job_name:")
        https_block, http_block = parts[1], parts[2]
        self.assertIn('- "10.1.2.3:34009"', https_block)
        self.assertNotIn("10.1.2.3:34009", http_block)
        self.assertLess(
            https_block.index('- "10.1.2.3:34009"'),
            https_block.index("tls_config:"),
        )
        self.assertIn("job_name: 'dcgm_exporter'", text)
        self.restart_mock.assert_called_once()

    def test_http_and_empty_protocol_append_to_http_job(self):
        self.assertTrue(register_model_target("10.9.9.9", 80, "http"))
        self.assertIn('- "10.9.9.9:80"', self._text().split("HengNao_model_http", 1)[1])
        self.restart_mock.reset_mock()
        self.assertTrue(register_model_target("10.8.8.8", 81, ""))
        http_block = self._text().split("HengNao_model_http", 1)[1]
        self.assertIn('- "10.8.8.8:81"', http_block.split("job_name:", 1)[0])
        self.restart_mock.assert_called_once()

    def test_duplicate_ignores_quotes_and_skips_restart(self):
        self.assertFalse(register_model_target("10.20.152.55", 34006, "https"))
        self.assertFalse(register_model_target("10.20.152.55", 34001, "http"))
        self.assertEqual(self._text(), SAMPLE)
        self.persist_mock.assert_not_called()
        self.restart_mock.assert_not_called()

    def test_same_address_in_other_job_is_not_a_duplicate(self):
        self.assertTrue(register_model_target("10.20.152.55", 34006, "http"))
        http_block = self._text().split("HengNao_model_http", 1)[1].split("job_name:", 1)[0]
        self.assertIn('- "10.20.152.55:34006"', http_block)

    def test_missing_job_leaves_file_unchanged(self):
        with open(self.tmp.name, "w", encoding="utf-8") as fh:
            fh.write("scrape_configs:\n  - job_name: 'dcgm_exporter'\n")
        original = self._text()
        self.assertFalse(register_model_target("10.1.2.3", 1, "https"))
        self.assertEqual(self._text(), original)
        self.persist_mock.assert_not_called()
        self.restart_mock.assert_not_called()


class PersistAndRestartTest(unittest.TestCase):
    def test_persist_restores_owner_and_mode(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as fh:
            fh.write("old\n")
            path = fh.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        os.chmod(path, 0o640)
        st = os.stat(path)
        with patch("services.prometheus_scrape_service.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0)
            _persist_config(path, "new: true\n")
        cmds = [call.args[0] for call in run.call_args_list]
        self.assertEqual(cmds[0][:3], ["sudo", "-n", "cp"])
        self.assertEqual(cmds[0][-1], path)
        self.assertEqual(
            cmds[1],
            ["sudo", "-n", "chown", f"{st.st_uid}:{st.st_gid}", path],
        )
        self.assertEqual(cmds[2], ["sudo", "-n", "chmod", "640", path])

    def test_restart_uses_docker(self):
        with patch("services.prometheus_scrape_service.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0)
            _restart_prometheus()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][:2], ["docker", "restart"])
        self.assertEqual(run.call_args.args[0][2], "hn-prometheus")


if __name__ == "__main__":
    unittest.main()
