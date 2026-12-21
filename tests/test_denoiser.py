"""Offline tests for streaming 4mic-aec music/white-noise neural denoiser."""
from __future__ import annotations

from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import numpy as np

from r1.audio import Models
from r1.dashboard import valid
from r1.denoiser import (
    MusicSpeechDenoiser,
    has_denoiser_model,
    normalize_denoise_mode,
    normalize_denoise_model,
)
from r1.session import DEFAULT_SPEAKING_GAIN, Runtime, Session, normalize_speaking_gain


def _pcm_frame(samples_f32: np.ndarray) -> bytes:
    return np.clip(samples_f32 * 32767.0, -32768.0, 32767.0).astype("<i2").tobytes()


class DenoiserUnitTests(unittest.TestCase):
    def test_normalization_and_dashboard_validation(self):
        self.assertEqual(normalize_denoise_mode("auto"), "auto")
        self.assertEqual(normalize_denoise_mode("ALWAYS"), "always")
        self.assertEqual(normalize_denoise_mode("off"), "off")
        self.assertEqual(normalize_denoise_mode("bad"), "auto")

        self.assertEqual(normalize_denoise_model("dpdfnet2"), "dpdfnet2")
        self.assertEqual(normalize_denoise_model("gtcrn_simple.onnx"), "gtcrn")
        self.assertEqual(normalize_denoise_model("dpdfnet_baseline"), "dpdfnet_baseline")
        self.assertEqual(normalize_denoise_model("unknown"), "dpdfnet2")

        self.assertTrue(valid("music_denoise", "auto"))
        self.assertTrue(valid("music_denoise", "always"))
        self.assertTrue(valid("music_denoise", "off"))
        self.assertFalse(valid("music_denoise", "invalid"))

        self.assertTrue(valid("music_denoise_model", "dpdfnet2"))
        self.assertTrue(valid("music_denoise_model", "dpdfnet_baseline"))
        self.assertTrue(valid("music_denoise_model", "dpdfnet4"))
        self.assertTrue(valid("music_denoise_model", "gtcrn"))
        self.assertFalse(valid("music_denoise_model", "invalid"))

        self.assertTrue(valid("r1_speaking_gain", 1.5))
        self.assertTrue(valid("r1_speaking_gain", 3.2))
        self.assertTrue(valid("r1_speaking_gain", 5.0))
        self.assertFalse(valid("r1_speaking_gain", 1.4))
        self.assertFalse(valid("r1_speaking_gain", 5.1))
        self.assertFalse(valid("r1_speaking_gain", True))
        self.assertFalse(valid("r1_speaking_gain", float("nan")))
        self.assertFalse(valid("r1_speaking_gain", float("inf")))

        self.assertEqual(normalize_speaking_gain(3.5), 3.5)
        self.assertEqual(normalize_speaking_gain(0.5), 1.5)
        self.assertEqual(normalize_speaking_gain(9.0), 5.0)
        self.assertEqual(normalize_speaking_gain(float("nan")), DEFAULT_SPEAKING_GAIN)
        self.assertEqual(normalize_speaking_gain(float("inf")), DEFAULT_SPEAKING_GAIN)
        self.assertEqual(normalize_speaking_gain(True), DEFAULT_SPEAKING_GAIN)
        self.assertEqual(normalize_speaking_gain("bad"), DEFAULT_SPEAKING_GAIN)

    def test_denoiser_post_gain_constants_tuned_for_soft_speech(self):
        self.assertEqual(MusicSpeechDenoiser.PRE_GAIN_TARGET, 2.0)
        self.assertEqual(MusicSpeechDenoiser.PRE_GAIN_MAX, 2.2)
        self.assertEqual(MusicSpeechDenoiser.POST_GAIN_IDLE_TARGET, 1.2)
        self.assertEqual(MusicSpeechDenoiser.POST_SPEECH_GATE_PEAK, 200.0)
        self.assertEqual(MusicSpeechDenoiser.POST_GAIN_INIT, 1.6)
        self.assertEqual(MusicSpeechDenoiser.POST_GAIN_SPEECH_TARGET, 2.1)
        self.assertEqual(MusicSpeechDenoiser.POST_GAIN_MAX, 2.4)

    def test_missing_model_graceful_fallback_and_conservative_gain(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertFalse(has_denoiser_model(root))
            self.assertFalse(Models(root).denoiser_ready)

            d = MusicSpeechDenoiser(models_dir=root, model_name="dpdfnet2", use_executor=False)
            self.assertTrue(d.should_enable("auto", True))
            self.assertFalse(d.should_enable("auto", False))
            self.assertTrue(d.should_enable("always", False))
            self.assertFalse(d.should_enable("off", True))

            rng = np.random.default_rng(3)
            raw = _pcm_frame((rng.standard_normal(640) * 0.05).astype(np.float32))
            for _ in range(30):
                out = d.process_pcm16_sync(raw)
                self.assertEqual(len(out), len(raw))

            self.assertFalse(d.available)
            self.assertLessEqual(d._pre_gain, d.PRE_GAIN_MAX + 1e-6)
            d.close()


class DenoiserSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_auto_mode_music_state_and_off_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            rt = Runtime(Models(Path(td)), {"k1": Path(td) / "a.wav"}, moss_key="test-key", default_engine="moss-live")
            ws = SimpleNamespace(closed=False, send_json=AsyncMock(), send_bytes=AsyncMock())
            sess = Session(ws, rt, browser=False)
            sess.mic_mode = "4mic-aec"
            sess.until = time.monotonic() + 30

            forwarded: list[bytes] = []

            class _FakeMoss:
                starting = False
                started = True
                client = SimpleNamespace(connected=True)

                async def handle_pcm_frame(self, pcm: bytes):
                    forwarded.append(pcm)

                def has_inflight_activity(self) -> bool:
                    return False

            sess.moss = _FakeMoss()
            try:
                rng = np.random.default_rng(11)
                frame = _pcm_frame((rng.standard_normal(640) * 0.04).astype(np.float32))

                # 1) Music idle + auto => strict passthrough
                await sess.frame(frame)
                self.assertFalse(rt.music_playing)
                self.assertFalse(sess.denoiser.active)
                self.assertEqual(len(forwarded), 1)

                # 2) Emit music.play => auto activates denoiser
                await sess.emit("music.play", keys=["k1"])
                self.assertTrue(rt.music_playing)
                await sess.frame(frame)
                self.assertTrue(sess.denoiser.active)
                self.assertEqual(len(forwarded), 2)

                # 3) Pause music => immediately returns to passthrough
                await sess.emit("music.control", action="pause")
                self.assertFalse(rt.music_playing)
                await sess.frame(frame)
                self.assertFalse(sess.denoiser.active)

                # 4) Resume music but set music_denoise=off => one-click rollback
                await sess.emit("music.control", action="play")
                self.assertTrue(rt.music_playing)
                rt.settings["music_denoise"] = "off"
                await sess.frame(frame)
                self.assertFalse(sess.denoiser.active)
            finally:
                sess.denoiser.close()

    async def test_tts_playback_gain_cap_tail_recovery_and_off_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            rt = Runtime(Models(Path(td)), {}, moss_key="test-key", default_engine="moss-live")
            ws = SimpleNamespace(closed=False, send_json=AsyncMock(), send_bytes=AsyncMock())
            sess = Session(ws, rt, browser=False)
            sess.mic_mode = "4mic-aec"
            sess.until = time.monotonic() + 30
            sess.array_gain = 5.0

            class _FakeMoss:
                starting = False
                started = True
                client = SimpleNamespace(connected=True)
                _active_audio_started = False
                _draining_play_id = ""

                async def handle_pcm_frame(self, pcm: bytes):
                    pass

                def has_inflight_activity(self) -> bool:
                    return False

            sess.moss = _FakeMoss()
            try:
                frame = _pcm_frame(np.full(640, 0.01, dtype=np.float32))
                self.assertFalse(sess._assistant_playing_audio())

                # During TTS playback, gain attacks smoothly from 5.0 toward default r1_speaking_gain (3.2)
                sess.moss._active_audio_started = True
                for _ in range(5):
                    await sess.frame(frame)
                self.assertLess(sess.array_gain, 3.5)
                self.assertGreater(sess.array_gain, 3.2)

                # Custom r1_speaking_gain is honored (clamped [1.5, 5.0])
                rt.settings["r1_speaking_gain"] = 3.6
                for _ in range(8):
                    await sess.frame(frame)
                self.assertGreater(sess.array_gain, 3.5)
                self.assertLessEqual(sess.array_gain, 3.65)

                # Reset back to default 3.2 for tail & fast recovery checks
                rt.settings["r1_speaking_gain"] = 3.2
                for _ in range(10):
                    await sess.frame(frame)
                self.assertLess(sess.array_gain, 3.25)

                # Post-TTS 280ms tail keeps protection active
                sess.moss._active_audio_started = False
                sess._last_tts_end_mono = time.monotonic() - 0.10
                prev_gain = sess.array_gain
                await sess.frame(frame)
                self.assertLessEqual(sess.array_gain, prev_gain)

                # Once tail expires and gain < 4.0, fast-recovery uses 0.20 step capped at 4.0
                sess._last_tts_end_mono = time.monotonic() - 0.40
                sess.array_gain = 3.2
                await sess.frame(frame)
                self.assertAlmostEqual(sess.array_gain, 3.2 + 0.20 * (5.0 - 3.2), places=5)
                for _ in range(2):
                    await sess.frame(frame)
                self.assertAlmostEqual(sess.array_gain, 4.0, places=5)

                # Above 4.0, switches back to gentle 0.04/frame climb toward 5.0
                await sess.frame(frame)
                self.assertAlmostEqual(sess.array_gain, 4.0 + 0.04 * (5.0 - 4.0), places=5)

                # Rollback mode "off" strictly preserves legacy 5.0 ramp
                sess.moss._active_audio_started = True
                sess.array_gain = 3.5
                rt.settings["music_denoise"] = "off"
                await sess.frame(frame)
                self.assertAlmostEqual(sess.array_gain, 3.5 + 0.04 * (5.0 - 3.5), places=5)
            finally:
                sess.denoiser.close()


if __name__ == "__main__":
    unittest.main()
