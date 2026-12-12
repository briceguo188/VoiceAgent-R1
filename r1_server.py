"""VoiceAgent R1: one private HTTPS/WSS gateway, no device discovery or account sync."""
import asyncio
import json
import os
import re
import secrets
import ssl
import wave
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from r1.audio import Models
from r1.dashboard import Dashboard, fail
from r1.session import Runtime, Session
from setup_r1 import PRIVATE, validate_address

ROOT = Path(__file__).resolve().parent


def library(folder):
    tracks = {}
    for path in sorted(folder.glob("*.wav")):
        if len(tracks) >= 100:
            break
        if path.is_symlink() or not path.is_file() or path.resolve().parent != folder.resolve():
            continue
        try:
            with wave.open(str(path), "rb") as f:
                if (f.getnchannels(), f.getsampwidth(), f.getframerate()) == (2, 2, 44100):
                    tracks[secrets.token_urlsafe(12)] = path
        except (EOFError, wave.Error, OSError):
            continue
    return tracks


def configured_runtime():
    url, model = os.getenv("R1_CHAT_URL", ""), os.getenv("R1_CHAT_MODEL", "")
    if url or model:
        p = urlsplit(url)
        local = p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1", "::1")
        if not (p.scheme == "https" or local) or not p.hostname or not model or p.username or p.password or p.query or p.fragment:
            raise ValueError("Set R1_CHAT_MODEL and a complete HTTPS or loopback R1_CHAT_URL")
    return Runtime(Models(ROOT / "models"), library(ROOT / "music"), url, model,
                   os.getenv("R1_CHAT_KEY", ""), os.getenv("R1_EDGE_TTS") == "1")


def application(rt, admin, pair):
    if admin == pair or not all(re.fullmatch("[0-9a-f]{64}", k) for k in (admin, pair)):
        raise RuntimeError("Initialize fresh, independent keys first")
    dashboard = Dashboard(admin, rt)

    @web.middleware
    async def auth(request, handler):
        route = request.match_info.route
        if route.name in ("device", "music"):
            supplied = request.headers.get("Authorization", "").encode()
            if not secrets.compare_digest(supplied, ("Bearer " + pair).encode()):
                raise web.HTTPUnauthorized()
        elif (route.name or "").startswith("console_"):
            try:
                return await dashboard.gate(request, handler)
            except (json.JSONDecodeError, UnicodeDecodeError):
                return fail("无效的请求")
        elif handler != dashboard.asset:
            raise web.HTTPNotFound()
        return await handler(request)

    async def voice(request):
        if rt.device is not None:
            raise web.HTTPConflict()
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=16384, compress=False)
        rt.device = Session(ws, rt)
        try:
            await ws.prepare(request)
            await rt.device.serve()
        finally:
            rt.device = None
        return ws

    async def music(request):
        path = rt.tracks.get(request.match_info["key"])
        if not path or path.is_symlink() or not path.is_file():
            raise web.HTTPNotFound()
        with wave.open(str(path), "rb") as wav:
            resp = web.StreamResponse(headers={"Content-Type": "application/octet-stream",
                                               "Cache-Control": "no-store"})
            await resp.prepare(request)
            while chunk := wav.readframes(4096):
                await resp.write(chunk)
            return resp

    async def shutdown(app):
        sockets = list(dashboard.simulators.values())
        if rt.device is not None:
            sockets.append(rt.device.ws)
        await asyncio.gather(*(ws.close(code=1001) for ws in sockets), return_exceptions=True)

    app = web.Application(middlewares=[auth], client_max_size=4 * 1024 * 1024)
    app.router.add_get("/r1", voice, name="device")
    app.router.add_get("/music/{key}", music, name="music")
    dashboard.mount(app)
    app.on_shutdown.append(shutdown)
    return app


if __name__ == "__main__":
    if not PRIVATE.exists():
        raise SystemExit("Run python setup_r1.py first.")
    ip = validate_address((PRIVATE / "host.txt").read_text().strip().removesuffix(":8443"))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(PRIVATE / "gateway.pem", PRIVATE / "gateway.key")
    app = application(configured_runtime(), (PRIVATE / "admin").read_text().strip(),
                      (PRIVATE / "pair").read_text().strip())
    web.run_app(app, host=str(ip), port=8443, ssl_context=ctx, access_log=None, shutdown_timeout=3)
