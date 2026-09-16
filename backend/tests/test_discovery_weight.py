import unittest
from types import SimpleNamespace
from unittest import mock

# 在导入服务前先 stub SSHService，避免真实连接
import services.ssh_service as _ssh_mod


class _SSHStub:
    """模拟远端: 在 /data/models/<name> 路径下发现模型，du 返回固定字节数。"""

    def __init__(self, *args, **kwargs):
        self.commands = []

    def exec_command(self, cmd, timeout=60):
        self.commands.append(cmd)
        if cmd.startswith("find "):
            # 模型在 /data/models/<name> 存在（maxdepth 3 内）
            if cmd.startswith("find /data/models"):
                return (0, "/data/models/qwen-35b\n", "")
            return (0, "", "")
        if cmd.startswith("du -sb"):
            return (0, "70500000000\n", "")
        return (1, "", "")

    def close(self):
        pass


class DiscoverWritesSizeTest(unittest.TestCase):
    """discovery 时把 du 实测值同时写入 ModelLocation.size_bytes 与 Model.weight_bytes。"""

    @mock.patch.object(_ssh_mod, "SSHService", _SSHStub)
    def test_discover_on_server_writes_weight(self):
        import services.model_location_service as svc
        # service 内部 from services.ssh_service import SSHService 已经 bind 到模块级，
        # 所以直接 patch svc.SSHService
        original = svc.SSHService
        svc.SSHService = _SSHStub
        try:
            from sqlalchemy import create_engine
            from sqlalchemy.orm import sessionmaker
            from sqlalchemy.pool import StaticPool
            from database.models import Base, Model, Server, ModelLocation

            engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
            Base.metadata.create_all(engine)
            Session = sessionmaker(bind=engine)
            db = Session()
            server = Server(name="s", ip="1.1.1.1", ssh_user="root")
            model = Model(name="qwen-35b", path="", gpu_required=1)
            db.add_all([server, model])
            db.commit()
            db.refresh(server); db.refresh(model)

            result = svc.discover_on_server(db, model.id, server.id)
            self.assertTrue(result["found"])
            self.assertEqual(result["path"], "/data/models/qwen-35b")
            self.assertEqual(result["size_bytes"], 70_500_000_000)
            # 关键: weight_bytes 被远端实测值反写
            db.refresh(model)
            self.assertEqual(model.weight_bytes, 70_500_000_000)
            # 后续估算直接用实测值
            est = svc.estimate_gpus_per_gpu_type(
                model, [SimpleNamespace(id=server.id, gpu_name="A800", gpu_memory_mi=81920)]
            )
            # 70.5GB + 15GB = 85.5GB / 80GB 单卡 → 2 卡
            self.assertEqual(est[0]["cards"], 2)
        finally:
            svc.SSHService = original

    @mock.patch.object(_ssh_mod, "SSHService", _SSHStub)
    def test_discover_finds_nested_model_dir(self):
        """模型在 <root>/<user>/llm_models/<name> 二级目录下也要能找到（74 服务器场景）。"""
        import services.model_location_service as svc
        original = svc.SSHService

        class _NestedSSHStub(_SSHStub):
            def exec_command(self, cmd, timeout=60):
                if cmd.startswith("find "):
                    if cmd.startswith("find /home "):
                        return (0, "/home/qjsys/llm_models/qwen-35b\n", "")
                    return (0, "", "")
                return super().exec_command(cmd, timeout)

        svc.SSHService = _NestedSSHStub
        try:
            from sqlalchemy import create_engine
            from sqlalchemy.orm import sessionmaker
            from sqlalchemy.pool import StaticPool
            from database.models import Base, Model, Server

            engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
            Base.metadata.create_all(engine)
            Session = sessionmaker(bind=engine)
            db = Session()
            server = Server(name="s", ip="1.1.1.1", ssh_user="root")
            model = Model(name="qwen-35b", path="", gpu_required=1)
            db.add_all([server, model])
            db.commit()
            db.refresh(server); db.refresh(model)

            result = svc.discover_on_server(db, model.id, server.id)
            self.assertTrue(result["found"])
            self.assertEqual(result["path"], "/home/qjsys/llm_models/qwen-35b")
        finally:
            svc.SSHService = original


if __name__ == "__main__":
    unittest.main()
