"""Local-only audio processing. Models are supplied by the operator, never fetched."""
from __future__ import annotations

import io
import os
import threading
import time
import wave
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import numpy as np
import sherpa_onnx as onnx

from .denoiser import has_denoiser_model


@dataclass
class AsrResult:
    text: str
    raw_text: str
    emotion: str | None = None
    emotion_raw: str | None = None
    language: str | None = None
    event: str | None = None
    elapsed_ms: int = 0
    seg_sec: float = 0.0
    seg_rms: float = 0.0
    seg_peak: float = 0.0


def _is_valid_xasr_dir(path: Path) -> bool:
    return (
        (path / "encoder.int8.onnx").is_file()
        and (path / "decoder.onnx").is_file()
        and (path / "joiner.int8.onnx").is_file()
        and (path / "tokens.txt").is_file()
    )


def _resolve_xasr_dir(models_dir: Path | None = None) -> Path | None:
    candidates: list[Path] = []
    for env_name in ("R1_XASR_DIR", "VOICE_XASR_DIR"):
        env_dir = (os.getenv(env_name) or "").strip()
        if env_dir:
            candidates.append(Path(env_dir))
    base = models_dir if models_dir is not None else (Path(__file__).resolve().parent.parent / "models")
    candidates.append(base / "x-asr-480ms-int8")
    if base.is_dir():
        for match in sorted(base.glob("sherpa-onnx-x-asr-480ms-streaming-zipformer-transducer-zh-en-punct-int8-*")):
            if match.is_dir():
                candidates.append(match)
    for d in candidates:
        if _is_valid_xasr_dir(d):
            return d
    return None


class LocalXAsrEngine:
    """Thread-safe native streaming Zipformer2 Transducer (X-ASR zh-en 480ms int8).

    Uses sherpa-onnx OnlineRecognizer built-in endpoint detection — ZERO Silero VAD required.
    Caches at most 2 recognizer instances to bound memory when silence settings change.
    """

    def __init__(
        self,
        model_dir: Path | None = None,
        *,
        models_dir: Path | None = None,
        num_threads: int = 2,
    ) -> None:
        self._models_dir = models_dir
        self._explicit_dir = model_dir
        self.model_dir = model_dir if model_dir is not None else _resolve_xasr_dir(models_dir)
        self.num_threads = max(1, int(num_threads))
        self._lock = threading.Lock()
        self._recognizers: dict[float, onnx.OnlineRecognizer] = {}

    @property
    def available(self) -> bool:
        if self._explicit_dir is not None:
            self.model_dir = self._explicit_dir
            return _is_valid_xasr_dir(self._explicit_dir)
        if self.model_dir is not None and _is_valid_xasr_dir(self.model_dir):
            return True
        self.model_dir = _resolve_xasr_dir(self._models_dir)
        return self.model_dir is not None

    def get_recognizer(self, rule2_silence: float = 0.55) -> onnx.OnlineRecognizer:
        if not self.available or self.model_dir is None:
            raise FileNotFoundError("X-ASR 480ms int8 model directory not found")
        key = round(max(0.25, min(2.5, float(rule2_silence))), 2)
        rec = self._recognizers.get(key)
        if rec is not None:
            return rec
        with self._lock:
            rec = self._recognizers.get(key)
            if rec is None:
                rec = onnx.OnlineRecognizer.from_transducer(
                    tokens=str(self.model_dir / "tokens.txt"),
                    encoder=str(self.model_dir / "encoder.int8.onnx"),
                    decoder=str(self.model_dir / "decoder.onnx"),
                    joiner=str(self.model_dir / "joiner.int8.onnx"),
                    num_threads=self.num_threads,
                    sample_rate=16000,
                    feature_dim=80,
                    decoding_method="greedy_search",
                    enable_endpoint_detection=True,
                    rule1_min_trailing_silence=2.4,
                    rule2_min_trailing_silence=key,
                    rule3_min_utterance_length=15.0,
                    provider="cpu",
                )
                if len(self._recognizers) >= 2:
                    oldest = next(iter(self._recognizers))
                    self._recognizers.pop(oldest, None)
                self._recognizers[key] = rec
            return rec

    def transcribe(
        self,
        samples_f32: np.ndarray,
        sample_rate: int = 16000,
        hotwords: dict[str, str] | None = None,
    ) -> AsrResult:
        """One-shot convenience helper (simulator WAVs / fallback replay) using X-ASR weights."""
        t0 = time.perf_counter()
        seg_sec = float(samples_f32.size) / float(sample_rate) if samples_f32.size else 0.0
        seg_rms = float(np.sqrt(np.mean(samples_f32 * samples_f32))) if samples_f32.size else 0.0
        seg_peak = float(np.max(np.abs(samples_f32))) if samples_f32.size else 0.0

        rec = self.get_recognizer(0.55)
        stream = rec.create_stream()
        tail = np.zeros(int(sample_rate * 0.55), dtype=np.float32)
        stream.accept_waveform(sample_rate, np.concatenate([samples_f32, tail]).tolist())
        stream.input_finished()
        while rec.is_ready(stream):
            rec.decode_stream(stream)
        raw = (rec.get_result(stream) or "").strip()
        clean = raw
        if hotwords:
            for src, dst in hotwords.items():
                if src and dst:
                    clean = clean.replace(src, dst)
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return AsrResult(
            text=clean,
            raw_text=raw,
            emotion=None,
            emotion_raw="XASR_OK" if clean else "EMO_UNKNOWN",
            language="zh-en" if clean else None,
            event="SPEECH" if clean else "NOSPEECH",
            elapsed_ms=elapsed_ms,
            seg_sec=seg_sec,
            seg_rms=seg_rms,
            seg_peak=seg_peak,
        )


class XAsrStreamSession:
    """Thread-safe per-connection true streaming X-ASR session with built-in endpointing (NO Silero VAD).

    All stream mutations (feed_pcm16, flush, reset, reconfigure) are serialized via an internal RLock
    with a monotonic generation counter so concurrent resets can never race with worker threads.
    """

    MAX_UTT_SAMPLES = 16000 * 16

    def __init__(self, engine: LocalXAsrEngine, silence_s: float = 0.55) -> None:
        self.engine = engine
        self._lock = threading.RLock()
        self.generation = 0
        self.silence_s = round(max(0.25, min(2.5, float(silence_s))), 2)
        self._pending_silence_s: float | None = None
        self.rec = engine.get_recognizer(self.silence_s)
        self.stream = self.rec.create_stream()
        self._utt_buf: list[np.ndarray] = []
        self._utt_samples = 0
        self._received_samples = 0
        self.in_speech = False
        self.last_text = ""

    def reconfigure(self, silence_s: float) -> None:
        new_s = round(max(0.25, min(2.5, float(silence_s))), 2)
        with self._lock:
            if new_s == self.silence_s and self._pending_silence_s is None:
                return
            if self.in_speech or self._received_samples > 0:
                self._pending_silence_s = new_s
            else:
                self.silence_s = new_s
                self._pending_silence_s = None
                self.rec = self.engine.get_recognizer(new_s)
                self._reset_locked()

    def _apply_pending_reconfig_locked(self) -> None:
        if self._pending_silence_s is not None and self._pending_silence_s != self.silence_s:
            self.silence_s = self._pending_silence_s
            self._pending_silence_s = None
            self.rec = self.engine.get_recognizer(self.silence_s)

    def _reset_locked(self) -> None:
        self.generation += 1
        self._apply_pending_reconfig_locked()
        self.stream = self.rec.create_stream()
        self._utt_buf.clear()
        self._utt_samples = 0
        self._received_samples = 0
        self.in_speech = False
        self.last_text = ""

    def reset(self) -> None:
        with self._lock:
            self._reset_locked()

    @staticmethod
    def _trim_leading_silence(seg: np.ndarray, *, pad_samples: int = 4000) -> np.ndarray:
        """Trim dead digital silence ahead of speech onset while keeping full speech + 250ms lead-in."""
        if seg.size <= pad_samples:
            return seg
        win = 320  # 20ms
        first_active = 0
        for pos in range(0, seg.size - win + 1, win):
            chunk = seg[pos : pos + win]
            rms = float(np.sqrt(np.mean(chunk * chunk)))
            if rms >= 0.004:
                first_active = max(0, pos - pad_samples)
                break
        return seg[first_active:] if first_active > 0 else seg

    @staticmethod
    def _build_result(raw: str, seg_f32: np.ndarray, elapsed_ms: int, hotwords: dict[str, str] | None) -> AsrResult:
        clean = raw.strip()
        if hotwords:
            for src, dst in hotwords.items():
                if src and dst:
                    clean = clean.replace(src, dst)
        seg_sec = float(seg_f32.size) / 16000.0 if seg_f32.size else 0.0
        seg_rms = float(np.sqrt(np.mean(seg_f32 * seg_f32))) if seg_f32.size else 0.0
        seg_peak = float(np.max(np.abs(seg_f32))) if seg_f32.size else 0.0
        return AsrResult(
            text=clean,
            raw_text=raw.strip(),
            emotion=None,
            emotion_raw="XASR_OK" if clean else "EMO_UNKNOWN",
            language="zh-en" if clean else None,
            event="SPEECH" if clean else "NOSPEECH",
            elapsed_ms=elapsed_ms,
            seg_sec=seg_sec,
            seg_rms=seg_rms,
            seg_peak=seg_peak,
        )

    def feed_pcm16(self, raw_bytes: bytes, *, hotwords: dict[str, str] | None = None) -> dict:
        """Feed 16kHz mono Int16 PCM directly into X-ASR OnlineRecognizer (zero Silero VAD)."""
        events: dict = {
            "generation": self.generation,
            "rms": 0.0,
            "speech_started": False,
            "partial_text": "",
            "partial_changed": False,
            "final_items": [],
            "endpoint_mono": 0.0,
        }
        if not raw_bytes:
            return events
        even = len(raw_bytes) - (len(raw_bytes) % 2)
        if even <= 0:
            return events
        f32 = np.frombuffer(raw_bytes[:even], dtype="<i2").astype(np.float32) / 32768.0
        if f32.size == 0:
            return events

        raw_rms = float(np.sqrt(np.mean(f32 * f32)))
        events["rms"] = min(1.0, raw_rms * 3.8)

        with self._lock:
            gen_start = self.generation
            events["generation"] = gen_start

            # Keep full bounded PCM from utterance start so late first-token never chops speech onset
            self._utt_buf.append(f32)
            self._utt_samples += f32.size
            self._received_samples += f32.size
            while self._utt_samples > self.MAX_UTT_SAMPLES and len(self._utt_buf) > 1:
                dropped = self._utt_buf.pop(0)
                self._utt_samples -= dropped.size

            t0 = time.perf_counter()
            self.stream.accept_waveform(16000, f32.tolist())
            while self.rec.is_ready(self.stream):
                self.rec.decode_stream(self.stream)
            cur_text = (self.rec.get_result(self.stream) or "").strip()
            decode_ms = int((time.perf_counter() - t0) * 1000)

            if cur_text and not self.in_speech:
                self.in_speech = True
                events["speech_started"] = True

            if cur_text and cur_text != self.last_text:
                self.last_text = cur_text
                events["partial_text"] = cur_text
                events["partial_changed"] = True

            if self.rec.is_endpoint(self.stream):
                final_text = cur_text
                seg = self._trim_leading_silence(np.concatenate(self._utt_buf)) if self._utt_buf else f32
                self._apply_pending_reconfig_locked()
                self.stream = self.rec.create_stream()
                self._utt_buf.clear()
                self._utt_samples = 0
                self._received_samples = 0
                self.in_speech = False
                self.last_text = ""
                if final_text:
                    events["endpoint_mono"] = time.monotonic()
                    events["final_items"].append(
                        (self._build_result(final_text, seg, decode_ms, hotwords), seg)
                    )

        return events

    def flush(self, *, hotwords: dict[str, str] | None = None) -> list[tuple[AsrResult, np.ndarray]]:
        """Force-flush ALL buffered audio on manual stop / sleep, even if first token hasn't appeared yet."""
        with self._lock:
            if self._received_samples < 800:
                self._reset_locked()
                return []
            t0 = time.perf_counter()
            tail = np.zeros(int(16000 * 0.55), dtype=np.float32)
            self.stream.accept_waveform(16000, tail.tolist())
            self.stream.input_finished()
            while self.rec.is_ready(self.stream):
                self.rec.decode_stream(self.stream)
            final_text = (self.rec.get_result(self.stream) or "").strip()
            decode_ms = int((time.perf_counter() - t0) * 1000)
            seg = (
                self._trim_leading_silence(np.concatenate(self._utt_buf))
                if self._utt_buf
                else np.zeros(0, dtype=np.float32)
            )
            self._reset_locked()
            if final_text and seg.size >= 800:
                return [(self._build_result(final_text, seg, decode_ms, hotwords), seg)]
            return []


def samples(data, minimum=6400, maximum=480000):
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            n = wav.getnframes()
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000) or not minimum <= n <= maximum:
                raise ValueError()
            raw = wav.readframes(n)
            if len(raw) != n * 2:
                raise ValueError()
    except (EOFError, wave.Error) as exc:
        raise ValueError("Invalid PCM WAV") from exc
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768


def waveform(pcm):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", ""))
        wav.writeframes(pcm)
    return buf.getvalue()


class Models:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.members = {}
        self.kws_paths = {name: path / "kws" / (name + ".onnx") for name in ("encoder", "decoder", "joiner")}
        self.kws_paths.update(tokens=path / "kws/tokens.txt", keywords_file=path / "kws/keywords.txt")
        self.kws_ready = all(f.is_file() for f in self.kws_paths.values())
        self.asr_ready = all((path / f).is_file() for f in ("sensevoice/model.int8.onnx", "sensevoice/tokens.txt"))
        self.vad_ready = (path / "silero_vad.onnx").is_file()
        self.speaker_ready = (path / "speaker.onnx").is_file()
        self.denoiser_ready = has_denoiser_model(path)
        self.xasr = LocalXAsrEngine(models_dir=path, num_threads=2)

    @property
    def xasr_ready(self) -> bool:
        return self.xasr.available

    @cached_property
    def recognizer(self):
        return onnx.OfflineRecognizer.from_sense_voice(
            model=str(self.path / "sensevoice/model.int8.onnx"),
            tokens=str(self.path / "sensevoice/tokens.txt"), num_threads=2, use_itn=True,
            language="zh", provider="cpu")

    @cached_property
    def spotter(self):
        return onnx.KeywordSpotter(**{k: str(v) for k, v in self.kws_paths.items()},
                                   num_threads=2, keywords_threshold=.25, num_trailing_blanks=1)

    def keyword(self, audio):
        with self.lock:
            stream = self.spotter.create_stream()
            stream.accept_waveform(16000, np.concatenate((audio, np.zeros(16000, dtype=np.float32))))
            while self.spotter.is_ready(stream):
                self.spotter.decode_stream(stream)
                word = self.spotter.get_result(stream)
                if word:
                    return word
        return ""

    def vad(self, cfg):
        c = onnx.VadModelConfig()
        c.silero_vad.model = str(self.path / "silero_vad.onnx")
        c.silero_vad.threshold = cfg["vad_threshold"]
        c.silero_vad.min_silence_duration = cfg["vad_silence_s"]
        c.silero_vad.min_speech_duration = .22
        c.silero_vad.window_size = 512
        c.sample_rate = 16000
        c.num_threads = 1
        return onnx.VoiceActivityDetector(c, buffer_size_in_seconds=30)

    def transcribe(self, audio):
        with self.lock:
            stream = self.recognizer.create_stream()
            stream.accept_waveform(16000, audio)
            self.recognizer.decode_stream(stream)
            return stream.result.text.strip()

    @cached_property
    def extractor(self):
        cfg = onnx.SpeakerEmbeddingExtractorConfig(
            model=str(self.path / "speaker.onnx"), num_threads=2, debug=False, provider="cpu")
        if not cfg.validate():
            raise ValueError("Incompatible speaker model")
        return onnx.SpeakerEmbeddingExtractor(cfg)

    def embedding(self, audio):
        with self.lock:
            stream = self.extractor.create_stream()
            stream.accept_waveform(16000, audio)
            stream.input_finished()
            if not self.extractor.is_ready(stream):
                raise ValueError("Not enough speech")
            vec = np.asarray(self.extractor.compute(stream), dtype=np.float32)
            return vec / max(float(np.linalg.norm(vec)), 1e-8)

    def identify(self, vector, threshold):
        scores = [(float(vec @ vector), name) for name, vectors in self.members.items() for vec in vectors]
        score, name = max(scores, default=(0, None))
        return name if score >= threshold else None
