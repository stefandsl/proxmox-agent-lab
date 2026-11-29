"""Agent chat of the workspace, against a fake Claude API and the fake VM screen. Evidence level: PASS (fixture)."""

import json
import os
import sys
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tests"))

import test_gateway as tg  # noqa: E402  (sets up sys.path and skips when aiohttp is missing)
import test_computers_console as tc  # noqa: E402

try:
    import anthropic
except ImportError:  # the console image has it (guest/gateway/requirements.lock)
    raise unittest.SkipTest("the anthropic package is not installed")

import fake_anthropic as fa  # noqa: E402
import fake_rfb  # noqa: E402
from palgw import chat  # noqa: E402
from palgw.keys import CHAT_KEY  # noqa: E402


class Plan(unittest.TestCase):
    """Members of the computer toolset become the lab's own screen tools."""

    def test_every_enabled_member_maps_to_screen_tools(self):
        frame = (1280, 800)
        cases = {
            ("screenshot", ()): [("screenshot", {})],
            ("left_click", (("coordinate", (10, 20)),)): [("click", {"x": 10, "y": 20, "button": "left", "double": False})],
            ("right_click", (("coordinate", (10, 20)),)): [("click", {"x": 10, "y": 20, "button": "right", "double": False})],
            ("middle_click", (("coordinate", (1, 2)),)): [("click", {"x": 1, "y": 2, "button": "middle", "double": False})],
            ("double_click", (("coordinate", (1, 2)),)): [("click", {"x": 1, "y": 2, "button": "left", "double": True})],
            ("triple_click", (("coordinate", (1, 2)),)): [("click", {"x": 1, "y": 2, "double": True}), ("click", {"x": 1, "y": 2})],
            ("left_click_drag", (("start_coordinate", (1, 2)), ("coordinate", (3, 4)))): [("drag", {"x1": 1, "y1": 2, "x2": 3, "y2": 4})],
            ("mouse_move", (("coordinate", (7, 8)),)): [("move", {"x": 7, "y": 8})],
            ("scroll", (("scroll_direction", "down"), ("scroll_amount", 3), ("coordinate", (5, 6)))): [("scroll", {"x": 5, "y": 6, "dy": 3})],
            ("scroll", (("scroll_direction", "up"), ("scroll_amount", 2))): [("scroll", {"x": 640, "y": 400, "dy": -2})],
            ("type", (("text", "ciao"),)): [("type", {"text": "ciao"})],
            ("key", (("text", "ctrl+s"),)): [("key", {"keys": "ctrl+s"})],
            ("key", (("text", "Tab"), ("repeat", 3))): [("key", {"keys": "Tab"})] * 3,
            ("wait", (("duration", 2),)): [("wait", {"seconds": 2.0})],
            ("wait", (("duration", 300),)): [("wait", {"seconds": 30.0})],
        }
        for (name, arguments), expected in cases.items():
            self.assertEqual(chat.plan(name, {k: list(v) if isinstance(v, tuple) else v for k, v in arguments}, frame), expected, name)
        enabled = {name for name, _ in cases}
        disabled = set(chat.TOOLSET["configs"])
        self.assertEqual(len(enabled | disabled), 17, "every member of the toolset is either mapped or switched off")
        self.assertFalse(enabled & disabled)

    def test_what_the_screen_cannot_do_is_an_error_for_the_model(self):
        for name, arguments in (
                ("left_click", {"coordinate": [1, 2], "text": "ctrl"}), ("left_click", {}), ("left_click", {"coordinate": [1]}),
                ("left_click", {"coordinate": [-1, 2]}), ("left_click", {"coordinate": [True, 2]}),
                ("scroll", {"scroll_direction": "left", "scroll_amount": 1}), ("scroll", {"scroll_direction": "down", "scroll_amount": 0}),
                ("key", {"text": ""}), ("key", {"text": "a", "repeat": 101}), ("type", {"text": 5}), ("wait", {"duration": -1}),
                ("zoom", {"region": [0, 0, 1, 1]}), ("hold_key", {"text": "a", "duration": 1}), ("screenshot", [])):
            with self.assertRaises(chat.ActionError, msg="%s %s" % (name, arguments)):
                chat.plan(name, arguments, (1280, 800))


class Base(tc.Base):
    def setUp(self):
        super().setUp()
        self.rfb = fake_rfb.FakeRfbServer(password="fakepass", width=40, height=30)
        self.stack._run(self.rfb.start())
        self.addCleanup(lambda: self.stack._run(self.rfb.close()))
        self.ctl.rfb_port = self.rfb.port
        self.api_app = fa.create_app()
        self.api = self.api_app[fa.FAKE_KEY]
        self.api_runner, api_port = self.stack._serve(self.api_app)
        self.addCleanup(lambda: self.stack._run(self.api_runner.cleanup()))
        self.service = self.stack.gw_app[CHAT_KEY]
        self.service.client_factory = lambda key: anthropic.AsyncAnthropic(
            api_key=key, base_url="http://127.0.0.1:%d" % api_port, max_retries=0)
        self.create()

    def configure(self, key=fa.VALID_KEY):
        status, data = self.browser.json("POST", "/lab/api/chat-settings", {"api_key": key})
        self.assertEqual(status, 200, data)

    def send(self, text="apri il blocco note", computer_id="win-1"):
        return self.browser.json("POST", "/lab/api/chat/%s" % computer_id, {"text": text})

    def events(self, computer_id="win-1", until_idle=True):
        deadline = time.time() + 20
        while True:
            status, data = self.browser.json("GET", "/lab/api/chat/%s?after=0" % computer_id)
            self.assertEqual(status, 200, data)
            if not until_idle or not data["running"]:
                return data
            self.assertLess(time.time(), deadline, "the run did not end: %s" % data["events"])
            time.sleep(0.05)

    def assert_valid_history(self, messages):
        """Every tool_use of an assistant turn is answered in the next user turn, with the toolset name."""
        for index, message in enumerate(messages):
            if message["role"] != "assistant" or isinstance(message["content"], str):
                continue
            calls = [block["id"] for block in message["content"] if block["type"] == "tool_use"]
            if not calls:
                continue
            answers = {block["tool_use_id"]: block for block in messages[index + 1]["content"] if block["type"] == "tool_result"}
            self.assertEqual(sorted(calls), sorted(answers), "turn %d" % index)
            for answer in answers.values():
                self.assertEqual(answer["toolset_name"], "computer")


class Settings(Base):
    def test_key_is_stored_and_never_returned(self):
        status, data = self.browser.json("GET", "/lab/api/chat-settings")
        self.assertEqual((status, data["configured"], data["model"]), (200, False, "claude-opus-5-5"))
        self.assertEqual([m["id"] for m in data["models"]], ["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5", "claude-haiku-5-5"])
        for bad in ("hello", "sk-ant-short", "sk-ant-" + "a" * 30 + " x", 5):
            status, data = self.browser.json("POST", "/lab/api/chat-settings", {"api_key": bad})
            self.assertEqual(status, 400, bad)
        status, data = self.browser.json("POST", "/lab/api/chat-settings", {"api_key": fa.VALID_KEY, "model": "claude-sonnet-5-5"})
        self.assertEqual((status, data["configured"], data["key_hint"], data["model"]), (200, True, fa.VALID_KEY[-4:], "claude-sonnet-5-5"))
        for path in ("/lab/api/chat-settings", "/lab/api/overview"):
            self.assertNotIn(fa.VALID_KEY, json.dumps(self.browser.json("GET", path)[1]))
        self.assertNotIn(fa.VALID_KEY, json.dumps(self.stack.gateway.store.audit_tail()))
        status, _ = self.browser.json("POST", "/lab/api/chat-settings", {"model": "gpt-9"})
        self.assertEqual(status, 400)
        status, data = self.browser.json("POST", "/lab/api/chat-settings", {"api_key": ""})
        self.assertEqual((status, data["configured"], data["key_hint"]), (200, False, ""))

    def test_no_key_no_run(self):
        status, data = self.send()
        self.assertEqual(status, 409, data)
        self.assertIn("chiave API", data["error"])
        self.assertEqual(self.api.requests, [])

    def test_only_a_signed_in_operator_reaches_the_chat(self):
        anonymous = tg.Browser(self.stack.base)
        for method, path in (("GET", "/lab/api/chat-settings"), ("GET", "/lab/api/chat/win-1"), ("POST", "/lab/api/chat/win-1")):
            self.assertEqual(anonymous.json(method, path, {} if method == "POST" else None)[0], 401, path)
        status, _, _ = anonymous.request("POST", "/lab/api/chat/win-1", {"text": "x"}, headers={"X-API-Key": "pal_not-a-key"})
        self.assertEqual(status, 401, "an agent key is not an operator")
        status, _, _ = self.browser.request("POST", "/lab/api/chat/win-1", {"text": "x"}, headers={"X-CSRF-Token": "wrong"})
        self.assertEqual(status, 403)
        self.assertEqual(self.browser.json("GET", "/lab/api/chat/nobody")[0], 404)
        status, _, page = self.browser.request("GET", "/lab/workspace", html=True)
        self.assertEqual(status, 200)
        self.assertIn(b"workspace.js", page)


class Run(Base):
    def setUp(self):
        super().setUp()
        self.configure()

    def test_the_model_sees_the_screen_and_acts_on_it(self):
        self.api.script = [
            {"content": [fa.note("Guardo lo schermo."), fa.tool("t1", "screenshot")], "stop_reason": "tool_use"},
            {"content": [fa.tool("t2", "left_click", coordinate=[5, 6]), fa.tool("t3", "type", text="ok"),
                         fa.tool("t4", "key", text="Return"), fa.tool("t5", "screenshot")], "stop_reason": "tool_use"},
            {"content": [fa.text("Fatto: ho scritto ok.")], "stop_reason": "end_turn"},
        ]
        status, data = self.send("scrivi ok")
        self.assertEqual((status, data["running"]), (202, True), data)
        data = self.events()
        kinds = [(e["type"], e.get("name") or e.get("text")) for e in data["events"]]
        self.assertEqual(kinds, [
            ("user", "scrivi ok"), ("note", "Guardo lo schermo."), ("action", "screenshot"), ("action", "left_click"),
            ("action", "type"), ("action", "key"), ("action", "screenshot"), ("assistant", "Fatto: ho scritto ok."), ("done", None)])
        self.assertTrue(all(e["ok"] for e in data["events"] if e["type"] == "action"))
        self.assertIn((5, 6, 1), self.rfb.pointer_events)
        self.assertIn((ord("o"), True), self.rfb.key_events)
        self.assertIn((0xFF0D, True), self.rfb.key_events)

        first, second, third = (r["body"] for r in self.api.requests)
        self.assertEqual(first["model"], "claude-opus-5-5")
        self.assertEqual(first["tools"], [chat.TOOLSET])
        self.assertEqual(first["messages"], [{"role": "user", "content": "scrivi ok"}])
        self.assertEqual(first["thinking"], {"type": "adaptive", "display": "summarized"})
        self.assertEqual(first["output_config"], {"effort": "medium"})
        self.assertEqual(first["fallbacks"], "default")
        self.assertTrue(first["stream"])
        self.assertIn(chat.FALLBACK_BETA, self.api.requests[0]["headers"].get("anthropic-beta", ""))
        self.assertEqual(self.api.requests[0]["headers"]["Authorization"], "Bearer " + fa.VALID_KEY)
        shot = second["messages"][-1]["content"][0]
        self.assertEqual((shot["type"], shot["tool_use_id"], shot["toolset_name"]), ("tool_result", "t1", "computer"))
        self.assertEqual(shot["content"][0]["source"]["media_type"], "image/png")
        self.assertEqual(second["messages"][1]["content"][0], {"type": "thinking", "thinking": "Guardo lo schermo.", "signature": "sig-fake"},
                         "thinking blocks go back unchanged")
        answers = third["messages"][-1]["content"]
        self.assertEqual([a["tool_use_id"] for a in answers], ["t2", "t3", "t4", "t5"])
        self.assertEqual([a["content"][0].get("text") for a in answers[:3]], ["OK", "OK", "OK"])
        self.assertEqual(second["messages"][:1], first["messages"], "the history only grows (prompt cache)")
        self.assert_valid_history(third["messages"])
        self.assertNotIn(fa.VALID_KEY, json.dumps(data))

    def test_after_a_failed_action_the_rest_of_the_turn_is_not_run(self):
        self.api.script = [
            {"content": [fa.tool("t1", "left_click", coordinate=[3, 4], text="ctrl"), fa.tool("t2", "type", text="zz")], "stop_reason": "tool_use"},
            {"content": [fa.text("Non posso usare i modificatori.")], "stop_reason": "end_turn"},
        ]
        self.send()
        data = self.events()
        actions = [e for e in data["events"] if e["type"] == "action"]
        self.assertEqual([(a["name"], a["ok"]) for a in actions], [("left_click", False)])
        self.assertIn("modifier", actions[0]["error"])
        answers = self.api.requests[1]["body"]["messages"][-1]["content"]
        self.assertEqual([a.get("is_error") for a in answers], [True, True])
        self.assertEqual(answers[1]["content"][0]["text"], "Not executed: an earlier computer action in this turn failed.")
        self.assertEqual(self.rfb.pointer_events, [])
        self.assertEqual(self.rfb.key_events, [])

    def test_stop_ends_the_run_and_the_history_stays_valid(self):
        self.api.script = [
            {"content": [fa.tool("t1", "wait", duration=30)], "stop_reason": "tool_use"},
            {"content": [fa.text("Riprendo.")], "stop_reason": "end_turn"},
        ]
        self.send()
        deadline = time.time() + 10
        while len(self.api.requests) < 1 or not any(m["role"] == "assistant" for m in self.service.conversation("win-1").messages):
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        status, data = self.send("ancora")
        self.assertEqual(status, 409, "one run at a time for each computer")
        status, data = self.browser.json("POST", "/lab/api/chat/win-1/stop", {})
        self.assertEqual((status, data["stopped"]), (200, True))
        data = self.events()
        self.assertFalse(data["running"])
        self.assertIn(("status", "Fermato dall'operatore."), [(e["type"], e.get("text")) for e in data["events"]])
        self.assertEqual(self.send("continua")[0], 202)
        self.events()
        messages = self.api.requests[-1]["body"]["messages"]
        self.assert_valid_history(messages)
        stopped = messages[2]["content"][0]
        self.assertEqual((stopped["is_error"], stopped["content"][0]["text"]), (True, "Not executed: the operator stopped the run."))

    def test_errors_of_the_model_service_are_shown_without_the_key(self):
        cases = (
            ({"status": 429, "error": {"type": "rate_limit_error", "message": "slow down"}}, "Limite di richieste"),
            ({"status": 400, "error": {"type": "invalid_request_error", "message": "bad tools"}}, "HTTP 400"),
            ({"content": [fa.text("")], "stop_reason": "refusal"}, "rifiutato"),
            ({"content": [fa.tool("t9", "screenshot")], "stop_reason": "max_tokens"}, "troncata"),
        )
        for answer, expected in cases:
            self.api.script = [answer]
            self.assertEqual(self.send()[0], 202)
            data = self.events()
            errors = [e["text"] for e in data["events"] if e["type"] == "error"]
            self.assertTrue(errors and expected in errors[-1], (expected, errors))
            self.assertNotIn(fa.VALID_KEY, json.dumps(data))
        self.api.script = [{"content": [fa.text("Ora va.")], "stop_reason": "end_turn"}]
        self.send()
        self.events()
        self.assert_valid_history(self.api.requests[-1]["body"]["messages"])
        self.configure("sk-ant-api03-wrong-key-000000000000000000000000")
        self.send()
        self.assertIn("non è valida", [e["text"] for e in self.events()["events"] if e["type"] == "error"][-1])

    def test_new_chat_reset_and_delete_forget_the_conversation(self):
        self.api.script = [{"content": [fa.text("Ciao.")], "stop_reason": "end_turn"}] * 3
        self.send()
        self.assertTrue(self.events()["events"])
        self.assertEqual(self.browser.json("POST", "/lab/api/chat/win-1/clear", {})[0], 200)
        self.assertEqual(self.events()["events"], [])
        self.send()
        self.events()
        self.assertEqual(self.api.requests[-1]["body"]["messages"], [{"role": "user", "content": "apri il blocco note"}], "a new chat starts empty")
        status, job = self.browser.json("POST", "/lab/api/computers/win-1/reset", {"confirm": "win-1"})
        self.assertEqual(status, 202, job)
        self.browser.wait_job(job)
        self.assertEqual(self.events()["events"], [], "a reset computer is a new computer: its chat is gone")

    def test_the_chosen_model_is_used_and_haiku_has_no_fallback(self):
        self.browser.json("POST", "/lab/api/chat-settings", {"model": "claude-haiku-5-5"})
        self.api.script = [{"content": [fa.text("Ciao.")], "stop_reason": "end_turn"}]
        self.send()
        self.events()
        body = self.api.requests[-1]["body"]
        self.assertEqual(body["model"], "claude-haiku-5-5")
        self.assertNotIn("fallbacks", body)

    def test_long_poll_returns_when_something_happens(self):
        self.api.script = [{"content": [fa.text("Ciao.")], "stop_reason": "end_turn", "hold": True}]
        self.send()
        self.stack._run(self._wait_holding())
        status, data = self.browser.json("GET", "/lab/api/chat/win-1?after=0")
        seen = data["seq"]
        self.stack.loop.call_soon_threadsafe(self.api.release)
        started = time.time()
        status, data = self.browser.json("GET", "/lab/api/chat/win-1?after=%d&wait=1" % seen)
        self.assertLess(time.time() - started, 10)
        self.assertEqual(data["events"][0]["type"], "assistant")
        self.assertEqual(self.browser.json("GET", "/lab/api/chat/win-1?after=x")[0], 400)

    async def _wait_holding(self):
        import asyncio
        await asyncio.wait_for(self.api.holding.wait(), 10)


if __name__ == "__main__":
    unittest.main()
