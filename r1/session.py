"""Shared R1 and simulator protocol supporting dual engines: Traditional SSE and MOSS-Live-1.1."""
import asyncio
import json
import math
import re
import secrets
import time

import numpy as np
from aiohttp import ClientSession, ClientTimeout, WSMsgType

from .audio import samples
from .denoiser import DEFAULT_DENOISE_MODE, DEFAULT_DENOISE_MODEL, MusicSpeechDenoiser
from .moss_bridge import MossBridge, VALID_SCENARIOS
from .moss_client import DEFAULT_MOSS_API_BASE, DEFAULT_MOSS_VOICE_ID, DEFAULT_MOSS_WS_BASE
from .tts import pop_ready_clause, synthesize_edge_pcm, synthesize_openai_pcm

_VOLUME_ABS_RE = re.compile(r"音量(?:调到|设置为|调至)?\s*(100|\d{1,2})%?[。！]?")
_MUSIC_CMD_MAP = {
    "暂停音乐": "pause", "暂停播放": "pause", "暂停": "pause",
    "继续播放": "play", "继续音乐": "play", "恢复播放": "play",
    "下一首": "next", "切歌": "next",
    "上一首": "previous",
    "停止播放": "stop", "停止音乐": "stop",
}


DEFAULT_SPEAKING_GAIN = 3.2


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
        self.device = None
        self.music_playing = False
        initial_engine = "moss-live" if (default_engine == "moss-live" and self.moss_key) else "traditional"
        self.settings = {
            "engine": initial_engine,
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
        self.until = 0
        self.messages = []
        self.mic_mode = ""
        self.array_gain = 4.0
        self._last_tts_end_mono = 0.0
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

        asyncio.create_task(_boot(bridge))

    def _finish_deferred_sleep(self) -> None:
        if not self._sleep_pending:
            return
        self._sleep_pending = False
        self.until = 0
        self.vad = None
        if self.denoiser is not None:
            self.denoiser.reset()
        self.array_gain = 2.0 if getattr(self.rt, "music_playing", False) else 4.0
        if self.moss is not None and not self.browser:
            asyncio.create_task(self.close_moss(reason="sleep"))

    async def cancel(self, reason=""):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.moss is not None and self.moss.started:
            await self.moss.interrupt(reason=reason or "interrupted")
        if self.play_id and not self.ws.closed:
            extra = {"reason": reason} if reason else {}
            await self.emit("speech.cancel", **extra)
        self.play_id = self.vad = None

    async def _stream_audio_clauses(self, turn_id: str, clauses_q: asyncio.Queue):
        started = False
        while True:
            clause = await clauses_q.get()
            if clause is None:
                break
            pcm = await self.rt.speak(clause)
            if not pcm:
                continue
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

    async def recognize(self, audio):
        models = self.rt.models
        if not models.asr_ready:
            await self.emit("error", message="未配置 SenseVoice，可直接输入文字。")
            return
        start = time.monotonic()
        text = await asyncio.to_thread(models.transcribe, audio)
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
            if not self.browser and not self.play_id and self.until:
                self.until = time.monotonic() + 13
                self.vad = None

    def busy(self):
        return self.play_id is not None or (self.task is not None and not self.task.done())

    def _assistant_playing_audio(self) -> bool:
        if self.play_id:
            return True
        moss = getattr(self, "moss", None)
        if moss is not None and (
            getattr(moss, "_active_audio_started", False) or getattr(moss, "_draining_play_id", "")
        ):
            return True
        tts_end = float(getattr(self, "_last_tts_end_mono", 0.0) or 0.0)
        return tts_end > 0.0 and (time.monotonic() - tts_end) < 0.28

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
            if time.monotonic() < self.until and 0 < len(data) <= 8192 and not len(data) % 2:
                if self.moss is None and not self._moss_boot_failed:
                    self._start_device_moss()
                if self.moss is not None:
                    processed = await self._process_array_pcm(data)
                    if processed:
                        await self.moss.handle_pcm_frame(processed)
            return

        models = self.rt.models
        if self.busy():
            return
        if self.browser:
            if data.startswith(b"KWS1"):
                word = ""
                if models.kws_ready:
                    audio = samples(data[4:], maximum=96000)
                    word = await asyncio.to_thread(models.keyword, audio)
                await self.emit("wake.result", unavailable=not models.kws_ready, word=word)
            else:
                self.task = asyncio.create_task(self.run_turn(self.recognize, samples(data)))
        elif time.monotonic() < self.until and 0 < len(data) <= 8192 and not len(data) % 2:
            if not models.vad_ready or not models.asr_ready:
                self.until = 0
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
                await self.moss.handle_client_playback_ended(pid)
                if not self.browser and self.until and not self._sleep_pending:
                    # Match R1's unified 10s post-reply follow-up window (+3s server safety margin).
                    self.until = time.monotonic() + 13
            elif self.play_id and pid == self.play_id:
                self.play_id = None
                self._last_tts_end_mono = time.monotonic()
                if self.until:
                    self.until = time.monotonic() + 13
        elif not self.browser and kind == "wake":
            self._sleep_pending = False
            self._moss_boot_failed = False
            self._last_tts_end_mono = 0.0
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
            if self.denoiser is not None:
                self.denoiser.reset()
            self.array_gain = 2.0 if getattr(self.rt, "music_playing", False) else 4.0
            if self.moss is not None and self.moss.has_inflight_activity():
                self._sleep_pending = True
                self.until = max(self.until, time.monotonic() + 30)
                return
            self._sleep_pending = False
            await self.close_moss(reason="sleep")
            await self.cancel()
            self.messages.clear()
            self.until = 0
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
