import unittest
from types import SimpleNamespace

from services.gpu_meta_service import detect_gpu_meta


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


class GpuMetaServiceTest(unittest.TestCase):
    def test_parses_name_and_memory(self):
        ssh_stub = _SSHStub("NVIDIA A800-SXM4-80GB, 81920\nNVIDIA A800-SXM4-80GB, 81920\n")
        import services.gpu_meta_service as svc
        original = svc.SSHService
        svc.SSHService = lambda **kw: ssh_stub
        try:
            result = detect_gpu_meta(SimpleNamespace(ip="1.1.1.1", ssh_user="root", ssh_key=None))
        finally:
            svc.SSHService = original
        self.assertEqual(result["gpu_name"], "NVIDIA A800-SXM4-80GB")
        self.assertEqual(result["gpu_memory_mi"], 81920)

    def test_returns_none_on_failure(self):
        ssh_stub = _SSHStub("", exit_code=1)
        import services.gpu_meta_service as svc
        original = svc.SSHService
        svc.SSHService = lambda **kw: ssh_stub
        try:
            result = detect_gpu_meta(SimpleNamespace(ip="1.1.1.1", ssh_user="root", ssh_key=None))
        finally:
            svc.SSHService = original
        self.assertIsNone(result["gpu_name"])
        self.assertIsNone(result["gpu_memory_mi"])


if __name__ == "__main__":
    unittest.main()
