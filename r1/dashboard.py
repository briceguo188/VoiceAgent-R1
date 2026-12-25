"""Authenticated controls for a single speaker on a trusted LAN."""
import asyncio
import math
import re
import secrets
import time
from pathlib import Path
from urllib.parse import unquote

from aiohttp import web

from .audio import samples, waveform
from .denoiser import DENOISE_MODES, MODEL_SPECS
from .moss_bridge import VALID_SCENARIOS
from .moss_client import BUILTIN_MOSS_VOICES, DEFAULT_MOSS_VOICE_ID, fetch_moss_voices
from .session import VALID_ASR_BACKENDS, Session

ASSETS = Path(__file__).parent / "console"
PUBLIC = {"index.html", "app.css", "app.js", "icons.svg", "speaker.svg",
          "enrollment.js", "mic-worklet.js", "simulator.js", "simulator.css",
          "r1-model.js", "r1-model.css"}

VOICES = [{"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓"},
          {"id": "zh-CN-YunxiNeural", "name": "云希"},
          {"id": "zh-CN-XiaoyiNeural", "name": "晓伊"}]
RANGES = {
    "vad_threshold": (.1, .95),
    "vad_silence_s": (.2, 2.5),
    "speaker_threshold": (.1, .99),
    "r1_speaking_gain": (1.5, 5.0),
}
_VOICE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def valid(key, value):
    if key == "speaker_enabled":
        return type(value) is bool
    if key == "edge_voice":
        return value in [v["id"] for v in VOICES]
    if key == "engine":
        return value in ("traditional", "moss-live")
    if key == "asr_backend":
        return value in VALID_ASR_BACKENDS
    if key == "moss_voice_id":
        return isinstance(value, str) and bool(_VOICE_ID_RE.fullmatch(value))
    if key == "moss_scenario_preset":
        return value in VALID_SCENARIOS
    if key == "music_denoise":
        return value in DENOISE_MODES
    if key == "music_denoise_model":
        return value in MODEL_SPECS
    if key in RANGES and type(value) in (int, float):
        low, high = RANGES[key]
        return low <= value <= high and math.isfinite(value)
    return False


def fail(message, status=400):
    return web.json_response({"error": message}, status=status)


class Dashboard:
    def __init__(self, admin, runtime):
        self.runtime = runtime
        self.admin = admin
        self.sessions = {}
        self.preview_lock = asyncio.Lock()
        self.simulators = {}
        self.sim_sessions = {}
        self.started = time.monotonic()

    @staticmethod
    def issue(pool, seconds):
        now = time.monotonic()
        for token, expires in list(pool.items()):
            if expires <= now:
                pool.pop(token)
        if len(pool) >= 32:
            pool.pop(next(iter(pool)))
        token = secrets.token_urlsafe(32)
        pool[token] = now + seconds
        return token

    async def asset(self, request):
        name = request.match_info.get("file") or "index.html"
        if name not in PUBLIC:
            raise web.HTTPNotFound()
        return web.FileResponse(ASSETS / name, headers={
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; media-src blob: 'self'; style-src 'self' 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache",
        })

    async def gate(self, request, handler):
        # Browser WebSockets cannot set custom headers. Require both an exact Origin
        # and our subprotocol instead, only on the dedicated console socket.
        socket = request.match_info.route.name == "console_simulator"
        if socket:
            if (request.headers.get("Origin") != f"{request.scheme}://{request.host}" or
                    request.headers.get("Sec-WebSocket-Protocol") != "r1.console.v1"):
                return fail("模拟器来源不匹配", 403)
        elif request.headers.get("X-R1-Console") != "1":
            return fail("需要登录", 401)
        origin = request.headers.get("Origin")
        if origin and origin != f"{request.scheme}://{request.host}":
            return fail("来源不匹配", 403)
        sid = request.cookies.get("__Host-r1", "")
        if request.match_info.route.name != "console_login" and self.sessions.get(sid, 0) <= time.monotonic():
            return fail("请重新登录", 401)
        resp = await handler(request)
        if not resp.prepared:
            resp.headers["Cache-Control"] = "no-store"
        return resp

    async def login(self, request):
        raw = await request.json()
        key = raw.get("key") if isinstance(raw, dict) else None
        if not isinstance(key, str) or not secrets.compare_digest(key.encode(), self.admin.encode()):
            return fail("登录凭证无效或已过期", 401)
        await self.revoke(request)
        resp = web.json_response({"ok": True})
        resp.set_cookie("__Host-r1", self.issue(self.sessions, 43200), secure=True,
                        httponly=True, samesite="Strict", max_age=43200, path="/")
        return resp

    async def revoke(self, request):
        sid = request.cookies.get("__Host-r1", "")
        self.sessions.pop(sid, None)
        ws = self.simulators.get(sid)
        if ws is not None:
            await ws.close(code=1008)

    async def logout(self, request):
        await self.revoke(request)
        resp = web.json_response({"ok": True})
        resp.set_cookie("__Host-r1", "", secure=True, httponly=True, samesite="Strict", max_age=0, path="/")
        return resp

    async def state(self, request):
        rt = self.runtime
        session = rt.device
        connected = bool(session and not session.ws.closed)
        moss_voices = BUILTIN_MOSS_VOICES
        asr_st = rt.effective_asr_status()
        return web.json_response({
            "config": rt.settings,
            "voices": {"edge_voice": VOICES, "moss_voice_id": moss_voices},
            "moss": {
                "configured": rt.moss_ready,
                "default_voice": DEFAULT_MOSS_VOICE_ID,
                "voices": moss_voices,
            },
            "attached": connected,
            "mic_mode": session.mic_mode if connected else "",
            "speaking": bool(connected and (session.play_id or (session.moss and session.moss.has_inflight_activity()))),
            "listening": bool(connected and session.until > time.monotonic()),
            "uptime": int(time.monotonic() - self.started),
            "members": {name: len(vectors) for name, vectors in rt.models.members.items()},
            "services": {
                "asr": asr_st["asr_ready"],
                "xasr": asr_st["xasr_ready"],
                "sensevoice": asr_st["sensevoice_ready"],
                "desktop_asr": asr_st["desktop_connected"],
                "desktop_streaming": asr_st["desktop_streaming"],
                "asr_backend_configured": asr_st["configured"],
                "asr_backend_active": asr_st["active"],
                "asr_model": asr_st["asr_model"],
                "asr_degraded": asr_st["degraded"],
                "vad": rt.models.vad_ready,
                "tts": rt.tts_ready,
                "tts_mode": "openai" if rt.tts_url else ("edge" if rt.online_tts else "off"),
                "speaker": rt.models.speaker_ready,
                "denoiser": getattr(rt.models, "denoiser_ready", False),
                "chat": bool(rt.chat_url),
                "moss": rt.moss_ready,
            },
            "tracks": len(rt.tracks),
        })

    async def moss_voices(self, request):
        rt = self.runtime
        voices = await fetch_moss_voices(rt.moss_key, rt.moss_api_base) if rt.moss_ready else BUILTIN_MOSS_VOICES
        return web.json_response({
            "configured": rt.moss_ready,
            "default_voice": DEFAULT_MOSS_VOICE_ID,
            "voices": voices,
        })

    async def settings(self, request):
        changes = await request.json()
        if not changes or not isinstance(changes, dict) or not all(valid(k, v) for k, v in changes.items()):
            return fail("设置值无效")
        if changes.get("speaker_enabled") and not self.runtime.models.speaker_ready:
            return fail("请先配置声纹模型")
        if changes.get("engine") == "moss-live" and not self.runtime.moss_ready:
            return fail("请先在环境变量配置 MOSS_API_KEY")
        prev_engine = self.runtime.settings.get("engine")
        self.runtime.settings.update(changes)
        device = self.runtime.device
        if device is not None and not device.ws.closed:
            if "engine" in changes and changes["engine"] != prev_engine:
                await device.apply_engine(changes["engine"])
            elif device.moss is not None and ("moss_voice_id" in changes or "moss_scenario_preset" in changes):
                await device.moss.update_options(
                    voice_id=changes.get("moss_voice_id"),
                    scenario_preset=changes.get("moss_scenario_preset"),
                )
            if "vad_silence_s" in changes and getattr(device, "xasr_session", None) is not None:
                await asyncio.to_thread(device.xasr_session.reconfigure, max(0.55, float(changes["vad_silence_s"])))
            if "vad_threshold" in changes or "vad_silence_s" in changes:
                device.vad = None
        return web.json_response(self.runtime.settings)

    async def enroll(self, request):
        models = self.runtime.models
        if not models.speaker_ready:
            return fail("请先配置声纹模型")
        name = unquote(request.headers.get("X-R1-Alias", "")).strip()
        if not name.isprintable() or not 1 <= len(name) <= 24:
            return fail("请使用 1 至 24 字的别名")
        try:
            audio = samples(await request.read(), minimum=16000)
            vec = await asyncio.to_thread(models.embedding, audio)
        except Exception:
            return fail("请检查模型和 WAV，使用 16 kHz 单声道 PCM16，长度 1 到 30 秒")
        if len(models.members) >= 32 and name not in models.members:
            return fail("已达到人数上限")
        profiles = models.members.setdefault(name, [])
        if len(profiles) >= 10:
            return fail("此用户样本已达上限")
        profiles.append(vec)
        return web.json_response({"ok": True})

    async def preview(self, request):
        data = await request.json()
        if not isinstance(data, dict) or set(data) - {"text"}:
            return fail("试听请求无效")
        text = data.get("text", "你好，我是你的语音助手。今天有什么想聊的？")
        if not isinstance(text, str) or not text.strip() or len(text) > 200:
            return fail("请输入 1 到 200 字的试听文本")
        text = text.strip()
        if not self.runtime.tts_ready:
            return fail("网关未开启语音合成", 409)
        if self.preview_lock.locked():
            return fail("已有试听正在生成", 409)
        try:
            async with self.preview_lock, asyncio.timeout(20):
                pcm = await self.runtime.speak(text)
                if not pcm:
                    return fail("未收到音频", 502)
                return web.Response(body=waveform(pcm), content_type="audio/wav")
        except Exception:
            return fail("音色试听暂不可用", 502)

    async def control(self, request):
        obj = await request.json()
        session = self.runtime.device
        if not session or session.ws.closed:
            return fail("音箱未连接", 409)
        if not isinstance(obj, dict):
            return fail("控制命令无效")
        action = obj.get("action")
        if action == "volume":
            value = obj.get("value")
            if type(value) is not int or not 0 <= value <= 100:
                return fail("音量必须为 0 至 100 的整数")
            await session.emit("volume", mode="absolute", value=value)
        elif action == "start" and self.runtime.tracks:
            await session.emit("music.play", keys=list(self.runtime.tracks))
        elif action in ("pause", "play", "next", "previous", "stop"):
            await session.emit("music.control", action=action)
        else:
            return fail("请检查音乐目录或命令")
        return web.json_response({"ok": True})

    async def simulator(self, request):
        sid = request.cookies.get("__Host-r1", "")
        if self.simulators:
            raise web.HTTPConflict(text="已有模拟器连接")
        ws = web.WebSocketResponse(protocols=("r1.console.v1",), heartbeat=20,
                                   max_msg_size=961024, compress=False)
        sim = Session(ws, self.runtime, browser=True)
        self.simulators[sid] = ws
        self.sim_sessions[sid] = sim
        try:
            await ws.prepare(request)
            try:
                async with asyncio.timeout(max(0, self.sessions.get(sid, 0) - time.monotonic())):
                    await sim.serve(lambda: self.sessions.get(sid, 0) > time.monotonic())
            except TimeoutError:
                await ws.close(code=1008)
        finally:
            self.simulators.pop(sid, None)
            self.sim_sessions.pop(sid, None)
        return ws

    def mount(self, app):
        for path in ("/", "/console", "/console/", "/console/{file}"):
            app.router.add_get(path, self.asset)
        for path in ("login", "logout", "settings", "preview", "enroll", "control", "state", "simulator"):
            method = "GET" if path in ("state", "simulator") else "POST"
            app.router.add_route(method, "/console/api/" + path, getattr(self, path), name="console_" + path)
        app.router.add_get("/console/api/moss/voices", self.moss_voices, name="console_moss_voices")
