"""Local-only audio processing. Models are supplied by the operator, never fetched."""
import io
import threading
import wave
from functools import cached_property

import numpy as np
import sherpa_onnx as onnx

from .denoiser import has_denoiser_model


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
