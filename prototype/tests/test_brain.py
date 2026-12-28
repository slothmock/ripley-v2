import json
import unittest

import httpx

from core.brain import Brain
from core.conversation import Conversation


class BrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_and_generation_options(self):
        calls = []

        def handler(request):
            calls.append(json.loads(request.content))
            return httpx.Response(200, content=(
                b'{"message":{"content":"Hello"},"done":false}\n'
                b'{"done":true,"done_reason":"stop"}\n'
            ))

        brain = Brain(transport=httpx.MockTransport(handler))
        conv = Conversation(brain)
        self.assertEqual([chunk async for chunk in conv.reply("Hi")], ["Hello"])
        self.assertEqual(calls[0]["options"], {"num_ctx": 8192, "num_predict": 768})
        self.assertEqual(conv.history.recent(10), [("Hi", "Hello")])

    async def test_length_limited_reply_not_saved(self):
        def handler(request):
            return httpx.Response(200, content=(
                b'{"message":{"content":"Partial"},"done":false}\n'
                b'{"done":true,"done_reason":"length"}\n'
            ))

        conv = Conversation(Brain(transport=httpx.MockTransport(handler)))
        with self.assertRaisesRegex(RuntimeError, "output limit"):
            async for _ in conv.reply("Hi"):
                pass
        self.assertEqual(conv.history.recent(10), [])

    async def test_incomplete_response_not_saved(self):
        def handler(request):
            return httpx.Response(200, content=b'{"message":{"content":"Partial"},"done":false}\n')

        conv = Conversation(Brain(transport=httpx.MockTransport(handler)))
        with self.assertRaisesRegex(RuntimeError, "Incomplete"):
            async for _ in conv.reply("Hi"):
                pass
        self.assertEqual(conv.history.recent(10), [])
