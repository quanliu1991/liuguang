"""协议记错时，探测应换一次协议，并用探通的那次结果下结论。"""
import asyncio
import unittest
from unittest import mock

from services.service_probe_service import _probe_endpoint


class ProbeProtocolFallbackTest(unittest.TestCase):
    def test_http_empty_reply_retries_https(self):
        async def fake_probe(url, payload, headers, timeout=30, verify_ssl=False):
            del payload, headers, timeout, verify_ssl
            if url.startswith("https://"):
                return 200, 18.0, '{"ok":true}'
            return 0, 4.0, "Empty reply from server"

        async def run():
            with mock.patch("services.service_probe_service._do_probe", side_effect=fake_probe):
                return await _probe_endpoint(
                    14, "10.20.152.35", 42002, "bge-large-zh-v1.5",
                    "/v1/embeddings", {"model": "bge", "input": "hello"},
                    "embedding", protocol="http",
                )

        result = asyncio.run(run())
        self.assertEqual(result.status, "healthy")
        self.assertEqual(result.protocol, "https")
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.endpoint.startswith("https://"))

    def test_https_unauthorized_is_auth_failed(self):
        async def fake_probe(url, payload, headers, timeout=30, verify_ssl=False):
            del payload, headers, timeout, verify_ssl
            if url.startswith("http://"):
                return 0, 3.0, "Empty reply from server"
            return 401, 20.0, '{"error":"Unauthorized"}'

        async def run():
            with mock.patch("services.service_probe_service._do_probe", side_effect=fake_probe):
                return await _probe_endpoint(
                    68, "10.20.152.90", 34001, "HengNao",
                    "/v1/chat/completions", {"model": "HengNao"},
                    "chat", protocol="http",
                )

        result = asyncio.run(run())
        self.assertEqual(result.status, "auth_failed")
        self.assertEqual(result.protocol, "https")
        self.assertEqual(result.status_code, 401)

    def test_both_protocols_fail_keeps_original(self):
        async def fake_probe(url, payload, headers, timeout=30, verify_ssl=False):
            del url, payload, headers, timeout, verify_ssl
            return 0, 5.0, "Connection refused"

        async def run():
            with mock.patch("services.service_probe_service._do_probe", side_effect=fake_probe):
                return await _probe_endpoint(
                    77, "10.20.152.35", 44001, "HengNao",
                    "/v1/chat/completions", {"model": "HengNao"},
                    "chat", protocol="https",
                )

        result = asyncio.run(run())
        self.assertEqual(result.status, "unhealthy")
        self.assertEqual(result.protocol, "https")
        self.assertEqual(result.status_code, 0)


if __name__ == "__main__":
    unittest.main()
