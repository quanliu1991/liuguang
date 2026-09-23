import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, AgentAction, AgentAuditLog, AgentConversation, AgentEvent, AgentMessage
from api.agent import (
    ActionConfirmError,
    cancel_action,
    confirm_action,
    create_conversation,
    create_message,
    delete_conversation,
    expire_stale_actions,
    get_action,
    get_conversation,
    list_conversations,
    list_messages,
    propose_action,
    to_action_response,
)
from services.agent.constants import UNDEPLOY_RISK_WARNING


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class AgentPersistenceTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()

    def tearDown(self):
        self.db.close()

    def test_create_conversation_and_messages(self):
        conversation = create_conversation(self.db, title="部署助手")
        user_msg = create_message(self.db, conversation.id, role="user", content="帮我部署模型")
        assistant_msg = create_message(
            self.db,
            conversation.id,
            role="assistant",
            content="请确认参数",
            event_type="message.completed",
        )

        stored = get_conversation(self.db, conversation.id)
        messages = list_messages(self.db, conversation.id)
        listed = list_conversations(self.db)

        self.assertEqual(stored.title, "部署助手")
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0].id, user_msg.id)
        self.assertEqual(messages[1].id, assistant_msg.id)
        self.assertEqual(listed[0].id, conversation.id)

    def test_user_message_renames_placeholder_title(self):
        conversation = create_conversation(self.db)
        create_message(self.db, conversation.id, role="user", content="帮我在空闲 GPU 上部署一个对话模型")
        stored = get_conversation(self.db, conversation.id)
        self.assertEqual(stored.title, "帮我在空闲 GPU 上部署一个对话模型")

        long_text = "查" * 40
        another = create_conversation(self.db, title="智能体会话")
        create_message(self.db, another.id, role="user", content=long_text)
        renamed = get_conversation(self.db, another.id)
        self.assertEqual(renamed.title, ("查" * 28) + "…")
        self.assertEqual(len(renamed.title), 29)

    def test_later_message_keeps_auto_title(self):
        conversation = create_conversation(self.db)
        create_message(self.db, conversation.id, role="user", content="哪台服务器还有空闲显卡")
        create_message(self.db, conversation.id, role="user", content="再看一下 75 的显存")
        self.assertEqual(get_conversation(self.db, conversation.id).title, "哪台服务器还有空闲显卡")

    def test_list_backfills_placeholder_title_from_first_message(self):
        conversation = create_conversation(self.db, title="新对话")
        self.db.add(AgentMessage(conversation_id=conversation.id, role="user", content="汇总已接入的服务器"))
        self.db.commit()
        listed = list_conversations(self.db)
        self.assertEqual(listed[0].title, "汇总已接入的服务器")

    def test_propose_action_stores_hash_token_and_redacted_response(self):
        conversation = create_conversation(self.db)
        action, raw_token = propose_action(
            self.db,
            conversation_id=conversation.id,
            action_type="deploy",
            params={"server_id": 1, "api_key": "sk-live"},
        )

        stored = get_action(self.db, action.id)
        response = to_action_response(stored, include_token=True, raw_token=raw_token)

        self.assertEqual(stored.status, "proposed")
        self.assertEqual(stored.params_hash, hashlib.sha256(stored.params_json.encode("utf-8")).hexdigest())
        self.assertNotEqual(stored.confirm_token, raw_token)
        self.assertEqual(stored.confirm_token, hashlib.sha256(raw_token.encode("utf-8")).hexdigest())
        self.assertEqual(response["params"]["api_key"], "[REDACTED]")
        self.assertEqual(response["confirm_token"], raw_token)
        self.assertIsNone(json.loads(stored.params_json).get("ssh_key"))

    def test_confirm_action_is_one_time_and_idempotent(self):
        conversation = create_conversation(self.db)
        action, raw_token = propose_action(
            self.db,
            conversation_id=conversation.id,
            action_type="undeploy",
            params={"deployment_id": 9},
        )

        first = confirm_action(self.db, action.id, raw_token, idempotency_key="click-1")
        second = confirm_action(self.db, action.id, raw_token, idempotency_key="click-1")

        self.assertEqual(first.status, "confirmed")
        self.assertEqual(second.id, first.id)
        self.assertEqual(first.idempotency_key, "click-1")
        self.assertIn(UNDEPLOY_RISK_WARNING, json.loads(first.result_json or "{}").get("warnings", []))

        with self.assertRaises(ActionConfirmError):
            confirm_action(self.db, action.id, raw_token, idempotency_key="click-2")

    def test_confirm_rejects_tampered_or_expired_token(self):
        conversation = create_conversation(self.db)
        action, raw_token = propose_action(
            self.db,
            conversation_id=conversation.id,
            action_type="deploy",
            params={"server_id": 2},
        )

        with self.assertRaises(ActionConfirmError):
            confirm_action(self.db, action.id, raw_token + "x")

        action.token_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.db.commit()
        with self.assertRaises(ActionConfirmError):
            confirm_action(self.db, action.id, raw_token)
        self.assertEqual(get_action(self.db, action.id).status, "expired")

        stale, _token = propose_action(
            self.db,
            conversation_id=conversation.id,
            action_type="deploy",
            params={"server_id": 8},
        )
        stale.token_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.db.commit()
        expired = expire_stale_actions(self.db)
        self.assertEqual(expired, 1)
        self.assertEqual(get_action(self.db, stale.id).status, "expired")

    def test_cancel_proposed_action(self):
        conversation = create_conversation(self.db)
        action, _token = propose_action(
            self.db,
            conversation_id=conversation.id,
            action_type="deploy",
            params={"server_id": 3},
        )
        cancelled = cancel_action(self.db, action.id)
        self.assertEqual(cancelled.status, "cancelled")

    def test_audit_log_is_written_on_propose_and_confirm(self):
        conversation = create_conversation(self.db)
        action, raw_token = propose_action(
            self.db,
            conversation_id=conversation.id,
            action_type="deploy",
            params={"server_id": 1, "api_key": "secret"},
        )
        confirm_action(self.db, action.id, raw_token, idempotency_key="k1")

        logs = self.db.query(AgentAuditLog).order_by(AgentAuditLog.id.asc()).all()
        events = [row.event for row in logs]
        self.assertIn("action.proposed", events)
        self.assertIn("action.confirmed", events)
        self.assertTrue(all("secret" not in (row.summary or "") for row in logs))

    def test_delete_conversation_removes_its_records_only(self):
        target = create_conversation(self.db, title="要删的")
        kept = create_conversation(self.db, title="留下的")
        target_id = target.id
        kept_id = kept.id
        create_message(self.db, target_id, role="user", content="你好")
        self.db.add(AgentEvent(conversation_id=target_id, event_type="turn.completed", payload="{}"))
        self.db.commit()
        action, _token = propose_action(
            self.db,
            conversation_id=target_id,
            action_type="deploy",
            params={"server_id": 1},
        )
        action_id = action.id

        self.assertTrue(delete_conversation(self.db, target_id))

        self.assertIsNone(get_conversation(self.db, target_id))
        self.assertEqual(list_messages(self.db, target_id), [])
        self.assertEqual(self.db.query(AgentEvent).filter(AgentEvent.conversation_id == target_id).count(), 0)
        self.assertIsNone(get_action(self.db, action_id))
        self.assertEqual(self.db.query(AgentAuditLog).filter(AgentAuditLog.conversation_id == target_id).count(), 0)
        self.assertEqual(get_conversation(self.db, kept_id).title, "留下的")

    def test_running_conversation_cannot_be_deleted(self):
        conversation = create_conversation(self.db)
        conversation.status = "running"
        self.db.commit()

        with self.assertRaises(ValueError):
            delete_conversation(self.db, conversation.id)

        self.assertEqual(get_conversation(self.db, conversation.id).status, "running")


if __name__ == "__main__":
    unittest.main()
