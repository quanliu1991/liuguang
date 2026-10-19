"""标准部署 API 回归测试：preview 分支 / RuntimeError→400 / 参数组装。

背景（回归的 bug）：
1. standard_deploy 的 preview_only 分支引用了 _build_standard_deploy_payload
   内部的局部变量 profile_row/target → NameError 被吞，预览永远没有启动命令。
2. 只捕获 ValueError，pick_free_gpus/pick_free_port 的 RuntimeError（空闲卡不足/
   端口占满）会变 500；应与 clone_deploy 一致转 400。
"""
import unittest
from datetime import datetime
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, Deployment, Model, Server, StandardProfile
from services.deploy_service import image_ref_key

SWR = "swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/vllm/vllm-openai:v0.20.2"


def _make_app(db):
    """构造只挂 standard-deploy 路由的迷你 app（避免拖起完整 app 的调度器）。"""
    import app as appmod
    from fastapi import Depends

    def override_db():
        try:
            yield db
        finally:
            pass

    mini = FastAPI()
    mini.post("/api/standard-deploy")(appmod.standard_deploy)
    mini.dependency_overrides[appmod.get_db] = override_db
    return TestClient(mini)


class StandardDeployApiTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.server = Server(
            name="srv-a800", ip="10.0.0.1", ssh_user="root", gpu_count=8,
            gpu_name="NVIDIA A800-SXM4-80GB", gpu_memory_mi=81920,
        )
        self.model = Model(name="Qwen3-32B", gpu_required=2, weight_bytes=65_000_000_000)
        self.db.add_all([self.server, self.model])
        self.db.commit()
        self.profile = StandardProfile(
            model_id=self.model.id, gpu_type="A800",
            image_ref=SWR, image_key=image_ref_key(SWR),
            template_name="vllm-chat", service_type="chat", gpu_count=2,
            base_port=34001, success_count=1, last_success_at=datetime.utcnow(),
        )
        self.db.add(self.profile)
        self.db.add(Deployment(
            service_name="other-svc", server_id=self.server.id, model_id=self.model.id,
            image=SWR, port=34099, gpus="6,7", status="running",
        ))
        self.db.commit()
        self.db.refresh(self.profile)
        self.client = _make_app(self.db)

    def tearDown(self):
        self.db.close()

    def _ssh_stub(self):
        """SSH 替身：docker info 报 nvidia runtime，test -e 全部存在。"""
        class _FakeSSH:
            def exec_command(self, cmd, timeout=120):
                if "docker info" in cmd:
                    return 0, '{"nvidia":{}}', ""
                if "test -e" in cmd or "ls -1" in cmd:
                    return 0, "OK\n", ""
                if "find" in cmd and "safetensors" in cmd:
                    return 0, "x.safetensors", ""
                return 0, "", ""

            def close(self):
                pass

        return _FakeSSH()

    def test_preview_includes_docker_run_not_nameerror(self):
        """preview_only 必须带出 docker_run（回归：NameError 被吞后永远为空）。"""
        with patch("services.deployment_clone_service.pick_free_gpus", return_value=[0, 1]), \
             patch("services.deployment_clone_service.pick_free_port", return_value=34001), \
             patch("services.ssh_service.SSHService", side_effect=lambda **kw: self._ssh_stub()):
            resp = self.client.post("/api/standard-deploy", json={
                "model_id": self.model.id, "profile_id": self.profile.id, "preview_only": True,
            })
        self.assertEqual(resp.status_code, 200)
        preview = resp.json()["preview"]
        self.assertIn("docker run", preview["docker_run"])
        self.assertNotIn("command_error", preview)
        self.assertEqual(preview["gpus"], "0,1")
        self.assertEqual(preview["port"], 34001)

    def test_runtime_error_maps_to_400(self):
        """空闲卡不足（RuntimeError）→ 400 带 detail，不是 500。"""
        with patch(
            "services.deployment_clone_service.pick_free_gpus",
            side_effect=RuntimeError("目标服务器 srv-a800 空闲 GPU 不足: 需要 2 张, 仅 1 张空闲 ([0])"),
        ):
            resp = self.client.post("/api/standard-deploy", json={
                "model_id": self.model.id, "profile_id": self.profile.id, "preview_only": True,
            })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("空闲 GPU 不足", resp.json()["detail"])

    def test_port_exhaustion_maps_to_400(self):
        with patch(
            "services.deployment_clone_service.pick_free_gpus", return_value=[0, 1],
        ), patch(
            "services.deployment_clone_service.pick_free_port",
            side_effect=RuntimeError("端口 34001~34050 都被占用"),
        ):
            resp = self.client.post("/api/standard-deploy", json={
                "model_id": self.model.id, "profile_id": self.profile.id, "preview_only": True,
            })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("都被占用", resp.json()["detail"])

    def test_unverified_profile_rejected(self):
        self.profile.success_count = 0
        self.profile.is_locked = 0
        self.db.commit()
        resp = self.client.post("/api/standard-deploy", json={
            "model_id": self.model.id, "profile_id": self.profile.id, "preview_only": True,
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("未经验证", resp.json()["detail"])

    def test_service_name_conflict_gets_suffix(self):
        """同名服务已存在 → 自动加 -2 后缀，不是直接 400。"""
        self.db.add(Deployment(
            service_name="qwen3-32b-a800", server_id=self.server.id, model_id=self.model.id,
            image=SWR, port=34002, gpus="4,5", status="running",
        ))
        self.db.commit()
        from app import _build_standard_deploy_payload, StandardDeployRequest
        req = StandardDeployRequest(model_id=self.model.id, profile_id=self.profile.id, preview_only=True)
        with patch("services.deployment_clone_service.pick_free_gpus", return_value=[0, 1]), \
             patch("services.deployment_clone_service.pick_free_port", return_value=34001):
            payload = _build_standard_deploy_payload(self.db, req)
        self.assertEqual(payload["create_req"].service_name, "qwen3-32b-a800-2")


if __name__ == "__main__":
    unittest.main()
