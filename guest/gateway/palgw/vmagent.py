"""MCP over HTTP handler for controlling one Proxmox VM computer via RFB.

Protocol version: 2025-06-18 (JSON responses, no streaming). Every tool acts
exclusively on the computer owned by the caller's agent key; no tool accepts a
computer identifier.

Screen tools share one coordinate frame: the screen scaled down to fit FRAME_MAX (never up).
The screenshot is that frame, and every x/y a tool takes is a point of it. When the VM's guest
agent is online, two more tools appear: `desktop` (agent-desktop, the accessibility tree) and
`shell` (docs/PLAN-AGENT-API.md, sections 2.1 and 2.6).
"""

import asyncio
import base64
import json
import math
import re

from . import png, rfb

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "pal-computer"
MAX_TEXT_LEN = 4000
MAX_KEY_COMBO_LEN = 200
MAX_WAIT_SECONDS = 30.0
MAX_SCROLL_STEPS = 100
MAX_BATCH = 16
FRAME_MAX = (1280, 800)
MAX_ARGS = 40
MAX_ARG_LEN = 2000
MAX_STDIN = 10000
MAX_SHELL_LEN = 8000
MAX_SHELL_SECONDS = 120
DESKTOP_TIMEOUT_SECONDS = 90
# agent-desktop 1.3.1 commands an agent may run in its VM. Left out on purpose: screenshot (writes a file in the
# VM; use the screen tool), batch (its nested commands would escape this list), sandbox, mcp, session, trace,
# cursor-overlay, and the held key/button commands.
DESKTOP_COMMANDS = (
    "snapshot", "find", "get", "is",
    "click", "double-click", "triple-click", "right-click", "type", "set-value", "clear", "focus", "select",
    "toggle", "check", "uncheck", "expand", "collapse", "scroll", "scroll-to",
    "press", "hover", "drag", "mouse-move", "mouse-click", "mouse-wheel",
    "launch", "close-app", "list-windows", "list-displays", "list-apps", "focus-window", "resize-window",
    "move-window", "minimize", "maximize", "restore", "list-surfaces", "open-system-surface",
    "list-notifications", "dismiss-notification", "dismiss-all-notifications", "notification-action",
    "clipboard-get", "clipboard-set", "clipboard-clear", "wait", "status", "permissions", "version", "skills",
)
DESKTOP_STDIN_COMMANDS = ("type", "set-value", "clipboard-set")
# For the commands that take text, the text must come through stdin: only these flags and at most this many
# positional arguments (the element ref) are allowed, so no text ends up in a process argument.
STDIN_COMMAND_FLAGS = {"--timeout-ms": 1, "--interval-ms": 1, "--session": 1, "--agent-id": 1, "--headed": 0}
STDIN_COMMAND_POSITIONALS = {"type": 1, "set-value": 1, "clipboard-set": 0}
FORBIDDEN_FLAGS = ("--screenshot", "--trace", "--trace-strict", "--debug")
# agent-desktop 1.3.1: "Qualified ref from snapshot (@<snapshot_id>:eN)". Only a ref of that form may be a positional
# argument of type and set-value, so no other text reaches the process arguments (review round 2, round 1 #8).
REF_RE = re.compile(r"^@[A-Za-z0-9_-]{1,64}:e[0-9]{1,9}$")
SCOPE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
NUMBER_RE = re.compile(r"^[0-9]{1,7}$")
STDIN_FLAG_VALUE = {"--timeout-ms": NUMBER_RE, "--interval-ms": NUMBER_RE, "--session": SCOPE_RE, "--agent-id": SCOPE_RE}


def frame_size(width, height):
    """Size of the coordinate frame for a screen of width x height."""
    factor = min(1.0, FRAME_MAX[0] / float(width), FRAME_MAX[1] / float(height))
    return max(1, int(round(width * factor))), max(1, int(round(height * factor)))


def to_screen(x, y, width, height):
    """Map a point of the frame to the screen (the centre of the screen area the frame pixel covers)."""
    fw, fh = frame_size(width, height)
    sx = min(width - 1, int((x + 0.5) * width / fw))
    sy = min(height - 1, int((y + 0.5) * height / fh))
    return sx, sy

ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602

TOOLS = (
    {
        "name": "screenshot",
        "description": ("Capture the screen as a PNG, scaled down to fit 1280x800. Every x/y of the other tools is a "
                        "point of this image. The text part gives its width and height and the real screen size."),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "click",
        "description": "Click the mouse at (x, y) of the screenshot image.",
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
        "description": "Move the mouse pointer to (x, y) of the screenshot image.",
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
        "description": "Drag with the left button held from (x1, y1) to (x2, y2) of the screenshot image.",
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
        "description": "Scroll at (x, y) of the screenshot image. Positive dy scrolls down, negative up.",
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

GUEST_TOOLS = (
    {
        "name": "desktop",
        "description": ("Run agent-desktop in this computer's user session: read the accessibility tree and act on "
                        "apps by element ref. Start with command 'skills' args ['get', 'desktop'], then 'snapshot' "
                        "args ['--app', '<name>', '-i', '--compact'], then act on a ref such as 'click' args "
                        "['@s1:e5']. Put text for type/set-value/clipboard-set in stdin. The answer is "
                        "agent-desktop's JSON."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "enum": list(DESKTOP_COMMANDS)},
                "args": {"type": "array", "items": {"type": "string", "maxLength": MAX_ARG_LEN}, "maxItems": MAX_ARGS},
                "stdin": {"type": "string", "maxLength": MAX_STDIN},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
    {
        "name": "shell",
        "description": ("Run one shell command as the logged-in user of this computer (bash on Linux, PowerShell on "
                        "Windows) and return exit code, stdout and stderr. Output is capped at 1 MB."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "minLength": 1, "maxLength": MAX_SHELL_LEN},
                "timeout_s": {"type": "integer", "minimum": 1, "maximum": MAX_SHELL_SECONDS, "default": 60},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
)

TOOL_NAMES = frozenset(tool["name"] for tool in TOOLS)
GUEST_TOOL_NAMES = frozenset(tool["name"] for tool in GUEST_TOOLS)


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


def encode_frame(screen_w, screen_h, rgb):
    """(width, height, PNG bytes) of the coordinate frame of one screen image."""
    width, height = frame_size(screen_w, screen_h)
    width, height, rgb = png.resize_rgb(screen_w, screen_h, rgb, width, height)
    return width, height, png.encode_rgb(width, height, rgb)


def _mapped(client, x, y):
    """A point of the coordinate frame on this client's screen."""
    if client.width <= 0 or client.height <= 0:
        return x, y
    return to_screen(x, y, client.width, client.height)


def _format_callback_output(value, fallback="ok"):
    if value is None:
        return fallback
    if isinstance(value, str):
        return value
    return json.dumps(value)


class VmAgent:
    """MCP JSON-RPC dispatcher controlling a single VM computer over RFB."""

    def __init__(self, open_client, status=None, power=None, server_version="1.0.0", guest=None, still_valid=None):
        """guest: optional object with `online()` -> bool and async `run(kind, payload, timeout)` -> dict
        {"exit", "stdout", "stderr"}; it reaches the guest agent of this computer only."""
        self._open_client = open_client
        self._status = status
        self._power = power
        self._guest = guest
        self._still_valid = still_valid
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
            if len(payload) > MAX_BATCH:
                return 400, _rpc_error(None, ERR_INVALID_REQUEST, "at most %d messages per batch" % MAX_BATCH)
            responses = []
            for item in payload:
                if self._still_valid is not None and not self._still_valid():
                    # The key lost this computer during the batch: the rest is refused (review round 3, #1).
                    if isinstance(item, dict) and "id" in item:
                        responses.append(_rpc_error(item["id"], ERR_INVALID_REQUEST, "the key no longer belongs to this computer"))
                    continue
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
            return _rpc_result(msg_id, {"tools": self.tool_list()})
        if method == "tools/call":
            if params is None:
                return _rpc_error(msg_id, ERR_INVALID_PARAMS, "missing params")
            name = params.get("name")
            if not isinstance(name, str) or name not in TOOL_NAMES | GUEST_TOOL_NAMES:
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

    def guest_online(self):
        return self._guest is not None and bool(self._guest.online())

    def tool_list(self):
        """Screen tools always; the guest tools only while the guest agent of this computer is online."""
        tools = [dict(t) for t in TOOLS]
        if self.guest_online():
            tools += [dict(t) for t in GUEST_TOOLS]
        return tools

    async def call_tool(self, name, args):
        """Run one tool outside JSON-RPC (fleet API). Raises ValueError for bad arguments."""
        if not isinstance(name, str) or name not in TOOL_NAMES | GUEST_TOOL_NAMES:
            raise ValueError("unknown tool: %r" % (name,))
        if not isinstance(args, dict):
            raise ValueError("arguments must be an object")
        try:
            return await self._call_tool(name, args)
        except _BadParams as err:
            raise ValueError(str(err)) from None

    async def _call_tool(self, name, args):
        if name == "desktop":
            return await self._tool_desktop(args)
        if name == "shell":
            return await self._tool_shell(args)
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
        _check_keys(args, ())
        try:
            screen_w, screen_h, rgb = await self._with_rfb(lambda client: client.screenshot())
            # Scaling and compression take seconds on a large screen: never on the event loop.
            width, height, encoded = await asyncio.get_running_loop().run_in_executor(
                None, encode_frame, screen_w, screen_h, rgb)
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
                    "text": json.dumps({"width": width, "height": height,
                                        "screen_width": screen_w, "screen_height": screen_h}),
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
                await self._with_rfb(lambda client: client.double_click(*_mapped(client, x, y), button=button))
            else:
                await self._with_rfb(lambda client: client.click(*_mapped(client, x, y), button=button))
        except (rfb.RfbError, OSError) as err:
            return _tool_error("click failed: %s" % err)
        return _tool_ok()

    async def _tool_move(self, args):
        _check_keys(args, ("x", "y"))
        x = _coord(args, "x")
        y = _coord(args, "y")
        try:
            await self._with_rfb(lambda client: client.move(*_mapped(client, x, y)))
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
            await self._with_rfb(lambda client: client.drag(*_mapped(client, x1, y1), *_mapped(client, x2, y2)))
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
            await self._with_rfb(lambda client: client.scroll(*_mapped(client, x, y), dy))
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


# ---------------------------------------------------------------- guest tools
def _desktop_argv(args):
    """Validate the `desktop` arguments and return (argv, stdin) for the guest agent."""
    _check_keys(args, ("command",), ("args", "stdin"))
    command = args["command"]
    if not isinstance(command, str) or command not in DESKTOP_COMMANDS:
        raise _BadParams("command must be one of the allowed agent-desktop commands")
    extra = args.get("args", [])
    if not isinstance(extra, list) or len(extra) > MAX_ARGS:
        raise _BadParams("args must be a list of at most %d strings" % MAX_ARGS)
    for item in extra:
        if not isinstance(item, str) or len(item) > MAX_ARG_LEN:
            raise _BadParams("each argument must be a string of at most %d characters" % MAX_ARG_LEN)
        if "\x00" in item:
            raise _BadParams("arguments must not contain NUL characters")
        if any(item == flag or item.startswith(flag + "=") for flag in FORBIDDEN_FLAGS):
            raise _BadParams("flag not allowed here: %s" % item.split("=", 1)[0])
        if item == "--stdin":
            raise _BadParams("pass text in the stdin field, not with --stdin")
    stdin = args.get("stdin")
    if command in DESKTOP_STDIN_COMMANDS:
        _check_text_command(command, extra, stdin)
    argv = [command] + list(extra)
    if stdin is not None:
        if not isinstance(stdin, str) or len(stdin) > MAX_STDIN:
            raise _BadParams("stdin must be a string of at most %d characters" % MAX_STDIN)
        if command not in DESKTOP_STDIN_COMMANDS:
            raise _BadParams("stdin is only for %s" % ", ".join(DESKTOP_STDIN_COMMANDS))
        argv.append("--stdin")
    return argv, stdin


def _check_text_command(command, extra, stdin):
    """type, set-value and clipboard-set: the text comes only through stdin, never as an argument."""
    if stdin is None:
        raise _BadParams("%s needs its text in the stdin field" % command)
    positionals, index = 0, 0
    while index < len(extra):
        item = extra[index]
        name = item.split("=", 1)[0]
        if item.startswith("-"):
            if name not in STDIN_COMMAND_FLAGS:
                raise _BadParams("flag not allowed for %s: %s" % (command, name))
            if STDIN_COMMAND_FLAGS[name]:
                if "=" in item:
                    value = item.split("=", 1)[1]
                else:
                    index += 1
                    value = extra[index] if index < len(extra) else ""
                if not STDIN_FLAG_VALUE[name].fullmatch(value):
                    raise _BadParams("bad value for %s" % name)
            elif "=" in item:
                raise _BadParams("%s takes no value" % name)
        else:
            if not REF_RE.fullmatch(item):
                raise _BadParams("%s takes an element ref such as @s1:e3 as its only argument; the text goes in stdin" % command)
            positionals += 1
        index += 1
    if positionals > STDIN_COMMAND_POSITIONALS[command]:
        raise _BadParams("%s takes its text from stdin; only the element ref may be an argument" % command)


def _guest_result(answer):
    """MCP text result from a guest job answer; a non-zero exit is a tool error."""
    exit_code = answer.get("exit")
    stdout = answer.get("stdout") or ""
    stderr = answer.get("stderr") or ""
    if exit_code == 0:
        return _tool_ok(stdout or "ok")
    text = stdout or ""
    if stderr:
        text = (text + "\n" if text else "") + "stderr: " + stderr
    return _tool_error("exit %s: %s" % (exit_code, text or "no output"))


async def _run_guest(agent, kind, payload, timeout):
    if not agent.guest_online():
        return _tool_error("the guest agent of this computer is offline: only the screen tools work now")
    try:
        answer = await agent._guest.run(kind, payload, timeout)
    except Exception as err:  # noqa: BLE001 - report tool failure cleanly to agent
        return _tool_error("%s failed: %s" % (kind, str(err) or type(err).__name__))
    return _guest_result(answer)


async def _tool_desktop(self, args):
    argv, stdin = _desktop_argv(args)
    return await _run_guest(self, "desktop", {"argv": argv, "stdin": stdin}, DESKTOP_TIMEOUT_SECONDS)


async def _tool_shell(self, args):
    _check_keys(args, ("command",), ("timeout_s",))
    command = args["command"]
    if not isinstance(command, str) or not command or len(command) > MAX_SHELL_LEN:
        raise _BadParams("command must be a non-empty string of at most %d characters" % MAX_SHELL_LEN)
    timeout_s = args.get("timeout_s", 60)
    if not _is_strict_int(timeout_s) or not 1 <= timeout_s <= MAX_SHELL_SECONDS:
        raise _BadParams("timeout_s must be an integer between 1 and %d" % MAX_SHELL_SECONDS)
    return await _run_guest(self, "shell", {"command": command, "timeout_s": timeout_s}, timeout_s + 15)


VmAgent._tool_desktop = _tool_desktop
VmAgent._tool_shell = _tool_shell
