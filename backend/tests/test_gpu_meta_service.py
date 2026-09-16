import unittest
from types import SimpleNamespace

from services.gpu_meta_service import detect_gpu_meta, infer_gpu_from_server_name


class _SSHStub:
    def __init__(self, output, exit_code=0):
        self.output = output
        self.exit_code = exit_code
        self.commands = []

    def exec_command(self, cmd, timeout=60):
        self.commands.append(cmd)
        return self.exit_code, self.output, ""

    def close(self):
        pass


def _server(name=None, **kw):
    payload = {"ip": "1.1.1.1", "ssh_user": "root", "ssh_key": None}
    if name is not None:
        payload["name"] = name
    return SimpleNamespace(**payload)


class GpuMetaServiceTest(unittest.TestCase):
    def test_parses_name_and_memory(self):
        ssh_stub = _SSHStub("NVIDIA A800-SXM4-80GB, 81920\nNVIDIA A800-SXM4-80GB, 81920\n")
        import services.gpu_meta_service as svc
        original = svc.SSHService
        svc.SSHService = lambda **kw: ssh_stub
        try:
            result = detect_gpu_meta(_server())
        finally:
            svc.SSHService = original
        self.assertEqual(result["gpu_name"], "NVIDIA A800-SXM4-80GB")
        self.assertEqual(result["gpu_memory_mi"], 81920)

    def test_returns_none_on_failure_without_name_hint(self):
        ssh_stub = _SSHStub("", exit_code=1)
        import services.gpu_meta_service as svc
        original = svc.SSHService
        svc.SSHService = lambda **kw: ssh_stub
        try:
            result = detect_gpu_meta(_server())
        finally:
            svc.SSHService = original
        self.assertIsNone(result["gpu_name"])
        self.assertIsNone(result["gpu_memory_mi"])

    def test_fallback_to_server_name(self):
        """SSH 失败时按 server.name 中的机型标注兜底（如 75-A800-8卡 → A800 80GB）。"""
        ssh_stub = _SSHStub("", exit_code=1)
        import services.gpu_meta_service as svc
        original = svc.SSHService
        svc.SSHService = lambda **kw: ssh_stub
        try:
            result = detect_gpu_meta(_server(name="75-A800-8卡"))
        finally:
            svc.SSHService = original
        self.assertEqual(result["gpu_name"], "A800")
        self.assertEqual(result["gpu_memory_mi"], 81920)

    def test_ssh_result_wins_over_name_hint(self):
        """SSH 拿到的真实值优先于 server.name 推断。"""
        ssh_stub = _SSHStub("NVIDIA H100-SXM5, 81920\n")
        import services.gpu_meta_service as svc
        original = svc.SSHService
        svc.SSHService = lambda **kw: ssh_stub
        try:
            result = detect_gpu_meta(_server(name="75-A800-8卡"))
        finally:
            svc.SSHService = original
        self.assertEqual(result["gpu_name"], "NVIDIA H100-SXM5")
        self.assertEqual(result["gpu_memory_mi"], 81920)

    def test_infer_from_server_name_direct(self):
        cases = {
            "74-A800-8卡": ("A800", 81920),
            "63-L20-6卡": ("L20", 49152),
            "90-L20-3卡": ("L20", 49152),
            "node-4090D-x": ("4090D", 24564),
            "no-gpu-here": (None, None),
            None: (None, None),
        }
        for name, expected in cases.items():
            got = infer_gpu_from_server_name(name)
            self.assertEqual((got["gpu_name"], got["gpu_memory_mi"]), expected, msg=name)


if __name__ == "__main__":
    unittest.main()
