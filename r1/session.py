"""Shared R1 and simulator protocol supporting dual engines: Traditional SSE and MOSS-Live-1.1."""
from __future__ import annotations

import asyncio
import json
import math
import re
import secrets
import time

import numpy as np
from aiohttp import ClientSession, ClientTimeout, WSMsgType

from .asr_link import DesktopAsr, DesktopStreamHandle
from .audio import AsrResult, XAsrStreamSession, samples
from .denoiser import DEFAULT_DENOISE_MODE, DEFAULT_DENOISE_MODEL, MusicSpeechDenoiser
from .moss_bridge import MossBridge, VALID_SCENARIOS
from .moss_client import DEFAULT_MOSS_API_BASE, DEFAULT_MOSS_VOICE_ID, DEFAULT_MOSS_WS_BASE
from .tts import pop_ready_clause, synthesize_edge_pcm, synthesize_openai_pcm
from .voice_guards import (
    check_echo_against_clauses,
    classify_barge_in_text,
    is_degenerate_transcript,
)

_VOLUME_ABS_RE = re.compile(r"音量(?:调到|设置为|调至)?\s*(100|\d{1,2})%?[。！]?")
_MUSIC_CMD_MAP = {
    "暂停音乐": "pause", "暂停播放": "pause", "暂停": "pause",
    "继续播放": "play", "继续音乐": "play", "恢复播放": "play",
    "下一首": "next", "切歌": "next",
    "上一首": "previous",
    "停止播放": "stop", "停止音乐": "stop",
}

VALID_ASR_BACKENDS = ("desktop-r2t2", "desktop-qwen3", "x-asr-cpu", "sensevoice-cpu")
DEFAULT_SPEAKING_GAIN = 3.2

_R2T2_INCOMPLETE_TAIL_RE = re.compile(
    r"(?:[，、：,;:\-—…]$|"
    r"(?:我说|我想|我要|就是|然后|但是|不过|因为|所以|如果|虽然|或者|还是|而且|并且|比如|"
    r"帮我|给我|请帮我|请问|那个|这个|就是说|我的意思是|把|让|叫|"
    r"放一首|换一首|播放|打开|关闭|查一下|搜一下|告诉我|能不能|可以帮我)$)"
)


def compute_r2t2_endpoint_ms(text: str, base_silence_s: float = 0.40) -> int:
    """Compute required model-native trailing silence (ms) for Confucius4-R2T2 endpointing.

    Follows Kaldi/Sherpa-ONNX audio-time trailing-blank rules combined with LiveKit/AssemblyAI
    semantic end-of-turn tiers (no hand-tuned RMS energy thresholds):
      - Incomplete syntactic/continuation tail (e.g. '那你没听到吗？我说' / trailing comma): >= 1440 ms
      - Terminal punctuation ('。！？.!?') with >= 2 content chars: >= 640 ms
      - Unpunctuated or single-char fragment: >= 960 ms
    """
    t = (text or "").strip()
    base_ms = max(400, int(round(float(base_silence_s or 0.40) * 1000)))
    if not t:
        return max(960, int(round(base_ms * 2.0)))
    if _R2T2_INCOMPLETE_TAIL_RE.search(t):
        return max(1440, int(round(base_ms * 2.5)))
    content_chars = re.sub(r"[\s，。！？；：、,.!?;:\-—…]+", "", t)
    if t[-1] in "。！？.!?" and len(content_chars) >= 2:
        return max(640, int(round(base_ms * 1.3)))
    return max(960, int(round(base_ms * 2.0)))


def normalize_speaking_gain(value, fallback: float = DEFAULT_SPEAKING_GAIN) -> float:
    if isinstance(value, bool):
        return fallback
    try:
        num = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(num):
        return fallback
    return max(1.5, min(5.0, num))


class Runtime:
    def __init__(
        self,
        models,
        tracks,
        chat_url="",
        model="",
        api_key="",
        online_tts=False,
        *,
        tts_url="",
        tts_model="",
        tts_voice="alloy",
        tts_key="",
        moss_key="",
        moss_ws_base=DEFAULT_MOSS_WS_BASE,
        moss_api_base=DEFAULT_MOSS_API_BASE,
        default_engine="traditional",
        desktop_asr: DesktopAsr | None = None,
        default_asr_backend: str = "desktop-r2t2",
    ):
        self.models = models
        self.tracks = tracks
        self.chat_url, self.model, self.api_key = chat_url, model, api_key
        self.online_tts = online_tts
        self.tts_url = tts_url
        self.tts_model = tts_model
        self.tts_voice = tts_voice
        self.tts_key = tts_key
        self.moss_key = (moss_key or "").strip()
        self.moss_ws_base = (moss_ws_base or DEFAULT_MOSS_WS_BASE).rstrip("/")
        self.moss_api_base = (moss_api_base or DEFAULT_MOSS_API_BASE).rstrip("/")
        self.desktop_asr = desktop_asr if desktop_asr is not None else DesktopAsr()
        self.device = None
        self.music_playing = False
        initial_engine = "moss-live" if (default_engine == "moss-live" and self.moss_key) else "traditional"
        initial_asr = default_asr_backend if default_asr_backend in VALID_ASR_BACKENDS else "desktop-r2t2"
        self.settings = {
            "engine": initial_engine,
            "asr_backend": initial_asr,
            "hotwords": {},
            "barge_in": True,
            "speaker_enabled": False,
            "speaker_threshold": 0.58,
            "vad_threshold": 0.5,
            "vad_silence_s": 0.55,
            "edge_voice": "zh-CN-XiaoxiaoNeural",
            "moss_voice_id": DEFAULT_MOSS_VOICE_ID,
            "moss_scenario_preset": "normal",
            "music_denoise": DEFAULT_DENOISE_MODE,
            "music_denoise_model": DEFAULT_DENOISE_MODEL,
            "r1_speaking_gain": DEFAULT_SPEAKING_GAIN,
        }

    @property
    def tts_ready(self) -> bool:
        return bool(self.online_tts or self.tts_url)

    @property
    def moss_ready(self) -> bool:
        return bool(self.moss_key)

    def effective_asr_status(self) -> dict:
        configured = str(self.settings.get("asr_backend") or "desktop-r2t2")
        if configured not in VALID_ASR_BACKENDS:
            configured = "desktop-r2t2"
        desktop = self.desktop_asr
        desktop_connected = bool(desktop and desktop.ready and desktop.ws is not None and not desktop.ws.closed)
        desktop_streaming = bool(desktop and desktop.streaming_available)
        desktop_model = str(getattr(desktop, "model_label", "") or "")
        desktop_quant = str(getattr(desktop, "quant", "") or "")
        xasr_ready = bool(getattr(self.models, "xasr_ready", False))
        sensevoice_ready = bool(getattr(self.models, "asr_ready", False))

        active = "none"
        degraded = False
        if configured == "desktop-r2t2":
            if desktop_streaming:
                active = "desktop-r2t2"
            elif xasr_ready:
                active = "x-asr-cpu"
                degraded = True
            elif desktop_connected:
                active = "desktop-qwen3"
                degraded = True
            elif sensevoice_ready:
                active = "sensevoice-cpu"
                degraded = True
            else:
                degraded = True
        elif configured == "desktop-qwen3":
            if desktop_connected:
                active = "desktop-qwen3"
            elif sensevoice_ready:
                active = "sensevoice-cpu"
                degraded = True
            elif xasr_ready:
                active = "x-asr-cpu"
                degraded = True
            else:
                degraded = True
        elif configured == "x-asr-cpu":
            if xasr_ready:
                active = "x-asr-cpu"
            elif sensevoice_ready:
                active = "sensevoice-cpu"
                degraded = True
            else:
                degraded = True
        elif configured == "sensevoice-cpu":
            if sensevoice_ready:
                active = "sensevoice-cpu"
            else:
                degraded = True

        if active == "desktop-r2t2":
            base_model = desktop_model or "Confucius4-R2T2"
            asr_model = (
                f"{base_model} ({desktop_quant})"
                if desktop_quant and desktop_quant.lower() not in base_model.lower()
                else base_model
            )
        elif active == "desktop-qwen3":
            base_model = desktop_model or "Desktop GPU ASR"
            asr_model = (
                f"{base_model} ({desktop_quant})"
                if desktop_quant and desktop_quant.lower() not in base_model.lower()
                else base_model
            )
        elif active == "x-asr-cpu":
            asr_model = "X-ASR 480ms (CPU)"
        elif active == "sensevoice-cpu":
            asr_model = "SenseVoice (CPU)"
        else:
            asr_model = "未配置"

        return {
            "configured": configured,
            "active": active,
            "desktop_connected": desktop_connected,
            "desktop_streaming": desktop_streaming,
            "desktop_model": desktop_model,
            "desktop_quant": desktop_quant,
            "xasr_ready": xasr_ready,
            "sensevoice_ready": sensevoice_ready,
            "degraded": degraded,
            "asr_ready": active != "none",
            "asr_model": asr_model,
        }

    async def speak(self, text: str) -> bytes:
        snippet = (text or "")[:500]
        if self.tts_url:
            async with asyncio.timeout(30):
                return await synthesize_openai_pcm(
                    snippet,
                    self.tts_url,
                    self.tts_model,
                    self.tts_voice,
                    api_key=self.tts_key,
                )
        if not self.online_tts:
            raise ValueError("TTS disabled")
        async with asyncio.timeout(30):
            return await synthesize_edge_pcm(snippet, voice=self.settings["edge_voice"])

    async def reply(self, messages) -> str:
        chunks = []
        async for delta in self.stream_reply(messages):
            chunks.append(delta)
        return "".join(chunks).strip()[:1000]

    async def stream_reply(self, messages):
        if not self.chat_url:
            yield "本地回声：" + messages[-1]["content"]
            return
        headers = {"Authorization": "Bearer " + self.api_key} if self.api_key else {}
        payload = {"model": self.model, "messages": messages, "max_tokens": 320, "stream": True}
        async with ClientSession(timeout=ClientTimeout(total=45), trust_env=False) as client:
            async with client.post(self.chat_url, headers=headers, json=payload, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError("Chat service unavailable")
                ctype = (response.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in ctype:
                    emitted = 0
                    async for raw_line in response.content:
                        line = raw_line.decode("utf-8", errors="ignore").strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            obj = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        choices = obj.get("choices") or []
                        if not choices:
                            continue
                        delta = (choices[0].get("delta") or {}).get("content")
                        if isinstance(delta, str) and delta:
                            remaining = 1000 - emitted
                            if remaining <= 0:
                                break
                            piece = delta[:remaining]
                            emitted += len(piece)
                            yield piece
                    if emitted == 0:
                        raise ValueError("Empty reply")
                    return
                body = await response.json()
                answer = body["choices"][0]["message"]["content"]
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError("Empty reply")
                yield answer.strip()[:1000]


class Session:
    def __init__(self, ws, runtime, browser=False):
        self.ws = ws
        self.rt = runtime
        self.browser = browser
        self.task = self.vad = self.play_id = None
        self.until = 0.0
        self.messages = []
        self.mic_mode = ""
        self.array_gain = 4.0
        self._last_tts_end_mono = 0.0
        self.last_playback_end_mono = 0.0
        self.capture_epoch = 0
        self._mic_accept = True
        self._spoken_clauses_history: list[str] = []
        self.bg_tasks: set[asyncio.Task] = set()
        self._final_seg_queue: list[tuple] = []
        self._final_seg_worker: asyncio.Task | None = None

        # No-VAD streaming ASR state (Desktop R2T2 / NAS CPU X-ASR)
        self.xasr_session: XAsrStreamSession | None = None
        self._xasr_lock = asyncio.Lock()
        self._xasr_barge_fired = False
        self._xasr_overlapped_playback = False
        self._utterance_backend = ""
        self._r2t2_handle: DesktopStreamHandle | None = None
        self._r2t2_opening = False
        self._r2t2_epoch = 0
        self._r2t2_pcm_pending = bytearray()
        self._r2t2_next_utt_pcm = bytearray()
        self._r2t2_preroll: list[np.ndarray] = []
        self._r2t2_preroll_samples = 0
        self._r2t2_utt_buf: list[np.ndarray] = []
        self._r2t2_utt_samples = 0
        self._r2t2_open_mono = 0.0
        self._r2t2_last_text = ""
        self._r2t2_last_change_mono = 0.0
        self._r2t2_last_delta_mono = 0.0
        self._r2t2_trailing_silent_ms = 0
        self._r2t2_endpoint_ms = 0
        self._r2t2_barge_fired = False
        self._r2t2_overlapped_playback = False
        self._r2t2_finishing = False
        self._r2t2_finalize_task: asyncio.Task | None = None
        self._last_stream_awake_mono = 0.0
        self.last_asr_engine = ""

        self.denoiser = (
            None
            if browser
            else MusicSpeechDenoiser(
                models_dir=getattr(getattr(runtime, "models", None), "path", None),
                model_name=runtime.settings.get("music_denoise_model", DEFAULT_DENOISE_MODEL),
            )
        )
        self._superseded = False
        self._sleep_pending = False
        self._moss_boot_failed = False
        self.engine = "traditional" if browser else self._desired_device_engine()
        self.moss: MossBridge | None = None
        self._moss_session_id: str = ""
        self._moss_session_ts: float = 0.0

    def _track_bg(self, task: asyncio.Task) -> asyncio.Task:
        self.bg_tasks.add(task)
        task.add_done_callback(self.bg_tasks.discard)
        return task

    def _desired_device_engine(self) -> str:
        want = self.rt.settings.get("engine", "traditional")
        return "moss-live" if (want == "moss-live" and self.rt.moss_ready) else "traditional"

    async def emit(self, kind, **data):
        if not self.browser:
            if kind == "music.play":
                self.rt.music_playing = True
            elif kind == "music.control":
                act = data.get("action")
                if act in ("pause", "stop"):
                    self.rt.music_playing = False
                elif act in ("play", "next", "previous"):
                    self.rt.music_playing = True
        await self.ws.send_json({"type": kind, **data})

    async def close_moss(self, reason: str = "close") -> dict:
        m = self.moss
        if m is None:
            return {}
        self.moss = None
        if m.session_id:
            self._moss_session_id = m.session_id
            self._moss_session_ts = time.monotonic()
        return await m.close(reason=reason)

    async def apply_engine(self, engine: str) -> None:
        """Hot-switch a connected physical R1 between Traditional and MOSS Live."""
        if self.browser:
            return
        self.capture_epoch += 1
        self._final_seg_queue.clear()
        self.reset_streaming_asr()
        want_moss = (engine == "moss-live" and self.rt.moss_ready)
        self.engine = "moss-live" if want_moss else "traditional"
        if not self.ws.closed:
            await self.emit("duplex", enabled=want_moss)
        if not want_moss:
            await self.close_moss(reason="engine_switched_traditional")
            if not self.ws.closed:
                await self.emit("speech.cancel")
        else:
            self._moss_boot_failed = False
            await self.cancel(reason="engine_switched_moss")
            if self.until > time.monotonic():
                self._start_device_moss()

    def _start_device_moss(self) -> None:
        if self.browser or not self.rt.moss_ready:
            return
        alive = (
            self.moss is not None
            and (self.moss.starting or (self.moss.started and self.moss.client and self.moss.client.connected))
        )
        if alive:
            return
        resume_id = self._moss_session_id if (time.monotonic() - self._moss_session_ts) < 1800 else None
        bridge = MossBridge(self, self.rt, resume_session_id=resume_id)
        self.moss = bridge

        async def _boot(b: MossBridge):
            try:
                info = await b.start()
                if self.moss is not b:
                    await b.close(reason="stale_boot")
                    return
                if info.get("session_id"):
                    self._moss_session_id = str(info["session_id"])
                    self._moss_session_ts = time.monotonic()
            except Exception:
                if self.moss is b:
                    self.moss = None
                    self._moss_boot_failed = True
                    self.until = 0
                    if not self.ws.closed:
                        await self.emit("error")

        self._track_bg(asyncio.create_task(_boot(bridge)))

    def _has_inflight_turn(self) -> bool:
        try:
            cur_task = asyncio.current_task()
        except RuntimeError:
            cur_task = None
        if self.task is not None and not self.task.done() and self.task is not cur_task:
            return True
        if self.play_id is not None:
            return True
        if self.moss is not None and self.moss.has_inflight_activity():
            return True
        if self._final_seg_queue:
            return True
        if self._r2t2_finishing:
            return True
        fin_task = self._r2t2_finalize_task
        if fin_task is not None and not fin_task.done() and fin_task is not cur_task:
            return True
        seg_worker = self._final_seg_worker
        if seg_worker is not None and not seg_worker.done() and seg_worker is not cur_task:
            return True
        return False

    def _finish_deferred_sleep(self) -> None:
        if not self._sleep_pending or self._has_inflight_turn():
            return
        self._sleep_pending = False
        self._mic_accept = False
        self.capture_epoch += 1
        self.until = 0.0
        self.vad = None
        self.reset_streaming_asr()
        if self.denoiser is not None:
            self.denoiser.reset()
        self.array_gain = 2.0 if getattr(self.rt, "music_playing", False) else 4.0
        if self.moss is not None and not self.browser:
            self._track_bg(asyncio.create_task(self.close_moss(reason="sleep")))

    async def _cancel_output(self, reason: str = "") -> None:
        if self.task:
            task = self.task
            self.task = None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self.moss is not None and self.moss.started:
            await self.moss.interrupt(reason=reason or "interrupted")
        if self.play_id:
            self.last_playback_end_mono = time.monotonic()
            if not self.ws.closed:
                extra = {"reason": reason} if reason else {}
                await self.emit("speech.cancel", **extra)
        self.play_id = None

    async def cancel(self, reason: str = ""):
        if reason != "barge_in":
            self.capture_epoch += 1
            self._final_seg_queue.clear()
            self.reset_streaming_asr()
            self.vad = None
        await self._cancel_output(reason=reason)

    async def _stream_audio_clauses(self, turn_id: str, clauses_q: asyncio.Queue):
        started = False
        while True:
            clause = await clauses_q.get()
            if clause is None:
                break
            pcm = await self.rt.speak(clause)
            if not pcm:
                continue
            self._spoken_clauses_history.append(clause)
            if len(self._spoken_clauses_history) > 12:
                del self._spoken_clauses_history[:-12]
            if not started:
                self.play_id = turn_id
                await self.emit("speech.start", play_id=turn_id)
                started = True
            for offset in range(0, len(pcm), 8192):
                await self.ws.send_bytes(pcm[offset:offset + 8192])
                await asyncio.sleep(0)
        if started:
            await self.emit("speech.stream_done", play_id=turn_id)
        return started

    async def _transcribe_oneshot(self, audio: np.ndarray) -> tuple[str, str]:
        models = self.rt.models
        backend = str(self.rt.settings.get("asr_backend") or "desktop-r2t2")
        hotwords = self.rt.settings.get("hotwords") or {}
        if backend in ("desktop-r2t2", "desktop-qwen3") and self.rt.desktop_asr.available:
            res = await self.rt.desktop_asr.transcribe(audio, hotwords=hotwords)
            if res is not None:
                return res.text, backend
        if backend in ("desktop-r2t2", "x-asr-cpu") and getattr(models, "xasr_ready", False):
            res = await asyncio.to_thread(models.xasr.transcribe, audio, 16000, hotwords)
            return res.text, "x-asr-cpu"
        if models.asr_ready:
            text = await asyncio.to_thread(models.transcribe, audio)
            if hotwords and text:
                for src, dst in hotwords.items():
                    if src and dst:
                        text = text.replace(src, dst)
            return text, "sensevoice-cpu"
        return "", ""

    async def recognize(self, audio):
        models = self.rt.models
        has_any_asr = bool(
            models.asr_ready
            or getattr(models, "xasr_ready", False)
            or self.rt.desktop_asr.available
        )
        if not has_any_asr:
            await self.emit("error", message="未配置语音识别引擎，可直接输入文字。")
            return
        start = time.monotonic()
        text, eng = await self._transcribe_oneshot(audio)
        if eng:
            self.last_asr_engine = eng
        if not text:
            await self.emit("input.ignored")
            if not self.browser:
                await self.emit("music.duck", duck=False)
        elif self.browser:
            name = None
            if self.rt.settings["speaker_enabled"] and models.members:
                vector = await asyncio.to_thread(models.embedding, audio)
                name = models.identify(vector, self.rt.settings["speaker_threshold"])
            await self.emit("draft", text=text, speaker=name, asr_ms=round((time.monotonic() - start) * 1000))
        else:
            await self.respond(text[:500])

    async def respond(self, text):
        turn_id = secrets.token_hex(8)
        if self.browser:
            await self.emit("input.finalized", text=text)

        stripped = text.strip().rstrip("。！!？?")
        volume = _VOLUME_ABS_RE.fullmatch(text)
        music_act = _MUSIC_CMD_MAP.get(stripped) if not self.browser else None

        if volume:
            await self.emit("volume", mode="absolute", value=int(volume[1]))
            answer = "音量已设为百分之" + volume[1] + "。"
            if self.browser:
                await self.emit("assistant.done", turn_id=turn_id, text=answer)
            if self.rt.tts_ready:
                q: asyncio.Queue = asyncio.Queue()
                await q.put(answer)
                await q.put(None)
                if not await self._stream_audio_clauses(turn_id, q):
                    raise ValueError("No audio")
            elif not self.browser:
                await self.emit("voice.exit")
            return

        if music_act and self.rt.tracks:
            await self.emit("music.control", action=music_act)
            labels = {"pause": "已暂停播放。", "play": "已继续播放。", "next": "已切到下一首。",
                      "previous": "已切到上一首。", "stop": "已停止播放。"}
            answer = labels[music_act]
            if self.rt.tts_ready:
                q = asyncio.Queue()
                await q.put(answer)
                await q.put(None)
                await self._stream_audio_clauses(turn_id, q)
            else:
                await self.emit("voice.exit")
            return

        prompt = {"role": "user", "content": text}
        history = self.messages[-10:] + [prompt]
        tts_enabled = self.rt.tts_ready
        clauses_q: asyncio.Queue = asyncio.Queue()
        synth_task = asyncio.create_task(self._stream_audio_clauses(turn_id, clauses_q)) if tts_enabled else None

        parts: list[str] = []
        tts_buf = ""
        try:
            async for delta in self.rt.stream_reply(history):
                parts.append(delta)
                if self.browser and self.rt.chat_url:
                    await self.emit("assistant.delta", turn_id=turn_id, delta=delta)
                if synth_task is not None:
                    tts_buf += delta
                    while True:
                        clause, tts_buf = pop_ready_clause(tts_buf)
                        if not clause:
                            break
                        await clauses_q.put(clause)
            answer = "".join(parts).strip()[:1000]
            if not answer:
                raise ValueError("Empty reply")
            self.messages = self.messages[-10:] + [prompt, {"role": "assistant", "content": answer}]
            if self.browser:
                await self.emit("assistant.done", turn_id=turn_id, text=answer)
            if synth_task is not None:
                tail_clause, _ = pop_ready_clause(tts_buf, force=True)
                if tail_clause:
                    await clauses_q.put(tail_clause)
                await clauses_q.put(None)
                started = await synth_task
                if not started:
                    raise ValueError("No audio")
            elif not self.browser:
                await self.emit("voice.exit")
        except BaseException:
            if synth_task is not None and not synth_task.done():
                synth_task.cancel()
                await asyncio.gather(synth_task, return_exceptions=True)
            raise

    async def run_turn(self, fn, arg):
        try:
            await fn(arg)
        except Exception:
            self.play_id = None
            if not self.ws.closed:
                await self.emit("error", message="请求失败，请检查模型、接口或语音合成配置。")
        finally:
            if self.browser and not self.ws.closed:
                await self.emit("turn.idle")
            if not self.browser and not self.play_id:
                if self._sleep_pending:
                    self._finish_deferred_sleep()
                elif self.until:
                    self.until = time.monotonic() + 13
                    self.vad = None

    def busy(self):
        return self.play_id is not None or (self.task is not None and not self.task.done())

    def _is_playback_active(self) -> bool:
        if self.play_id:
            return True
        moss = getattr(self, "moss", None)
        if moss is not None and (
            getattr(moss, "_active_audio_started", False) or getattr(moss, "_draining_play_id", "")
        ):
            return True
        return False

    def _user_in_speech(self) -> bool:
        vad_obj = self.vad
        if vad_obj is not None:
            if getattr(vad_obj, "in_speech", False) is True:
                return True
            checker = getattr(vad_obj, "is_speech_detected", None)
            if callable(checker):
                try:
                    if checker() is True:
                        return True
                except Exception:
                    pass
        if self.xasr_session is not None and getattr(self.xasr_session, "in_speech", False):
            return True
        if self._r2t2_last_text or self._r2t2_finishing:
            return True
        if self._r2t2_finalize_task is not None and not self._r2t2_finalize_task.done():
            return True
        return False

    def _assistant_playing_audio(self) -> bool:
        if self._is_playback_active():
            return True
        tts_end = float(getattr(self, "_last_tts_end_mono", 0.0) or 0.0)
        return tts_end > 0.0 and (time.monotonic() - tts_end) < 0.28

    # ── No-VAD Streaming ASR Pipeline (Desktop R2T2 / NAS CPU X-ASR) ─────────

    def _active_streaming_mode(self) -> str:
        """Return 'desktop-r2t2' or 'x-asr-cpu' when true no-VAD streaming ASR is active, else ''.

        Pins an active in-progress utterance to its chosen backend so desktop disconnect/reconnect
        mid-sentence never silently splits or drops the utterance.
        """
        pinned = self._utterance_backend
        if pinned in ("desktop-r2t2", "x-asr-cpu"):
            return pinned
        backend = str(self.rt.settings.get("asr_backend") or "desktop-r2t2")
        xasr_ok = bool(getattr(self.rt.models, "xasr_ready", False))
        if backend == "desktop-r2t2":
            if self.rt.desktop_asr.streaming_available:
                return "desktop-r2t2"
            return "x-asr-cpu" if xasr_ok else ""
        if backend == "x-asr-cpu":
            return "x-asr-cpu" if xasr_ok else ""
        return ""

    def _build_r2t2_context(self) -> str:
        # Empty by default so R2T2 never echoes static prompt words during low-volume onset.
        # Only pass user-configured custom hotword targets when explicitly configured.
        terms: list[str] = []
        for dst in (self.rt.settings.get("hotwords") or {}).values():
            s = str(dst or "").strip()
            if s and s not in terms:
                terms.append(s)
        return ", ".join(terms[:16])

    def _maybe_extend_stream_awake(self) -> None:
        """Keep physical R1 listening window alive while user is actively speaking in streaming mode."""
        if self.browser or not self._mic_accept or self.until <= 0.0 or self.ws.closed:
            return
        now = time.monotonic()
        if (now - self._last_stream_awake_mono) < 4.0:
            return
        self._last_stream_awake_mono = now
        self.until = max(self.until, now + 30.0)

        async def _send_awake() -> None:
            if not self.ws.closed and self._mic_accept:
                try:
                    await self.emit("awake")
                except Exception:
                    pass

        try:
            self._track_bg(asyncio.create_task(_send_awake()))
        except RuntimeError:
            pass

    def reset_streaming_asr(self) -> None:
        """Reset any active no-VAD streaming ASR state (X-ASR / Desktop R2T2) and cancel stale finalize."""
        if self.xasr_session is not None:
            self.xasr_session.reset()
        self._xasr_barge_fired = False
        self._xasr_overlapped_playback = False
        self._utterance_backend = ""
        fin_task = self._r2t2_finalize_task
        self._r2t2_finalize_task = None
        if fin_task is not None and not fin_task.done():
            fin_task.cancel()
        handle = self._r2t2_handle
        self._r2t2_handle = None
        self._r2t2_opening = False
        self._r2t2_pcm_pending.clear()
        self._r2t2_next_utt_pcm.clear()
        self._r2t2_preroll.clear()
        self._r2t2_preroll_samples = 0
        self._r2t2_utt_buf.clear()
        self._r2t2_utt_samples = 0
        self._r2t2_open_mono = 0.0
        self._r2t2_last_text = ""
        self._r2t2_last_change_mono = 0.0
        self._r2t2_last_delta_mono = 0.0
        self._r2t2_trailing_silent_ms = 0
        self._r2t2_endpoint_ms = 0
        self._r2t2_barge_fired = False
        self._r2t2_overlapped_playback = False
        self._r2t2_finishing = False
        if handle is not None:
            try:
                self._track_bg(asyncio.create_task(handle.cancel()))
            except RuntimeError:
                pass

    def flush_streaming_asr_sync(self) -> bool:
        """Flush active streaming ASR on sleep; returns True if an utterance flush was scheduled."""
        scheduled = False
        hotwords = self.rt.settings.get("hotwords") or {}
        cur_epoch = self.capture_epoch
        if self.xasr_session is not None and getattr(self.xasr_session, "_received_samples", 0) >= 800:
            overlapped = bool(self._xasr_overlapped_playback)
            self._xasr_overlapped_playback = False
            self._utterance_backend = ""
            items = self.xasr_session.flush(hotwords=hotwords)
            now = time.monotonic()
            for res, seg in items:
                self._enqueue_final_segment(
                    seg,
                    vad_stop_mono=now,
                    prebuilt_asr=res,
                    prebuilt_engine="x-asr-cpu",
                    capture_epoch=cur_epoch,
                    overlapped_playback=overlapped,
                )
                scheduled = True
        if self._r2t2_finishing:
            return True
        if self._r2t2_handle is not None and self._r2t2_last_text:
            self._schedule_r2t2_finalize(time.monotonic())
            scheduled = True
        elif self._r2t2_handle is not None:
            self.reset_streaming_asr()
        return scheduled

    def _schedule_r2t2_finalize(self, stop_mono: float) -> None:
        if self._r2t2_finishing:
            return
        task = asyncio.create_task(self._finalize_r2t2_stream(stop_mono))
        self._r2t2_finalize_task = task
        self._track_bg(task)

    async def _maybe_streaming_barge_in(self, text: str, *, fired_attr: str) -> None:
        if (
            getattr(self, fired_attr, False)
            or not self.rt.settings.get("barge_in", True)
            or not self._is_playback_active()
            or not text
        ):
            return
        spoken = list(self._spoken_clauses_history[-6:])
        verdict = classify_barge_in_text(text, spoken, min_words=3)
        if verdict["action"] in ("stop", "interrupt"):
            setattr(self, fired_attr, True)
            await self.cancel(reason="barge_in")

    async def _on_r2t2_delta(self, data: dict) -> None:
        if self._r2t2_finishing or self._r2t2_handle is None:
            return
        text = str(data.get("text") or "").strip()
        trailing_ms = max(0, int(data.get("trailing_silent_ms") or 0))
        now = time.monotonic()
        self._r2t2_last_delta_mono = now
        if not text:
            self._r2t2_trailing_silent_ms = 0
            return
        if not self._r2t2_last_text:
            self._utterance_backend = "desktop-r2t2"
        if text != self._r2t2_last_text:
            prev_content = re.sub(r"[\s，。！？；：、,.!?;:\-—…]+", "", self._r2t2_last_text)
            cur_content = re.sub(r"[\s，。！？；：、,.!?;:\-—…]+", "", text)
            self._r2t2_last_text = text
            if cur_content != prev_content:
                self._r2t2_last_change_mono = now
                self._maybe_extend_stream_awake()
            await self._maybe_streaming_barge_in(text, fired_attr="_r2t2_barge_fired")
        # Evaluate model-native audio-time trailing silence combined with semantic completeness
        self._r2t2_trailing_silent_ms = trailing_ms
        base_sil = float(self.rt.settings.get("vad_silence_s", 0.40) or 0.40)
        need_ms = compute_r2t2_endpoint_ms(self._r2t2_last_text, base_sil)
        if trailing_ms >= need_ms:
            self._r2t2_endpoint_ms = trailing_ms
            self._schedule_r2t2_finalize(now)

    async def _failover_r2t2_to_local(self, reason: str, *, playback_active: bool = False) -> None:
        """Fail over an active R2T2 utterance to local CPU X-ASR/SenseVoice without losing PCM."""
        if self._r2t2_finishing:
            return
        handle = self._r2t2_handle
        if handle is None:
            return
        self._r2t2_handle = None
        self._r2t2_opening = False
        utt_epoch = self._r2t2_epoch
        overlapped = bool(self._r2t2_overlapped_playback)
        seg = np.concatenate(self._r2t2_utt_buf) if self._r2t2_utt_buf else np.zeros(0, dtype=np.float32)
        self._r2t2_utt_buf.clear()
        self._r2t2_utt_samples = 0
        self._r2t2_pcm_pending.clear()
        self._r2t2_last_text = ""
        self._r2t2_last_change_mono = 0.0
        self._r2t2_last_delta_mono = 0.0
        self._r2t2_trailing_silent_ms = 0
        self._r2t2_endpoint_ms = 0
        self._r2t2_open_mono = 0.0
        self._r2t2_barge_fired = False
        self._r2t2_overlapped_playback = False
        try:
            await handle.cancel()
        except Exception:
            pass
        if seg.size < 800:
            self._utterance_backend = ""
            return
        if getattr(self.rt.models, "xasr_ready", False):
            self._utterance_backend = "x-asr-cpu"
            self._xasr_overlapped_playback = overlapped
            raw_i16 = np.clip(seg * 32768.0, -32768, 32767).astype("<i2").tobytes()
            await self._handle_xasr_stream_pcm(raw_i16, playback_active=playback_active)
        else:
            self._utterance_backend = ""
            self._enqueue_final_segment(
                seg,
                vad_stop_mono=time.monotonic(),
                capture_epoch=utt_epoch,
                overlapped_playback=overlapped,
            )

    async def _finalize_r2t2_stream(self, stop_mono: float) -> None:
        if self._r2t2_finishing:
            return
        handle = self._r2t2_handle
        if handle is None:
            return
        self._r2t2_finishing = True
        self._r2t2_handle = None
        self._r2t2_opening = False
        utt_epoch = self._r2t2_epoch
        overlapped = self._r2t2_overlapped_playback
        pending_tail = bytes(self._r2t2_pcm_pending)
        self._r2t2_pcm_pending.clear()
        seg = np.concatenate(self._r2t2_utt_buf) if self._r2t2_utt_buf else np.zeros(0, dtype=np.float32)
        self._r2t2_utt_buf.clear()
        self._r2t2_utt_samples = 0
        self._r2t2_preroll.clear()
        self._r2t2_preroll_samples = 0
        self._r2t2_last_text = ""
        self._r2t2_last_change_mono = 0.0
        self._r2t2_last_delta_mono = 0.0
        self._r2t2_trailing_silent_ms = 0
        self._r2t2_endpoint_ms = 0
        self._r2t2_open_mono = 0.0
        self._r2t2_barge_fired = False
        self._r2t2_overlapped_playback = False
        replay_next = b""
        try:
            if pending_tail and not handle.failed:
                await handle.feed_pcm16(pending_tail)
            fin = await handle.finish(timeout=2.0)

            # Drop stale result if a new wake/reset/sleep bumped capture_epoch while awaiting finish
            if utt_epoch != self.capture_epoch:
                return
            if seg.size < 800:
                return

            hotwords = self.rt.settings.get("hotwords") or {}
            if fin is not None and fin.get("ok") is True:
                # Explicit valid final from GPU: respect empty string (e.g. context echo / silence)
                raw_text = str(fin.get("text") or "").strip()
                if not raw_text:
                    return
                asr_ms = int(fin.get("asr_ms") or 0)
                clean = raw_text
                for src, dst in hotwords.items():
                    if src and dst:
                        clean = clean.replace(src, dst)
                res = AsrResult(
                    text=clean,
                    raw_text=raw_text,
                    emotion=None,
                    emotion_raw="R2T2_OK",
                    language="zh-en",
                    event="SPEECH",
                    elapsed_ms=asr_ms,
                    seg_sec=float(seg.size) / 16000.0,
                    seg_rms=float(np.sqrt(np.mean(seg * seg))),
                    seg_peak=float(np.max(np.abs(seg))),
                )
                self._enqueue_final_segment(
                    seg,
                    vad_stop_mono=stop_mono,
                    prebuilt_asr=res,
                    prebuilt_engine="desktop-r2t2",
                    capture_epoch=utt_epoch,
                    overlapped_playback=overlapped,
                )
            else:
                # Transport failure / timeout: fallback to local CPU ASR using captured PCM
                fallback_res: AsrResult | None = None
                fallback_eng = "sensevoice-cpu"
                if getattr(self.rt.models, "xasr_ready", False):
                    fallback_res = await asyncio.to_thread(self.rt.models.xasr.transcribe, seg, 16000, hotwords)
                    fallback_eng = "x-asr-cpu"
                elif self.rt.models.asr_ready:
                    t0 = time.perf_counter()
                    raw = await asyncio.to_thread(self.rt.models.transcribe, seg)
                    clean = raw
                    for src, dst in hotwords.items():
                        if src and dst:
                            clean = clean.replace(src, dst)
                    fallback_res = AsrResult(
                        text=clean,
                        raw_text=raw,
                        emotion=None,
                        emotion_raw="SV_OK" if clean else "EMO_UNKNOWN",
                        language="zh",
                        event="SPEECH" if clean else "NOSPEECH",
                        elapsed_ms=int((time.perf_counter() - t0) * 1000),
                        seg_sec=float(seg.size) / 16000.0,
                        seg_rms=float(np.sqrt(np.mean(seg * seg))),
                        seg_peak=float(np.max(np.abs(seg))),
                    )
                if utt_epoch != self.capture_epoch:
                    return
                if fallback_res is not None and fallback_res.text:
                    self._enqueue_final_segment(
                        seg,
                        vad_stop_mono=stop_mono,
                        prebuilt_asr=fallback_res,
                        prebuilt_engine=fallback_eng,
                        capture_epoch=utt_epoch,
                        overlapped_playback=overlapped,
                    )
        except asyncio.CancelledError:
            await handle.cancel()
            raise
        finally:
            self._r2t2_finishing = False
            if self._r2t2_finalize_task is asyncio.current_task():
                self._r2t2_finalize_task = None
            if self._utterance_backend == "desktop-r2t2":
                self._utterance_backend = ""
            if self._r2t2_next_utt_pcm:
                if utt_epoch == self.capture_epoch and self._mic_accept and (self.until > 0.0 or self._is_playback_active()):
                    replay_next = bytes(self._r2t2_next_utt_pcm)
                self._r2t2_next_utt_pcm.clear()
            if self._sleep_pending:
                self._finish_deferred_sleep()
        if replay_next:
            await self._route_streaming_pcm(replay_next)

    async def _route_streaming_pcm(self, pcm_bytes: bytes) -> None:
        stream_mode = self._active_streaming_mode()
        playback_active = self._is_playback_active()
        if stream_mode == "desktop-r2t2":
            await self._handle_r2t2_stream_pcm(pcm_bytes, playback_active=playback_active)
        elif stream_mode == "x-asr-cpu":
            await self._handle_xasr_stream_pcm(pcm_bytes, playback_active=playback_active)

    async def _handle_r2t2_stream_pcm(self, raw_bytes: bytes, *, playback_active: bool) -> None:
        if not raw_bytes:
            return
        even = len(raw_bytes) - (len(raw_bytes) % 2)
        if even <= 0:
            return
        pcm_slice = raw_bytes[:even]
        f32 = np.frombuffer(pcm_slice, dtype="<i2").astype(np.float32) / 32768.0
        now = time.monotonic()

        if self._r2t2_finishing:
            # Buffer next-utterance audio during finish instead of dropping onset syllables (capped at 4s)
            if len(self._r2t2_next_utt_pcm) + len(pcm_slice) <= 16000 * 2 * 4:
                self._r2t2_next_utt_pcm.extend(pcm_slice)
            return

        # Continuous no-VAD streaming (matches official Confucius4-R2T2 & X-ASR architecture):
        # Never block stream opening with hand-tuned RMS gates; R2T2 emits wait ('|') with zero
        # hallucination during silence and triggers endpointing via model-native trailing_silent_ms.
        if self._r2t2_handle is None:
            self._r2t2_preroll.append(f32)
            self._r2t2_preroll_samples += f32.size
            while self._r2t2_preroll_samples > 16000 * 2 and len(self._r2t2_preroll) > 1:
                dropped = self._r2t2_preroll.pop(0)
                self._r2t2_preroll_samples -= dropped.size
            if self._r2t2_opening:
                return
            self._r2t2_opening = True
            open_epoch = self.capture_epoch
            try:
                handle = await self.rt.desktop_asr.start_stream(
                    context=self._build_r2t2_context(),
                    language="",
                    chunk_ms=160,
                    lookahead_ms=160,
                    unfixed_token_num=1,
                    on_delta=self._on_r2t2_delta,
                    on_error=lambda reason: self._failover_r2t2_to_local(
                        reason, playback_active=self._is_playback_active()
                    ),
                )
            finally:
                self._r2t2_opening = False
            if open_epoch != self.capture_epoch or not self._mic_accept or self._r2t2_finishing:
                if handle is not None:
                    await handle.cancel()
                return
            if handle is None:
                if getattr(self.rt.models, "xasr_ready", False):
                    preroll_i16 = np.clip(np.concatenate(self._r2t2_preroll) * 32768.0, -32768, 32767).astype("<i2").tobytes()
                    self._r2t2_preroll.clear()
                    self._r2t2_preroll_samples = 0
                    await self._handle_xasr_stream_pcm(preroll_i16, playback_active=playback_active)
                return
            self._r2t2_handle = handle
            self._r2t2_epoch = open_epoch
            self._r2t2_open_mono = now
            self._r2t2_last_text = ""
            self._r2t2_last_change_mono = now
            self._r2t2_last_delta_mono = now
            self._r2t2_trailing_silent_ms = 0
            self._r2t2_endpoint_ms = 0
            self._r2t2_barge_fired = False
            self._r2t2_overlapped_playback = bool(playback_active)
            self._r2t2_utt_buf = list(self._r2t2_preroll)
            self._r2t2_utt_samples = self._r2t2_preroll_samples
            preroll_i16 = np.clip(np.concatenate(self._r2t2_preroll) * 32768.0, -32768, 32767).astype("<i2").tobytes()
            self._r2t2_preroll.clear()
            self._r2t2_preroll_samples = 0
            self._r2t2_pcm_pending.extend(preroll_i16)
        else:
            if playback_active:
                self._r2t2_overlapped_playback = True
            self._r2t2_utt_buf.append(f32)
            self._r2t2_utt_samples += f32.size
            if not self._r2t2_last_text:
                while self._r2t2_utt_samples > 25600 and len(self._r2t2_utt_buf) > 1:
                    dropped = self._r2t2_utt_buf.pop(0)
                    self._r2t2_utt_samples -= dropped.size
            self._r2t2_pcm_pending.extend(pcm_slice)

        # Push in 160ms (5120 bytes) chunks matching R2T2 BF16 chunk_ms=160
        while len(self._r2t2_pcm_pending) >= 5120 and self._r2t2_handle is not None:
            chunk_bytes = bytes(self._r2t2_pcm_pending[:5120])
            del self._r2t2_pcm_pending[:5120]
            ok = await self._r2t2_handle.feed_pcm16(chunk_bytes)
            if not ok:
                await self._failover_r2t2_to_local("feed_failed", playback_active=playback_active)
                return

        if self._r2t2_handle is None:
            return

        # Kaldi Rule 3 hard utterance cap (15s once speech started) to bound memory & latency
        if self._r2t2_last_text and self._r2t2_utt_samples >= 16000 * 15:
            self._r2t2_endpoint_ms = max(int(self._r2t2_trailing_silent_ms), 160)
            self._schedule_r2t2_finalize(now)
            return

        # Safety net if GPU stops emitting deltas while text is already present
        if self._r2t2_last_text:
            base_sil = float(self.rt.settings.get("vad_silence_s", 0.40) or 0.40)
            need_s = compute_r2t2_endpoint_ms(self._r2t2_last_text, base_sil) / 1000.0
            stalled_s = now - float(self._r2t2_last_delta_mono or self._r2t2_last_change_mono or now)
            if stalled_s >= max(2.4, need_s + 1.2):
                self._r2t2_endpoint_ms = int(round((now - self._r2t2_last_change_mono) * 1000))
                self._schedule_r2t2_finalize(now)

    async def _handle_xasr_stream_pcm(self, raw_bytes: bytes, *, playback_active: bool) -> None:
        if not raw_bytes:
            return
        desired_sil = round(max(0.55, float(self.rt.settings.get("vad_silence_s", 0.55))), 2)
        if self.xasr_session is None:
            self.xasr_session = await asyncio.to_thread(XAsrStreamSession, self.rt.models.xasr, desired_sil)
        elif (
            desired_sil != self.xasr_session.silence_s
            or getattr(self.xasr_session, "_pending_silence_s", None) not in (None, desired_sil)
        ):
            await asyncio.to_thread(self.xasr_session.reconfigure, desired_sil)
        if playback_active:
            self._xasr_overlapped_playback = True
        cur_epoch = self.capture_epoch
        hotwords = self.rt.settings.get("hotwords") or {}
        async with self._xasr_lock:
            events = await asyncio.to_thread(
                self.xasr_session.feed_pcm16,
                raw_bytes,
                hotwords=hotwords,
            )
            # Drop stale worker result if reset_streaming_asr() bumped generation mid-flight
            if events.get("generation") != self.xasr_session.generation:
                return
        now = time.monotonic()
        if events["speech_started"] or self.xasr_session.in_speech:
            self._utterance_backend = "x-asr-cpu"
        if events["speech_started"]:
            self._xasr_barge_fired = False
            self._maybe_extend_stream_awake()
        if events["partial_changed"] and events["partial_text"]:
            self._maybe_extend_stream_awake()
            if playback_active:
                await self._maybe_streaming_barge_in(events["partial_text"], fired_attr="_xasr_barge_fired")
        if events["final_items"]:
            overlapped = bool(self._xasr_overlapped_playback)
            self._xasr_barge_fired = False
            self._xasr_overlapped_playback = False
            self._utterance_backend = ""
            ep_ts = float(events.get("endpoint_mono") or now)
            for res, seg in events["final_items"]:
                self._enqueue_final_segment(
                    seg,
                    vad_stop_mono=ep_ts,
                    prebuilt_asr=res,
                    prebuilt_engine="x-asr-cpu",
                    capture_epoch=cur_epoch,
                    overlapped_playback=overlapped,
                )

    def _enqueue_final_segment(
        self,
        seg_f32: np.ndarray,
        *,
        vad_stop_mono: float = 0.0,
        prebuilt_asr: AsrResult | None = None,
        prebuilt_engine: str = "",
        capture_epoch: int | None = None,
        overlapped_playback: bool = False,
    ) -> None:
        ts = vad_stop_mono or time.monotonic()
        ep = self.capture_epoch if capture_epoch is None else capture_epoch
        self._final_seg_queue.append((seg_f32, ts, prebuilt_asr, prebuilt_engine, ep, bool(overlapped_playback)))
        if self._final_seg_worker is None or self._final_seg_worker.done():
            self._final_seg_worker = self._track_bg(asyncio.create_task(self._final_segment_consumer()))

    async def _final_segment_consumer(self) -> None:
        try:
            while self._final_seg_queue and not self.ws.closed:
                seg, vad_stop_mono, prebuilt_asr, prebuilt_engine, item_epoch, overlapped = self._final_seg_queue.pop(0)
                if item_epoch != self.capture_epoch:
                    continue
                try:
                    await self._handle_final_speech(
                        seg,
                        vad_stop_mono=vad_stop_mono,
                        prebuilt_asr=prebuilt_asr,
                        prebuilt_engine=prebuilt_engine,
                        capture_epoch=item_epoch,
                        overlapped_playback=overlapped,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if not self.ws.closed:
                        await self.emit("error", message="请求失败，请检查模型、接口或语音合成配置。")
        except asyncio.CancelledError:
            return
        finally:
            if self._final_seg_worker is asyncio.current_task():
                self._final_seg_worker = None
            if self._sleep_pending:
                self._finish_deferred_sleep()

    async def _handle_final_speech(
        self,
        seg_f32: np.ndarray,
        *,
        vad_stop_mono: float = 0.0,
        prebuilt_asr: AsrResult | None = None,
        prebuilt_engine: str = "",
        capture_epoch: int | None = None,
        overlapped_playback: bool = False,
    ) -> None:
        if capture_epoch is not None and capture_epoch != self.capture_epoch:
            return
        if prebuilt_asr is not None:
            res = prebuilt_asr
            used_engine = prebuilt_engine or "streaming"
        else:
            text, used_engine = await self._transcribe_oneshot(seg_f32)
            if capture_epoch is not None and capture_epoch != self.capture_epoch:
                return
            res = AsrResult(
                text=text,
                raw_text=text,
                seg_sec=float(seg_f32.size) / 16000.0 if seg_f32.size else 0.0,
                seg_rms=float(np.sqrt(np.mean(seg_f32 * seg_f32))) if seg_f32.size else 0.0,
                seg_peak=float(np.max(np.abs(seg_f32))) if seg_f32.size else 0.0,
            )

        if used_engine:
            self.last_asr_engine = used_engine

        text = (res.text or "").strip()
        if not text or is_degenerate_transcript(text, float(res.seg_sec or 0.0)):
            if not self.ws.closed:
                await self.emit("input.ignored")
            return

        # Dedicated last_playback_end_mono (never polluted by user ASR completion timestamp)
        last_pb = float(self.last_playback_end_mono or 0.0)
        near_playback = (
            overlapped_playback
            or self._is_playback_active()
            or (last_pb > 0.0 and (time.monotonic() - last_pb) < 1.2)
        )
        if near_playback and self._spoken_clauses_history:
            echo_res = check_echo_against_clauses(text, self._spoken_clauses_history[-6:])
            if echo_res["is_echo"]:
                if not self.ws.closed:
                    await self.emit("input.ignored")
                return
            if echo_res["residual"]:
                text = echo_res["residual"]

        # Suppress overlapping backchannel / echo turns while assistant is speaking
        if overlapped_playback and self._is_playback_active():
            barge_verdict = classify_barge_in_text(text, list(self._spoken_clauses_history[-6:]), min_words=3)
            if barge_verdict["action"] in ("backchannel", "echo"):
                if not self.ws.closed:
                    await self.emit("input.ignored")
                return

        if capture_epoch is not None and capture_epoch != self.capture_epoch:
            return

        if self.busy():
            await self.cancel(reason="barge_in")
            if capture_epoch is not None and capture_epoch != self.capture_epoch:
                return

        self.task = asyncio.create_task(self.run_turn(self.respond, text[:500]))

    # ── Mic Array Normalization / Denoising & Frame Routing ──────────────────

    def _normalize_array_pcm(self, data: bytes, *, tts_protect: bool = False) -> bytes:
        if self.mic_mode != "4mic-aec":
            return data
        block = np.frombuffer(data, dtype="<i2")
        if block.size == 0:
            return data
        peak = int(max(abs(int(block.min())), abs(int(block.max()))))
        ceiling = 29000 / max(1, peak)
        if tts_protect and self._assistant_playing_audio():
            spk_gain = normalize_speaking_gain(self.rt.settings.get("r1_speaking_gain", DEFAULT_SPEAKING_GAIN))
            self.array_gain = min(ceiling, self.array_gain + 0.35 * (spk_gain - self.array_gain))
        elif tts_protect and self.array_gain < 4.0:
            # Fast recovery out of speaking attenuation back to 4.0x, then gentle climb to 5.0x.
            self.array_gain = min(ceiling, min(4.0, self.array_gain + 0.20 * (5.0 - self.array_gain)))
        else:
            self.array_gain = min(ceiling, self.array_gain + 0.04 * (5.0 - self.array_gain))
        return (block.astype(np.float32) * self.array_gain).astype("<i2").tobytes()

    async def _process_array_pcm(self, data: bytes) -> bytes:
        denoiser = getattr(self, "denoiser", None)
        if self.mic_mode != "4mic-aec":
            if denoiser is not None:
                denoiser.note_inactive()
            return data
        mode = self.rt.settings.get("music_denoise", DEFAULT_DENOISE_MODE)
        music_on = bool(getattr(self.rt, "music_playing", False))
        if denoiser is not None and denoiser.should_enable(mode, music_on):
            return await denoiser.process_pcm16(
                data,
                model_name=self.rt.settings.get("music_denoise_model", DEFAULT_DENOISE_MODEL),
            )
        if denoiser is not None:
            denoiser.note_inactive()
        return self._normalize_array_pcm(data, tts_protect=(mode != "off"))

    async def frame(self, data):
        if self.browser and data.startswith(b"PCM1"):
            if self.moss is not None and (self.moss.started or self.moss.starting):
                await self.moss.handle_pcm_frame(data[4:])
            return

        if not self.browser and self.engine == "moss-live":
            if self._mic_accept and time.monotonic() < self.until and 0 < len(data) <= 8192 and not len(data) % 2:
                if self.moss is None and not self._moss_boot_failed:
                    self._start_device_moss()
                if self.moss is not None:
                    processed = await self._process_array_pcm(data)
                    if processed:
                        await self.moss.handle_pcm_frame(processed)
            return

        models = self.rt.models
        if self.browser:
            if self.busy():
                return
            if data.startswith(b"KWS1"):
                word = ""
                if models.kws_ready:
                    audio = samples(data[4:], maximum=96000)
                    word = await asyncio.to_thread(models.keyword, audio)
                await self.emit("wake.result", unavailable=not models.kws_ready, word=word)
            else:
                self.task = asyncio.create_task(self.run_turn(self.recognize, samples(data)))
            return

        if not self._mic_accept or not (0 < len(data) <= 8192) or (len(data) % 2):
            return

        stream_mode = self._active_streaming_mode()
        if stream_mode in ("desktop-r2t2", "x-asr-cpu"):
            playback_active = self._is_playback_active()
            if time.monotonic() >= self.until and not playback_active:
                return
            processed = await self._process_array_pcm(data)
            if not processed:
                return
            if stream_mode == "desktop-r2t2":
                await self._handle_r2t2_stream_pcm(processed, playback_active=playback_active)
            else:
                await self._handle_xasr_stream_pcm(processed, playback_active=playback_active)
            return

        if self.busy():
            return
        if time.monotonic() < self.until:
            has_asr = bool(
                models.asr_ready
                or self.rt.desktop_asr.available
                or getattr(models, "xasr_ready", False)
            )
            if not models.vad_ready or not has_asr:
                self.until = 0.0
                await self.emit("error")
                await self.emit("voice.exit")
                return
            data = await self._process_array_pcm(data)
            if not data:
                return
            if self.vad is None:
                self.vad = models.vad(self.rt.settings)
            self.vad.accept_waveform(np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768)
            if not self.vad.empty():
                segment = np.array(self.vad.front.samples, dtype=np.float32, copy=True)
                self.vad = None
                self.task = asyncio.create_task(self.run_turn(self.recognize, segment))

    async def command(self, cmd):
        if not isinstance(cmd, dict):
            return
        kind = cmd.get("type")
        if kind == "mic.status" and not self.browser:
            mode = str(cmd.get("mode") or "")
            if mode in ("4mic-aec", "sw-aec", "waiting"):
                self.mic_mode = mode
        elif kind == "playback.ended":
            pid = str(cmd.get("play_id") or "")
            if self.moss is not None and self.moss.owns_play_id(pid):
                self.last_playback_end_mono = time.monotonic()
                await self.moss.handle_client_playback_ended(pid)
                if not self.browser and self.until and not self._sleep_pending:
                    # Match R1's unified 10s post-reply follow-up window (+3s server safety margin).
                    self.until = time.monotonic() + 13
            elif self.play_id and pid == self.play_id:
                now = time.monotonic()
                self.play_id = None
                self._last_tts_end_mono = now
                self.last_playback_end_mono = now
                if self._sleep_pending:
                    self._finish_deferred_sleep()
                elif self.until:
                    self.until = now + 13
        elif not self.browser and kind == "wake":
            self.capture_epoch += 1
            self._mic_accept = True
            self._sleep_pending = False
            self._moss_boot_failed = False
            self._last_tts_end_mono = 0.0
            self.last_playback_end_mono = 0.0
            self._final_seg_queue.clear()
            self.reset_streaming_asr()
            if self.denoiser is not None:
                self.denoiser.reset()
            self.array_gain = 2.0 if getattr(self.rt, "music_playing", False) else 4.0
            want_engine = self._desired_device_engine()
            if want_engine != self.engine:
                self.engine = want_engine
                await self.emit("duplex", enabled=(want_engine == "moss-live"))
            if want_engine == "moss-live":
                self.until = time.monotonic() + 30
                if self.moss is not None and (self.moss.starting or self.moss.started):
                    self.moss.on_wake_rearmed()
                    if self.moss.started:
                        await self.moss.interrupt("wake")
                else:
                    self._start_device_moss()
                await self.emit("awake")
            else:
                await self.close_moss(reason="engine_traditional")
                await self.cancel(reason="wake")
                self.messages.clear()
                self.until = time.monotonic() + 18
                await self.emit("awake")
        elif not self.browser and kind == "sleep":
            self._mic_accept = False
            if self.denoiser is not None:
                self.denoiser.reset()
            self.array_gain = 2.0 if getattr(self.rt, "music_playing", False) else 4.0
            if self.engine == "traditional":
                stream_flushed = self.flush_streaming_asr_sync()
                if stream_flushed:
                    self._sleep_pending = True
                    self.until = max(self.until, time.monotonic() + 30)
                    return
            if self._has_inflight_turn():
                self._sleep_pending = True
                self.until = max(self.until, time.monotonic() + 30)
                return
            self._sleep_pending = False
            self.capture_epoch += 1
            await self.close_moss(reason="sleep")
            await self.cancel()
            self.messages.clear()
            self.until = 0.0
            self.vad = None
        elif self.browser and kind == "moss.start":
            if not self.rt.moss_ready:
                await self.emit("error", message="网关未配置 MOSS_API_KEY，无法启用 MOSS Live。")
                return
            await self.cancel()
            await self.close_moss(reason="restart")
            self.engine = "moss-live"
            voice_id = str(cmd.get("voice_id") or "").strip() or None
            scenario = str(cmd.get("scenario_preset") or "").strip() or None
            if scenario not in VALID_SCENARIOS:
                scenario = None
            self.moss = MossBridge(self, self.rt, voice_id=voice_id, scenario_preset=scenario)
            try:
                await self.moss.start()
            except Exception as exc:
                self.moss = None
                self.engine = "traditional"
                await self.emit("error", message=f"MOSS Live 启动失败：{exc}")
        elif self.browser and kind == "moss.stop":
            usage = await self.close_moss(reason="user_stop")
            self.engine = "traditional"
            await self.emit("moss.usage", usage=usage, stopped=True)
        elif self.browser and kind == "moss.config":
            if self.moss is not None:
                changed = await self.moss.update_options(
                    voice_id=str(cmd.get("voice_id") or "").strip() or None,
                    scenario_preset=str(cmd.get("scenario_preset") or "").strip() or None,
                )
                if changed:
                    await self.emit("moss.state", state="configured", **changed)
        elif self.browser and kind == "moss.text":
            text = str(cmd.get("text") or "").strip()
            if not 1 <= len(text) <= 500:
                await self.emit("notice", message="请输入 1 到 500 字内容")
                return
            if self.moss is None or not self.moss.started:
                await self.emit("notice", message="请先连接 MOSS Live 实时引擎")
                return
            await self.moss.send_text(text)
        elif self.browser and kind == "stop":
            if self.moss is not None and self.moss.started:
                await self.moss.interrupt("user_stop")
            else:
                await self.cancel()
            await self.emit("turn.idle")
        elif self.browser and kind == "submit":
            text = cmd.get("text")
            if cmd.get("confirmed") is not True or not isinstance(text, str) or not 1 <= len(text.strip()) <= 500:
                await self.emit("notice", message="请核对并确认要发送的内容")
                return
            await self.cancel()
            self.task = asyncio.create_task(self.run_turn(self.respond, text.strip()))

    async def serve(self, authorized=lambda: True):
        duplex = (not self.browser and self.engine == "moss-live")
        await self.emit("session.ready", rate=24000, kws=self.rt.models.kws_ready, duplex=duplex)
        try:
            async for msg in self.ws:
                if not authorized():
                    await self.ws.close(code=1008)
                    break
                try:
                    if msg.type == WSMsgType.BINARY:
                        await self.frame(msg.data)
                    elif msg.type == WSMsgType.TEXT:
                        await self.command(json.loads(msg.data))
                except Exception:
                    await self.emit("error", message="请检查音频格式和模型配置。")
        finally:
            if self.denoiser is not None:
                self.denoiser.close()
            await self.close_moss(reason="disconnect")
            await self.cancel()
            if self.bg_tasks:
                for t in list(self.bg_tasks):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*list(self.bg_tasks), return_exceptions=True)
