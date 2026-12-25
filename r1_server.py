"""VoiceAgent R1: one private HTTPS/WSS gateway with Traditional and MOSS-Live-1.1 engines."""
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
from r1.moss_client import DEFAULT_MOSS_API_BASE, DEFAULT_MOSS_WS_BASE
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


def _validate_endpoint(url: str, *, schemes: tuple[str, ...], name: str) -> None:
    p = urlsplit(url)
    loopback_ok = p.scheme in ("http", "ws") and p.hostname in ("localhost", "127.0.0.1", "::1")
    if not (p.scheme in schemes or loopback_ok) or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise ValueError(f"Use a complete HTTPS/WSS or loopback URL for {name}")


def configured_runtime():
    url, model = os.getenv("R1_CHAT_URL", ""), os.getenv("R1_CHAT_MODEL", "")
    if url or model:
        _validate_endpoint(url, schemes=("https",), name="R1_CHAT_URL")
        if not model:
            raise ValueError("Set R1_CHAT_MODEL alongside R1_CHAT_URL")
    tts_url = os.getenv("R1_TTS_URL", "")
    tts_model = os.getenv("R1_TTS_MODEL", "")
    if tts_url or tts_model:
        _validate_endpoint(tts_url, schemes=("https",), name="R1_TTS_URL")
        if not tts_model:
            raise ValueError("Set R1_TTS_MODEL alongside R1_TTS_URL")
    moss_ws = os.getenv("MOSS_WS_BASE", DEFAULT_MOSS_WS_BASE)
    moss_api = os.getenv("MOSS_API_BASE", DEFAULT_MOSS_API_BASE)
    _validate_endpoint(moss_ws, schemes=("wss",), name="MOSS_WS_BASE")
    _validate_endpoint(moss_api, schemes=("https",), name="MOSS_API_BASE")
    return Runtime(
        Models(ROOT / "models"),
        library(ROOT / "music"),
        url,
        model,
        os.getenv("R1_CHAT_KEY", ""),
        os.getenv("R1_EDGE_TTS") == "1",
        tts_url=tts_url,
        tts_model=tts_model,
        tts_voice=os.getenv("R1_TTS_VOICE", "alloy"),
        tts_key=os.getenv("R1_TTS_KEY", ""),
        moss_key=os.getenv("MOSS_API_KEY", ""),
        moss_ws_base=moss_ws,
        moss_api_base=moss_api,
        default_engine=os.getenv("R1_DEFAULT_ENGINE", "traditional"),
        default_asr_backend=os.getenv("R1_ASR_BACKEND", "desktop-r2t2"),
    )


async def _close_superseded(old: Session) -> None:
    try:
        await old.close_moss(reason="superseded")
    except Exception:
        pass
    try:
        await asyncio.wait_for(old.ws.close(code=4000, message=b"superseded"), timeout=0.5)
    except Exception:
        transport = getattr(getattr(old.ws, "_req", None), "transport", None)
        if transport is not None:
            try:
                transport.abort()
            except Exception:
                pass


def application(rt, admin, pair, asr_token=None):
    if admin == pair or not all(re.fullmatch("[0-9a-f]{64}", k) for k in (admin, pair)):
        raise RuntimeError("Initialize fresh, independent keys first")
    if asr_token is not None:
        if (
            not isinstance(asr_token, str)
            or not re.fullmatch("[0-9a-f]{64}", asr_token)
            or asr_token in (admin, pair)
        ):
            raise RuntimeError("Initialize fresh, independent keys first")
    dashboard = Dashboard(admin, rt)
    evict_tasks: set[asyncio.Task] = set()

    @web.middleware
    async def auth(request, handler):
        route = request.match_info.route
        if route.name in ("device", "music"):
            supplied = request.headers.get("Authorization", "").encode()
            if not secrets.compare_digest(supplied, ("Bearer " + pair).encode()):
                raise web.HTTPUnauthorized()
        elif route.name == "desktop_asr":
            if asr_token is None:
                raise web.HTTPNotFound()
            supplied = request.headers.get("Authorization", "").encode()
            if not secrets.compare_digest(supplied, ("Bearer " + asr_token).encode()):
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
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=16384, compress=False)
        await ws.prepare(request)
        session = Session(ws, rt)
        old = rt.device
        if old is not None and old is not session:
            old._superseded = True
            t = asyncio.create_task(_close_superseded(old))
            evict_tasks.add(t)
            t.add_done_callback(evict_tasks.discard)
        rt.device = session
        try:
            await session.serve()
        finally:
            if rt.device is session:
                rt.device = None
        return ws

    async def music(request):
        path = rt.tracks.get(request.match_info["key"])
        if not path or path.is_symlink() or not path.is_file():
            raise web.HTTPNotFound()
        with wave.open(str(path), "rb") as wav:
            resp = web.StreamResponse(headers={"Content-Type": "application/octet-stream",
                                               "Cache-Control": "no-store"})
            try:
                await resp.prepare(request)
                while chunk := wav.readframes(4096):
                    await resp.write(chunk)
                await resp.write_eof()
            except (ConnectionError, ConnectionResetError, BrokenPipeError):
                return resp
            return resp

    async def desktop_asr_ws(request):
        return await rt.desktop_asr.handle(request)

    async def shutdown(app):
        if getattr(rt, "desktop_asr", None) is not None:
            try:
                await rt.desktop_asr.shutdown(app)
            except Exception:
                pass
        moss_closes = []
        active_sessions = list(dashboard.sim_sessions.values())
        if rt.device is not None:
            active_sessions.append(rt.device)
        for sess in active_sessions:
            if sess.moss is not None:
                moss_closes.append(asyncio.wait_for(sess.close_moss(reason="service_shutdown"), timeout=2.5))
        if moss_closes:
            await asyncio.gather(*moss_closes, return_exceptions=True)
        sockets = list(dashboard.simulators.values())
        if rt.device is not None:
            sockets.append(rt.device.ws)
        await asyncio.gather(*(ws.close(code=1001) for ws in sockets), return_exceptions=True)
        if evict_tasks:
            await asyncio.gather(*list(evict_tasks), return_exceptions=True)

    app = web.Application(middlewares=[auth], client_max_size=4 * 1024 * 1024)
    app.router.add_get("/r1", voice, name="device")
    app.router.add_get("/music/{key}", music, name="music")
    app.router.add_get("/pc/asr-v1", desktop_asr_ws, name="desktop_asr")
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
    asr_path = PRIVATE / "asr"
    asr_key = asr_path.read_text().strip() if asr_path.is_file() else None
    app = application(
        configured_runtime(),
        (PRIVATE / "admin").read_text().strip(),
        (PRIVATE / "pair").read_text().strip(),
        asr_token=asr_key,
    )
    web.run_app(app, host=str(ip), port=8443, ssl_context=ctx, access_log=None, shutdown_timeout=3)
