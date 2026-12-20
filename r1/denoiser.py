"""Streaming neural speech denoiser for Phicomm R1 4mic-aec uplink during music playback.

Pipeline when active (`mode == "always"` or `mode == "auto"` while music is playing):
    raw 16kHz PCM16 (40ms / 640 samples)
      -> 1) Conservative pre-gain (cap ~2.2x with instantaneous peak headroom)
      -> 2) Streaming sherpa-onnx OnlineSpeechDenoiser (DPDFNet2 default, fallback DPDFNet-baseline / GTCRN)
            offloaded to a dedicated single-thread FIFO executor so asyncio I/O is never blocked
      -> 3) Noise-gated post-normalization + soft peak limiter (lifts clean speech only, never lifts silence)

Models are supplied locally by the operator under `models/` and never fetched automatically.
When inactive or when no denoiser model is present, callers bypass or fall back cleanly.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
from pathlib import Path
import threading
import time
from typing import Any

import numpy as np

log = logging.getLogger("r1.denoiser")

DENOISE_MODES: tuple[str, ...] = ("auto", "always", "off")
DEFAULT_DENOISE_MODE: str = "auto"

# model_id -> (architecture, filename)
MODEL_SPECS: dict[str, tuple[str, str]] = {
    "dpdfnet2": ("dpdfnet", "dpdfnet2.onnx"),
    "dpdfnet_baseline": ("dpdfnet", "dpdfnet_baseline.onnx"),
    "dpdfnet4": ("dpdfnet", "dpdfnet4.onnx"),
    "gtcrn": ("gtcrn", "gtcrn_simple.onnx"),
}
DEFAULT_DENOISE_MODEL: str = "dpdfnet2"
FALLBACK_ORDER: tuple[str, ...] = ("dpdfnet2", "dpdfnet_baseline", "gtcrn", "dpdfnet4")


def normalize_denoise_mode(value: Any) -> str:
    s = str(value or "").strip().lower()
    return s if s in DENOISE_MODES else DEFAULT_DENOISE_MODE


def normalize_denoise_model(value: Any) -> str:
    s = str(value or "").strip().lower()
    if s in ("gtcrn_simple", "gtcrn_simple.onnx"):
        return "gtcrn"
    if s.endswith(".onnx"):
        s = s[:-5]
    return s if s in MODEL_SPECS else DEFAULT_DENOISE_MODEL


def has_denoiser_model(models_dir: Path | str | None) -> bool:
    if models_dir is None:
        return False
    base = Path(models_dir)
    return any((base / fname).is_file() for _, fname in MODEL_SPECS.values())


class MusicSpeechDenoiser:
    """Per-session streaming neural speech denoiser with conservative AGC and graceful fallback."""

    PRE_GAIN_INIT = 2.0
    PRE_GAIN_TARGET = 2.0
    PRE_GAIN_MAX = 2.2
    PRE_GAIN_MIN = 0.25
    PRE_GAIN_HEADROOM = 29000.0

    POST_GAIN_INIT = 1.35
    POST_GAIN_IDLE_TARGET = 1.2
    POST_GAIN_SPEECH_TARGET = 1.85
    POST_GAIN_MAX = 2.2
    POST_GAIN_MIN = 1.0
    POST_GAIN_HEADROOM = 26000.0
    POST_SPEECH_GATE_PEAK = 350.0  # ~ -39 dBFS after denoising

    def __init__(
        self,
        *,
        models_dir: Path | str | None = None,
        model_name: str = DEFAULT_DENOISE_MODEL,
        sample_rate: int = 16000,
        num_threads: int = 1,
        attenuation_limit_db: float = 0.0,
        use_executor: bool = True,
    ) -> None:
        default_dir = Path(__file__).resolve().parents[1] / "models"
        self.models_dir = Path(models_dir) if models_dir is not None else default_dir
        self.sample_rate = int(sample_rate)
        self.num_threads = max(1, int(num_threads))
        self.attenuation_limit_db = float(attenuation_limit_db)
        self._use_executor = bool(use_executor)

        self._requested_model: str = normalize_denoise_model(model_name)
        self._loaded_model: str = ""
        self._denoiser: Any = None
        self._load_failed_key: tuple[str, str] | None = None

        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False

        self._active = False
        self._pre_gain = self.PRE_GAIN_INIT
        self._post_gain = self.POST_GAIN_INIT

        self._frames = 0
        self._total_ms = 0.0
        self._max_ms = 0.0
        self._errors = 0

    @property
    def active(self) -> bool:
        return self._active

    @property
    def loaded_model(self) -> str:
        return self._loaded_model

    @property
    def available(self) -> bool:
        return self._denoiser is not None

    def should_enable(self, mode: Any, music_active: bool) -> bool:
        norm = normalize_denoise_mode(mode)
        if norm == "off":
            return False
        if norm == "always":
            return True
        return bool(music_active)

    def _resolve_model_candidate(self, preferred: str) -> tuple[str, str, Path] | None:
        order: list[str] = [preferred] + [m for m in FALLBACK_ORDER if m != preferred]
        for name in order:
            arch, filename = MODEL_SPECS[name]
            path = self.models_dir / filename
            if path.is_file() and path.stat().st_size > 0:
                return name, arch, path
        return None

    def _ensure_loaded_locked(self, requested_model: str) -> bool:
        req = normalize_denoise_model(requested_model)
        if self._denoiser is not None and req == self._requested_model:
            return True

        fail_key = (req, str(self.models_dir))
        if self._load_failed_key == fail_key:
            return False

        cand = self._resolve_model_candidate(req)
        if cand is None:
            self._denoiser = None
            self._loaded_model = ""
            self._requested_model = req
            self._load_failed_key = fail_key
            log.warning("Music denoiser model missing under %s (requested=%s); falling back",
                        self.models_dir, req)
            return False

        resolved_name, arch, path = cand
        if self._denoiser is not None and resolved_name == self._loaded_model:
            self._requested_model = req
            return True

        try:
            import sherpa_onnx

            if arch == "gtcrn":
                mcfg = sherpa_onnx.OfflineSpeechDenoiserModelConfig(
                    gtcrn=sherpa_onnx.OfflineSpeechDenoiserGtcrnModelConfig(model=str(path)),
                    num_threads=self.num_threads,
                    provider="cpu",
                )
            else:
                mcfg = sherpa_onnx.OfflineSpeechDenoiserModelConfig(
                    dpdfnet=sherpa_onnx.OfflineSpeechDenoiserDpdfNetModelConfig(
                        model=str(path),
                        attenuation_limit_db=self.attenuation_limit_db,
                    ),
                    num_threads=self.num_threads,
                    provider="cpu",
                )
            cfg = sherpa_onnx.OnlineSpeechDenoiserConfig(model=mcfg)
            denoiser = sherpa_onnx.OnlineSpeechDenoiser(cfg)
        except Exception as exc:  # noqa: BLE001
            self._denoiser = None
            self._loaded_model = ""
            self._requested_model = req
            self._load_failed_key = fail_key
            self._errors += 1
            log.warning("Failed to initialize music denoiser (%s): %s", resolved_name, exc)
            return False

        self._denoiser = denoiser
        self._loaded_model = resolved_name
        self._requested_model = req
        self._load_failed_key = None
        return True

    def note_inactive(self) -> None:
        if not self._active:
            return
        with self._lock:
            self._active = False
            self._pre_gain = self.PRE_GAIN_INIT
            self._post_gain = self.POST_GAIN_INIT
            if self._denoiser is not None:
                try:
                    self._denoiser.reset()
                except Exception:  # noqa: BLE001
                    pass

    def reset(self) -> None:
        with self._lock:
            self._pre_gain = self.PRE_GAIN_INIT
            self._post_gain = self.POST_GAIN_INIT
            if self._denoiser is not None:
                try:
                    self._denoiser.reset()
                except Exception:  # noqa: BLE001
                    pass

    def _apply_pre_gain_locked(self, block: np.ndarray) -> np.ndarray:
        peak = float(np.max(np.abs(block))) if block.size else 0.0
        ceiling = self.PRE_GAIN_HEADROOM / max(1.0, peak)
        target = min(self.PRE_GAIN_TARGET, self.PRE_GAIN_MAX)
        next_gain = self._pre_gain + 0.05 * (target - self._pre_gain)
        self._pre_gain = max(self.PRE_GAIN_MIN, min(self.PRE_GAIN_MAX, ceiling, next_gain))
        return np.clip((block.astype(np.float32) * self._pre_gain) / 32768.0, -0.995, 0.995)

    def _apply_post_gain_locked(self, samples_f32: np.ndarray) -> bytes:
        if samples_f32.size == 0:
            return b""
        if not np.all(np.isfinite(samples_f32)):
            samples_f32 = np.nan_to_num(samples_f32, nan=0.0, posinf=0.0, neginf=0.0)
        scaled = samples_f32 * 32768.0
        peak = float(np.max(np.abs(scaled)))
        if peak >= self.POST_SPEECH_GATE_PEAK:
            ceiling = self.POST_GAIN_HEADROOM / max(1.0, peak)
            desired = min(self.POST_GAIN_SPEECH_TARGET, ceiling)
            step = self._post_gain + 0.15 * (desired - self._post_gain)
            self._post_gain = max(self.POST_GAIN_MIN, min(self.POST_GAIN_MAX, ceiling, step))
        else:
            self._post_gain = max(
                self.POST_GAIN_MIN,
                self._post_gain + 0.04 * (self.POST_GAIN_IDLE_TARGET - self._post_gain),
            )
        return np.clip(scaled * self._post_gain, -32768.0, 32767.0).astype("<i2").tobytes()

    def process_pcm16_sync(self, pcm_bytes: bytes, *, model_name: str | None = None) -> bytes:
        if not pcm_bytes or len(pcm_bytes) % 2:
            return b""
        req_model = normalize_denoise_model(model_name or self._requested_model)
        block = np.frombuffer(pcm_bytes, dtype="<i2")
        if block.size == 0:
            return b""

        with self._lock:
            if self._closed:
                return pcm_bytes
            transitioned_on = not self._active
            if transitioned_on:
                self._active = True
                self._pre_gain = self.PRE_GAIN_INIT
                self._post_gain = self.POST_GAIN_INIT

            pre_f32 = self._apply_pre_gain_locked(block)
            if not self._ensure_loaded_locked(req_model):
                return np.clip(pre_f32 * 32768.0, -32768.0, 32767.0).astype("<i2").tobytes()

            if transitioned_on:
                try:
                    self._denoiser.reset()
                except Exception:  # noqa: BLE001
                    pass

            t0 = time.perf_counter()
            try:
                res = self._denoiser.run(pre_f32.tolist(), self.sample_rate)
                arr = np.asarray(res.samples, dtype=np.float32)
            except Exception as exc:  # noqa: BLE001
                self._errors += 1
                if self._errors <= 3 or self._errors % 100 == 0:
                    log.warning("Music denoiser frame failed (errors=%d): %s", self._errors, exc)
                return np.clip(pre_f32 * 32768.0, -32768.0, 32767.0).astype("<i2").tobytes()

            dt_ms = (time.perf_counter() - t0) * 1000.0
            self._frames += 1
            self._total_ms += dt_ms
            if dt_ms > self._max_ms:
                self._max_ms = dt_ms
            return self._apply_post_gain_locked(arr)

    async def process_pcm16(self, pcm_bytes: bytes, *, model_name: str | None = None) -> bytes:
        if not pcm_bytes or len(pcm_bytes) % 2:
            return b""
        if not self._use_executor:
            return self.process_pcm16_sync(pcm_bytes, model_name=model_name)
        if self._closed:
            return pcm_bytes
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="r1-denoise")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor,
            lambda: self.process_pcm16_sync(pcm_bytes, model_name=model_name),
        )

    def stats(self) -> dict[str, Any]:
        avg = (self._total_ms / self._frames) if self._frames else 0.0
        return {
            "active": self._active,
            "available": self._denoiser is not None,
            "model": self._loaded_model or self._requested_model,
            "frames": self._frames,
            "avg_ms": round(avg, 2),
            "max_ms": round(self._max_ms, 2),
            "errors": self._errors,
        }

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._active = False
            self._denoiser = None
        ex = self._executor
        self._executor = None
        if ex is not None:
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001
                pass
