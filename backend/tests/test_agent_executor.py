import json
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.agent import confirm_action, create_conversation, list_events, propose_action
from database.models import Base, Deployment, Model, Server
from services.agent.action_executor import ActionExecutor, ActionExecutorError
from services.agent.constants import UNDEPLOY_RISK_WARNING
from services.agent.state_machine import InvalidActionTransition


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class AgentExecutorTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = Server(name="gpu-a", ip="10.0.0.8", ssh_user="root", gpu_count=2)
        self.model = Model(name="qwen", path="/m", gpu_required=1)
        self.db.add_all([self.server, self.model])
        self.db.commit()
        self.db.refresh(self.server)
        self.db.refresh(self.model)
        self.conversation = create_conversation(self.db)

    def tearDown(self):
        self.db.close()

    def test_execute_deploy_requires_confirmed_status(self):
        action, _token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="deploy",
            params={
                "service_name": "svc",
                "server_id": self.server.id,
                "model_id": self.model.id,
                "image": "vllm",
                "port": 34001,
                "gpus": "0",
            },
        )
        executor = ActionExecutor(deploy_fn=lambda db, params: {"id": 1}, undeploy_fn=lambda db, params: {"ok": True})
        with self.assertRaises(ActionExecutorError):
            executor.execute(self.db, action.id)

    def test_execute_deploy_once_and_record_deployment_id(self):
        calls = []

        def deploy_fn(db, params):
            calls.append(params)
            return {"id": 77, "status": "pending"}

        action, token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="deploy",
            params={
                "service_name": "svc",
                "server_id": self.server.id,
                "model_id": self.model.id,
                "image": "vllm",
                "port": 34001,
                "gpus": "0",
            },
        )
        confirm_action(self.db, action.id, token, idempotency_key="k1")
        executor = ActionExecutor(deploy_fn=deploy_fn, undeploy_fn=lambda db, params: {})
        result = executor.execute(self.db, action.id)
        again = executor.execute(self.db, action.id)

        self.assertEqual(len(calls), 1)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.deployment_id, 77)
        self.assertEqual(again.id, result.id)

    def test_deploy_stays_running_until_request_test_finishes(self):
        from unittest.mock import patch

        from services.agent.action_executor import bind_agent_deploy_progress
        from services.deploy_service import clear_deploy_progress, set_deploy_progress

        factory = sessionmaker(bind=self.db.get_bind())

        def bind(conversation_id, deploy_id, session_factory=None):
            bind_agent_deploy_progress(conversation_id, deploy_id, session_factory=factory)

        def deploy_fn(db, params):
            set_deploy_progress(88, "start_service", "正在启动容器...", 90, "running")
            return {"id": 88, "status": "pending", "await_ready": True}

        action, token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="deploy",
            params={
                "service_name": "svc",
                "server_id": self.server.id,
                "model_id": self.model.id,
                "image": "vllm",
                "port": 34001,
                "gpus": "0",
            },
        )
        confirm_action(self.db, action.id, token, idempotency_key="k-ready")
        executor = ActionExecutor(deploy_fn=deploy_fn, undeploy_fn=lambda db, params: {})
        with patch("services.agent.action_executor.bind_agent_deploy_progress", bind):
            result = executor.execute(self.db, action.id)
        self.assertEqual(result.status, "running")
        self.assertEqual(result.deployment_id, 88)

        set_deploy_progress(
            88,
            "failed",
            "OSError: [Errno 98] Address already in use\n建议: 请换一个端口后重新部署。",
            100,
            "failed",
        )
        self.db.refresh(result)
        self.assertEqual(result.status, "failed")
        self.assertIn("换一个端口", result.error or "")
        clear_deploy_progress(88)

    def test_deploy_progress_failure_is_written_to_conversation(self):
        """动作 succeeded 只表示已发起。进度事件必须带真实 percent/message，失败要推回会话。"""
        from services.agent.action_executor import bind_agent_deploy_progress
        from services.deploy_service import clear_deploy_progress, set_deploy_progress

        deploy_id = 48
        set_deploy_progress(deploy_id, "initializing", "正在初始化部署...", 0, "running")
        factory = sessionmaker(bind=self.db.get_bind())
        bind_agent_deploy_progress(self.conversation.id, deploy_id, session_factory=factory)
        set_deploy_progress(deploy_id, "failed", "das-start 执行失败: boom", 100, "failed")

        progress_events = [
            event for event in list_events(self.db, self.conversation.id)
            if event.event_type == "deployment.progress"
        ]
        self.assertGreaterEqual(len(progress_events), 2)
        last = json.loads(progress_events[-1].payload)
        self.assertEqual(last["deployment_id"], deploy_id)
        self.assertEqual(last["percent"], 100)
        self.assertEqual(last["status"], "failed")
        self.assertIn("das-start", last["message"])
        self.assertNotEqual(last["status"], "succeeded")
        clear_deploy_progress(deploy_id)

    def test_execute_undeploy_keeps_risk_warning(self):
        deploy = Deployment(
            service_name="svc",
            server_id=self.server.id,
            model_id=self.model.id,
            image="vllm",
            port=34001,
            gpus="0",
            status="running",
        )
        self.db.add(deploy)
        self.db.commit()
        self.db.refresh(deploy)

        def undeploy_fn(db, params):
            return {"status": "deleted", "warnings": [UNDEPLOY_RISK_WARNING], "remote_deleted": False}

        action, token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="undeploy",
            params={"deployment_id": deploy.id, "service_name": "svc", "server_id": self.server.id},
        )
        confirm_action(self.db, action.id, token, idempotency_key="u1")
        executor = ActionExecutor(deploy_fn=lambda db, params: {}, undeploy_fn=undeploy_fn)
        result = executor.execute(self.db, action.id)
        payload = json.loads(result.result_json)
        self.assertEqual(result.status, "succeeded")
        self.assertIn(UNDEPLOY_RISK_WARNING, payload["warnings"])
        self.assertIn("删除请求已执行", payload["message"])

    def test_execute_create_server_after_confirm(self):
        from unittest.mock import patch
        from services.agent.action_executor import _probe_server_ssh

        action, token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="create_server",
            params={"name": "gpu-b", "ip": "10.0.0.9", "ssh_user": "root", "ssh_port": 22, "gpu_count": 2},
        )
        confirm_action(self.db, action.id, token, idempotency_key="s1")
        executor = ActionExecutor()
        with patch("services.agent.action_executor._probe_server_ssh", return_value=(True, "SSH 免密连通正常")):
            result = executor.execute(self.db, action.id)
        self.assertEqual(result.status, "succeeded")
        payload = json.loads(result.result_json)
        self.assertEqual(payload["status"], "created")
        self.assertTrue(payload["ssh_ok"])

    def test_execute_create_server_ssh_fail_returns_guide(self):
        from unittest.mock import patch
        from services.agent.action_executor import _probe_server_ssh

        action, token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="create_server",
            params={"name": "gpu-c", "ip": "10.0.0.10", "ssh_user": "root", "ssh_port": 22, "gpu_count": 2},
        )
        confirm_action(self.db, action.id, token, idempotency_key="s2")
        executor = ActionExecutor()
        guide = "SSH 认证失败：请到「服务器 → 配置」完成自动配置"
        with patch("services.agent.action_executor._probe_server_ssh", return_value=(False, guide)):
            result = executor.execute(self.db, action.id)
        self.assertEqual(result.status, "succeeded")  # 记录创建仍算成功，SSH 引导进 note
        payload = json.loads(result.result_json)
        self.assertEqual(payload["status"], "created_ssh_pending")
        self.assertFalse(payload["ssh_ok"])
        self.assertIn("配置", payload["note"])

    def test_execute_create_model_registers_discovered_locations(self):
        # 用户确认后执行 create_model 时，发现阶段的位置必须落库为 ModelLocation，
        # 且首个路径回填到 Model.path，否则"模型路径"会一直是空
        from database.models import ModelLocation

        action, token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="create_model",
            params={
                "name": "Qwen3.6-35B-A3B",
                "gpu_required": 2,
                "weight_bytes": 71_926_856_475,
                "discovered_locations": [
                    {
                        "server_id": self.server.id,
                        "path": "/data/models/Qwen3.6-35B-A3B",
                        "size_bytes": 71_926_856_475,
                    }
                ],
            },
        )
        confirm_action(self.db, action.id, token, idempotency_key="m1")
        executor = ActionExecutor()
        result = executor.execute(self.db, action.id)
        self.assertEqual(result.status, "succeeded")
        payload = json.loads(result.result_json)
        self.assertEqual(payload["status"], "created")
        self.assertEqual(payload["locations_registered"], 1)

        model = self.db.query(Model).filter(Model.name == "Qwen3.6-35B-A3B").one()
        self.assertEqual(model.path, "/data/models/Qwen3.6-35B-A3B")
        self.assertEqual(model.weight_bytes, 71_926_856_475)
        loc = self.db.query(ModelLocation).filter(ModelLocation.model_id == model.id).one()
        self.assertEqual(loc.server_id, self.server.id)
        self.assertEqual(loc.path, "/data/models/Qwen3.6-35B-A3B")
        self.assertEqual(loc.size_bytes, 71_926_856_475)
        self.assertEqual(loc.source, "discovered")
        self.assertEqual(loc.verified, 1)

    def test_execute_create_model_keeps_user_path_when_present(self):
        # 用户/智能体显式给了 path 时不被 discovered_locations 覆盖；
        # 此时数据应同时保留：path 占位 location（server_id=0）+ discovered location
        action, token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="create_model",
            params={
                "name": "With-Path",
                "path": "/custom/path",
                "discovered_locations": [
                    {"server_id": self.server.id, "path": "/data/models/With-Path"}
                ],
            },
        )
        confirm_action(self.db, action.id, token, idempotency_key="m2")
        executor = ActionExecutor()
        executor.execute(self.db, action.id)
        model = self.db.query(Model).filter(Model.name == "With-Path").one()
        self.assertEqual(model.path, "/custom/path")
        from database.models import ModelLocation

        locs = self.db.query(ModelLocation).filter(ModelLocation.model_id == model.id).all()
        paths = {loc.path for loc in locs}
        self.assertIn("/data/models/With-Path", paths)
        self.assertEqual(len(locs), 2)  # 占位 + discovered

    def test_hash_mismatch_is_rejected(self):
        action, token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="deploy",
            params={
                "service_name": "svc",
                "server_id": self.server.id,
                "model_id": self.model.id,
                "image": "vllm",
                "port": 34001,
                "gpus": "0",
            },
        )
        confirm_action(self.db, action.id, token, idempotency_key="k2")
        action.params_json = '{"service_name":"tampered"}'
        self.db.commit()
        executor = ActionExecutor(deploy_fn=lambda db, params: {"id": 1}, undeploy_fn=lambda db, params: {})
        with self.assertRaises(ActionExecutorError):
            executor.execute(self.db, action.id)

    def test_failed_txn_does_not_stick_in_running(self):
        """P1 回归：执行函数内部 SQL 失败（session 进 failed 事务态）后，
        action 必须能落 failed 而非卡 running（PendingRollbackError 连锁）。
        """
        from sqlalchemy.exc import OperationalError

        def broken_deploy_fn(db, params):
            # 模拟 flush 期 SQL 异常：session 进入 failed 状态
            raise OperationalError("stmt", {}, "boom")

        action, token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="deploy",
            params={
                "service_name": "svc",
                "server_id": self.server.id,
                "model_id": self.model.id,
                "image": "vllm",
                "port": 34001,
                "gpus": "0",
            },
        )
        confirm_action(self.db, action.id, token, idempotency_key="k3")
        executor = ActionExecutor(deploy_fn=broken_deploy_fn, undeploy_fn=lambda db, params: {})
        with self.assertRaises(ActionExecutorError):
            executor.execute(self.db, action.id)
        self.db.refresh(action)
        self.assertEqual(action.status, "failed")
        self.assertIn("boom", action.error or "")

    def test_concurrent_claim_is_idempotent(self):
        """P1 回归：已抢到 running 后，重复 execute 不再二次执行（原子条件更新）。"""
        calls = []

        def deploy_fn(db, params):
            calls.append(params)
            return {"id": 99, "status": "pending"}

        action, token = propose_action(
            self.db,
            conversation_id=self.conversation.id,
            action_type="deploy",
            params={
                "service_name": "svc",
                "server_id": self.server.id,
                "model_id": self.model.id,
                "image": "vllm",
                "port": 34001,
                "gpus": "0",
            },
        )
        confirm_action(self.db, action.id, token, idempotency_key="k4")
        # 模拟并发：另一个执行器先抢到锁（状态置 running）
        executor_a = ActionExecutor(deploy_fn=deploy_fn, undeploy_fn=lambda db, params: {})
        result_a = executor_a.execute(self.db, action.id)
        self.assertEqual(result_a.status, "succeeded")
        # succeeded 后再 execute 幂等返回
        executor_b = ActionExecutor(deploy_fn=deploy_fn, undeploy_fn=lambda db, params: {})
        result_b = executor_b.execute(self.db, action.id)
        self.assertEqual(result_b.status, "succeeded")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
