"""A fake Claude Messages API for the chat tests: scripted answers, streamed as server-sent events.

It serves POST /v1/messages the way the real API streams it, and records every request (headers and body).
Each scripted answer is {"content": [blocks], "stop_reason": "..."} or {"status": 401, "error": {...}}.
An answer with "hold": True waits until release() is called (to test the stop button).
"""

import asyncio
import json

from aiohttp import web

FAKE_KEY = web.AppKey("fake_anthropic")
VALID_KEY = "sk-ant-api03-test-key-for-the-fake-server-000000000000"


def text(value):
    return {"type": "text", "text": value}


def note(value):
    return {"type": "thinking", "thinking": value, "signature": "sig-fake"}


def tool(call_id, name, **arguments):
    return {"type": "tool_use", "id": call_id, "name": name, "toolset_name": "computer", "input": arguments}


class FakeAnthropic:
    def __init__(self):
        self.script = []
        self.requests = []
        self.gate = asyncio.Event()
        # Local UI work (tests/dev_stack.py): with no script, play a short demo for every operator message.
        self.demo = False
        self.holding = asyncio.Event()

    def release(self):
        self.gate.set()

    @staticmethod
    def _demo_answer(messages):
        turns = 0
        for message in reversed(messages):
            if message["role"] == "user" and isinstance(message["content"], str):
                break
            turns += message["role"] == "assistant"
        if turns == 0:
            return {"content": [note("Guardo lo schermo per capire da dove partire."), tool("demo-a", "screenshot")], "stop_reason": "tool_use"}
        if turns == 1:
            return {"content": [tool("demo-b", "left_click", coordinate=[320, 200]), tool("demo-c", "type", text="ciao dal lab"),
                                tool("demo-d", "key", text="Return"), tool("demo-e", "screenshot")], "stop_reason": "tool_use"}
        return {"content": [text("Fatto. Ho fatto clic al centro dello schermo, ho scritto \"ciao dal lab\" e ho premuto Invio. "
                                 "Questo è un modello finto per provare l'interfaccia.")], "stop_reason": "end_turn"}

    async def messages(self, request):
        body = await request.json()
        self.requests.append({"headers": dict(request.headers), "query": dict(request.query), "body": body})
        # The SDK sends the key as a bearer token (API version 2026-10-21); older clients use x-api-key.
        sent = request.headers.get("x-api-key") or request.headers.get("Authorization", "").removeprefix("Bearer ")
        if sent != VALID_KEY:
            return web.json_response({"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}, status=401)
        if not self.script and self.demo:
            self.script.append(self._demo_answer(body["messages"]))
            await asyncio.sleep(1.2)
        if not self.script:
            return web.json_response({"type": "error", "error": {"type": "invalid_request_error", "message": "no scripted answer"}}, status=400)
        answer = self.script.pop(0)
        if "status" in answer:
            return web.json_response({"type": "error", "error": answer["error"]}, status=answer["status"])
        if answer.get("hold"):
            self.holding.set()
            await self.gate.wait()
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)

        async def send(event, data):
            await response.write(("event: %s\ndata: %s\n\n" % (event, json.dumps(dict(data, type=event)))).encode())

        usage = {"input_tokens": 10, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        await send("message_start", {"message": {
            "id": "msg_fake_%d" % len(self.requests), "type": "message", "role": "assistant", "model": body["model"],
            "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}})
        for index, block in enumerate(answer["content"]):
            if block["type"] == "text":
                await send("content_block_start", {"index": index, "content_block": {"type": "text", "text": ""}})
                await send("content_block_delta", {"index": index, "delta": {"type": "text_delta", "text": block["text"]}})
            elif block["type"] == "thinking":
                await send("content_block_start", {"index": index, "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
                await send("content_block_delta", {"index": index, "delta": {"type": "thinking_delta", "thinking": block["thinking"]}})
                await send("content_block_delta", {"index": index, "delta": {"type": "signature_delta", "signature": block["signature"]}})
            else:
                await send("content_block_start", {"index": index, "content_block": dict(block, input={})})
                await send("content_block_delta", {"index": index, "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}})
            await send("content_block_stop", {"index": index})
        await send("message_delta", {"delta": {"stop_reason": answer.get("stop_reason", "end_turn"), "stop_sequence": None},
                                     "usage": {"output_tokens": 20}})
        await send("message_stop", {})
        await response.write_eof()
        return response


def create_app():
    app = web.Application()
    fake = FakeAnthropic()
    app[FAKE_KEY] = fake
    app.router.add_post("/v1/messages", fake.messages)
    return app
