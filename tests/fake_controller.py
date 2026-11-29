"""Fake node controller for the console tests (contract: docs/PLAN-COMPUTERS.md, section 2.1).

It checks the request signature on its own (not with the console's code), keeps computers in memory, runs jobs
in a few steps, and serves the screen WebSocket by piping bytes to a TCP server (the fake RFB server) when one
is set, else by echoing them.
"""

import asyncio
import hashlib
import json
import hmac
import secrets
import time

from aiohttp import WSMsgType, web

FAKE_KEY = web.AppKey("fake")

STAGES = ["Controllo capacità", "Clonazione del template", "Controllo della rete", "Accensione"]


class FakeController:
    def __init__(self, secret):
        self.secret = secret.encode("utf-8")
        self.types = [
            {"id": "windows", "label": "Windows 11", "os": "windows", "cores": 4, "memory_mb": 8192, "disk_gb": 80,
             "template_vmid": 9001, "available": True, "reason": ""},
            {"id": "android", "label": "Android", "os": "android", "cores": 2, "memory_mb": 4096, "disk_gb": 32,
             "template_vmid": 9002, "available": False, "reason": "Il template 9002 non esiste sul nodo."},
        ]
        self.limits = {"computers": 2, "cores": 8, "memory_mb": 16384, "disk_gb": 200}
        self.computers = {}
        self.jobs = {}
        self.vnc_sessions = {}
        self.rejected = 0
        self.nonces = set()
        self.requests = []
        self.rfb_port = None
        self.fail_next_create = ""
        self.next_vmid = 9300
        self.guests = {}  # computer id -> the guest record {"token", "url"} the controller received
        self.waiting = {}  # computer id -> sizes that wait for the next start
        self.resizes = []  # (computer id, sizes) of every accepted resize

    # ---- signature, written independently of palgw.controller.sign ----------------------------------
    def verify(self, request, body):
        stamp = request.headers.get("X-PAL-Time", "")
        given = request.headers.get("X-PAL-Signature", "")
        nonce = request.headers.get("X-PAL-Nonce", "")
        if not stamp.isdigit() or abs(time.time() - int(stamp)) > 60:
            return False
        if len(nonce) != 32 or nonce in self.nonces:
            return False
        self.nonces.add(nonce)
        text = "%s\n%s\n%s\n%s\n%s" % (request.method, request.raw_path, stamp, nonce, hashlib.sha256(body).hexdigest())
        wanted = hmac.new(self.secret, text.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(wanted, given)

    def used(self):
        items = list(self.computers.values())
        return {"computers": len(items), "cores": sum(c["cores"] for c in items),
                "memory_mb": sum(c["memory_mb"] for c in items), "disk_gb": sum(c["disk_gb"] for c in items)}

    def quota(self):
        used = self.used()
        answer = {k: {"used": used[k], "max": self.limits[k]} for k in self.limits}
        answer["node_free_memory_mb"] = 65536
        answer["max_cores_per_computer"] = 8
        answer["memory_step_mb"] = 1024
        return answer

    def start_job(self, steps, result=None, error=""):
        job_id = secrets.token_hex(6)
        job = {"state": "running", "stage": 0, "stages": list(STAGES), "error": "", "result": result or {}}
        self.jobs[job_id] = job

        async def run():
            for index, step in enumerate(steps):
                job["stage"] = index
                await asyncio.sleep(getattr(self, "create_delay", 0.0) or 0.02)
                if step is not None:
                    step()
            if error:
                job["state"], job["error"] = "failed", error
            else:
                job["state"] = "done"
        asyncio.get_event_loop().create_task(run())
        return job_id


def create_app(secret):
    fake = FakeController(secret)
    app = web.Application()
    app[FAKE_KEY] = fake

    @web.middleware
    async def signed(request, handler):
        body = await request.read()
        fake.requests.append((request.method, request.path))
        if request.path != "/v1/health" and not fake.verify(request, body):
            fake.rejected += 1
            return web.json_response({"error": "firma non valida"}, status=401)
        return await handler(request)
    app.middlewares.append(signed)

    async def catalog(request):
        return web.json_response({"types": fake.types})

    async def quota(request):
        return web.json_response(fake.quota())

    async def computers(request):
        return web.json_response({"computers": list(fake.computers.values())})

    async def create(request):
        body = await request.json()
        kind = {t["id"]: t for t in fake.types}.get(body.get("type"))
        if kind is None or not kind["available"]:
            return web.json_response({"error": "Tipo non disponibile."}, status=409)
        if body["id"] in fake.computers:
            return web.json_response({"error": "Esiste già."}, status=409)
        used = fake.used()
        if used["memory_mb"] + kind["memory_mb"] > fake.limits["memory_mb"] or used["computers"] + 1 > fake.limits["computers"]:
            return web.json_response({"error": "Quota del lab superata: RAM insufficiente."}, status=409)
        vmid, fake.next_vmid = fake.next_vmid, fake.next_vmid + 1
        if body.get("guest") is not None:
            fake.guests[body["id"]] = body["guest"]
        error, fake.fail_next_create = fake.fail_next_create, ""
        if getattr(fake, "lose_create_answer", False):
            # The node accepts and clones, but the answer never reaches the console (connection reset).
            fake.lose_create_answer = False
            fake.computers[body["id"]] = {"id": body["id"], "type": kind["id"], "vmid": vmid, "name": "pal-lab-" + body["id"],
                                          "status": "running", "cores": kind["cores"], "memory_mb": kind["memory_mb"],
                                          "disk_gb": kind["disk_gb"], "created": time.time()}
            request.transport.close()
            return web.Response(status=500)
        if getattr(fake, "hidden_vm_appears", False):
            # A VM of this name existed but the controller missed it at the first listing; its check (stage 0) now
            # sees it and fails. The VM is not this create's.
            fake.hidden_vm_appears = False
            fake.computers[body["id"]] = {"id": body["id"], "type": kind["id"], "vmid": 9999, "name": "pal-lab-" + body["id"],
                                          "status": "running", "cores": kind["cores"], "memory_mb": kind["memory_mb"],
                                          "disk_gb": kind["disk_gb"], "created": time.time()}
            job = fake.start_job([], {}, "Esiste già un computer con identificativo '%s'." % body["id"])
            return web.json_response({"job": job}, status=202)

        def made():
            if not error:
                fake.computers[body["id"]] = {"id": body["id"], "type": kind["id"], "vmid": vmid, "name": "pal-lab-" + body["id"],
                                              "status": "running", "cores": kind["cores"], "memory_mb": kind["memory_mb"],
                                              "disk_gb": kind["disk_gb"], "created": time.time()}
        job = fake.start_job([None, made, None, None], {"vmid": vmid}, error)
        return web.json_response({"job": job}, status=202)

    async def job(request):
        found = fake.jobs.get(request.match_info["job"])
        return web.json_response(found) if found else web.json_response({"error": "nessun job"}, status=404)

    async def action(request):
        computer = fake.computers.get(request.match_info["id"])
        if computer is None:
            return web.json_response({"error": "Computer non trovato."}, status=404)
        name = request.match_info["action"]
        if name in ("start", "stop"):
            if name == "start" and computer["status"] != "running":
                computer.update(fake.waiting.pop(computer["id"], {}))
            computer["status"] = "running" if name == "start" else "stopped"
            return web.json_response({"ok": True})
        if name == "reset":
            raw = await request.read()  # already read by the signature middleware: read() returns the cached body
            body = json.loads(raw) if raw else {}
            if isinstance(body, dict) and body.get("guest") is not None:
                fake.guests[computer["id"]] = body["guest"]
            return web.json_response({"job": fake.start_job([None, None, None, lambda: computer.update(status="running")])}, status=202)
        if name == "resize":
            # The rules of the real controller in small: Linux changes while it runs, the rest at the next start,
            # a disk only grows, the quota holds.
            sizes = json.loads(await request.read() or b"{}")
            was = {k: computer[k] for k in ("cores", "memory_mb", "disk_gb")}
            if sizes.get("disk_gb", was["disk_gb"]) < was["disk_gb"]:
                return web.json_response({"error": "Il disco si può solo allargare (ora %d GB): ridurlo cancellerebbe dati." % was["disk_gb"]}, status=400)
            used = fake.used()
            for key in sizes:
                if used[key] - was[key] + sizes[key] > fake.limits[key]:
                    return web.json_response({"error": "Quota insufficiente per %s." % key}, status=409)
            running = computer["status"] == "running"
            live = {t["id"]: t["os"] for t in fake.types}.get(computer["type"]) == "linux" or not running
            applied = {}
            for key, val in sizes.items():
                if val == was[key]:
                    applied[key] = "same"
                elif key == "disk_gb" or live:
                    applied[key] = "live"
                    computer[key] = val
                else:
                    applied[key] = "restart"
                    fake.waiting.setdefault(computer["id"], {})[key] = val
            fake.resizes.append((computer["id"], sizes))
            return web.json_response(dict({k: sizes.get(k, was[k]) for k in was}, ok=True, id=computer["id"], running=running,
                                          was=was, applied=applied, restart_needed="restart" in applied.values()))
        if name == "vnc":
            session = secrets.token_hex(8)
            fake.vnc_sessions[session] = (computer["id"], time.time())
            return web.json_response({"session": session, "password": "fakepass"})
        return web.json_response({"error": "azione sconosciuta"}, status=404)

    async def destroy(request):
        computer_id = request.match_info["id"]
        if computer_id not in fake.computers:
            return web.json_response({"error": "Computer non trovato."}, status=404)
        return web.json_response({"job": fake.start_job([None, lambda: fake.computers.pop(computer_id, None)])}, status=202)

    async def screen(request):
        entry = fake.vnc_sessions.pop(request.match_info["session"], None)
        if entry is None or entry[0] != request.match_info["id"] or time.time() - entry[1] > 30:
            return web.json_response({"error": "sessione dello schermo non valida"}, status=404)
        ws = web.WebSocketResponse(protocols=("binary",), max_msg_size=0)
        await ws.prepare(request)
        if fake.rfb_port is None:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    await ws.send_bytes(msg.data)
                else:
                    break
            return ws
        reader, writer = await asyncio.open_connection("127.0.0.1", fake.rfb_port)

        async def up():
            async for msg in ws:
                if msg.type != WSMsgType.BINARY:
                    break
                writer.write(msg.data)
                await writer.drain()

        async def down():
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                await ws.send_bytes(data)
        tasks = [asyncio.ensure_future(up()), asyncio.ensure_future(down())]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            task.cancel()
        writer.close()
        await ws.close()
        return ws

    r = app.router
    r.add_get("/v1/health", lambda request: web.json_response({"ok": True}))
    r.add_get("/v1/catalog", catalog)
    r.add_get("/v1/quota", quota)
    r.add_get("/v1/computers", computers)
    r.add_post("/v1/computers", create)
    r.add_get("/v1/jobs/{job}", job)
    r.add_post("/v1/computers/{id}/{action}", action)
    r.add_delete("/v1/computers/{id}", destroy)
    r.add_get("/v1/computers/{id}/vnc/{session}", screen)
    return app
