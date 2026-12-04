import json
import unittest

import httpx
from app.content import DeepSeek


class CompatibleAPITests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_endpoint_and_no_auth(self):
        requests = []
        def handler(request):
            requests.append(request)
            result = {"vacancy": False, "title": "", "route": "review", "target": "", "evidence": "", "letter": "", "reason": ""}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}]})
        ai = DeepSeek("", "custom", "http://localhost:9000/v1/chat/completions", "none", False)
        await ai.client.aclose()
        ai.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            self.assertFalse((await ai.analyze("post", "resume")).vacancy)
            req = requests[0]
            self.assertEqual(str(req.url), "http://localhost:9000/v1/chat/completions")
            self.assertNotIn("authorization", req.headers)
            payload = json.loads(req.content)
            self.assertEqual(payload["model"], "custom")
            self.assertNotIn("thinking", payload)
        finally:
            await ai.client.aclose()

    async def test_network_error_does_not_expose_secret(self):
        def handler(request):
            raise httpx.ConnectError("secret-in-error", request=request)
        ai = DeepSeek("secret", "custom", "https://example.test/v1/chat/completions", "bearer", False)
        await ai.client.aclose()
        ai.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(ValueError) as error:
                await ai.analyze("post", "resume")
            self.assertNotIn("secret", str(error.exception))
        finally:
            await ai.client.aclose()
