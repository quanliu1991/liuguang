"""event_bus 单测：订阅/退订/广播/慢消费者保护。"""
import sys
import os
import json
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import event_bus  # noqa: E402


class EventBusTest(unittest.TestCase):
    def test_emit_reaches_subscriber(self):
        sub_id, buf = event_bus.subscribe()
        try:
            event_bus.emit("deployment.status", 42, {"status": "running"})
            self.assertEqual(len(buf), 1)
            parsed = json.loads(buf[0])
            self.assertEqual(parsed["type"], "deployment.status")
            self.assertEqual(parsed["deploy_id"], 42)
            self.assertEqual(parsed["data"]["status"], "running")
            self.assertIn("id", parsed)
            self.assertIn("ts", parsed)
        finally:
            event_bus.unsubscribe(sub_id)

    def test_unsubscribe_stops_delivery(self):
        sub_id, buf = event_bus.subscribe()
        event_bus.unsubscribe(sub_id)
        event_bus.emit("deployment.status", 1, None)
        self.assertEqual(len(buf), 0)

    def test_multiple_subscribers(self):
        a_id, a = event_bus.subscribe()
        b_id, b = event_bus.subscribe()
        try:
            event_bus.emit("deployment.deleted", 7, {"service_name": "x"})
            self.assertEqual(len(a), 1)
            self.assertEqual(len(b), 1)
        finally:
            event_bus.unsubscribe(a_id)
            event_bus.unsubscribe(b_id)

    def test_bounded_buffer_drops_oldest(self):
        sub_id, buf = event_bus.subscribe()
        try:
            # 塞超过容量的消息，旧的应被丢弃
            for i in range(event_bus._MAX_BUFFER + 50):
                event_bus.emit("test.tick", i, {"i": i})
            self.assertEqual(len(buf), event_bus._MAX_BUFFER)
            newest = json.loads(buf[-1])
            self.assertEqual(newest["data"]["i"], event_bus._MAX_BUFFER + 49)
        finally:
            event_bus.unsubscribe(sub_id)

    def test_emit_never_raises_on_bad_payload(self):
        sub_id, buf = event_bus.subscribe()
        try:
            # 不可序列化对象：default=str 兜底，不应抛异常
            event_bus.emit("test.bad", 1, {"obj": object()})
            self.assertEqual(len(buf), 1)
        finally:
            event_bus.unsubscribe(sub_id)

    def test_event_ids_monotonic(self):
        sub_id, buf = event_bus.subscribe()
        try:
            event_bus.emit("test.a", None, None)
            event_bus.emit("test.b", None, None)
            ids = [json.loads(e)["id"] for e in buf]
            self.assertGreater(ids[1], ids[0])
        finally:
            event_bus.unsubscribe(sub_id)


if __name__ == "__main__":
    unittest.main()
