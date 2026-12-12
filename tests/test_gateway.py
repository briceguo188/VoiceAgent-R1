"""Offline integration tests: disposable keys, browser sessions and a synthetic speaker."""
import asyncio
import io
import secrets
import ssl
import tempfile
import unittest
import wave
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, CookieJar, WSServerHandshakeError, web

from r1.audio import Models
from r1.session import Runtime
from r1_server import application, configured_runtime, library
from setup_r1 import initialize, validate_address


class Gateway(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        creds = root / "private"
        with redirect_stdout(io.StringIO()):
            initialize(creds, "127.0.0.1")
        self.admin = (creds / "admin").read_text()
        self.pair = (creds / "pair").read_text()
        self.pcm = b"\0" * 16384
        with wave.open(str(root / "sample.wav"), "wb") as wav:
            wav.setparams((2, 2, 44100, 0, "NONE", ""))
            wav.writeframes(self.pcm)
        self.rt = Runtime(Models(root / "models"), library(root))
        app = application(self.rt, self.admin, self.pair)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(creds / "gateway.pem", creds / "gateway.key")
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ctx).start()
        self.origin = "https://127.0.0.1:" + str(runner.addresses[0][1])
        self.browser = ClientSession(base_url=self.origin, cookie_jar=CookieJar(unsafe=True))
        self.addAsyncCleanup(self.browser.close)
        self.tls = ssl.create_default_context(cafile=str(creds / "gateway.pem"))

    async def api(self, path, data=None, **kwargs):
        return await self.browser.request("GET" if data is None else "POST", "/console/api/" + path,
                                          json=data, headers={"X-R1-Console": "1"}, ssl=self.tls, **kwargs)

    async def login(self):
        response = await self.api("login", {"key": self.admin})
        self.assertEqual(response.status, 200)
        cookie = response.cookies["__Host-r1"]
        self.assertTrue(cookie["secure"] and cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")

    async def test_dashboard_permissions(self):
        for path in ("/console", "/console/app.js", "/console/speaker.svg"):
            async with self.browser.get(path, ssl=self.tls) as r:
                self.assertEqual(r.status, 200)
                self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])
        self.assertEqual((await self.api("state")).status, 401)
        self.assertEqual((await self.api("login", {"key": self.pair})).status, 401)
        await self.login()
        state = await (await self.api("state")).json()
        self.assertFalse(state["attached"] or state["services"]["tts"] or state["services"]["chat"])
        self.assertEqual((await self.api("settings", {"vad_threshold": 1.5})).status, 400)
        self.assertEqual((await self.api("settings", {"vad_threshold": .7})).status, 200)
        self.assertEqual((await self.api("preview", {})).status, 409)
        self.assertEqual((await self.api("logout", {})).status, 200)
        self.assertEqual((await self.api("state")).status, 401)

    async def test_simulator_requires_confirmation(self):
        await self.login()
        async def connect(origin):
            return await self.browser.ws_connect("/console/api/simulator", protocols=("r1.console.v1",),
                                                  origin=origin, ssl=self.tls)
        with self.assertRaises(WSServerHandshakeError):
            await connect("https://example.invalid")
        ws = await connect(self.origin)
        self.addAsyncCleanup(ws.close)
        self.assertEqual((await ws.receive_json())["type"], "session.ready")
        await ws.send_json({"type": "submit", "text": "hello"})
        self.assertEqual((await ws.receive_json())["type"], "notice")
        await ws.send_json({"type": "submit", "text": "hello", "confirmed": True})
        self.assertEqual((await ws.receive_json())["type"], "input.finalized")
        self.assertEqual((await ws.receive_json())["text"], "本地回声：hello")
        self.assertEqual((await ws.receive_json())["type"], "turn.idle")

    async def test_speaker_control_and_music(self):
        await self.login()
        with self.assertRaises(WSServerHandshakeError):
            await self.browser.ws_connect("/r1", headers={"Authorization": "Bearer " + self.admin}, ssl=self.tls)
        auth = {"Authorization": "Bearer " + self.pair}
        ws = await self.browser.ws_connect("/r1", headers=auth, ssl=self.tls)
        self.addAsyncCleanup(ws.close)
        self.assertEqual((await ws.receive_json())["type"], "session.ready")
        await ws.send_json({"type": "wake"})
        self.assertEqual((await ws.receive_json())["type"], "awake")
        self.rt.device.messages.append({"role": "user", "content": "sample"})
        await ws.send_json({"type": "sleep"})
        await ws.send_json({"type": "wake"})
        self.assertEqual((await ws.receive_json())["type"], "awake")
        self.assertFalse(self.rt.device.messages)
        self.assertEqual((await self.api("control", {"action": "volume", "value": 101})).status, 400)
        await self.api("control", {"action": "volume", "value": 30})
        self.assertEqual((await ws.receive_json())["value"], 30)
        await self.api("control", {"action": "start"})
        key = (await ws.receive_json())["keys"][0]
        path = "/music/" + key
        self.assertEqual((await self.browser.get(path, ssl=self.tls)).status, 401)
        async with self.browser.get(path, headers=auth, ssl=self.tls) as response:
            self.assertEqual(await response.read(), self.pcm)

    async def test_synthetic_voice_round_trip(self):
        auth = {"Authorization": "Bearer " + self.pair}
        ws = await self.browser.ws_connect("/r1", headers=auth, ssl=self.tls)
        self.addAsyncCleanup(ws.close)
        await ws.receive_json()
        self.rt.online_tts = True
        self.rt.speak = AsyncMock(return_value=self.pcm)
        self.rt.models.asr_ready = self.rt.models.vad_ready = True
        with patch.object(self.rt.models, "vad") as vad, patch.object(self.rt.models, "transcribe", return_value="早上好"):
            vad.return_value.empty.return_value = False
            vad.return_value.front.samples = [0.] * 16000
            await ws.send_json({"type": "wake"})
            await ws.receive_json()
            await ws.send_bytes(self.pcm[:1280])
            async with asyncio.timeout(5):
                start = await ws.receive_json()
                self.assertEqual(start["type"], "speech.start")
                self.assertEqual(await ws.receive_bytes() + await ws.receive_bytes(), self.pcm)
                self.assertEqual((await ws.receive_json())["play_id"], start["play_id"])
                await ws.send_json({"type": "playback.ended", "play_id": start["play_id"]})
            self.rt.speak.assert_awaited_once_with("本地回声：早上好")


class Config(unittest.TestCase):
    def test_no_wildcard_or_public_listener(self):
        for addr in ("0.0.0.0", "203.0.113.7"):
            with self.assertRaises(ValueError):
                validate_address(addr)

    def test_reject_plaintext_remote_chat(self):
        with patch.dict("os.environ", {"R1_CHAT_URL": "http://example.invalid/chat", "R1_CHAT_MODEL": "demo"}):
            with self.assertRaises(ValueError):
                configured_runtime()

    def test_keys_are_not_interchangeable(self):
        token = secrets.token_hex(32)
        with self.assertRaises(RuntimeError):
            application(None, token, token)
