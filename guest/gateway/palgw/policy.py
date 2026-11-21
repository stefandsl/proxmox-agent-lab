"""Scope policy for agent requests on the MCP endpoint.

An agent key belongs to exactly one desktop. The gateway enforces that here,
before the request reaches the upstream server, and independently of upstream's
own checks. Default is deny.
"""

import json
import re

DESKTOP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")

# Tools that act on one desktop and take a desktop_id argument.
DESKTOP_TOOLS = frozenset({
    "desktop_screenshot", "desktop_look", "desktop_click", "desktop_type", "desktop_key", "desktop_shell",
    "desktop_batch", "desktop_chrome", "desktop_window", "desktop_file", "desktop_debug",
    "desktop_wait_stable", "desktop_wait_change", "screenbox_logs",
})
# Tools without a desktop.
GLOBAL_TOOLS = frozenset({"desktop_help"})
# Lifecycle and identity belong to the operator, not to a scoped agent.
MANAGE_ALLOWED = frozenset({
    "status", "health", "heartbeat", "acquire", "release",
    "clipboard_get", "clipboard_set", "grid_on", "grid_off", "overlay",
    "install", "uninstall", "app_launch", "proc_list", "proc_kill",
    "scroll", "drag", "mouse_move", "mouse_down", "mouse_up", "right_click", "wait_window", "wait_idle",
    "snapshot_save", "snapshot_list",
})
PASS_METHODS = frozenset({"initialize", "ping", "tools/list", "resources/list", "resources/templates/list", "prompts/list"})


def no_duplicate_keys(pairs):
    """JSON object builder that refuses a repeated key. Parsers disagree on which copy wins."""
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key %r" % key)
        out[key] = value
    return out


def canonical(payload):
    """Return the payload with every batch written in one unambiguous encoding.

    A batch may arrive as JSON text inside the arguments. The text that was checked is replaced by a fresh
    encoding of the parsed value, so the backend cannot read it differently from the policy.
    """
    for message in (payload if isinstance(payload, list) else [payload]):
        if not isinstance(message, dict) or message.get("method") != "tools/call":
            continue
        params = message.get("params")
        args = params.get("arguments") if isinstance(params, dict) else None
        if isinstance(args, dict) and params.get("name") == "desktop_batch" and isinstance(args.get("actions"), str) and args["actions"].strip():
            args["actions"] = json.dumps(json.loads(args["actions"], object_pairs_hook=no_duplicate_keys))
    return payload


def _names_other_desktop(actions, desktop_id, depth=0):
    """True when a batch names any desktop other than the agent's own, at any nesting level.

    The batch is a JSON text or a list. Text that is not JSON cannot be checked, so it is refused.
    """
    if depth > 6:
        return True
    if isinstance(actions, str):
        if not actions.strip():
            return False
        try:
            actions = json.loads(actions, object_pairs_hook=no_duplicate_keys)
        except ValueError:
            return True
    if isinstance(actions, dict):
        for key, value in actions.items():
            if key in ("desktop_id", "desktop", "target_desktop") and value != desktop_id:
                return True
            if key in ("actions", "steps", "params", "arguments", "args") and isinstance(value, (dict, list, str)) \
                    and _names_other_desktop(value, desktop_id, depth + 1):
                return True
        return False
    if isinstance(actions, list):
        return any(_names_other_desktop(item, desktop_id, depth + 1) for item in actions if isinstance(item, (dict, list)))
    return False


def check_call(desktop_id, name, arguments):
    """Return None when the tool call is allowed, else the reason for the refusal."""
    if not isinstance(name, str):
        return "invalid tool name"
    if not isinstance(arguments, dict):
        arguments = {}
    target = arguments.get("desktop_id")
    if name in GLOBAL_TOOLS:
        return None
    if name in DESKTOP_TOOLS:
        if target != desktop_id:
            return "this key is scoped to desktop '%s'" % desktop_id
        if name == "desktop_batch" and _names_other_desktop(arguments.get("actions"), desktop_id):
            return "a batch may only act on desktop '%s'" % desktop_id
        return None
    if name == "desktop_manage":
        action = arguments.get("action")
        if not isinstance(action, str) or action not in MANAGE_ALLOWED:
            return "action '%s' is reserved to the lab operator" % action
        if target != desktop_id:
            return "this key is scoped to desktop '%s'" % desktop_id
        return None
    return "tool '%s' is not available to a scoped agent" % name


def check_message(desktop_id, message):
    """Check one JSON-RPC message. Return None when allowed, else the reason."""
    if not isinstance(message, dict):
        return "invalid JSON-RPC message"
    method = message.get("method")
    if method is None:
        return None  # a response from the client to a server request
    if method in PASS_METHODS or (isinstance(method, str) and method.startswith("notifications/")):
        return None
    if method == "tools/call":
        params = message.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return "invalid tools/call parameters"
        if params.get("arguments") is not None and not isinstance(params["arguments"], dict):
            return "tool arguments must be an object"
        return check_call(desktop_id, params["name"], params.get("arguments"))
    return "method '%s' is not available to a scoped agent" % method


def check_payload(desktop_id, payload):
    """Check a request body (one message or a batch). Return (allowed, denials).

    denials is a list of (message id, reason) for refused messages.
    """
    messages = payload if isinstance(payload, list) else [payload]
    if not messages:
        return False, [(None, "empty batch")]
    denials = []
    for message in messages:
        reason = check_message(desktop_id, message)
        if reason:
            denials.append((message.get("id") if isinstance(message, dict) else None, reason))
    return not denials, denials


def filter_tools(tools):
    """Hide tools a scoped agent can never call from a tools/list result."""
    allowed = DESKTOP_TOOLS | GLOBAL_TOOLS | {"desktop_manage"}
    return [t for t in tools if t.get("name") in allowed]
