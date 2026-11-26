"""The console's client sessions never follow a redirect, also in the WebSocket handshake.

Review round 2 (round 1 #7): aiohttp's ws_connect has no allow_redirects argument and follows redirects, so signed
controller headers could reach another URL. palgw.nofollow stops the request before a second one is sent.
Evidence level: PASS (fixture). A local aiohttp server answers 302.
"""

import asyncio
import os
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tests"))

import test_gateway  # noqa: E402  (puts aiohttp and palgw on the path; skips when aiohttp is missing)
from aiohttp import web  # noqa: E402
from palgw import nofollow  # noqa: E402

del test_gateway  # imported only for its side effects


class NoRedirects(unittest.TestCase):
    def run_async(self, coro):
        return asyncio.run(coro)

    async def _serve(self, hits):
        async def redirect(request):
            hits.append(request.path)
            raise web.HTTPFound("/elsewhere")

        async def elsewhere(request):
            hits.append(request.path)
            return web.Response(text="should never be reached")
        app = web.Application()
        app.router.add_get("/ws", redirect)
        app.router.add_get("/plain", redirect)
        app.router.add_get("/elsewhere", elsewhere)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        return runner, "http://127.0.0.1:%d" % port

    def test_websocket_handshake_redirect_is_refused(self):
        async def scenario():
            hits = []
            runner, base = await self._serve(hits)
            try:
                async with nofollow.session() as http:
                    with self.assertRaises(nofollow.RedirectRefused):
                        await http.ws_connect(base + "/ws", headers={"X-PAL-Signature": "secret-signature"})
                    with self.assertRaises(nofollow.RedirectRefused):
                        async with http.get(base + "/plain"):
                            pass
            finally:
                await runner.cleanup()
            return hits
        self.assertEqual(self.run_async(scenario()), ["/ws", "/plain"], "the redirect target was never requested")

    def test_the_console_sessions_use_it(self):
        from palgw.controller import Controller
        from palgw.upstream import Upstream

        async def scenario():
            ctl = Controller("http://127.0.0.1:1", "s")
            up = Upstream.__new__(Upstream)
            up._http = None
            sessions = [ctl.http, up.http]
            try:
                return [[cb for t in http._trace_configs for cb in t.on_request_redirect] for http in sessions]
            finally:
                for http in sessions:
                    await http.close()
        for callbacks in self.run_async(scenario()):
            self.assertIn(nofollow._refuse, callbacks)


if __name__ == "__main__":
    unittest.main()
