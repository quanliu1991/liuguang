"""R3 部署分级超时测试。"""
import unittest

from services.deploy_service import readiness_timeout_for_weight


class ReadinessTimeoutTest(unittest.TestCase):
    """按 weight_bytes 分档的就绪超时（PRD 风险表：≥60GB 给足时间防误杀）。"""

    def test_unknown_weight_gets_middle_tier(self):
        self.assertEqual(readiness_timeout_for_weight(None), 900)
        self.assertEqual(readiness_timeout_for_weight(0), 900)

    def test_small_model(self):
        # 7B ≈ 14GB → 15 分钟
        self.assertEqual(readiness_timeout_for_weight(14 * 1024**3), 900)

    def test_medium_model(self):
        # 35B ≈ 67GB？不对——35B 权重约 70GB 落最高档；20–60GB 是中档
        self.assertEqual(readiness_timeout_for_weight(20 * 1024**3), 1500)
        self.assertEqual(readiness_timeout_for_weight(59 * 1024**3), 1500)

    def test_large_model(self):
        # 70GB+（消息 47 的 Qwen3.6-35B-A3B ≈ 67GB）→ 40 分钟
        self.assertEqual(readiness_timeout_for_weight(67 * 1024**3), 2400)
        self.assertEqual(readiness_timeout_for_weight(200 * 1024**3), 2400)

    def test_boundaries(self):
        # 恰好 60GB 落高档（>= 含边界）
        self.assertEqual(readiness_timeout_for_weight(60 * 1024**3), 2400)
        self.assertEqual(readiness_timeout_for_weight(20 * 1024**3), 1500)


class ReapStaleActionsTest(unittest.TestCase):
    """卡死动作兜底收割。"""

    def test_reap_marks_stale_running_failed(self):
        import os
        import tempfile
        from datetime import datetime, timedelta
        from unittest.mock import patch

        os.environ.setdefault("LIUGUANG_DB_PATH", tempfile.mktemp(suffix=".db"))
        from database.models import AgentAction, Base, SessionLocal, init_db
        from services.deploy_service import reap_stale_agent_deploy_actions

        engine_patch = None
        # 用独立内存库跑：patch SessionLocal 到临时引擎
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        tmpfile = tempfile.mktemp(suffix=".db")
        engine = create_engine(f"sqlite:///{tmpfile}")
        factory = sessionmaker(bind=engine)
        Base.metadata.create_all(engine)

        old = datetime.utcnow() - timedelta(minutes=800)
        with factory() as s:
            s.add(AgentAction(
                id=1, conversation_id=1, action_type="deploy",
                status="running", params_json="{}", params_hash="x" * 64, updated_at=old,
            ))
            s.add(AgentAction(
                id=2, conversation_id=1, action_type="deploy",
                status="succeeded", params_json="{}", params_hash="y" * 64, updated_at=old,
            ))
            s.commit()

        # reap 内部 `from database.models import ... SessionLocal` → patch 模块属性即可
        import database.models as dm
        with patch.object(dm, "SessionLocal", factory):
            reaped = reap_stale_agent_deploy_actions(max_age_minutes=720)
        self.assertEqual(reaped, 1)

        with factory() as s:
            a1 = s.get(AgentAction, 1)
            a2 = s.get(AgentAction, 2)
            self.assertEqual(a1.status, "failed")
            self.assertIn("终结", a1.error)
            self.assertEqual(a2.status, "succeeded")  # 不动已完成的

        engine.dispose()
        os.path.exists(tmpfile) and os.remove(tmpfile)


if __name__ == "__main__":
    unittest.main()
