"""Fake asyncio RFB 3.8 server for fixture tests of the RFB client and MCP agent.

Supports RFB 3.3, 3.7, and 3.8 handshakes, None (1) and VNC (2) authentication
with constant-time response comparison, pixel-format-aware Raw updates,
DesktopSize (-223) resizes, optional unsolicited messages (Bell, ServerCutText,
SetColourMapEntries), simulated read stalls, and recording of pointer/key events.
"""

import asyncio
import hmac
import os
import struct
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_GATEWAY = os.path.join(_REPO, "guest", "gateway")
if os.path.isdir(_GATEWAY) and _GATEWAY not in sys.path:
    sys.path.insert(0, _GATEWAY)

from palgw import des  # noqa: E402


def make_pattern(width, height):
    """Build a deterministic RGB24 test pattern where pixel values depend on (x, y)."""
    out = bytearray(width * height * 3)
    idx = 0
    for y in range(height):
        for x in range(width):
            out[idx] = (x * 7 + y * 3) & 0xFF
            out[idx + 1] = (x * 5 + y * 11 + 40) & 0xFF
            out[idx + 2] = (x * 13 + y * 2 + 90) & 0xFF
            idx += 3
    return bytes(out)


def _encode_pixels(rgb, width, height, pixel_format):
    """Pack an RGB24 buffer according to the client's negotiated SetPixelFormat."""
    bpp, _depth, big_endian, _true_colour, _rm, _gm, _bm, r_shift, g_shift, b_shift = pixel_format
    if bpp != 32:
        raise ValueError("FakeRfbServer only encodes 32 bpp pixel formats")
    endian = ">" if big_endian else "<"
    out = bytearray(width * height * 4)
    pack_into = struct.Struct(endian + "I").pack_into
    src_idx = 0
    dst_idx = 0
    total = width * height
    for _ in range(total):
        r = rgb[src_idx]
        g = rgb[src_idx + 1]
        b = rgb[src_idx + 2]
        val = (r << r_shift) | (g << g_shift) | (b << b_shift)
        pack_into(out, dst_idx, val)
        src_idx += 3
        dst_idx += 4
    return bytes(out)


class FakeRfbServer:
    """In-process asyncio RFB server listening on 127.0.0.1 with an ephemeral port."""

    def __init__(
        self,
        password="testpass",
        width=32,
        height=24,
        version=b"RFB 003.008\n",
        security_types=None,
        desktop_name="fake-vm",
    ):
        self.password = password
        self.width = width
        self.height = height
        self.version = version
        if security_types is None:
            self.security_types = [2] if password is not None else [1]
        else:
            self.security_types = list(security_types)
        self.desktop_name = desktop_name
        self.framebuffer = make_pattern(width, height)
        self.pixel_format = (32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
        self.encodings = []
        self.pointer_events = []
        self.key_events = []
        self.connections = 0
        self.auth_failures = 0
        self.send_noise_before_update = False
        self.stall_on_update = False
        self._pending_resize = None
        self._server = None
        self._tasks = set()
        self._writers = set()
        self.host = "127.0.0.1"
        self.port = 0

    async def start(self):
        self._server = await asyncio.start_server(self._on_connect, self.host, 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    def resize(self, width, height):
        """Schedule a DesktopSize (-223) resize for the next FramebufferUpdateRequest."""
        self._pending_resize = (width, height)

    async def close(self):
        """Shut down the listening socket and all active client connections cleanly."""
        writers = list(self._writers)
        for writer in writers:
            writer.close()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        for writer in writers:
            try:
                await writer.wait_closed()
            except OSError:
                pass
        self._writers.clear()
        self._tasks.clear()

    def _on_connect(self, reader, writer):
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._tasks.add(task)
        self._writers.add(writer)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, writer, data):
        writer.write(data)
        await writer.drain()

    async def _handle_client(self, reader, writer):
        self.connections += 1
        try:
            # 1. ProtocolVersion
            await self._send(writer, self.version)
            client_ver = await reader.readexactly(12)
            minor = int(client_ver[8:11].decode("ascii"))
            negotiated = 8 if minor >= 8 else (7 if minor == 7 else 3)

            # 2. Security negotiation
            if not await self._negotiate_security(reader, writer, negotiated):
                return

            # 3. ClientInit & ServerInit
            await reader.readexactly(1)  # shared flag
            name_bytes = self.desktop_name.encode("utf-8")
            pf_bytes = struct.pack(">BBBBHHHBBB3x", *self.pixel_format)
            server_init = struct.pack(">HH", self.width, self.height) + pf_bytes + struct.pack(">I", len(name_bytes)) + name_bytes
            await self._send(writer, server_init)

            # 4. Main client-to-server message loop
            while True:
                msg_type_raw = await reader.readexactly(1)
                msg_type = msg_type_raw[0]
                if msg_type == 0:  # SetPixelFormat
                    payload = await reader.readexactly(19)
                    self.pixel_format = struct.unpack(">3xBBBBHHHBBB3x", payload)
                elif msg_type == 2:  # SetEncodings
                    (count,) = struct.unpack(">xH", await reader.readexactly(3))
                    enc_raw = await reader.readexactly(count * 4)
                    self.encodings = list(struct.unpack(">%di" % count, enc_raw))
                elif msg_type == 3:  # FramebufferUpdateRequest
                    await reader.readexactly(9)
                    if self.stall_on_update:
                        await asyncio.sleep(60)
                        return
                    await self._send_update(writer)
                elif msg_type == 4:  # KeyEvent
                    down_flag, keysym = struct.unpack(">BxxI", await reader.readexactly(7))
                    self.key_events.append((keysym, bool(down_flag)))
                elif msg_type == 5:  # PointerEvent
                    mask, x, y = struct.unpack(">BHH", await reader.readexactly(5))
                    self.pointer_events.append((x, y, mask))
                elif msg_type == 6:  # ClientCutText
                    (length,) = struct.unpack(">3xI", await reader.readexactly(7))
                    await reader.readexactly(length)
                else:
                    return
        except (asyncio.IncompleteReadError, asyncio.CancelledError, ConnectionError, OSError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _negotiate_security(self, reader, writer, negotiated):
        if negotiated == 3:
            chosen = self.security_types[0]
            await self._send(writer, struct.pack(">I", chosen))
            if chosen == 1:
                return True
            if chosen == 2:
                return await self._check_vnc_auth(reader, writer, send_reason=False)
            return False

        await self._send(writer, struct.pack(">B", len(self.security_types)) + bytes(self.security_types))
        (chosen,) = struct.unpack(">B", await reader.readexactly(1))
        if chosen not in self.security_types:
            await self._send_auth_failure(writer, negotiated == 8, "Unsupported security type")
            return False
        if chosen == 2:
            return await self._check_vnc_auth(reader, writer, send_reason=(negotiated == 8))
        if chosen == 1:
            if negotiated == 8:
                await self._send(writer, struct.pack(">I", 0))
            return True
        return False

    async def _check_vnc_auth(self, reader, writer, send_reason):
        challenge = os.urandom(16)
        await self._send(writer, challenge)
        response = await reader.readexactly(16)
        expected = des.vnc_response(self.password or "", challenge)
        if hmac.compare_digest(response, expected):
            await self._send(writer, struct.pack(">I", 0))
            return True
        self.auth_failures += 1
        await self._send_auth_failure(writer, send_reason, "Authentication failed")
        return False

    async def _send_auth_failure(self, writer, send_reason, reason):
        packet = struct.pack(">I", 1)
        if send_reason:
            raw = reason.encode("utf-8")
            packet += struct.pack(">I", len(raw)) + raw
        await self._send(writer, packet)

    async def _send_update(self, writer):
        if self.send_noise_before_update:
            self.send_noise_before_update = False
            # Bell (2), ServerCutText (3), SetColourMapEntries (1).
            await self._send(writer, b"\x02")
            await self._send(writer, struct.pack(">B3xI", 3, 5) + b"hello")
            await self._send(writer, struct.pack(">BxHHHHH", 1, 0, 1, 100, 200, 300))

        if self._pending_resize is not None:
            new_w, new_h = self._pending_resize
            self._pending_resize = None
            self.width = new_w
            self.height = new_h
            self.framebuffer = make_pattern(new_w, new_h)
            header = struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 0, 0, new_w, new_h, -223)
            await self._send(writer, header)
            return

        pixels = _encode_pixels(self.framebuffer, self.width, self.height, self.pixel_format)
        header = struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 0, 0, self.width, self.height, 0)
        await self._send(writer, header + pixels)
