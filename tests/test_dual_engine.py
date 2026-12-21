"""Offline tests for Traditional streaming pipeline, MOSS-Live-1.1 client/bridge, and dual-engine switching."""
import asyncio
import io
import json
import ssl
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientSession, CookieJar, web

from r1.audio import Models
from r1.moss_bridge import PREBUFFER_MAX_FRAMES, MossBridge
from r1.moss_client import MossLiveClient, MossSessionConfig, _parse_retry_after
from r1.session import Runtime
from r1.tts import pop_ready_clause, split_clauses, strip_markdown_for_speech
from r1_server import application, configured_runtime
from setup_r1 import initialize


class TraditionalStreamingTests(unittest.IsolatedAsyncioTestCase):
    def test_markdown_strip_and_clause_split(self):
        self.assertEqual(strip_markdown_for_speech("你好，请看 [文档](https://example.com) **加粗** `code`。"), "你好，请看 文档 加粗 code。")
        clauses = split_clauses("第一句话比较完整。第二句话也很清楚！最后收尾。")
        self.assertEqual(clauses, ["第一句话比较完整。", "第二句话也很清楚！", "最后收尾。"])
        head, tail = pop_ready_clause("你好，这是一个足够长的测试句子。后面还有")
        self.assertEqual(head, "你好，这是一个足够长的测试句子。")
        self.assertEqual(tail, "后面还有")

    def test_reject_plaintext_remote_tts_and_moss(self):
        with patch.dict("os.environ", {"R1_TTS_URL": "http://example.invalid/tts", "R1_TTS_MODEL": "demo"}):
            with self.assertRaises(ValueError):
                configured_runtime()
        with patch.dict("os.environ", {"MOSS_WS_BASE": "ws://example.invalid"}):
            with self.assertRaises(ValueError):
                configured_runtime()

    async def test_sse_streaming_and_clause_tts(self):
        async def chat_handler(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            for delta in ("你好呀，今天天气真不错。", "有什么可以帮你？"):
                chunk = json.dumps({"choices": [{"delta": {"content": delta}}]}, ensure_ascii=False)
                await resp.write(f"data: {chunk}\n\n".encode("utf-8"))
            await resp.write(b"data: [DONE]\n\n")
            return resp

        app = web.Application()
        app.router.add_post("/v1/chat/completions", chat_handler)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]

        with tempfile.TemporaryDirectory() as tmp:
            rt = Runtime(
                Models(Path(tmp)), {},
                chat_url=f"http://127.0.0.1:{port}/v1/chat/completions",
                model="mock-llm",
                online_tts=True,
            )
            rt.speak = AsyncMock(side_effect=[b"\x01\x00" * 160, b"\x02\x00" * 160])
            events = []
            sent_audio = bytearray()
            ws = SimpleNamespace(
                closed=False,
                send_json=AsyncMock(side_effect=lambda obj: events.append(obj)),
                send_bytes=AsyncMock(side_effect=lambda b: sent_audio.extend(b)),
            )
            from r1.session import Session
            sess = Session(ws, rt, browser=True)
            await sess.respond("打个招呼")

        deltas = [e["delta"] for e in events if e["type"] == "assistant.delta"]
        self.assertEqual("".join(deltas), "你好呀，今天天气真不错。有什么可以帮你？")
        done = next(e for e in events if e["type"] == "assistant.done")
        self.assertEqual(done["text"], "你好呀，今天天气真不错。有什么可以帮你？")
        self.assertEqual(rt.speak.await_count, 2)
        self.assertEqual(bytes(sent_audio), b"\x01\x00" * 160 + b"\x02\x00" * 160)


class _FakeWebSocket:
    def __init__(self, script):
        self.sent = []
        self._queue = asyncio.Queue()
        self._script = script
        self.closed = False

    async def send(self, data):
        if isinstance(data, str):
            obj = json.loads(data)
            self.sent.append(obj)
            for reply in self._script(obj):
                await self._queue.put(reply)
        else:
            self.sent.append(data)

    async def close(self):
        self.closed = True
        await self._queue.put(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item


class MossClientAndBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_handshake_retry_scenario_and_tool_dedup(self):
        events = []

        def responder(msg):
            act = msg.get("action")
            if act == "attach_session":
                return [json.dumps({"action": "session_attached", "data": {"session_id": "s-1", "actual_model_id": "moss-live-1.1", "delegation": "none"}})]
            if act == "change_voice":
                return [json.dumps({"action": "voice_changed", "data": {}})]
            if act == "media.configure":
                return [json.dumps({"action": "media.configured", "data": {"output_audio": {"sample_rate": 24000}}})]
            if act == "session.update":
                return [json.dumps({"action": "session.updated", "data": {}})]
            if act == "mic_state":
                return [
                    json.dumps({"action": "response.function_call_arguments.done", "data": {"call_id": "c1", "name": "r1_time", "arguments": "{}"}}),
                    json.dumps({"action": "response.done", "data": {"response": {"output": [{"type": "function_call", "call_id": "c1", "name": "r1_time", "arguments": "{}"}]}}}),
                ]
            if act == "session.close":
                return [json.dumps({"action": "session.closed", "data": {"usage": {"total_seconds": 12}}})]
            return []

        fake_ws = _FakeWebSocket(responder)
        attempts = {"n": 0}

        async def fake_connect(*args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise OSError("HTTP 429 transient")
            return fake_ws

        async def on_event(action, data):
            events.append((action, data))

        client = MossLiveClient(MossSessionConfig(api_key="test-key"), on_event=on_event)
        with patch("r1.moss_client.websockets.connect", side_effect=fake_connect), \
             patch("r1.moss_client.asyncio.sleep", new=AsyncMock()):
            info = await client.connect()
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(info["session_id"], "s-1")

        await client.update_scenario("eager")
        await asyncio.sleep(0.05)
        tool_events = [d for a, d in events if a == "tool.call"]
        self.assertEqual(len(tool_events), 1)
        self.assertEqual(tool_events[0]["call_id"], "c1")
        usage = await client.close()
        self.assertEqual(usage, {"total_seconds": 12})

    async def test_bridge_playback_ms_idempotency_drain_and_tools(self):
        sess = SimpleNamespace(
            browser=False,
            _sleep_pending=True,
            _finish_deferred_sleep=Mock(),
            ws=SimpleNamespace(closed=False, send_bytes=AsyncMock()),
            emit=AsyncMock(),
        )
        rt = SimpleNamespace(settings={"moss_voice_id": "v1", "moss_scenario_preset": "normal"}, tracks={"k1": "a.wav"}, moss_key="k", moss_ws_base="wss://api.mosi.cn")
        bridge = MossBridge(sess, rt)
        bridge.started = True
        bridge.client = Mock(connected=True, is_call_cancelled=Mock(return_value=False))
        bridge.client.report_chunk_completed = AsyncMock()
        bridge.client.report_playback_completed = AsyncMock()
        bridge.client.report_playback_stopped = AsyncMock()
        bridge.client.cancel_response = AsyncMock()
        bridge.client.submit_tool_result = AsyncMock()
        bridge.client.close = AsyncMock(return_value={})

        # Audio stream + total duration clamped estimate
        await bridge._on_audio("r1", "t1", "ch1", 500.0, b"\x00" * 4800)
        self.assertTrue(bridge.owns_play_id("moss-r1-t1"))
        self.assertLessEqual(bridge._estimate_played_audio_ms(), 500)

        # response.ended transitions into draining state instead of finishing sleep early
        await bridge._on_event("response.ended", {"run_id": "r1", "turn_id": "t1", "status": "completed"})
        sess._finish_deferred_sleep.assert_not_called()
        self.assertTrue(bridge.has_inflight_activity())

        # Real playback.ended reports completed ONCE and triggers deferred sleep
        await bridge.handle_client_playback_ended("moss-r1-t1")
        await bridge.handle_client_playback_ended("moss-r1-t1")
        bridge.client.report_playback_completed.assert_awaited_once_with("r1", "t1")
        sess._finish_deferred_sleep.assert_called_once()

        # Local safe tool execution (including r1_exit)
        self.assertIn("已调节音量", await bridge._execute_local_tool("r1_volume", {"mode": "absolute", "value": 40}))
        sess.emit.assert_any_await("volume", mode="absolute", value=40)
        self.assertIn("本地音乐", await bridge._execute_local_tool("r1_music", {"action": "play"}))
        self.assertRegex(await bridge._execute_local_tool("r1_time", {}), r"\d{4}-\d{2}-\d{2}")
        self.assertIn("待机", await bridge._execute_local_tool("r1_exit", {}))
        sess.emit.assert_any_await("voice.exit", reason="tool_exit", immediate=False)

        # Chunk-level partial stop reporting on response.audio.stop
        bridge.client.report_chunk_completed.reset_mock()
        bridge.client.report_playback_stopped.reset_mock()
        await bridge._on_audio("r2", "t2", "c1", 200.0, b"\x00" * 9600)
        await bridge._on_audio("r2", "t2", "c2", 300.0, b"\x00" * 14400)
        bridge._active_audio_start_mono -= 0.28  # 280ms elapsed -> c1 completed, 80ms into c2
        await bridge._on_event("response.audio.stop", {"run_id": "r2", "turn_id": "t2", "reason": "barge_in"})
        bridge.client.report_chunk_completed.assert_awaited_once_with("r2", "t2", "c1")
        stop_args = bridge.client.report_playback_stopped.await_args
        self.assertEqual(stop_args.args[:2], ("r2", "t2"))
        self.assertGreaterEqual(stop_args.args[2], 50)
        self.assertLessEqual(stop_args.args[2], 150)

        # no_response after fresh wake keeps physical R1 awake instead of dropping silently
        sess.until = 0
        sess.emit.reset_mock()
        bridge.on_wake_rearmed()
        await bridge._on_event("turn.completed", {"outcome": "no_response"})
        sess.emit.assert_any_await("music.duck", duck=False)
        sess.emit.assert_any_await("awake", force=True)
        self.assertGreater(sess.until, 0)
        await bridge.close()

    async def test_client_429_four_retries_and_retry_after_parsing(self):
        class _ExcWithHeaders(Exception):
            def __init__(self, status_code, retry_after=None):
                super().__init__(f"HTTP {status_code}")
                hdrs = {} if retry_after is None else {"Retry-After": retry_after}
                self.response = SimpleNamespace(status_code=status_code, headers=hdrs)

        self.assertEqual(_parse_retry_after(_ExcWithHeaders(429, "1.5")), 1.5)
        self.assertEqual(_parse_retry_after(_ExcWithHeaders(429, "0.01")), 0.2)
        self.assertEqual(_parse_retry_after(_ExcWithHeaders(429, "99")), 4.0)
        self.assertIsNone(_parse_retry_after(_ExcWithHeaders(429, "nan")))
        self.assertIsNone(_parse_retry_after(_ExcWithHeaders(429, "inf")))
        self.assertIsNone(_parse_retry_after(_ExcWithHeaders(429, "bad")))

        def responder(msg):
            act = msg.get("action")
            if act == "attach_session":
                return [json.dumps({"action": "session_attached", "data": {"session_id": "s-retry", "actual_model_id": "moss-live-1.1", "delegation": "none"}})]
            if act == "change_voice":
                return [json.dumps({"action": "voice_changed", "data": {}})]
            if act == "media.configure":
                return [json.dumps({"action": "media.configured", "data": {"output_audio": {"sample_rate": 24000}}})]
            if act == "session.update":
                return [json.dumps({"action": "session.updated", "data": {}})]
            if act == "session.close":
                return [json.dumps({"action": "session.closed", "data": {}})]
            return []

        fake_ws = _FakeWebSocket(responder)
        attempts = {"n": 0}
        sleeps = []

        async def fake_connect(*args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] <= 4:
                if attempts["n"] == 2:
                    raise _ExcWithHeaders(429, "2.25")
                raise _ExcWithHeaders(429)
            return fake_ws

        async def fake_sleep(delay):
            sleeps.append(delay)

        client = MossLiveClient(MossSessionConfig(api_key="test-key"))
        with patch("r1.moss_client.websockets.connect", side_effect=fake_connect), \
             patch("r1.moss_client.asyncio.sleep", side_effect=fake_sleep):
            info = await client.connect()
        self.assertEqual(info["session_id"], "s-retry")
        self.assertEqual(attempts["n"], 5)
        self.assertEqual(len(sleeps), 4)
        self.assertEqual(sleeps[1], 2.25)
        await client.close()

    async def test_bridge_prebuffer_125_early_drain_cancel_dedup_and_exit_sleep(self):
        sess = SimpleNamespace(
            browser=False,
            _sleep_pending=True,
            _finish_deferred_sleep=Mock(),
            ws=SimpleNamespace(closed=False, send_bytes=AsyncMock()),
            emit=AsyncMock(),
        )
        rt = SimpleNamespace(settings={"moss_voice_id": "v1", "moss_scenario_preset": "normal"}, tracks={}, moss_key="k", moss_ws_base="wss://api.mosi.cn")
        bridge = MossBridge(sess, rt)
        self.assertEqual(PREBUFFER_MAX_FRAMES, 125)

        # Prebuffer retains up to 125 frames while starting
        bridge.starting = True
        for i in range(130):
            await bridge.handle_pcm_frame(i.to_bytes(2, "little"))
        self.assertEqual(len(bridge._prebuffer), 125)
        self.assertEqual(bridge._prebuffer[0], (5).to_bytes(2, "little"))

        bridge.starting = False
        bridge.started = True
        bridge.client = Mock(connected=True, is_call_cancelled=Mock(return_value=False))
        bridge.client.report_chunk_completed = AsyncMock()
        bridge.client.report_playback_completed = AsyncMock()
        bridge.client.report_playback_stopped = AsyncMock()
        bridge.client.cancel_response = AsyncMock()
        bridge.client.submit_tool_result = AsyncMock()
        bridge.client.close = AsyncMock(return_value={})

        # 1) playback.ended arrives BEFORE response.ended -> no phantom 2.5s draining state
        await bridge._on_audio("r10", "t10", "c1", 400.0, b"\x00" * 4800)
        await bridge.handle_client_playback_ended("moss-r10-t10")
        self.assertIn("moss-r10-t10", bridge._client_drained_play_ids)
        await bridge._on_event("response.ended", {"run_id": "r10", "turn_id": "t10", "status": "completed"})
        self.assertEqual(bridge._draining_play_id, "")
        self.assertIsNone(bridge._drain_timer_task)
        bridge.client.report_playback_completed.assert_awaited_once_with("r10", "t10")
        sess._finish_deferred_sleep.assert_called_once()

        # 2) interrupt() records cancelled run_id -> late response.audio.stop does NOT double-report
        bridge.client.report_playback_stopped.reset_mock()
        await bridge._on_audio("r11", "t11", "c1", 400.0, b"\x00" * 4800)
        await bridge.interrupt("user_interrupt")
        bridge.client.report_playback_stopped.assert_awaited_once()
        await bridge._on_event("response.audio.stop", {"run_id": "r11", "turn_id": "t11", "reason": "barge_in"})
        bridge.client.report_playback_stopped.assert_awaited_once()

        # 3) r1_exit tool does not leave _last_tool_done_mono blocking deferred sleep
        sess._sleep_pending = False
        sess._finish_deferred_sleep.reset_mock()
        await bridge._handle_tool_call({"call_id": "exit-1", "name": "r1_exit", "arguments": "{}"})
        self.assertTrue(sess._sleep_pending)
        self.assertEqual(bridge._last_tool_done_mono, 0.0)
        self.assertFalse(bridge.has_inflight_activity())

        # 4) non-exit tool schedules followup expiry timer that finishes deferred sleep cleanly
        sess._sleep_pending = True
        sess._finish_deferred_sleep.reset_mock()
        with patch("r1.moss_bridge.asyncio.sleep", new=AsyncMock()):
            await bridge._handle_tool_call({"call_id": "time-1", "name": "r1_time", "arguments": "{}"})
            self.assertIsNotNone(bridge._deferred_sleep_timer)
            bridge._last_tool_done_mono = 0.0
            await bridge._deferred_sleep_timer
        sess._finish_deferred_sleep.assert_called_once()
        await bridge.close()


class DualEngineGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        creds = root / "private"
        with redirect_stdout(io.StringIO()):
            initialize(creds, "127.0.0.1")
        self.admin = (creds / "admin").read_text()
        self.pair = (creds / "pair").read_text()
        self.rt = Runtime(Models(root / "models"), {}, moss_key="dummy-moss-key")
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

    async def api(self, path, data=None):
        return await self.browser.request(
            "GET" if data is None else "POST",
            "/console/api/" + path,
            json=data,
            headers={"X-R1-Console": "1"},
            ssl=self.tls,
        )

    async def test_hot_switch_between_traditional_and_moss(self):
        self.assertEqual((await self.api("login", {"key": self.admin})).status, 200)
        state = await (await self.api("state")).json()
        self.assertTrue(state["services"]["moss"])
        self.assertEqual(state["config"]["engine"], "traditional")

        ws = await self.browser.ws_connect("/r1", headers={"Authorization": "Bearer " + self.pair}, ssl=self.tls)
        self.addAsyncCleanup(ws.close)
        ready = await ws.receive_json()
        self.assertEqual(ready["type"], "session.ready")
        self.assertFalse(ready["duplex"])

        # Switch live to MOSS-Live-1.1
        self.assertEqual((await self.api("settings", {"engine": "moss-live"})).status, 200)
        msg = await ws.receive_json()
        self.assertEqual(msg, {"type": "duplex", "enabled": True})

        # Switch back to Traditional
        self.assertEqual((await self.api("settings", {"engine": "traditional"})).status, 200)
        msg = await ws.receive_json()
        self.assertEqual(msg, {"type": "duplex", "enabled": False})

    async def test_simulator_moss_lifecycle(self):
        self.assertEqual((await self.api("login", {"key": self.admin})).status, 200)
        ws = await self.browser.ws_connect(
            "/console/api/simulator",
            protocols=("r1.console.v1",),
            origin=self.origin,
            ssl=self.tls,
        )
        self.addAsyncCleanup(ws.close)
        self.assertEqual((await ws.receive_json())["type"], "session.ready")

        fake_client = Mock(connected=True, session_id="moss-sim-1", usage={"total_seconds": 3})
        fake_client.connect = AsyncMock(return_value={
            "session_id": "moss-sim-1", "resumed": False, "actual_model_id": "moss-live-1.1",
            "delegation": "none", "output_sample_rate": 24000, "voice_id": "v1",
        })
        fake_client.send_user_text = AsyncMock(return_value="e1")
        fake_client.send_audio_pcm16 = AsyncMock()
        fake_client.close = AsyncMock(return_value={"total_seconds": 3})

        with patch("r1.moss_bridge.MossLiveClient", return_value=fake_client):
            await ws.send_json({"type": "moss.start", "scenario_preset": "eager"})
            ready = await ws.receive_json()
            self.assertEqual(ready["type"], "moss.ready")
            self.assertEqual(ready["session_id"], "moss-sim-1")

            await ws.send_bytes(b"PCM1" + b"\x00" * 1280)
            await ws.send_json({"type": "moss.text", "text": "现在几点"})
            fin = await ws.receive_json()
            self.assertEqual(fin, {"type": "input.finalized", "text": "现在几点"})

            await ws.send_json({"type": "moss.stop"})
            stopped = await ws.receive_json()
            self.assertEqual(stopped["type"], "moss.usage")
            self.assertTrue(stopped["stopped"])
        fake_client.send_audio_pcm16.assert_awaited_once()
        fake_client.send_user_text.assert_awaited_once_with("现在几点")

    async def test_music_stream_disconnect_handled_silently(self):
        import wave
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "tone.wav"
            with wave.open(str(wav_path), "wb") as wf:
                wf.setparams((2, 2, 44100, 0, "NONE", ""))
                wf.writeframes(b"\x00\x00" * 44100)
            self.rt.tracks["k-disc"] = wav_path
            with patch.object(web.StreamResponse, "write", new=AsyncMock(side_effect=ConnectionResetError("client closed"))):
                async with self.browser.get(
                    "/music/k-disc",
                    headers={"Authorization": "Bearer " + self.pair},
                    ssl=self.tls,
                ) as resp:
                    self.assertEqual(resp.status, 200)
            self.rt.tracks.pop("k-disc", None)
