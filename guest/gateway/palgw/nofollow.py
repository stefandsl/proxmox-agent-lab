"""No redirect, ever, on the console's own client sessions.

Every request already sets allow_redirects=False, but aiohttp's WebSocket handshake (ws_connect) has no such
argument and follows redirects. Signed controller headers or the backend token would then reach another URL,
over plain HTTP too (outside review round 2, round 1 #7). This trace stops the request at the first redirect,
before a second request is sent.
"""

import aiohttp


class RedirectRefused(aiohttp.ClientError):
    """A redirect answer from the console's controller or backend: never followed."""


async def _refuse(session, context, params):
    status = params.response.status
    params.response.close()
    raise RedirectRefused("redirect refused (HTTP %d)" % status)


def no_redirects():
    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(_refuse)
    return trace


def session(**kwargs):
    """aiohttp.ClientSession that never follows a redirect."""
    return aiohttp.ClientSession(trace_configs=[no_redirects()], **kwargs)
