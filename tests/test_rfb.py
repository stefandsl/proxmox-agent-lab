"""Tests for DES, PNG encoding, RFB client, and VM agent MCP handler. Evidence level: PASS (fixture)."""

import asyncio
import base64
import json
import os
import struct
import sys
import unittest
import zlib

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for extra in (os.path.join(REPO, "guest", "gateway"), os.path.join(REPO, "tests")):
    if os.path.isdir(extra) and extra not in sys.path:
        sys.path.insert(0, extra)

import fake_rfb  # noqa: E402
from palgw import des, png, rfb, vmagent  # noqa: E402


def decode_png_rgb(data):
    """Independent PNG decoder for tests: verifies signature, chunk CRCs, filter 0, and returns (w, h, rgb)."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise AssertionError("invalid PNG signature")
    pos = 8
    width = height = 0
    idat_parts = []
    saw_iend = False
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        chunk_type = data[pos + 4 : pos + 8]
        payload = data[pos + 8 : pos + 8 + length]
        (crc_got,) = struct.unpack(">I", data[pos + 8 + length : pos + 12 + length])
        crc_want = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
        if crc_got != crc_want:
            raise AssertionError("CRC mismatch on chunk %r" % chunk_type)
        pos += 12 + length
        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", payload)
            if (bit_depth, color_type, comp, filt, interlace) != (8, 2, 0, 0, 0):
                raise AssertionError("unexpected IHDR fields")
        elif chunk_type == b"IDAT":
            idat_parts.append(payload)
        elif chunk_type == b"IEND":
            saw_iend = True
            break
    if not saw_iend:
        raise AssertionError("missing IEND chunk")
    raw = zlib.decompress(b"".join(idat_parts))
    stride = width * 3
    if len(raw) != (stride + 1) * height:
        raise AssertionError("unexpected decompressed scanline size")
    rgb = bytearray(stride * height)
    for y in range(height):
        row_start = y * (stride + 1)
        if raw[row_start] != 0:
            raise AssertionError("expected PNG filter 0 on row %d" % y)
        rgb[y * stride : (y + 1) * stride] = raw[row_start + 1 : row_start + 1 + stride]
    return width, height, bytes(rgb)


class TestDes(unittest.TestCase):
    def test_published_fips_vectors(self):
        vectors = [
            ("133457799BBCDFF1", "0123456789ABCDEF", "85E813540F0AB405"),
            ("0000000000000000", "0000000000000000", "8CA64DE9C1B123A7"),
            ("FFFFFFFFFFFFFFFF", "FFFFFFFFFFFFFFFF", "7359B2163E4EDC58"),
            # Parity bits (LSB of each key byte) are ignored by PC-1.
            ("0101010101010101", "0000000000000000", "8CA64DE9C1B123A7"),
        ]
        for key_hex, pt_hex, ct_hex in vectors:
            key = bytes.fromhex(key_hex)
            pt = bytes.fromhex(pt_hex)
            want = bytes.fromhex(ct_hex)
            got = des.encrypt_block(key, pt)
            self.assertEqual(got, want, "encrypt failed for key=%s pt=%s" % (key_hex, pt_hex))
            self.assertEqual(des.decrypt_block(key, got), pt)

    def test_complementation_property(self):
        key = bytes.fromhex("133457799BBCDFF1")
        pt = bytes.fromhex("0123456789ABCDEF")
        inv_key = bytes(b ^ 0xFF for b in key)
        inv_pt = bytes(b ^ 0xFF for b in pt)
        ct = des.encrypt_block(key, pt)
        inv_ct = des.encrypt_block(inv_key, inv_pt)
        self.assertEqual(inv_ct, bytes(b ^ 0xFF for b in ct))

    def test_vnc_response_independent_calculation(self):
        challenge = bytes.fromhex("0123456789ABCDEFFEDCBA9876543210")
        password = "secret"
        # Compute VNC response independently: zero-pad to 8 bytes, bit-reverse each byte, ECB on two halves.
        raw_key = password.encode("ascii").ljust(8, b"\x00")
        rev_key = bytes(sum(((b >> bit) & 1) << (7 - bit) for bit in range(8)) for b in raw_key)
        expected = des.encrypt_block(rev_key, challenge[:8]) + des.encrypt_block(rev_key, challenge[8:])
        self.assertEqual(des.vnc_response(password, challenge), expected)
        # Passwords longer than 8 bytes use only the first 8 bytes.
        self.assertEqual(
            des.vnc_response("abcdefghEXTRA", challenge),
            des.vnc_response("abcdefgh", challenge),
        )

    def test_invalid_lengths_rejected(self):
        with self.assertRaises(ValueError):
            des.encrypt_block(b"short", b"12345678")
        with self.assertRaises(ValueError):
            des.encrypt_block(b"12345678", b"short")
        with self.assertRaises(ValueError):
            des.vnc_response("pass", b"too-short")


class TestPng(unittest.TestCase):
    def test_encode_and_decode_pattern(self):
        width, height = 19, 13
        rgb = fake_rfb.make_pattern(width, height)
        encoded = png.encode_rgb(width, height, rgb)
        dw, dh, decoded = decode_png_rgb(encoded)
        self.assertEqual((dw, dh), (width, height))
        self.assertEqual(decoded, rgb)

    def test_downscale_box_filter(self):
        # 4x4 image composed of four distinct 2x2 quadrants.
        q00 = [(10, 20, 30), (30, 40, 50), (50, 60, 70), (70, 80, 90)]       # avg (40, 50, 60)
        q10 = [(100, 0, 200), (100, 0, 200), (100, 0, 200), (100, 0, 200)]   # avg (100, 0, 200)
        q01 = [(0, 10, 20), (4, 14, 24), (8, 18, 28), (12, 22, 32)]          # avg (6, 16, 26)
        q11 = [(255, 255, 255), (255, 255, 255), (0, 0, 0), (0, 0, 0)]       # avg (127, 127, 127)
        rows = [
            q00[0], q00[1], q10[0], q10[1],
            q00[2], q00[3], q10[2], q10[3],
            q01[0], q01[1], q11[0], q11[1],
            q01[2], q01[3], q11[2], q11[3],
        ]
        rgb = bytes(c for px in rows for c in px)
        w, h, scaled = png.downscale_rgb(4, 4, rgb, 2)
        self.assertEqual((w, h), (2, 2))
        expected = bytes([40, 50, 60, 100, 0, 200, 6, 16, 26, 127, 127, 127])
        self.assertEqual(scaled, expected)
        self.assertEqual(png.scale_rgb(4, 4, rgb, 0.5), (2, 2, expected))

    def test_scale_validation(self):
        rgb = fake_rfb.make_pattern(4, 4)
        for bad in (0, -0.5, 1.5, True, False, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                png.scale_rgb(4, 4, rgb, bad)


class TestRfbClient(unittest.IsolatedAsyncioTestCase):
    async def _connect(self, server, password="testpass", timeout=5.0):
        transport = await rfb.StreamTransport.connect(server.host, server.port, timeout=timeout)
        client = rfb.RfbClient(transport, password=password, timeout=timeout)
        self.addAsyncCleanup(client.close)
        await client.connect()
        return client

    async def test_vnc_auth_success_and_screenshot_matches_pattern(self):
        server = await fake_rfb.FakeRfbServer(password="s3cr3t!", width=24, height=16).start()
        self.addAsyncCleanup(server.close)
        client = await self._connect(server, password="s3cr3t!")

        w, h, rgb = await client.screenshot()
        self.assertEqual((w, h), (24, 16))
        self.assertEqual(rgb, fake_rfb.make_pattern(24, 16))

        png_bytes = png.encode_rgb(w, h, rgb)
        pw, ph, decoded = decode_png_rgb(png_bytes)
        self.assertEqual((pw, ph), (24, 16))
        self.assertEqual(decoded, fake_rfb.make_pattern(24, 16))

    async def test_vnc_auth_wrong_password(self):
        server = await fake_rfb.FakeRfbServer(password="rightpw").start()
        self.addAsyncCleanup(server.close)
        transport = await rfb.StreamTransport.connect(server.host, server.port, timeout=5.0)
        client = rfb.RfbClient(transport, password="wrongpw-secret", timeout=5.0)
        self.addAsyncCleanup(client.close)

        with self.assertRaises(rfb.RfbAuthError) as ctx:
            await client.connect()
        self.assertNotIn("wrongpw-secret", str(ctx.exception))
        self.assertNotIn("rightpw", str(ctx.exception))
        self.assertEqual(server.auth_failures, 1)

    async def test_rfb_33_and_37_and_none_auth(self):
        cases = [
            (b"RFB 003.003\n", "pw33", [2]),
            (b"RFB 003.003\n", None, [1]),
            (b"RFB 003.007\n", None, [1]),
            (b"RFB 003.008\n", None, [1]),
        ]
        for version, password, sec_types in cases:
            server = await fake_rfb.FakeRfbServer(
                password=password, width=10, height=8, version=version, security_types=sec_types
            ).start()
            self.addAsyncCleanup(server.close)
            client = await self._connect(server, password=password)
            w, h, rgb = await client.screenshot()
            self.assertEqual((w, h), (10, 8))
            self.assertEqual(rgb, fake_rfb.make_pattern(10, 8))

    async def test_desktop_size_change_and_ignored_messages(self):
        server = await fake_rfb.FakeRfbServer(password="pw", width=16, height=12).start()
        self.addAsyncCleanup(server.close)
        client = await self._connect(server, password="pw")

        w1, h1, rgb1 = await client.screenshot()
        self.assertEqual((w1, h1), (16, 12))
        self.assertEqual(rgb1, fake_rfb.make_pattern(16, 12))

        server.send_noise_before_update = True
        server.resize(28, 20)
        w2, h2, rgb2 = await client.screenshot()
        self.assertEqual((w2, h2), (28, 20))
        self.assertEqual((client.width, client.height), (28, 20))
        self.assertEqual(rgb2, fake_rfb.make_pattern(28, 20))

    async def test_pointer_click_drag_scroll_and_clamping(self):
        server = await fake_rfb.FakeRfbServer(password="pw", width=20, height=15).start()
        self.addAsyncCleanup(server.close)
        client = await self._connect(server, password="pw")

        await client.move(5, 6)
        await client.click(3, 4, button="left")
        await client.click(7, 8, button="right")
        await client.double_click(2, 2, delay=0.0)
        await client.drag(1, 1, 5, 5, steps=2)
        await client.scroll(10, 10, 2)   # down -> button 5 (mask 16)
        await client.scroll(10, 10, -1)  # up -> button 4 (mask 8)
        await client.pointer(999, -50, 1)  # clamped to (19, 0)
        # Round-trip screenshot ensures the server processed all preceding pointer events.
        await client.screenshot()

        expected = [
            (5, 6, 0),
            (3, 4, 0), (3, 4, 1), (3, 4, 0),
            (7, 8, 0), (7, 8, 4), (7, 8, 0),
            (2, 2, 0), (2, 2, 1), (2, 2, 0), (2, 2, 0), (2, 2, 1), (2, 2, 0),
            (1, 1, 0), (1, 1, 1), (3, 3, 1), (5, 5, 1), (5, 5, 0),
            (10, 10, 16), (10, 10, 0), (10, 10, 16), (10, 10, 0),
            (10, 10, 8), (10, 10, 0),
            (19, 0, 1),
        ]
        self.assertEqual(server.pointer_events, expected)

    async def test_type_text_and_key_combos(self):
        server = await fake_rfb.FakeRfbServer(password="pw", width=16, height=12).start()
        self.addAsyncCleanup(server.close)
        client = await self._connect(server, password="pw")

        await client.type_text("A\n\u00e9\u20ac")
        await client.key_combo("ctrl+alt+t")
        await client.key_combo("Return")
        await client.key_combo("Shift+F12")
        await client.key_combo("super+Page_Down")
        await client.screenshot()

        expected = [
            (ord("A"), True), (ord("A"), False),
            (0xFF0D, True), (0xFF0D, False),
            (0x00E9, True), (0x00E9, False),
            (0x010020AC, True), (0x010020AC, False),
            # ctrl+alt+t pressed in order, released in reverse order
            (0xFFE3, True), (0xFFE9, True), (ord("t"), True),
            (ord("t"), False), (0xFFE9, False), (0xFFE3, False),
            # Return
            (0xFF0D, True), (0xFF0D, False),
            # Shift+F12
            (0xFFE1, True), (0xFFC9, True), (0xFFC9, False), (0xFFE1, False),
            # super+Page_Down
            (0xFFEB, True), (0xFF56, True), (0xFF56, False), (0xFFEB, False),
        ]
        self.assertEqual(server.key_events, expected)

    async def test_read_timeout(self):
        server = await fake_rfb.FakeRfbServer(password="pw", width=16, height=12).start()
        self.addAsyncCleanup(server.close)
        server.stall_on_update = True
        client = await self._connect(server, password="pw", timeout=0.15)

        with self.assertRaises(rfb.RfbTimeoutError):
            await client.screenshot()


class TestBatchRevalidation(unittest.IsolatedAsyncioTestCase):
    async def test_a_key_that_loses_its_computer_mid_batch_does_nothing_more(self):
        # Review round 3, #1: after an awaited message the name may belong to a new computer.
        power_calls, checks = [], []

        async def power_cb(action):
            power_calls.append(action)
            return {"ok": True}

        def still_valid():
            checks.append(1)
            return len(checks) == 1  # valid for the first message only

        async def no_screen():
            raise OSError("no screen in this test")
        agent = vmagent.VmAgent(no_screen, power=power_cb, still_valid=still_valid)
        self.addAsyncCleanup(agent.close)
        call = lambda n, action: {"jsonrpc": "2.0", "id": n, "method": "tools/call",
                                  "params": {"name": "power", "arguments": {"action": action}}}
        status, replies = await agent.handle([call(1, "stop"), call(2, "start")])
        self.assertEqual(status, 200)
        self.assertEqual(power_calls, ["stop"], "the second message never reached the replacement")
        self.assertIn("no longer belongs", json.dumps(replies[1]))


class TestVmAgentMcp(unittest.IsolatedAsyncioTestCase):
    async def _make_agent(self, password="vmpw", client_password="vmpw", width=20, height=16, timeout=5.0):
        server = await fake_rfb.FakeRfbServer(password=password, width=width, height=height).start()
        self.addAsyncCleanup(server.close)
        power_calls = []

        async def open_client():
            transport = await rfb.StreamTransport.connect(server.host, server.port, timeout=timeout)
            client = rfb.RfbClient(transport, password=client_password, timeout=timeout)
            try:
                await client.connect()
            except Exception:
                await client.close()
                raise
            return client

        async def status_cb():
            return {"status": "running", "vmid": 9301}

        async def power_cb(action):
            power_calls.append(action)
            return {"ok": True, "action": action}

        agent = vmagent.VmAgent(open_client, status=status_cb, power=power_cb)
        self.addAsyncCleanup(agent.close)
        return server, agent, power_calls

    async def test_protocol_methods_and_tools_list(self):
        _server, agent, _power = await self._make_agent()

        status, body = await agent.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(body["result"]["serverInfo"]["name"], "pal-computer")
        self.assertIn("tools", body["result"]["capabilities"])

        status, body = await agent.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(status, 202)
        self.assertIsNone(body)

        status, body = await agent.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"], {})

        status, body = await agent.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        self.assertEqual(status, 200)
        tools = body["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(
            names,
            ["screenshot", "click", "move", "drag", "scroll", "type", "key", "wait", "status", "power"],
        )
        for tool in tools:
            props = tool["inputSchema"]["properties"]
            self.assertNotIn("computer_id", props)
            self.assertNotIn("desktop_id", props)
            self.assertFalse(tool["inputSchema"].get("additionalProperties", True))

    async def test_large_screen_is_shown_in_a_frame_and_points_map_back(self):
        server, agent, _ = await self._make_agent(width=2560, height=1600)
        st, resp = await agent.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": "screenshot", "arguments": {}}})
        dims = json.loads(resp["result"]["content"][1]["text"])
        self.assertEqual(dims, {"width": 1280, "height": 800, "screen_width": 2560, "screen_height": 1600})
        w, h, _ = decode_png_rgb(base64.b64decode(resp["result"]["content"][0]["data"]))
        self.assertEqual((w, h), (1280, 800))
        for name, args in (("click", {"x": 640, "y": 400}), ("move", {"x": 1279, "y": 799}), ("click", {"x": 0, "y": 0})):
            st, resp = await agent.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}})
            self.assertFalse(resp["result"].get("isError"), resp)
        await asyncio.sleep(0.2)
        points = [(x, y) for x, y, _ in server.pointer_events]
        self.assertIn((1281, 801), points, "frame point (640, 400) is the centre of screen pixels 1280-1281")
        self.assertIn((2559, 1599), points, "the last frame pixel maps to the last screen pixel")
        self.assertIn((1, 1), points)

    def test_frame_size_rules(self):
        self.assertEqual(vmagent.frame_size(1920, 1080), (1280, 720))
        self.assertEqual(vmagent.frame_size(1024, 768), (1024, 768), "never scaled up")
        self.assertEqual(vmagent.frame_size(1280, 1024), (1000, 800))
        self.assertEqual(vmagent.to_screen(0, 0, 1920, 1080), (0, 0))
        self.assertEqual(vmagent.to_screen(1279, 719, 1920, 1080), (1919, 1079))

    async def test_all_ten_tools_end_to_end(self):
        server, agent, power_calls = await self._make_agent(width=16, height=12)

        async def call(req_id, name, arguments=None):
            payload = {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
            st, resp = await agent.handle(payload)
            self.assertEqual(st, 200)
            self.assertNotIn("error", resp, "unexpected RPC error for %s: %r" % (name, resp))
            self.assertFalse(resp["result"].get("isError"), "unexpected tool error for %s: %r" % (name, resp))
            return resp["result"]

        # 1. screenshot: a screen smaller than the frame limit is the frame itself
        res = await call(1, "screenshot")
        self.assertEqual(res["content"][0]["type"], "image")
        self.assertEqual(res["content"][0]["mimeType"], "image/png")
        w, h, pixels = decode_png_rgb(base64.b64decode(res["content"][0]["data"]))
        self.assertEqual((w, h), (16, 12))
        self.assertEqual(pixels, fake_rfb.make_pattern(16, 12))
        dims = json.loads(res["content"][1]["text"])
        self.assertEqual(dims, {"width": 16, "height": 12, "screen_width": 16, "screen_height": 12})

        # 2-7. pointer and keyboard tools (reusing the same RFB connection)
        await call(3, "move", {"x": 4, "y": 5})
        await call(4, "click", {"x": 6, "y": 7, "button": "right"})
        await call(5, "click", {"x": 2, "y": 3, "double": True})
        await call(6, "drag", {"x1": 1, "y1": 1, "x2": 10, "y2": 8})
        await call(7, "scroll", {"x": 8, "y": 6, "dy": -2})
        await call(8, "type", {"text": "hi"})
        await call(9, "key", {"keys": "ctrl+alt+t"})
        # Flush RFB stream with a screenshot before inspecting recorded events.
        await call(10, "screenshot")
        self.assertEqual(server.connections, 1)
        self.assertIn((6, 7, 4), server.pointer_events)
        self.assertIn((8, 6, 8), server.pointer_events)
        self.assertEqual(
            server.key_events,
            [
                (ord("h"), True), (ord("h"), False),
                (ord("i"), True), (ord("i"), False),
                (0xFFE3, True), (0xFFE9, True), (ord("t"), True),
                (ord("t"), False), (0xFFE9, False), (0xFFE3, False),
            ],
        )

        # 8. wait
        res_wait = await call(11, "wait", {"seconds": 0.01})
        self.assertIn("0.01", res_wait["content"][0]["text"])

        # 9. status
        res_status = await call(12, "status")
        self.assertEqual(json.loads(res_status["content"][0]["text"]), {"status": "running", "vmid": 9301})

        # 10. power
        await call(13, "power", {"action": "stop"})
        await call(14, "power", {"action": "start"})
        self.assertEqual(power_calls, ["stop", "start"])
        # Stopping closed the cached RFB client, so next screenshot opens a fresh connection.
        await call(15, "screenshot")
        self.assertEqual(server.connections, 2)

    async def test_errors_and_argument_validation(self):
        _server, agent, _power = await self._make_agent()

        # Unknown method -> -32601
        st, resp = await agent.handle({"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
        self.assertEqual(st, 200)
        self.assertEqual(resp["error"]["code"], -32601)

        # Unknown tool -> -32602
        st, resp = await agent.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "shell", "arguments": {}}})
        self.assertEqual(st, 200)
        self.assertEqual(resp["error"]["code"], -32602)

        bad_calls = [
            ("click", {"x": True, "y": 5}),
            ("click", {"x": 5, "y": False}),
            ("click", {"x": -1, "y": 5}),
            ("click", {"x": 1.5, "y": 5}),
            ("click", {"x": 1, "y": 2, "button": "side"}),
            ("click", {"x": 1, "y": 2, "double": "yes"}),
            ("click", {"x": 1, "y": 2, "computer_id": "other"}),
            ("move", {"x": 0}),
            ("drag", {"x1": 0, "y1": 0, "x2": -5, "y2": 1}),
            ("scroll", {"x": 0, "y": 0, "dy": True}),
            ("scroll", {"x": 0, "y": 0, "dy": 500}),
            ("type", {"text": "a" * 4001}),
            ("type", {"text": 123}),
            ("type", {"text": "bad\x00nul"}),
            ("key", {"keys": ""}),
            ("key", {"keys": "ctrl+NotARealKey"}),
            ("wait", {"seconds": 31}),
            ("wait", {"seconds": -1}),
            ("wait", {"seconds": True}),
            ("wait", {"seconds": float("nan")}),
            ("screenshot", {"scale": 0.5}),
            ("status", {"extra": 1}),
            ("power", {"action": "destroy"}),
            ("power", {"action": "reset"}),
        ]
        for idx, (tool_name, args) in enumerate(bad_calls, start=10):
            st, resp = await agent.handle(
                {"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": {"name": tool_name, "arguments": args}}
            )
            self.assertEqual(st, 200, "unexpected HTTP status for %s(%r)" % (tool_name, args))
            self.assertIn("error", resp, "expected -32602 for %s(%r)" % (tool_name, args))
            self.assertEqual(resp["error"]["code"], -32602, "wrong code for %s(%r)" % (tool_name, args))

    async def test_batch_requests(self):
        _server, agent, _power = await self._make_agent()

        batch = [
            {"jsonrpc": "2.0", "id": "a", "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": "b", "method": "tools/call", "params": {"name": "status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": "c", "method": "no/such"},
        ]
        st, replies = await agent.handle(batch)
        self.assertEqual(st, 200)
        self.assertEqual(len(replies), 3)
        self.assertEqual([r["id"] for r in replies], ["a", "b", "c"])
        self.assertEqual(replies[0]["result"], {})
        self.assertIn("running", replies[1]["result"]["content"][0]["text"])
        self.assertEqual(replies[2]["error"]["code"], -32601)

        # Notification-only batch -> 202 with no body.
        st, body = await agent.handle([{"jsonrpc": "2.0", "method": "notifications/initialized"}])
        self.assertEqual(st, 202)
        self.assertIsNone(body)

        # Empty batch -> 400 Invalid Request.
        st, body = await agent.handle([])
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], -32600)

    async def test_tool_failure_returns_is_error_english(self):
        _server, agent, _power = await self._make_agent(password="good", client_password="bad-secret")

        st, resp = await agent.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "screenshot", "arguments": {}}})
        self.assertEqual(st, 200)
        self.assertTrue(resp["result"]["isError"])
        msg = resp["result"]["content"][0]["text"]
        self.assertIn("screenshot failed", msg)
        self.assertNotIn("bad-secret", msg)

        # Timeout on RFB update also surfaces as isError=True.
        server2, agent2, _power2 = await self._make_agent(timeout=0.15)
        server2.stall_on_update = True
        st2, resp2 = await agent2.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "screenshot", "arguments": {}}})
        self.assertEqual(st2, 200)
        self.assertTrue(resp2["result"]["isError"])
        self.assertIn("timed out", resp2["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
