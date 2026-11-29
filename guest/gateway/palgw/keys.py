"""Typed keys of the console's aiohttp application and requests (plain string keys raise NotAppKeyWarning)."""

from aiohttp import web

GATEWAY_KEY = web.AppKey("gateway")
COMPUTERS_KEY = web.AppKey("computers")
CHAT_KEY = web.AppKey("chat")
SESSION_KEY = web.RequestKey("session", dict)
