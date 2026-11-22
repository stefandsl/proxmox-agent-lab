"""Minimal RFB 3.8 client over an abstract async byte transport.

Implements RFC 6143 handshake (3.3, 3.7, 3.8), security types None (1) and VNC
authentication (2), 32-bit little-endian true-colour pixel format, Raw (0) and
DesktopSize (-223) encodings, framebuffer capture, pointer and keyboard events.
"""

import asyncio
import struct
import time

from . import des

SEC_INVALID = 0
SEC_NONE = 1
SEC_VNC_AUTH = 2

ENC_RAW = 0
ENC_DESKTOP_SIZE = -223

MSG_FRAMEBUFFER_UPDATE = 0
MSG_SET_COLOUR_MAP = 1
MSG_BELL = 2
MSG_SERVER_CUT_TEXT = 3

BUTTON_MASKS = {
    "left": 1,
    "middle": 2,
    "right": 4,
    1: 1,
    2: 2,
    3: 4,
}
SCROLL_UP_MASK = 8     # RFB button 4
SCROLL_DOWN_MASK = 16  # RFB button 5

MAX_DESKTOP_DIM = 16384
MAX_REASON_BYTES = 65536
MAX_CUT_TEXT_BYTES = 16 * 1024 * 1024
MAX_UPDATE_LOOPS = 32

# X11 keysym table (RFC 6143 section 7.5.4 and keysymdef.h), lowercase keys.
KEYSYMS = {
    "backspace": 0xFF08,
    "bs": 0xFF08,
    "tab": 0xFF09,
    "return": 0xFF0D,
    "enter": 0xFF0D,
    "escape": 0xFF1B,
    "esc": 0xFF1B,
    "insert": 0xFF63,
    "ins": 0xFF63,
    "delete": 0xFFFF,
    "del": 0xFFFF,
    "home": 0xFF50,
    "left": 0xFF51,
    "up": 0xFF52,
    "right": 0xFF53,
    "down": 0xFF54,
    "page_up": 0xFF55,
    "pageup": 0xFF55,
    "pgup": 0xFF55,
    "prior": 0xFF55,
    "page_down": 0xFF56,
    "pagedown": 0xFF56,
    "pgdn": 0xFF56,
    "next": 0xFF56,
    "end": 0xFF57,
    "f1": 0xFFBE,
    "f2": 0xFFBF,
    "f3": 0xFFC0,
    "f4": 0xFFC1,
    "f5": 0xFFC2,
    "f6": 0xFFC3,
    "f7": 0xFFC4,
    "f8": 0xFFC5,
    "f9": 0xFFC6,
    "f10": 0xFFC7,
    "f11": 0xFFC8,
    "f12": 0xFFC9,
    "shift": 0xFFE1,
    "shift_l": 0xFFE1,
    "lshift": 0xFFE1,
    "shift_r": 0xFFE2,
    "rshift": 0xFFE2,
    "ctrl": 0xFFE3,
    "control": 0xFFE3,
    "control_l": 0xFFE3,
    "lctrl": 0xFFE3,
    "control_r": 0xFFE4,
    "rctrl": 0xFFE4,
    "caps_lock": 0xFFE5,
    "capslock": 0xFFE5,
    "meta": 0xFFE7,
    "meta_l": 0xFFE7,
    "meta_r": 0xFFE8,
    "alt": 0xFFE9,
    "alt_l": 0xFFE9,
    "lalt": 0xFFE9,
    "alt_r": 0xFFEA,
    "ralt": 0xFFEA,
    "super": 0xFFEB,
    "super_l": 0xFFEB,
    "win": 0xFFEB,
    "windows": 0xFFEB,
    "cmd": 0xFFEB,
    "command": 0xFFEB,
    "super_r": 0xFFEC,
    "space": 0x0020,
    "plus": 0x002B,
    "minus": 0x002D,
    "print": 0xFF61,
    "printscreen": 0xFF61,
    "pause": 0xFF13,
    "menu": 0xFF67,
}


class RfbError(Exception):
    """Base error for RFB protocol or transport failures."""


class RfbTimeoutError(RfbError):
    """Raised when an RFB read or write exceeds the configured timeout."""


class RfbAuthError(RfbError):
    """Raised when RFB security negotiation or VNC authentication fails."""


class RfbProtocolError(RfbError):
    """Raised when the RFB peer sends invalid or unsupported protocol data."""


class StreamTransport:
    """Adapter turning an asyncio (StreamReader, StreamWriter) pair into an RFB transport."""

    def __init__(self, reader, writer):
        self._reader = reader
        self._writer = writer
        self._closed = False

    @classmethod
    async def connect(cls, host, port, timeout=20.0):
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        except asyncio.TimeoutError as err:
            raise RfbTimeoutError("RFB connect timed out after %.1fs" % timeout) from err
        return cls(reader, writer)

    async def recv(self, n):
        return await self._reader.read(n)

    async def send(self, data):
        self._writer.write(data)
        await self._writer.drain()

    async def close(self):
        if self._closed:
            return
        self._closed = True
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except OSError:
            pass


def char_to_keysym(ch):
    """Map one Unicode character to its X11 / RFB keysym."""
    if len(ch) != 1:
        raise ValueError("Expected a single character")
    if ch in ("\n", "\r"):
        return KEYSYMS["return"]
    if ch == "\t":
        return KEYSYMS["tab"]
    if ch == "\b":
        return KEYSYMS["backspace"]
    if ch == "\x1b":
        return KEYSYMS["escape"]
    if ch == "\x7f":
        return KEYSYMS["delete"]
    code = ord(ch)
    if 0x20 <= code <= 0x7E or 0xA0 <= code <= 0xFF:
        return code
    if code >= 0x100:
        return 0x01000000 + code
    raise ValueError("Unsupported control character: U+%04X" % code)


def parse_key_combo(combo):
    """Parse a key or chord string like 'ctrl+alt+t' or 'Return' into X11 keysyms."""
    if not isinstance(combo, str) or not combo:
        raise ValueError("Key combination must be a non-empty string")
    if combo == "+":
        return [KEYSYMS["plus"]]
    parts = combo.split("+")
    keysyms = []
    for part in parts:
        if not part:
            raise ValueError("Empty key name in %r" % combo)
        known = KEYSYMS.get(part.lower())
        if known is not None:
            keysyms.append(known)
        elif len(part) == 1:
            keysyms.append(char_to_keysym(part))
        else:
            raise ValueError("Unknown key name: %r" % part)
    return keysyms


def button_to_mask(button):
    """Convert a button name ('left', 'middle', 'right') or number (1..3) to an RFB mask."""
    if isinstance(button, bool):
        raise ValueError("Button must not be a boolean")
    key = button.lower() if isinstance(button, str) else button
    mask = BUTTON_MASKS.get(key)
    if mask is None:
        raise ValueError("Unsupported mouse button: %r" % (button,))
    return mask


class RfbClient:
    """Async RFB 3.8 client operating over any transport with recv(n), send(data), close()."""

    def __init__(self, transport, password=None, timeout=20.0):
        self._transport = transport
        self._password = password
        self._timeout = float(timeout)
        self._buf = bytearray()
        self.version = (3, 8)
        self.width = 0
        self.height = 0
        self.desktop_name = ""
        self._framebuffer = bytearray()
        self.connected = False
        self._closed = False

    async def __aenter__(self):
        if not self.connected:
            await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    async def _read_exact(self, n):
        """Read exactly `n` bytes from the transport within `self._timeout`."""
        if n == 0:
            return b""
        deadline = time.monotonic() + self._timeout
        while len(self._buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RfbTimeoutError("RFB read timed out after %.1fs" % self._timeout)
            need = n - len(self._buf)
            try:
                chunk = await asyncio.wait_for(self._transport.recv(need), timeout=remaining)
            except asyncio.TimeoutError as err:
                raise RfbTimeoutError("RFB read timed out after %.1fs" % self._timeout) from err
            except (EOFError, asyncio.IncompleteReadError) as err:
                self.connected = False
                raise RfbProtocolError("RFB connection closed unexpectedly") from err
            if not chunk:
                self.connected = False
                raise RfbProtocolError("RFB connection closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    async def _send(self, data):
        """Send bytes to the transport within `self._timeout`."""
        try:
            await asyncio.wait_for(self._transport.send(data), timeout=self._timeout)
        except asyncio.TimeoutError as err:
            self.connected = False
            raise RfbTimeoutError("RFB write timed out after %.1fs" % self._timeout) from err

    async def _read_reason(self):
        """Read an RFB length-prefixed UTF-8 error reason string if available."""
        try:
            (length,) = struct.unpack(">I", await self._read_exact(4))
            if length == 0 or length > MAX_REASON_BYTES:
                return ""
            raw = await self._read_exact(length)
            return raw.decode("utf-8", "replace").strip()
        except (RfbError, OSError):
            return ""

    async def connect(self):
        """Perform the RFB handshake, authentication, ServerInit, pixel format and encodings."""
        banner = await self._read_exact(12)
        if not banner.startswith(b"RFB ") or not banner.endswith(b"\n") or banner[7:8] != b".":
            raise RfbProtocolError("Invalid RFB protocol version banner")
        try:
            major = int(banner[4:7].decode("ascii"))
            minor = int(banner[8:11].decode("ascii"))
        except ValueError as err:
            raise RfbProtocolError("Invalid RFB version numbers") from err
        if major != 3 or minor < 3:
            raise RfbProtocolError("Unsupported RFB server version %d.%d" % (major, minor))

        if minor >= 8:
            self.version = (3, 8)
            await self._send(b"RFB 003.008\n")
        elif minor == 7:
            self.version = (3, 7)
            await self._send(b"RFB 003.007\n")
        else:
            self.version = (3, 3)
            await self._send(b"RFB 003.003\n")

        await self._authenticate()

        # ClientInit: shared-flag = 1 so the operator viewer can stay connected too.
        await self._send(b"\x01")
        header = await self._read_exact(24)
        width, height = struct.unpack(">HH", header[:4])
        (name_len,) = struct.unpack(">I", header[20:24])
        if width <= 0 or height <= 0 or width > MAX_DESKTOP_DIM or height > MAX_DESKTOP_DIM:
            raise RfbProtocolError("Invalid framebuffer dimensions: %dx%d" % (width, height))
        if name_len > MAX_REASON_BYTES:
            raise RfbProtocolError("Desktop name length too large: %d" % name_len)
        name_bytes = await self._read_exact(name_len)
        self.width = width
        self.height = height
        self.desktop_name = name_bytes.decode("utf-8", "replace")
        self._framebuffer = bytearray(width * height * 3)

        # SetPixelFormat: 32 bpp, depth 24, little-endian, true-colour, BGRX (R<<16, G<<8, B<<0).
        set_pf = struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
        await self._send(set_pf)

        # SetEncodings: Raw (0) and DesktopSize (-223).
        set_enc = struct.pack(">BxHii", 2, 2, ENC_RAW, ENC_DESKTOP_SIZE)
        await self._send(set_enc)
        self.connected = True

    async def _authenticate(self):
        """Negotiate security type (None or VNC auth) across RFB 3.3, 3.7, and 3.8."""
        if self.version == (3, 3):
            (sec_type,) = struct.unpack(">I", await self._read_exact(4))
            if sec_type == SEC_INVALID:
                reason = await self._read_reason()
                raise RfbAuthError("RFB server rejected connection" + (": " + reason if reason else ""))
            if sec_type == SEC_NONE:
                return
            if sec_type == SEC_VNC_AUTH:
                await self._vnc_auth()
                await self._check_security_result(read_reason=False)
                return
            raise RfbAuthError("Unsupported RFB 3.3 security type: %d" % sec_type)

        (count,) = struct.unpack(">B", await self._read_exact(1))
        if count == 0:
            reason = await self._read_reason()
            raise RfbAuthError("RFB server offered no security types" + (": " + reason if reason else ""))
        offered = list(await self._read_exact(count))
        chosen = self._select_security_type(offered)
        await self._send(struct.pack(">B", chosen))
        if chosen == SEC_VNC_AUTH:
            await self._vnc_auth()
        if self.version == (3, 8) or chosen == SEC_VNC_AUTH:
            await self._check_security_result(read_reason=(self.version == (3, 8)))

    def _select_security_type(self, offered):
        if self._password and SEC_VNC_AUTH in offered:
            return SEC_VNC_AUTH
        if SEC_NONE in offered:
            return SEC_NONE
        if SEC_VNC_AUTH in offered:
            if self._password is None:
                raise RfbAuthError("RFB server requires VNC authentication")
            return SEC_VNC_AUTH
        raise RfbAuthError("No supported RFB security type offered: %r" % offered)

    async def _vnc_auth(self):
        if self._password is None:
            raise RfbAuthError("RFB server requires VNC authentication")
        challenge = await self._read_exact(16)
        response = des.vnc_response(self._password, challenge)
        await self._send(response)

    async def _check_security_result(self, read_reason):
        (status,) = struct.unpack(">I", await self._read_exact(4))
        if status != 0:
            reason = await self._read_reason() if read_reason else ""
            raise RfbAuthError("VNC authentication failed" + (": " + reason if reason else ""))

    async def close(self):
        """Close the underlying transport. Safe to call more than once."""
        self.connected = False
        if self._closed:
            return
        self._closed = True
        await self._transport.close()

    def _require_connected(self):
        if not self.connected:
            raise RfbError("RFB client is not connected")

    def _clamp(self, x, y):
        cx = max(0, min(int(x), self.width - 1)) if self.width > 0 else 0
        cy = max(0, min(int(y), self.height - 1)) if self.height > 0 else 0
        return cx, cy

    async def _request_full_update(self):
        req = struct.pack(">BBHHHH", 3, 0, 0, 0, self.width, self.height)
        await self._send(req)

    def _apply_raw_rect(self, x, y, w, h, raw):
        rgb = bytearray(w * h * 3)
        rgb[0::3] = raw[2::4]
        rgb[1::3] = raw[1::4]
        rgb[2::3] = raw[0::4]
        if x == 0 and y == 0 and w == self.width and h == self.height:
            self._framebuffer = rgb
            return
        dst_stride = self.width * 3
        src_stride = w * 3
        copy_w = min(w, max(0, self.width - x))
        if copy_w <= 0:
            return
        copy_bytes = copy_w * 3
        for row in range(h):
            dy = y + row
            if dy < 0 or dy >= self.height:
                continue
            src_pos = row * src_stride
            dst_pos = dy * dst_stride + x * 3
            self._framebuffer[dst_pos : dst_pos + copy_bytes] = rgb[src_pos : src_pos + copy_bytes]

    async def screenshot(self):
        """Request a full non-incremental framebuffer update and return (width, height, rgb_bytes)."""
        self._require_connected()
        await self._request_full_update()
        for _ in range(MAX_UPDATE_LOOPS):
            (msg_type,) = struct.unpack(">B", await self._read_exact(1))
            if msg_type == MSG_BELL:
                continue
            if msg_type == MSG_SERVER_CUT_TEXT:
                (length,) = struct.unpack(">3xI", await self._read_exact(7))
                if length > MAX_CUT_TEXT_BYTES:
                    raise RfbProtocolError("ServerCutText length too large: %d" % length)
                await self._read_exact(length)
                continue
            if msg_type == MSG_SET_COLOUR_MAP:
                _, count = struct.unpack(">xHH", await self._read_exact(5))
                await self._read_exact(count * 6)
                continue
            if msg_type == MSG_FRAMEBUFFER_UPDATE:
                (num_rects,) = struct.unpack(">xH", await self._read_exact(3))
                got_pixels = False
                resized = False
                for _rect in range(num_rects):
                    x, y, w, h, encoding = struct.unpack(">HHHHi", await self._read_exact(12))
                    if encoding == ENC_DESKTOP_SIZE:
                        if w <= 0 or h <= 0 or w > MAX_DESKTOP_DIM or h > MAX_DESKTOP_DIM:
                            raise RfbProtocolError("Invalid DesktopSize dimensions: %dx%d" % (w, h))
                        self.width = w
                        self.height = h
                        self._framebuffer = bytearray(w * h * 3)
                        got_pixels = False
                        resized = True
                    elif encoding == ENC_RAW:
                        raw = await self._read_exact(w * h * 4)
                        if w > 0 and h > 0:
                            self._apply_raw_rect(x, y, w, h, raw)
                            got_pixels = True
                    else:
                        raise RfbProtocolError("Unsupported RFB encoding: %d" % encoding)
                if got_pixels:
                    return self.width, self.height, bytes(self._framebuffer)
                if resized:
                    await self._request_full_update()
                continue
            raise RfbProtocolError("Unknown RFB server message type: %d" % msg_type)
        raise RfbProtocolError("Too many RFB messages without framebuffer pixels")

    async def pointer(self, x, y, mask=0):
        """Send a PointerEvent with coordinates clamped to the current framebuffer."""
        self._require_connected()
        cx, cy = self._clamp(x, y)
        await self._send(struct.pack(">BBHH", 5, mask & 0xFF, cx, cy))

    async def move(self, x, y):
        """Move the mouse pointer without holding any button."""
        await self.pointer(x, y, 0)

    async def click(self, x, y, button="left"):
        """Move to (x, y), press and release the requested button."""
        mask = button_to_mask(button)
        await self.pointer(x, y, 0)
        await self.pointer(x, y, mask)
        await self.pointer(x, y, 0)

    async def double_click(self, x, y, button="left", delay=0.05):
        """Perform two clicks at (x, y) separated by `delay` seconds."""
        await self.click(x, y, button=button)
        if delay > 0:
            await asyncio.sleep(delay)
        await self.click(x, y, button=button)

    async def drag(self, x1, y1, x2, y2, button="left", steps=10):
        """Drag from (x1, y1) to (x2, y2) while holding `button`."""
        mask = button_to_mask(button)
        steps = max(1, int(steps))
        await self.pointer(x1, y1, 0)
        await self.pointer(x1, y1, mask)
        for step in range(1, steps + 1):
            ix = round(x1 + (x2 - x1) * step / steps)
            iy = round(y1 + (y2 - y1) * step / steps)
            await self.pointer(ix, iy, mask)
        await self.pointer(x2, y2, 0)

    async def scroll(self, x, y, dy):
        """Scroll at (x, y): positive dy scrolls down (button 5), negative scrolls up (button 4)."""
        self._require_connected()
        steps = int(dy)
        if steps == 0:
            await self.pointer(x, y, 0)
            return
        mask = SCROLL_DOWN_MASK if steps > 0 else SCROLL_UP_MASK
        for _ in range(abs(steps)):
            await self.pointer(x, y, mask)
            await self.pointer(x, y, 0)

    async def key(self, keysym, down):
        """Send one RFB KeyEvent."""
        self._require_connected()
        await self._send(struct.pack(">BBxxI", 4, 1 if down else 0, keysym & 0xFFFFFFFF))

    async def type_text(self, text):
        """Type a Unicode string by sending press+release KeyEvents for each character."""
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        keysyms = [char_to_keysym(ch) for ch in normalized]
        for keysym in keysyms:
            await self.key(keysym, True)
            await self.key(keysym, False)

    async def key_combo(self, combo):
        """Press a key chord like 'ctrl+alt+t' in order and release in reverse order."""
        keysyms = parse_key_combo(combo)
        for keysym in keysyms:
            await self.key(keysym, True)
        for keysym in reversed(keysyms):
            await self.key(keysym, False)
