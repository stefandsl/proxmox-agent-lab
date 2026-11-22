"""MCP over HTTP handler for controlling one Proxmox VM computer via RFB.

Protocol version: 2025-06-18 (JSON responses, no streaming). Every tool acts
exclusively on the computer owned by the caller's agent key; no tool accepts a
computer identifier.
"""

import asyncio
import base64
import json
import math

from . import png, rfb

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "pal-computer"
MAX_TEXT_LEN = 4000
MAX_KEY_COMBO_LEN = 200
MAX_WAIT_SECONDS = 30.0
MAX_SCROLL_STEPS = 100

ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602

TOOLS = (
    {
        "name": "screenshot",
        "description": "Capture the computer screen as a PNG image.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scale": {
                    "type": "number",
                    "description": "Optional downscale factor in (0, 1], for example 0.5 for half size.",
                    "exclusiveMinimum": 0,
                    "maximum": 1,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "click",
        "description": "Click the mouse at screen coordinates (x, y).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "minimum": 0},
                "y": {"type": "integer", "minimum": 0},
                "button": {"type": "string", "enum": ["left", "middle", "right"], "default": "left"},
                "double": {"type": "boolean", "default": False},
            },
            "required": ["x", "y"],
            "additionalProperties": False,
        },
    },
    {
        "name": "move",
        "description": "Move the mouse pointer to screen coordinates (x, y).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "minimum": 0},
                "y": {"type": "integer", "minimum": 0},
            },
            "required": ["x", "y"],
            "additionalProperties": False,
        },
    },
    {
        "name": "drag",
        "description": "Drag the mouse from (x1, y1) to (x2, y2) with the left button held.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x1": {"type": "integer", "minimum": 0},
                "y1": {"type": "integer", "minimum": 0},
                "x2": {"type": "integer", "minimum": 0},
                "y2": {"type": "integer", "minimum": 0},
            },
            "required": ["x1", "y1", "x2", "y2"],
            "additionalProperties": False,
        },
    },
    {
        "name": "scroll",
        "description": "Scroll vertically at (x, y). Positive dy scrolls down, negative scrolls up.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "minimum": 0},
                "y": {"type": "integer", "minimum": 0},
                "dy": {"type": "integer", "minimum": -MAX_SCROLL_STEPS, "maximum": MAX_SCROLL_STEPS},
            },
            "required": ["x", "y", "dy"],
            "additionalProperties": False,
        },
    },
    {
        "name": "type",
        "description": "Type text on the keyboard (up to 4000 characters).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "maxLength": MAX_TEXT_LEN},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "key",
        "description": "Press a key or key combination such as 'Return' or 'ctrl+alt+t'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {"type": "string", "minLength": 1, "maxLength": MAX_KEY_COMBO_LEN},
            },
            "required": ["keys"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wait",
        "description": "Wait for up to 30 seconds.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "seconds": {"type": "number", "minimum": 0, "maximum": MAX_WAIT_SECONDS},
            },
            "required": ["seconds"],
            "additionalProperties": False,
        },
    },
    {
        "name": "status",
        "description": "Return the current status of this computer.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "power",
        "description": "Start or stop this computer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "stop"]},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
)

TOOL_NAMES = frozenset(tool["name"] for tool in TOOLS)


class _BadParams(Exception):
    """Raised when JSON-RPC or tool arguments fail validation (-32602)."""


def _rpc_result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _rpc_error(msg_id, code, message):
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _tool_ok(text="ok"):
    return {"content": [{"type": "text", "text": text}]}


def _tool_error(message):
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _is_strict_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_strict_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_keys(args, required, optional=()):
    allowed = set(required) | set(optional)
    extra = sorted(set(args) - allowed)
    if extra:
        raise _BadParams("unexpected arguments: %s" % ", ".join(extra))
    missing = [key for key in required if key not in args]
    if missing:
        raise _BadParams("missing required arguments: %s" % ", ".join(missing))


def _coord(args, name):
    val = args[name]
    if not _is_strict_int(val) or val < 0:
        raise _BadParams("%s must be a non-negative integer" % name)
    return val


def _format_callback_output(value, fallback="ok"):
    if value is None:
        return fallback
    if isinstance(value, str):
        return value
    return json.dumps(value)


class VmAgent:
    """MCP JSON-RPC dispatcher controlling a single VM computer over RFB."""

    def __init__(self, open_client, status=None, power=None, server_version="1.0.0"):
        self._open_client = open_client
        self._status = status
        self._power = power
        self._server_version = server_version
        self._client = None
        self._lock = asyncio.Lock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    async def close(self):
        """Close any cached RFB client connection."""
        async with self._lock:
            await self._drop_client()

    async def _drop_client(self):
        client = self._client
        self._client = None
        if client is not None:
            await client.close()

    async def _with_rfb(self, coro_fn):
        """Run an RFB operation, reusing an open connection when available."""
        async with self._lock:
            try:
                if self._client is None or not self._client.connected:
                    await self._drop_client()
                    self._client = await self._open_client()
                return await coro_fn(self._client)
            except (rfb.RfbError, OSError):
                await self._drop_client()
                raise

    async def handle(self, payload):
        """Handle one JSON-RPC message or a batch. Return (http_status, body_or_none)."""
        if isinstance(payload, list):
            if not payload:
                return 400, _rpc_error(None, ERR_INVALID_REQUEST, "empty batch")
            responses = []
            for item in payload:
                reply = await self._handle_one(item)
                if reply is not None:
                    responses.append(reply)
            if not responses:
                return 202, None
            return 200, responses
        if isinstance(payload, dict):
            reply = await self._handle_one(payload)
            if reply is None:
                return 202, None
            return 200, reply
        return 400, _rpc_error(None, ERR_INVALID_REQUEST, "request must be a JSON-RPC object or array")

    async def _handle_one(self, msg):
        if not isinstance(msg, dict):
            return _rpc_error(None, ERR_INVALID_REQUEST, "invalid JSON-RPC message")
        has_id = "id" in msg
        msg_id = msg.get("id")
        if has_id and msg_id is not None and not isinstance(msg_id, str) and not _is_strict_int(msg_id):
            return _rpc_error(None, ERR_INVALID_REQUEST, "invalid JSON-RPC id")
        if "jsonrpc" in msg and msg["jsonrpc"] != "2.0":
            return _rpc_error(msg_id, ERR_INVALID_REQUEST, "jsonrpc must be '2.0'")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return _rpc_error(msg_id, ERR_INVALID_REQUEST, "missing method")

        if method == "notifications/initialized":
            return None
        if not has_id and method.startswith("notifications/"):
            return None

        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            return _rpc_error(msg_id, ERR_INVALID_PARAMS, "params must be an object")

        if method == "initialize":
            return _rpc_result(msg_id, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": self._server_version},
            })
        if method == "ping":
            return _rpc_result(msg_id, {})
        if method == "tools/list":
            return _rpc_result(msg_id, {"tools": [dict(t) for t in TOOLS]})
        if method == "tools/call":
            if params is None:
                return _rpc_error(msg_id, ERR_INVALID_PARAMS, "missing params")
            name = params.get("name")
            if not isinstance(name, str) or name not in TOOL_NAMES:
                return _rpc_error(msg_id, ERR_INVALID_PARAMS, "unknown tool: %r" % (name,))
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return _rpc_error(msg_id, ERR_INVALID_PARAMS, "arguments must be an object")
            try:
                result = await self._call_tool(name, arguments)
            except _BadParams as err:
                return _rpc_error(msg_id, ERR_INVALID_PARAMS, str(err))
            return _rpc_result(msg_id, result)
        return _rpc_error(msg_id, ERR_METHOD_NOT_FOUND, "unknown method: %s" % method)

    async def _call_tool(self, name, args):
        if name == "screenshot":
            return await self._tool_screenshot(args)
        if name == "click":
            return await self._tool_click(args)
        if name == "move":
            return await self._tool_move(args)
        if name == "drag":
            return await self._tool_drag(args)
        if name == "scroll":
            return await self._tool_scroll(args)
        if name == "type":
            return await self._tool_type(args)
        if name == "key":
            return await self._tool_key(args)
        if name == "wait":
            return await self._tool_wait(args)
        if name == "status":
            return await self._tool_status(args)
        if name == "power":
            return await self._tool_power(args)
        raise _BadParams("unknown tool: %s" % name)

    async def _tool_screenshot(self, args):
        _check_keys(args, (), ("scale",))
        scale = args.get("scale")
        if scale is not None:
            if not _is_strict_number(scale) or scale <= 0 or scale > 1:
                raise _BadParams("scale must be a number in (0, 1]")
        try:
            width, height, rgb = await self._with_rfb(lambda client: client.screenshot())
            if scale is not None and scale != 1:
                width, height, rgb = png.scale_rgb(width, height, rgb, scale)
            encoded = png.encode_rgb(width, height, rgb)
        except (rfb.RfbError, OSError, ValueError) as err:
            return _tool_error("screenshot failed: %s" % err)
        return {
            "content": [
                {
                    "type": "image",
                    "data": base64.b64encode(encoded).decode("ascii"),
                    "mimeType": "image/png",
                },
                {
                    "type": "text",
                    "text": json.dumps({"width": width, "height": height}),
                },
            ]
        }

    async def _tool_click(self, args):
        _check_keys(args, ("x", "y"), ("button", "double"))
        x = _coord(args, "x")
        y = _coord(args, "y")
        button = args.get("button", "left")
        if not isinstance(button, str) or button not in ("left", "middle", "right"):
            raise _BadParams("button must be 'left', 'middle', or 'right'")
        double = args.get("double", False)
        if not isinstance(double, bool):
            raise _BadParams("double must be a boolean")
        try:
            if double:
                await self._with_rfb(lambda client: client.double_click(x, y, button=button))
            else:
                await self._with_rfb(lambda client: client.click(x, y, button=button))
        except (rfb.RfbError, OSError) as err:
            return _tool_error("click failed: %s" % err)
        return _tool_ok()

    async def _tool_move(self, args):
        _check_keys(args, ("x", "y"))
        x = _coord(args, "x")
        y = _coord(args, "y")
        try:
            await self._with_rfb(lambda client: client.move(x, y))
        except (rfb.RfbError, OSError) as err:
            return _tool_error("move failed: %s" % err)
        return _tool_ok()

    async def _tool_drag(self, args):
        _check_keys(args, ("x1", "y1", "x2", "y2"))
        x1 = _coord(args, "x1")
        y1 = _coord(args, "y1")
        x2 = _coord(args, "x2")
        y2 = _coord(args, "y2")
        try:
            await self._with_rfb(lambda client: client.drag(x1, y1, x2, y2))
        except (rfb.RfbError, OSError) as err:
            return _tool_error("drag failed: %s" % err)
        return _tool_ok()

    async def _tool_scroll(self, args):
        _check_keys(args, ("x", "y", "dy"))
        x = _coord(args, "x")
        y = _coord(args, "y")
        dy = args["dy"]
        if not _is_strict_int(dy) or abs(dy) > MAX_SCROLL_STEPS:
            raise _BadParams("dy must be an integer between -%d and %d" % (MAX_SCROLL_STEPS, MAX_SCROLL_STEPS))
        try:
            await self._with_rfb(lambda client: client.scroll(x, y, dy))
        except (rfb.RfbError, OSError) as err:
            return _tool_error("scroll failed: %s" % err)
        return _tool_ok()

    async def _tool_type(self, args):
        _check_keys(args, ("text",))
        text = args["text"]
        if not isinstance(text, str):
            raise _BadParams("text must be a string")
        if len(text) > MAX_TEXT_LEN:
            raise _BadParams("text exceeds maximum length of %d characters" % MAX_TEXT_LEN)
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        try:
            for ch in normalized:
                rfb.char_to_keysym(ch)
        except ValueError as err:
            raise _BadParams(str(err)) from err
        try:
            await self._with_rfb(lambda client: client.type_text(text))
        except (rfb.RfbError, OSError) as err:
            return _tool_error("type failed: %s" % err)
        return _tool_ok()

    async def _tool_key(self, args):
        _check_keys(args, ("keys",))
        keys = args["keys"]
        if not isinstance(keys, str) or not keys or len(keys) > MAX_KEY_COMBO_LEN:
            raise _BadParams("keys must be a non-empty string of at most %d characters" % MAX_KEY_COMBO_LEN)
        try:
            rfb.parse_key_combo(keys)
        except ValueError as err:
            raise _BadParams(str(err)) from err
        try:
            await self._with_rfb(lambda client: client.key_combo(keys))
        except (rfb.RfbError, OSError) as err:
            return _tool_error("key failed: %s" % err)
        return _tool_ok()

    async def _tool_wait(self, args):
        _check_keys(args, ("seconds",))
        seconds = args["seconds"]
        if not _is_strict_number(seconds) or seconds < 0 or seconds > MAX_WAIT_SECONDS:
            raise _BadParams("seconds must be a number between 0 and %d" % int(MAX_WAIT_SECONDS))
        await asyncio.sleep(seconds)
        return _tool_ok("waited %s seconds" % seconds)

    async def _tool_status(self, args):
        _check_keys(args, ())
        if self._status is None:
            return _tool_error("status handler is not configured")
        try:
            info = await self._status()
        except Exception as err:  # noqa: BLE001 - report tool failure cleanly to agent
            return _tool_error("status failed: %s" % (str(err) or type(err).__name__))
        return _tool_ok(_format_callback_output(info))

    async def _tool_power(self, args):
        _check_keys(args, ("action",))
        action = args["action"]
        if not isinstance(action, str) or action not in ("start", "stop"):
            raise _BadParams("action must be 'start' or 'stop'")
        if self._power is None:
            return _tool_error("power handler is not configured")
        if action == "stop":
            await self.close()
        try:
            info = await self._power(action)
        except Exception as err:  # noqa: BLE001 - report tool failure cleanly to agent
            return _tool_error("power %s failed: %s" % (action, str(err) or type(err).__name__))
        return _tool_ok(_format_callback_output(info, fallback="ok: %s" % action))
