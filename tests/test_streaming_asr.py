"""Offline unit and integration tests for NAS/gateway no-VAD streaming ASR and Codex audit fixes."""
from __future__ import annotations

import asyncio
import io
import json
import secrets
import ssl
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from aiohttp import ClientSession, CookieJar, WSServerHandshakeError, web

from r1.asr_link import DesktopAsr, DesktopStreamHandle, PREFIX_ONESHOT, PREFIX_STREAM
from r1.audio import AsrResult, LocalXAsrEngine, Models, XAsrStreamSession
from r1.dashboard import valid
from r1.session import Runtime, Session, compute_r2t2_endpoint_ms
from r1.voice_guards import (
    check_echo_against_clauses,
    classify_barge_in_text,
    detect_stop_intent,
    is_closed_backchannel,
    is_degenerate_transcript,
)
from r1_server import application
from setup_r1 import init_asr_token, initialize


def _tone_pcm16(seconds: float, amp: float = 0.25, sr: int = 16000) -> bytes:
    n = int(round(seconds * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    sig = np.sin(2.0 * np.pi * 440.0 * t) * amp
    return np.clip(sig * 32767.0, -32768.0, 32767.0).astype("<i2").tobytes()


def _const_rms_pcm16(seconds: float, rms: float, sr: int = 16000) -> bytes:
    n = int(round(seconds * sr))
    val = int(round(max(-1.0, min(1.0, rms)) * 32767.0))
    arr = np.full(n, val, dtype="<i2")
    arr[1::2] = -val
    return arr.tobytes()


def _make_dummy_xasr_dir(root: Path) -> Path:
    d = root / "x-asr-480ms-int8"
    d.mkdir(parents=True, exist_ok=True)
    for name in ("encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx", "tokens.txt"):
        (d / name).write_bytes(b"dummy")
    return d


class _FakeOnlineStream:
    def __init__(self) -> None:
        self.samples = 0
        self.finished = False

    def accept_waveform(self, sr: int, data) -> None:
        self.samples += len(data)

    def input_finished(self) -> None:
        self.finished = True


class _FakeOnlineRecognizer:
    def __init__(self, *, text_on_finish: str = "测试结果", text_after_samples: int = 999999, endpoint_after: int = 999999) -> None:
        self.text_on_finish = text_on_finish
        self.text_after_samples = text_after_samples
        self.endpoint_after = endpoint_after
        self.decode_calls = 0

    def create_stream(self) -> _FakeOnlineStream:
        return _FakeOnlineStream()

    def is_ready(self, stream: _FakeOnlineStream) -> bool:
        if self.decode_calls == 0 and stream.samples > 0:
            return True
        if stream.finished and self.decode_calls < 2:
            return True
        return False

    def decode_stream(self, stream: _FakeOnlineStream) -> None:
        self.decode_calls += 1

    def get_result(self, stream: _FakeOnlineStream) -> str:
        if stream.finished:
            return self.text_on_finish
        if stream.samples >= self.text_after_samples:
            return self.text_on_finish
        return ""

    def is_endpoint(self, stream: _FakeOnlineStream) -> bool:
        return stream.samples >= self.endpoint_after


class VoiceGuardsTests(unittest.TestCase):
    def test_echo_stop_backchannel_and_degeneration(self):
        # Acoustic echo vs residual speech (echo share >= 50% + tail >= 4 chars extracts residual)
        echo = check_echo_against_clauses("今天天气很好", ["今天天气很好，适合出门散步。"])
        self.assertTrue(echo["is_echo"])
        mix = check_echo_against_clauses("今天天气非常好适合出门请帮我定闹钟", ["今天天气非常好适合出门"])
        self.assertFalse(mix["is_echo"])
        self.assertEqual(mix["residual"], "请帮我定闹钟")

        # Stop intent vs compound words
        self.assertTrue(detect_stop_intent("停一下")["is_stop"])
        self.assertEqual(detect_stop_intent("停一下")["kind"], "bare")
        self.assertFalse(detect_stop_intent("停车场在哪里")["is_stop"])

        # Backchannel vs real interruption
        self.assertTrue(is_closed_backchannel("嗯好的"))
        self.assertFalse(is_closed_backchannel("不对劲"))
        self.assertEqual(classify_barge_in_text("嗯好", ["这是一段播报"])["action"], "backchannel")
        self.assertEqual(classify_barge_in_text("请帮我查一下明天的天气", ["这是一段播报"])["action"], "interrupt")

        # Degenerate repetition filter
        self.assertTrue(is_degenerate_transcript("你好你好你好你好你好你好你好", 1.0))
        self.assertFalse(is_degenerate_transcript("明天早上八点叫我起床", 2.0))


class LocalXAsrTests(unittest.TestCase):
    def test_cache_cap_two_and_num_threads_default(self):
        with tempfile.TemporaryDirectory() as td:
            model_dir = _make_dummy_xasr_dir(Path(td))
            eng = LocalXAsrEngine(model_dir=model_dir)
            self.assertEqual(eng.num_threads, 2)
            self.assertTrue(eng.available)

            created = []

            def fake_from_transducer(**kwargs):
                rec = SimpleNamespace(kwargs=kwargs)
                created.append(kwargs["rule2_min_trailing_silence"])
                return rec

            with patch("r1.audio.onnx.OnlineRecognizer.from_transducer", side_effect=fake_from_transducer):
                r1 = eng.get_recognizer(0.55)
                r2 = eng.get_recognizer(0.80)
                r3 = eng.get_recognizer(1.10)
            self.assertEqual(created, [0.55, 0.80, 1.10])
            self.assertLessEqual(len(eng._recognizers), 2)
            self.assertNotIn(0.55, eng._recognizers)
            self.assertIs(eng._recognizers[0.80], r2)
            self.assertIs(eng._recognizers[1.10], r3)
            self.assertEqual(r1.kwargs["num_threads"], 2)

    def test_flush_before_first_token_p0_07(self):
        fake_rec = _FakeOnlineRecognizer(text_on_finish="打开客厅灯", text_after_samples=999999)
        eng = Mock(spec=LocalXAsrEngine)
        eng.get_recognizer.return_value = fake_rec
        sess = XAsrStreamSession(eng, silence_s=0.55)

        # Feed 200ms (3200 samples >= 800) with NO partial token emitted yet
        ev = sess.feed_pcm16(_tone_pcm16(0.20, amp=0.2))
        self.assertFalse(sess.in_speech)
        self.assertEqual(ev["partial_text"], "")
        self.assertEqual(sess._received_samples, 3200)

        # Flush must still append silence tail, call input_finished(), and recover the utterance
        items = sess.flush()
        self.assertEqual(len(items), 1)
        res, seg = items[0]
        self.assertEqual(res.text, "打开客厅灯")
        self.assertGreaterEqual(seg.size, 800)
        self.assertEqual(sess._received_samples, 0)

    def test_onset_preservation_and_trim_leading_silence_p1_10(self):
        fake_rec = _FakeOnlineRecognizer(text_on_finish="你好", text_after_samples=16000, endpoint_after=19200)
        eng = Mock(spec=LocalXAsrEngine)
        eng.get_recognizer.return_value = fake_rec
        sess = XAsrStreamSession(eng, silence_s=0.55)

        # 0.6s pure silence + 0.6s speech (first token arrives late at 1.0s)
        silence = bytes(int(16000 * 0.6) * 2)
        speech = _tone_pcm16(0.6, amp=0.25)
        sess.feed_pcm16(silence)
        ev = sess.feed_pcm16(speech)
        self.assertEqual(len(ev["final_items"]), 1)
        res, seg = ev["final_items"][0]
        self.assertEqual(res.text, "你好")
        # Kept speech (9600 samples) + <= 4000 samples (250ms) lead-in, trimming excess dead silence
        self.assertGreaterEqual(seg.size, 9600)
        self.assertLessEqual(seg.size, 9600 + 4400)

    def test_rlock_and_generation_thread_safety_p1_09(self):
        fake_rec = _FakeOnlineRecognizer(text_on_finish="并发安全", text_after_samples=1600)
        eng = Mock(spec=LocalXAsrEngine)
        eng.get_recognizer.return_value = fake_rec
        sess = XAsrStreamSession(eng, silence_s=0.55)
        errors = []
        chunk = _tone_pcm16(0.05, amp=0.2)

        def feeder():
            try:
                for _ in range(40):
                    ev = sess.feed_pcm16(chunk)
                    self.assertIsInstance(ev["generation"], int)
            except Exception as exc:
                errors.append(exc)

        def resetter():
            try:
                for _ in range(20):
                    sess.reset()
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=feeder)
        t2 = threading.Thread(target=resetter)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(sess.generation, 20)

    def test_hot_reconfigure_idle_vs_active_p2_03(self):
        rec_a = _FakeOnlineRecognizer()
        rec_b = _FakeOnlineRecognizer()
        rec_c = _FakeOnlineRecognizer()
        eng = Mock(spec=LocalXAsrEngine)
        eng.get_recognizer.side_effect = lambda s: {0.55: rec_a, 0.9: rec_b, 1.2: rec_c}[s]
        sess = XAsrStreamSession(eng, silence_s=0.55)
        self.assertIs(sess.rec, rec_a)

        # Idle reconfigure takes effect immediately
        sess.reconfigure(0.90)
        self.assertEqual(sess.silence_s, 0.90)
        self.assertIs(sess.rec, rec_b)

        # Mid-utterance reconfigure defers until reset/endpoint
        sess.feed_pcm16(_tone_pcm16(0.1, amp=0.2))
        sess.reconfigure(1.20)
        self.assertEqual(sess.silence_s, 0.90)
        self.assertIs(sess.rec, rec_b)
        sess.reset()
        self.assertEqual(sess.silence_s, 1.20)
        self.assertIs(sess.rec, rec_c)


class DesktopAsrLinkAndAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        creds = self.root / "private"
        with redirect_stdout(io.StringIO()):
            initialize(creds, "127.0.0.1")
        self.admin = (creds / "admin").read_text().strip()
        self.pair = (creds / "pair").read_text().strip()
        self.asr_token = (creds / "asr").read_text().strip()

        self.rt = Runtime(Models(self.root / "models"), {})
        app = application(self.rt, self.admin, self.pair, asr_token=self.asr_token)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(creds / "gateway.pem", creds / "gateway.key")
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ctx).start()
        self.origin = "https://127.0.0.1:" + str(runner.addresses[0][1])
        self.client = ClientSession(base_url=self.origin, cookie_jar=CookieJar(unsafe=True))
        self.addAsyncCleanup(self.client.close)
        self.tls = ssl.create_default_context(cafile=str(creds / "gateway.pem"))

    async def test_setup_init_asr_and_route_auth_isolation(self):
        # initialize() generated 3 distinct 64-hex keys
        self.assertEqual(len({self.admin, self.pair, self.asr_token}), 3)

        # init_asr_token() adds private/asr safely on existing installs without touching admin/pair
        with tempfile.TemporaryDirectory() as td:
            creds = Path(td) / "private"
            with redirect_stdout(io.StringIO()):
                initialize(creds, "127.0.0.1")
            (creds / "asr").unlink()
            orig_admin = (creds / "admin").read_text()
            orig_pair = (creds / "pair").read_text()
            with redirect_stdout(io.StringIO()):
                tok = init_asr_token(creds)
            self.assertEqual((creds / "admin").read_text(), orig_admin)
            self.assertEqual((creds / "pair").read_text(), orig_pair)
            self.assertEqual((creds / "asr").read_text(), tok)
            self.assertNotIn(tok, (orig_admin, orig_pair))
            with self.assertRaises(FileExistsError):
                init_asr_token(creds)

        # application() rejects duplicate asr_token
        with self.assertRaises(RuntimeError):
            application(self.rt, self.admin, self.pair, asr_token=self.pair)
        with self.assertRaises(RuntimeError):
            application(self.rt, self.admin, self.pair, asr_token="short")

        # /pc/asr-v1 rejects pair/admin tokens and unauthenticated requests
        for hdrs in ({}, {"Authorization": "Bearer " + self.pair}, {"Authorization": "Bearer " + self.admin}):
            with self.assertRaises(WSServerHandshakeError) as ctx_err:
                await self.client.ws_connect("/pc/asr-v1", headers=hdrs, ssl=self.tls)
            self.assertEqual(ctx_err.exception.status, 401)

        # Without asr_token configured, /pc/asr-v1 returns 404
        app_no_asr = application(Runtime(Models(self.root / "models"), {}), self.admin, self.pair)
        runner2 = web.AppRunner(app_no_asr, access_log=None)
        await runner2.setup()
        self.addAsyncCleanup(runner2.cleanup)
        await web.TCPSite(runner2, "127.0.0.1", 0).start()
        port2 = runner2.addresses[0][1]
        async with ClientSession() as plain:
            async with plain.get(f"http://127.0.0.1:{port2}/pc/asr-v1") as r:
                self.assertEqual(r.status, 404)

    async def test_ready_asr2_hello_sid_empty_final_error_and_cooldowns(self):
        auth = {"Authorization": "Bearer " + self.asr_token}
        ws = await self.client.ws_connect("/pc/asr-v1", headers=auth, ssl=self.tls)
        self.addAsyncCleanup(ws.close)
        await ws.send_str("ready:asr2")
        await ws.send_json({"op": "stream.hello", "model": "Confucius4-R2T2-1.7B", "is_r2t2": True, "quant": "bf16"})
        await asyncio.sleep(0.05)

        self.assertTrue(self.rt.desktop_asr.available)
        self.assertTrue(self.rt.desktop_asr.streaming_available)
        self.assertEqual(self.rt.desktop_asr.model_label, "Confucius4-R2T2-1.7B")
        self.assertEqual(self.rt.desktop_asr.quant, "bf16")

        # Dashboard state reflects accurate active desktop streaming model (P2-05)
        r_login = await self.client.post("/console/api/login", json={"key": self.admin}, headers={"X-R1-Console": "1"}, ssl=self.tls)
        self.assertEqual(r_login.status, 200)
        st = await (await self.client.get("/console/api/state", headers={"X-R1-Console": "1"}, ssl=self.tls)).json()
        self.assertEqual(st["services"]["asr_backend_active"], "desktop-r2t2")
        self.assertFalse(st["services"]["asr_degraded"])
        self.assertIn("Confucius4-R2T2-1.7B", st["services"]["asr_model"])
        self.assertIn("bf16", st["services"]["asr_model"])

        # Start stream + verify mismatched SID is ignored + explicit empty final (P0-01, P0-06)
        deltas = []
        handle = await self.rt.desktop_asr.start_stream(on_delta=lambda d: asyncio.sleep(0, result=deltas.append(d)))
        self.assertIsNotNone(handle)
        start_msg = await ws.receive_json()
        self.assertEqual(start_msg["op"], "stream.start")
        sid = start_msg["sid"]
        self.assertEqual(len(sid), 32)

        # Wrong SID must be ignored
        wrong_sid = "0" * 32 if sid != "0" * 32 else "1" * 32
        await ws.send_json({"op": "stream.delta", "sid": wrong_sid, "text": "错误串台", "fixed": "错误串台", "asr_ms": 10})
        await ws.send_json({"op": "stream.delta", "sid": sid, "text": "你好", "fixed": "你好", "asr_ms": 30})
        await asyncio.sleep(0.05)
        self.assertEqual([d["text"] for d in deltas], ["你好"])

        # Explicit empty final returns {"ok": True, "text": ""} (NOT None)
        async def _reply_empty_final():
            fin_req = await ws.receive_json()
            self.assertEqual(fin_req, {"op": "stream.finish", "sid": sid})
            await ws.send_json({"op": "stream.final", "sid": sid, "text": "", "asr_ms": 25})

        t_fin = asyncio.create_task(_reply_empty_final())
        fin_res = await handle.finish(timeout=2.0)
        await t_fin
        self.assertEqual(fin_res, {"ok": True, "text": "", "asr_ms": 25})

        # stream.error triggers on_error and makes finish() return None (P0-03)
        errors = []
        err_ev = asyncio.Event()

        async def _on_err(reason: str):
            errors.append(reason)
            err_ev.set()

        handle2 = await self.rt.desktop_asr.start_stream(on_error=_on_err)
        start2 = await ws.receive_json()
        await ws.send_json({"op": "stream.error", "sid": start2["sid"], "reason": "local_ws_dropped"})
        await asyncio.wait_for(err_ev.wait(), timeout=2.0)
        self.assertEqual(errors, ["local_ws_dropped"])
        self.assertTrue(handle2.failed)
        self.assertIsNone(await handle2.finish(timeout=0.5))

        # Separated cooldowns: oneshot cooldown does NOT disable streaming_available (P1-07)
        self.rt.desktop_asr.oneshot_cooldown = time.monotonic() + 10.0
        self.assertFalse(self.rt.desktop_asr.available)
        self.assertTrue(self.rt.desktop_asr.streaming_available)

    async def test_unified_timeout_on_stalled_send_p1_08(self):
        desktop = DesktopAsr()
        never_done = asyncio.Event()

        async def stalled_send(*args, **kwargs):
            await never_done.wait()

        desktop.ws = SimpleNamespace(closed=False, send_json=stalled_send, send_bytes=stalled_send)
        desktop.ready = True
        desktop.supports_streaming = True

        # start_stream respects timeout even when ws.send_json hangs
        t0 = time.monotonic()
        h = await desktop.start_stream(timeout=0.1)
        self.assertIsNone(h)
        self.assertLess(time.monotonic() - t0, 0.8)
        self.assertGreater(desktop.stream_cooldown, time.monotonic())

        # feed_pcm16 & finish respect unified timeout
        desktop.stream_cooldown = 0.0
        handle = DesktopStreamHandle(desktop, "a" * 32)
        desktop.stream_active = handle
        t1 = time.monotonic()
        ok = await handle.feed_pcm16(b"\x00" * 320, timeout=0.1)
        self.assertFalse(ok)
        self.assertTrue(handle.failed)
        self.assertLess(time.monotonic() - t1, 0.8)


class SessionStreamingPipelineTests(unittest.IsolatedAsyncioTestCase):
    def _make_session(self, *, xasr_ready: bool = False, streaming_available: bool = True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        models = Models(Path(tmp.name))
        if xasr_ready:
            _make_dummy_xasr_dir(Path(tmp.name))
            models = Models(Path(tmp.name))
        desktop = DesktopAsr()
        if streaming_available:
            desktop.ready = True
            desktop.supports_streaming = True
            desktop.ws = SimpleNamespace(closed=False, send_json=AsyncMock(), send_bytes=AsyncMock())
        rt = Runtime(models, {}, desktop_asr=desktop, default_asr_backend="desktop-r2t2")
        events = []
        ws = SimpleNamespace(
            closed=False,
            send_json=AsyncMock(side_effect=lambda obj: events.append(obj)),
            send_bytes=AsyncMock(),
            close=AsyncMock(),
        )
        sess = Session(ws, rt, browser=False)
        sess.until = time.monotonic() + 30.0
        sess._mic_accept = True
        return sess, rt, events

    async def test_context_empty_by_default_and_hotwords_only(self):
        sess, rt, _ = self._make_session()
        self.assertEqual(sess._build_r2t2_context(), "")
        rt.settings["hotwords"] = {"错词": "热词一", "重复": "热词一", "二": "CustomTerm"}
        self.assertEqual(sess._build_r2t2_context(), "热词一, CustomTerm")

    async def test_epoch_isolation_across_wake_during_finalize_p0_02(self):
        sess, rt, _ = self._make_session()
        sess.respond = AsyncMock()
        finish_gate = asyncio.Event()

        fake_handle = SimpleNamespace(
            failed=False,
            feed_pcm16=AsyncMock(return_value=True),
            finish=AsyncMock(side_effect=lambda timeout=2.0: finish_gate.wait()),
            cancel=AsyncMock(),
        )
        sess._r2t2_handle = fake_handle
        sess._r2t2_epoch = sess.capture_epoch
        sess._r2t2_utt_buf = [np.full(3200, 0.1, dtype=np.float32)]
        sess._r2t2_utt_samples = 3200
        sess._utterance_backend = "desktop-r2t2"

        async def _finish_return(timeout=2.0):
            await finish_gate.wait()
            return {"ok": True, "text": "旧轮次残留句子", "asr_ms": 20}

        fake_handle.finish = AsyncMock(side_effect=_finish_return)
        fin_task = asyncio.create_task(sess._finalize_r2t2_stream(time.monotonic()))
        await asyncio.sleep(0.02)

        # User triggers a fresh wake while finalize is still awaiting GPU
        await sess.command({"type": "wake"})
        self.assertGreater(sess.capture_epoch, 0)
        finish_gate.set()
        await fin_task
        await asyncio.sleep(0.05)

        # Stale utterance from previous epoch must be dropped
        sess.respond.assert_not_awaited()
        self.assertEqual(sess._final_seg_queue, [])

    async def test_empty_gpu_final_never_falls_back_or_uses_partial_p0_06(self):
        sess, rt, _ = self._make_session()
        rt.models.asr_ready = True
        rt.models.transcribe = Mock(return_value="不应该被调用")
        sess.respond = AsyncMock()

        fake_handle = SimpleNamespace(
            failed=False,
            feed_pcm16=AsyncMock(return_value=True),
            finish=AsyncMock(return_value={"ok": True, "text": "", "asr_ms": 15}),
            cancel=AsyncMock(),
        )
        sess._r2t2_handle = fake_handle
        sess._r2t2_epoch = sess.capture_epoch
        sess._r2t2_last_text = "疑似幻觉词"
        sess._r2t2_utt_buf = [np.full(3200, 0.1, dtype=np.float32)]
        sess._r2t2_utt_samples = 3200

        await sess._finalize_r2t2_stream(time.monotonic())
        await asyncio.sleep(0.05)

        rt.models.transcribe.assert_not_called()
        sess.respond.assert_not_awaited()

    async def test_per_utterance_pinning_and_pcm_failover_replay_p0_04(self):
        sess, rt, _ = self._make_session(xasr_ready=True, streaming_available=True)
        # Mock X-ASR engine so failover replays full PCM into X-ASR cleanly
        replayed_bytes = []

        async def fake_xasr_handler(raw_bytes: bytes, *, playback_active: bool):
            replayed_bytes.append(raw_bytes)

        sess._handle_xasr_stream_pcm = fake_xasr_handler

        fail_handle = SimpleNamespace(
            failed=False,
            feed_pcm16=AsyncMock(return_value=False),
            cancel=AsyncMock(),
        )
        rt.desktop_asr.start_stream = AsyncMock(return_value=fail_handle)

        # Send 200ms loud audio (> 5120 bytes) so start_stream opens and feed_pcm16 fails mid-utterance
        await sess.frame(_tone_pcm16(0.20, amp=0.3))
        self.assertEqual(sess._utterance_backend, "x-asr-cpu")
        self.assertEqual(sess._active_streaming_mode(), "x-asr-cpu")
        self.assertEqual(len(replayed_bytes), 1)
        self.assertGreaterEqual(len(replayed_bytes[0]), 6400)
        fail_handle.cancel.assert_awaited_once()

    async def test_continuous_stream_model_trailing_silence_and_next_utt_buffering_p0_05(self):
        sess, rt, _ = self._make_session(streaming_available=True)
        rt.settings["vad_silence_s"] = 0.40
        fed_chunks = []
        finish_gate = asyncio.Event()

        class _FakeHandle:
            failed = False

            async def feed_pcm16(self, raw: bytes, timeout: float = 0.8) -> bool:
                fed_chunks.append(len(raw))
                return True

            async def finish(self, timeout: float = 2.0):
                await finish_gate.wait()
                return {"ok": True, "text": "明天天气怎么样", "asr_ms": 40}

            async def cancel(self, timeout: float = 0.5):
                pass

        handle1 = _FakeHandle()
        handle2 = _FakeHandle()
        rt.desktop_asr.start_stream = AsyncMock(side_effect=[handle1, handle2])
        sess.respond = AsyncMock()

        # Quiet audio (e.g. denoised soft speech at 0.001 RMS) opens stream immediately with zero RMS gate
        quiet = _const_rms_pcm16(0.20, 0.001)
        for _ in range(10):
            await sess.frame(quiet)
        self.assertIs(sess._r2t2_handle, handle1)
        self.assertTrue(all(n == 5120 for n in fed_chunks))
        # While still silent (no text), rolling pre-speech buffer stays bounded <= 1.6s (25600 samples)
        self.assertLessEqual(sess._r2t2_utt_samples, 25600)
        self.assertFalse(sess._user_in_speech())

        # Incomplete syntactic tail ("那你没听到吗？我说") does NOT cut off at 800ms trailing silence
        self.assertGreaterEqual(compute_r2t2_endpoint_ms("那你没听到吗？我说", 0.40), 1440)
        await sess._on_r2t2_delta({"text": "那你没听到吗？我说", "trailing_silent_ms": 0})
        await sess._on_r2t2_delta({"text": "那你没听到吗？我说", "trailing_silent_ms": 800})
        self.assertFalse(sess._r2t2_finishing)

        # Complete terminal punctuation triggers finalize at 640ms model-native trailing silence
        await sess._on_r2t2_delta({"text": "明天天气怎么样。", "trailing_silent_ms": 0})
        await sess._on_r2t2_delta({"text": "明天天气怎么样。", "trailing_silent_ms": 480})
        self.assertFalse(sess._r2t2_finishing)
        await sess._on_r2t2_delta({"text": "明天天气怎么样。", "trailing_silent_ms": 640})
        await asyncio.sleep(0.02)
        self.assertTrue(sess._r2t2_finishing)

        # Next utterance onset arrives while _r2t2_finishing is True -> buffered in _r2t2_next_utt_pcm
        next_speech = _const_rms_pcm16(0.20, 0.25)
        await sess.frame(next_speech)
        self.assertEqual(len(sess._r2t2_next_utt_pcm), len(next_speech))

        # Release finish -> next utterance is replayed into handle2 automatically
        finish_gate.set()
        await asyncio.sleep(0.08)
        self.assertEqual(len(sess._r2t2_next_utt_pcm), 0)
        self.assertIs(sess._r2t2_handle, handle2)
        sess.respond.assert_awaited_once_with("明天天气怎么样")

    async def test_15s_utterance_cap_and_idle_rolling_trim_p1_03(self):
        sess, rt, _ = self._make_session(streaming_available=True)
        sess._schedule_r2t2_finalize = Mock()
        sess._r2t2_handle = SimpleNamespace(failed=False, feed_pcm16=AsyncMock(return_value=True), cancel=AsyncMock())
        sess._utterance_backend = "desktop-r2t2"
        sess._r2t2_open_mono = time.monotonic() - 15.0
        sess._r2t2_utt_samples = 16000 * 15
        sess._r2t2_last_text = "这是一段很长的持续发言"

        # 15s hard cap forces finalize once speech is active
        await sess.frame(_const_rms_pcm16(0.04, 0.05))
        sess._schedule_r2t2_finalize.assert_called_once()

    async def test_last_playback_end_mono_isolation_p1_04(self):
        sess, rt, _ = self._make_session()
        sess.respond = AsyncMock()
        self.assertEqual(sess.last_playback_end_mono, 0.0)

        # User ASR completion MUST NOT touch last_playback_end_mono
        res = AsrResult(text="你好世界", raw_text="你好世界", seg_sec=0.8, seg_rms=0.1, seg_peak=0.3)
        await sess._handle_final_speech(np.full(12800, 0.1, dtype=np.float32), prebuilt_asr=res, prebuilt_engine="desktop-r2t2")
        self.assertEqual(sess.last_playback_end_mono, 0.0)

        # Real playback.ended updates last_playback_end_mono
        sess.play_id = "turn-1"
        await sess.command({"type": "playback.ended", "play_id": "turn-1"})
        self.assertGreater(sess.last_playback_end_mono, 0.0)

        # Wake resets last_playback_end_mono
        await sess.command({"type": "wake"})
        self.assertEqual(sess.last_playback_end_mono, 0.0)

    async def test_overlapping_backchannel_suppression_vs_real_barge_in_p1_05(self):
        sess, rt, events = self._make_session()
        sess.play_id = "play-1"
        sess._spoken_clauses_history = ["这是一段正在播报的天气预报内容。"]
        sess.respond = AsyncMock()

        # 1) Partial backchannel during playback does NOT cancel playback
        await sess._maybe_streaming_barge_in("嗯好", fired_attr="_r2t2_barge_fired")
        self.assertEqual(sess.play_id, "play-1")

        # 2) Final backchannel that overlapped playback is suppressed and keeps play_id intact
        bc_res = AsrResult(text="嗯好", raw_text="嗯好", seg_sec=0.5, seg_rms=0.1, seg_peak=0.3)
        await sess._handle_final_speech(
            np.full(8000, 0.1, dtype=np.float32),
            prebuilt_asr=bc_res,
            prebuilt_engine="desktop-r2t2",
            overlapped_playback=True,
        )
        self.assertEqual(sess.play_id, "play-1")
        sess.respond.assert_not_awaited()
        self.assertTrue(any(e.get("type") == "input.ignored" for e in events))

        # 3) Explicit stop intent on partial DOES cancel playback without bumping capture_epoch
        ep_before = sess.capture_epoch
        await sess._maybe_streaming_barge_in("停一下", fired_attr="_r2t2_barge_fired")
        self.assertIsNone(sess.play_id)
        self.assertEqual(sess.capture_epoch, ep_before)
        self.assertTrue(any(e.get("type") == "speech.cancel" and e.get("reason") == "barge_in" for e in events))

    async def test_user_in_speech_and_awake_keepalive_p1_01_p1_06(self):
        sess, rt, events = self._make_session()
        self.assertFalse(sess._user_in_speech())

        sess._r2t2_handle = SimpleNamespace(failed=False, cancel=AsyncMock())
        self.assertFalse(sess._user_in_speech())
        sess._r2t2_last_text = "正在说话"
        self.assertTrue(sess._user_in_speech())
        sess._r2t2_last_text = ""
        sess._r2t2_handle = None
        sess._r2t2_finishing = True
        self.assertTrue(sess._user_in_speech())
        sess._r2t2_finishing = False
        sess.xasr_session = SimpleNamespace(in_speech=True, reset=Mock())
        self.assertTrue(sess._user_in_speech())

        # Throttled awake keepalive fires once and throttles within 4.0s
        sess.until = time.monotonic() + 5.0
        sess._maybe_extend_stream_awake()
        sess._maybe_extend_stream_awake()
        await asyncio.sleep(0.05)
        awake_msgs = [e for e in events if e.get("type") == "awake"]
        self.assertEqual(len(awake_msgs), 1)
        self.assertGreater(sess.until, time.monotonic() + 20.0)

    async def test_deferred_sleep_flush_and_empty_final_clears_pending_p1_02(self):
        sess, rt, _ = self._make_session()
        finish_gate = asyncio.Event()

        async def _finish_empty(timeout=2.0):
            await finish_gate.wait()
            return {"ok": True, "text": "", "asr_ms": 10}

        sess._r2t2_handle = SimpleNamespace(
            failed=False,
            feed_pcm16=AsyncMock(return_value=True),
            finish=AsyncMock(side_effect=_finish_empty),
            cancel=AsyncMock(),
        )
        sess._r2t2_epoch = sess.capture_epoch
        sess._r2t2_last_text = "短词"
        sess._r2t2_utt_buf = [np.full(4800, 0.1, dtype=np.float32)]
        sess._r2t2_utt_samples = 4800
        sess._utterance_backend = "desktop-r2t2"

        # Sleep flushes active streaming utterance and defers standby
        await sess.command({"type": "sleep"})
        self.assertTrue(sess._sleep_pending)
        self.assertFalse(sess._mic_accept)
        self.assertTrue(sess._has_inflight_turn())

        # When GPU returns explicit empty final, _sleep_pending clears and session enters standby cleanly
        finish_gate.set()
        await asyncio.sleep(0.08)
        self.assertFalse(sess._sleep_pending)
        self.assertEqual(sess.until, 0.0)
        self.assertFalse(sess._has_inflight_turn())

    async def test_dashboard_valid_asr_backend_and_xasr_reconfigure_propagation(self):
        self.assertTrue(valid("asr_backend", "desktop-r2t2"))
        self.assertTrue(valid("asr_backend", "desktop-qwen3"))
        self.assertTrue(valid("asr_backend", "x-asr-cpu"))
        self.assertTrue(valid("asr_backend", "sensevoice-cpu"))
        self.assertFalse(valid("asr_backend", "unknown-engine"))

        # Runtime.effective_asr_status degraded chain: desktop-r2t2 -> x-asr-cpu -> sensevoice-cpu -> none
        sess, rt, _ = self._make_session(xasr_ready=True, streaming_available=False)
        st = rt.effective_asr_status()
        self.assertEqual(st["configured"], "desktop-r2t2")
        self.assertEqual(st["active"], "x-asr-cpu")
        self.assertTrue(st["degraded"])
        self.assertTrue(st["asr_ready"])

        # Dashboard settings propagates vad_silence_s to active device.xasr_session.reconfigure (P2-03)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        creds = Path(tmp.name) / "private"
        with redirect_stdout(io.StringIO()):
            initialize(creds, "127.0.0.1")
        admin = (creds / "admin").read_text().strip()
        pair = (creds / "pair").read_text().strip()
        rt.device = sess
        sess.xasr_session = Mock()
        app = application(rt, admin, pair)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        async with ClientSession(base_url=f"http://127.0.0.1:{port}", cookie_jar=CookieJar(unsafe=True)) as client:
            # Login cookie has secure=True; test Dashboard.settings directly via authenticated session
            from r1.dashboard import Dashboard

            dash = Dashboard(admin, rt)
            req = SimpleNamespace(json=AsyncMock(return_value={"vad_silence_s": 0.85, "asr_backend": "x-asr-cpu"}))
            resp = await dash.settings(req)
            self.assertEqual(resp.status, 200)
            sess.xasr_session.reconfigure.assert_called_once_with(0.85)
            self.assertEqual(rt.settings["asr_backend"], "x-asr-cpu")

    async def test_xasr_idle_silence_does_not_sticky_pin_backend_p0_04(self):
        sess, rt, _ = self._make_session(xasr_ready=True, streaming_available=False)
        fake_rec = _FakeOnlineRecognizer(text_on_finish="说话了", text_after_samples=999999)
        fake_eng = Mock(spec=LocalXAsrEngine)
        fake_eng.get_recognizer.return_value = fake_rec
        sess.xasr_session = XAsrStreamSession(fake_eng, silence_s=0.55)

        # Desktop is offline -> falls back to x-asr-cpu and feeds idle silence (no speech detected)
        self.assertEqual(sess._active_streaming_mode(), "x-asr-cpu")
        await sess.frame(bytes(1280))
        self.assertFalse(sess.xasr_session.in_speech)
        self.assertEqual(sess._utterance_backend, "")

        # Desktop comes back online -> next frame immediately switches back to desktop-r2t2
        rt.desktop_asr.ready = True
        rt.desktop_asr.supports_streaming = True
        rt.desktop_asr.ws = SimpleNamespace(closed=False, send_json=AsyncMock(), send_bytes=AsyncMock())
        self.assertEqual(sess._active_streaming_mode(), "desktop-r2t2")

    async def test_start_stream_epoch_race_cancels_stale_handle_p0_02(self):
        sess, rt, _ = self._make_session(streaming_available=True)
        gate = asyncio.Event()
        leaked_handle = SimpleNamespace(failed=False, feed_pcm16=AsyncMock(return_value=True), cancel=AsyncMock())

        async def _slow_start(**kwargs):
            await gate.wait()
            return leaked_handle

        rt.desktop_asr.start_stream = AsyncMock(side_effect=_slow_start)
        frame_task = asyncio.create_task(sess.frame(_tone_pcm16(0.20, amp=0.25)))
        await asyncio.sleep(0.02)

        # Wake arrives while start_stream is awaiting -> bumps capture_epoch
        await sess.command({"type": "wake"})
        gate.set()
        await frame_task

        leaked_handle.cancel.assert_awaited_once()
        self.assertIsNone(sess._r2t2_handle)
        self.assertEqual(sess._utterance_backend, "")

    async def test_effective_asr_status_no_double_quant_label_p2_05(self):
        sess, rt, _ = self._make_session(streaming_available=True)
        rt.desktop_asr.model_label = "Confucius4-R2T2-1.7B (CUDA Graph bf16)"
        rt.desktop_asr.quant = "bf16"
        st = rt.effective_asr_status()
        self.assertEqual(st["asr_model"], "Confucius4-R2T2-1.7B (CUDA Graph bf16)")

        rt.desktop_asr.model_label = "Confucius4-R2T2-1.7B"
        rt.desktop_asr.quant = "int8"
        st2 = rt.effective_asr_status()
        self.assertEqual(st2["asr_model"], "Confucius4-R2T2-1.7B (int8)")


if __name__ == "__main__":
    unittest.main()
