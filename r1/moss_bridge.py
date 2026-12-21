"""Full-duplex MOSS-Live-1.1 bridge for both physical R1 speakers and the 3D browser simulator."""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import time
from collections import deque
from typing import Any

from .moss_client import (
    DEFAULT_MOSS_VOICE_ID,
    MossLiveClient,
    MossLiveError,
    MossSessionConfig,
)

log = logging.getLogger("voice-r1.moss-bridge")

PCM_BYTES_PER_MS_24K = 48  # 24000 Hz * 2 bytes/sample / 1000 ms
VALID_SCENARIOS = ("eager", "normal", "cautious")
PREBUFFER_MAX_FRAMES = 125  # ~5.0s @ 40ms frames to survive MOSS 429 connect retries


def local_tools_schema() -> list[dict[str, Any]]:
    """Safe, local-only tool definitions exposed to MOSS Live."""
    return [
        {
            "type": "function",
            "name": "r1_volume",
            "description": "调节当前音箱或模拟器的音量。mode=absolute 设置 0-100 百分比；mode=delta 按相对幅度增减。",
            "execution_mode": "sync",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["absolute", "delta"]},
                    "value": {"type": "integer", "minimum": -100, "maximum": 100},
                },
                "required": ["mode", "value"],
            },
        },
        {
            "type": "function",
            "name": "r1_music",
            "description": "控制网关本地 WAV 音乐播放：play/resume/pause/next/previous/stop。",
            "execution_mode": "sync",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["play", "resume", "pause", "next", "previous", "stop"],
                    },
                },
                "required": ["action"],
            },
        },
        {
            "type": "function",
            "name": "r1_time",
            "description": "获取服务器当前本地日期与时间。",
            "execution_mode": "sync",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "type": "function",
            "name": "r1_exit",
            "description": "当用户明确要求退下、再见、拜拜或结束本次语音对话时调用，让音箱播完告别语后自动收麦回待机。",
            "execution_mode": "sync",
            "parameters": {"type": "object", "properties": {}},
        },
    ]


class MossBridge:
    """Bridges one R1 or browser Session to a live MOSS-Live-1.1 WebSocket connection."""

    def __init__(
        self,
        session: Any,
        rt: Any,
        *,
        voice_id: str | None = None,
        scenario_preset: str | None = None,
        resume_session_id: str | None = None,
    ) -> None:
        self.session = session
        self.rt = rt
        self.voice_id = (voice_id or rt.settings.get("moss_voice_id") or DEFAULT_MOSS_VOICE_ID).strip()
        preset = (scenario_preset or rt.settings.get("moss_scenario_preset") or "normal").strip()
        self.scenario_preset = preset if preset in VALID_SCENARIOS else "normal"
        self.resume_session_id = (resume_session_id or "").strip() or None

        self.client: MossLiveClient | None = None
        self.starting = False
        self.started = False
        self._closing = False
        self._prebuffer: deque[bytes] = deque(maxlen=PREBUFFER_MAX_FRAMES)

        self._active_run_id = ""
        self._active_turn_id = ""
        self._active_play_id = ""
        self._active_audio_started = False
        self._active_audio_start_mono = 0.0
        self._active_total_audio_ms = 0.0
        self._active_stream_done = False
        self._active_chunks: list[tuple[str, float]] = []
        self._acked_chunks: set[str] = set()
        self._wake_turn_replied = False

        self._draining_play_id = ""
        self._draining_run_id = ""
        self._draining_turn_id = ""
        self._draining_done_event: asyncio.Event | None = None
        self._client_drained_play_ids: deque[str] = deque(maxlen=64)
        self._cancelled_run_ids: deque[str] = deque(maxlen=64)
        self._completed_turns: set[tuple[str, str]] = set()
        self._text_buf: dict[str, str] = {}
        self._pending_tools = 0
        self._tool_tasks: set[asyncio.Task] = set()
        self._last_tool_done_mono = 0.0
        self._drain_timer_task: asyncio.Task | None = None
        self._deferred_sleep_timer: asyncio.Task | None = None

    @property
    def session_id(self) -> str:
        return self.client.session_id if self.client else (self.resume_session_id or "")

    def owns_play_id(self, play_id: str) -> bool:
        return bool(play_id and play_id in (self._active_play_id, self._draining_play_id))

    def has_inflight_activity(self) -> bool:
        if self._pending_tools > 0:
            return True
        if self._active_run_id or self._active_play_id or self._draining_play_id:
            return True
        if self._last_tool_done_mono and (time.monotonic() - self._last_tool_done_mono) < 0.8:
            return True
        return False

    def on_wake_rearmed(self) -> None:
        self._wake_turn_replied = False

    def _estimate_played_audio_ms(self) -> int:
        if not self._active_audio_started or self._active_audio_start_mono <= 0.0:
            return 0
        elapsed_ms = (time.monotonic() - self._active_audio_start_mono) * 1000.0
        if self._active_total_audio_ms > 0.0:
            return max(0, int(min(elapsed_ms, self._active_total_audio_ms)))
        return max(0, int(elapsed_ms))

    async def _flush_completed_chunks_and_partial_ms(self, run_id: str, turn_id: str) -> int:
        """MOSS-Live 1.1 spec: ack completed chunks first, then report only the unfinished chunk's played_audio_ms."""
        total_played_ms = float(self._estimate_played_audio_ms())
        if total_played_ms <= 0.0:
            return 0
        if not self._active_chunks:
            return int(round(total_played_ms))
        cum_ms = 0.0
        partial_ms = 0
        for cid, dur_ms in list(self._active_chunks):
            chunk_dur = max(0.0, float(dur_ms))
            chunk_end = cum_ms + chunk_dur
            if total_played_ms >= chunk_end:
                if cid and cid not in self._acked_chunks and self.client and self.client.connected and run_id and turn_id:
                    self._acked_chunks.add(cid)
                    await self.client.report_chunk_completed(run_id, turn_id, cid)
                cum_ms = chunk_end
            else:
                partial_ms = int(round(max(0.0, min(chunk_dur, total_played_ms - cum_ms))))
                break
        return partial_ms

    async def start(self) -> dict[str, Any]:
        if self.started and self.client and self.client.connected:
            return {"session_id": self.client.session_id, "resumed": True}
        self.starting = True
        try:
            cfg = MossSessionConfig(
                api_key=self.rt.moss_key,
                ws_base=self.rt.moss_ws_base,
                voice_id=self.voice_id,
                scenario_preset=self.scenario_preset,
                tools=local_tools_schema(),
                session_id=self.resume_session_id,
            )
            client = MossLiveClient(cfg, on_event=self._on_event, on_audio=self._on_audio)
            self.client = client
            info = await client.connect()
            self.started = True
            self.starting = False
            if self.session.browser:
                await self.session.emit(
                    "moss.ready",
                    session_id=info["session_id"],
                    resumed=info["resumed"],
                    voice_id=self.voice_id,
                    scenario_preset=self.scenario_preset,
                )
            while self._prebuffer and client.connected:
                frame = self._prebuffer.popleft()
                await client.send_audio_pcm16(frame)
            return info
        except Exception:
            self.starting = False
            self.started = False
            if self.client is not None:
                c = self.client
                self.client = None
                await c.close()
            raise

    async def handle_pcm_frame(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes or self._closing:
            return
        if self.starting or not self.started:
            self._prebuffer.append(pcm_bytes)
            return
        if self.client and self.client.connected:
            await self.client.send_audio_pcm16(pcm_bytes)

    async def send_text(self, text: str) -> None:
        if not self.client or not self.client.connected:
            raise MossLiveError("MOSS Live 尚未连接", code="not_connected")
        if self.session.browser:
            await self.session.emit("input.finalized", text=text)
        await self.client.send_user_text(text)

    async def update_options(
        self,
        *,
        voice_id: str | None = None,
        scenario_preset: str | None = None,
    ) -> dict[str, str]:
        changed: dict[str, str] = {}
        if voice_id and voice_id != self.voice_id:
            self.voice_id = voice_id
            changed["voice_id"] = voice_id
            if self.client and self.client.connected:
                await self.client.change_voice(voice_id)
        if scenario_preset in VALID_SCENARIOS and scenario_preset != self.scenario_preset:
            self.scenario_preset = scenario_preset
            changed["scenario_preset"] = scenario_preset
            if self.client and self.client.connected:
                await self.client.update_scenario(scenario_preset)
        return changed

    async def interrupt(self, reason: str = "interrupted") -> None:
        if self._drain_timer_task and not self._drain_timer_task.done():
            self._drain_timer_task.cancel()
        self._cancel_deferred_sleep_timer()
        run_id = self._active_run_id or self._draining_run_id
        turn_id = self._active_turn_id or self._draining_turn_id
        if run_id and run_id not in self._cancelled_run_ids:
            self._cancelled_run_ids.append(run_id)
        had_play = bool(self._active_play_id or self._draining_play_id)
        if had_play and not self.session.ws.closed:
            await self.session.emit("speech.cancel", reason=reason)
        if self.client and self.client.connected and run_id:
            await self.client.cancel_response(run_id=run_id)
            if turn_id:
                played = await self._flush_completed_chunks_and_partial_ms(run_id, turn_id)
                await self.client.report_playback_stopped(run_id, turn_id, played, reason=reason)
        self._clear_active_playback()
        self._clear_draining_playback()
        self._active_run_id = ""
        self._active_turn_id = ""
        setattr(self.session, "_last_tts_end_mono", 0.0)

    async def _report_playback_completed_once(self, run_id: str, turn_id: str) -> None:
        key = (run_id, turn_id)
        if not run_id or not turn_id or key in self._completed_turns:
            return
        self._completed_turns.add(key)
        if len(self._completed_turns) > 128:
            self._completed_turns.pop()
        if self.client and self.client.connected:
            await self.client.report_playback_completed(run_id, turn_id)

    def _clear_active_playback(self) -> None:
        self._active_play_id = ""
        self._active_audio_started = False
        self._active_audio_start_mono = 0.0
        self._active_total_audio_ms = 0.0
        self._active_stream_done = False
        self._active_chunks.clear()
        self._acked_chunks.clear()

    def _clear_draining_playback(self) -> None:
        self._draining_play_id = ""
        self._draining_run_id = ""
        self._draining_turn_id = ""
        if self._draining_done_event is not None:
            self._draining_done_event.set()
            self._draining_done_event = None

    def _cancel_deferred_sleep_timer(self) -> None:
        t = self._deferred_sleep_timer
        self._deferred_sleep_timer = None
        if t is not None and not t.done():
            t.cancel()

    def _schedule_followup_expiry_check(self, delay_s: float) -> None:
        self._cancel_deferred_sleep_timer()
        if self._closing or delay_s <= 0:
            return

        async def _wait_and_check() -> None:
            try:
                await asyncio.sleep(delay_s + 0.05)
                if (
                    not self._closing
                    and getattr(self.session, "_sleep_pending", False)
                    and not self.has_inflight_activity()
                ):
                    self.session._finish_deferred_sleep()
            except asyncio.CancelledError:
                return

        self._deferred_sleep_timer = asyncio.create_task(_wait_and_check())

    async def _schedule_drain_fallback(self, play_id: str, run_id: str, turn_id: str, wait_s: float) -> None:
        try:
            await asyncio.sleep(max(2.5, min(wait_s, 6.0)))
        except asyncio.CancelledError:
            return
        if self._draining_play_id == play_id:
            await self.handle_client_playback_ended(play_id, run_id=run_id, turn_id=turn_id, from_client=False)

    async def handle_client_playback_ended(
        self,
        play_id: str,
        *,
        run_id: str = "",
        turn_id: str = "",
        from_client: bool = True,
    ) -> None:
        if not play_id:
            return
        if from_client and play_id not in self._client_drained_play_ids:
            self._client_drained_play_ids.append(play_id)
        rid = run_id
        tid = turn_id
        if play_id == self._draining_play_id:
            rid = rid or self._draining_run_id
            tid = tid or self._draining_turn_id
            self._clear_draining_playback()
            if self._drain_timer_task and not self._drain_timer_task.done():
                self._drain_timer_task.cancel()
        elif play_id == self._active_play_id:
            rid = rid or self._active_run_id
            tid = tid or self._active_turn_id
            self._clear_active_playback()
        else:
            return
        await self._report_playback_completed_once(rid, tid)
        setattr(self.session, "_last_tts_end_mono", time.monotonic())
        if getattr(self.session, "_sleep_pending", False) and not self.has_inflight_activity():
            self.session._finish_deferred_sleep()

    async def _on_audio(self, run_id: str, turn_id: str, chunk_id: str, duration_ms: float, pcm: bytes) -> None:
        if self._closing or self.session.ws.closed:
            return
        if run_id and not self._active_run_id:
            self._active_run_id = run_id
        if turn_id:
            self._active_turn_id = turn_id
        if not self._active_audio_started:
            self._active_play_id = f"moss-{run_id or 'r'}-{turn_id or 't'}"
            self._active_audio_started = True
            self._active_audio_start_mono = time.monotonic()
            self._active_total_audio_ms = 0.0
            self._active_stream_done = False
            self._active_chunks.clear()
            self._acked_chunks.clear()
            await self.session.emit("speech.start", play_id=self._active_play_id)

        dur = duration_ms if duration_ms > 0 else (len(pcm) / PCM_BYTES_PER_MS_24K)
        self._active_total_audio_ms += dur
        if chunk_id:
            self._active_chunks.append((chunk_id, dur))
        for offset in range(0, len(pcm), 8192):
            if self.session.ws.closed:
                return
            await self.session.ws.send_bytes(pcm[offset:offset + 8192])
            await asyncio.sleep(0)

    async def _on_event(self, action: str, data: dict[str, Any]) -> None:
        if action in ("input.speech.started", "user.speech_started"):
            if self._active_play_id and self.session.browser:
                await self.interrupt(reason="barge_in")
            if self.session.browser:
                await self.session.emit("moss.state", state="listening")
            return

        if action in ("input.transcript.partial", "input.audio_transcription.delta"):
            text = str(data.get("text") or data.get("delta") or "")
            if self.session.browser and text:
                await self.session.emit("input.partial", text=text)
            return

        if action in ("input.transcript.done", "input.audio_transcription.completed"):
            text = str(data.get("text") or data.get("transcript") or "").strip()
            if self.session.browser and text:
                await self.session.emit("input.finalized", text=text)
            return

        if action == "turn.completed":
            outcome = str(data.get("outcome") or "")
            if outcome == "no_response":
                if not self.session.browser and not self._active_run_id and not self._tool_tasks and not self.session.ws.closed:
                    await self.session.emit("music.duck", duck=False)
                    if not self._wake_turn_replied:
                        self.session.until = max(self.session.until, time.monotonic() + 13)
                        await self.session.emit("awake", force=True)
                if self.session.browser:
                    await self.session.emit("moss.state", state="idle", outcome="no_response")
            return

        if action == "response.created":
            rid = str(data.get("run_id") or "")
            tid = str(data.get("turn_id") or "")
            self._wake_turn_replied = True
            self._cancel_deferred_sleep_timer()
            if rid:
                self._active_run_id = rid
            if tid:
                self._active_turn_id = tid
            if self.session.browser:
                await self.session.emit("moss.state", state="thinking")
            return

        if action == "response.audio.stop":
            rid = str(data.get("run_id") or "")
            if rid and rid in self._cancelled_run_ids:
                return
            if rid and self._active_run_id and rid != self._active_run_id:
                return
            eff_rid = rid or self._active_run_id
            eff_tid = str(data.get("turn_id") or self._active_turn_id or "")
            reason = str(data.get("reason") or "barge_in")
            if self._drain_timer_task and not self._drain_timer_task.done():
                self._drain_timer_task.cancel()
            if not self.session.ws.closed:
                await self.session.emit("speech.cancel", reason=reason)
            if self.client and self.client.connected and eff_rid and eff_tid:
                played_ms = await self._flush_completed_chunks_and_partial_ms(eff_rid, eff_tid)
                await self.client.report_playback_stopped(eff_rid, eff_tid, played_ms, reason=reason)
            self._clear_active_playback()
            self._clear_draining_playback()
            setattr(self.session, "_last_tts_end_mono", 0.0)
            self._active_run_id = ""
            self._active_turn_id = ""
            return

        if action in ("response.text.delta", "response.output_text.delta"):
            delta = str(data.get("delta") or data.get("text") or "")
            tid = str(data.get("turn_id") or self._active_turn_id or self._active_run_id or "moss")
            if delta:
                self._text_buf[tid] = self._text_buf.get(tid, "") + delta
                if self.session.browser:
                    await self.session.emit("assistant.delta", turn_id=tid, delta=delta)
            return

        if action in ("response.ended", "response.completed"):
            rid = str(data.get("run_id") or "")
            if rid and self._active_run_id and rid != self._active_run_id:
                return
            eff_rid = rid or self._active_run_id
            eff_tid = str(data.get("turn_id") or self._active_turn_id or eff_rid or "moss")
            full_text = self._text_buf.pop(eff_tid, "")
            if self.session.browser and full_text:
                await self.session.emit("assistant.done", turn_id=eff_tid, text=full_text)
            status = str(data.get("status") or "completed")
            already_drained = bool(self._active_play_id and self._active_play_id in self._client_drained_play_ids)
            if self._active_play_id and not self._active_stream_done:
                pid = self._active_play_id
                total_ms = self._active_total_audio_ms
                self._active_stream_done = True
                if not self.session.ws.closed:
                    await self.session.emit("speech.stream_done", play_id=pid)
                if status == "completed" and not already_drained:
                    if self.client and self.client.connected and eff_rid and eff_tid:
                        for cid, _ in list(self._active_chunks):
                            if cid and cid not in self._acked_chunks:
                                self._acked_chunks.add(cid)
                                await self.client.report_chunk_completed(eff_rid, eff_tid, cid)
                    self._draining_play_id = pid
                    self._draining_run_id = eff_rid
                    self._draining_turn_id = eff_tid
                    self._draining_done_event = asyncio.Event()
                    self._clear_active_playback()
                    wait_s = max(2.5, (total_ms / 1000.0) + 1.5)
                    self._drain_timer_task = asyncio.create_task(
                        self._schedule_drain_fallback(pid, eff_rid, eff_tid, wait_s)
                    )
                else:
                    if status == "completed":
                        if self.client and self.client.connected and eff_rid and eff_tid:
                            for cid, _ in list(self._active_chunks):
                                if cid and cid not in self._acked_chunks:
                                    self._acked_chunks.add(cid)
                                    await self.client.report_chunk_completed(eff_rid, eff_tid, cid)
                        await self._report_playback_completed_once(eff_rid, eff_tid)
                    self._clear_active_playback()
            elif status == "completed" and not self._active_play_id:
                await self._report_playback_completed_once(eff_rid, eff_tid)
            self._active_run_id = ""
            self._active_turn_id = ""
            if self.session.browser:
                await self.session.emit("moss.state", state="idle")
            if getattr(self.session, "_sleep_pending", False) and not self.has_inflight_activity():
                self.session._finish_deferred_sleep()
            return

        if action == "tool.call":
            t = asyncio.create_task(self._handle_tool_call(data))
            self._tool_tasks.add(t)
            t.add_done_callback(self._tool_tasks.discard)
            return

        if action in ("connection.closed", "connection.error", "error"):
            if action == "connection.closed":
                was_speaking = bool(self._active_audio_started or self._active_play_id or self._draining_play_id)
                self._clear_active_playback()
                self._clear_draining_playback()
                setattr(self.session, "_last_tts_end_mono", 0.0)
                if was_speaking and not self.session.browser and not self.session.ws.closed:
                    await self.session.emit("speech.cancel", reason="connection_closed")
            if not self._closing and self.session.browser:
                msg = str(data.get("message") or (data.get("error") or {}).get("message") or "MOSS Live 连接异常")
                await self.session.emit("error", message=msg)

    async def _handle_tool_call(self, data: dict[str, Any]) -> None:
        call_id = str(data.get("call_id") or "")
        name = str(data.get("name") or "")
        raw_args = data.get("arguments")
        if not call_id or not name or not self.client:
            return
        self._wake_turn_replied = True
        self._pending_tools += 1
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else (raw_args or {})
            if not isinstance(args, dict):
                args = {}
            if self.session.browser:
                await self.session.emit("tool.event", name=name, phase="start")
            result = await self._execute_local_tool(name, args)
            if self.session.browser:
                await self.session.emit("tool.event", name=name, phase="end", summary=result)
            if self.client and self.client.connected and not self.client.is_call_cancelled(call_id):
                await self.client.submit_tool_result(call_id, {"report": result})
        except Exception as exc:  # noqa: BLE001
            log.warning("MOSS tool %s failed: %s", name, exc)
            if self.client and self.client.connected and not self.client.is_call_cancelled(call_id):
                await self.client.submit_tool_result(call_id, {"report": f"执行失败：{exc}"})
        finally:
            self._pending_tools = max(0, self._pending_tools - 1)
            if name == "r1_exit":
                self._last_tool_done_mono = 0.0
                self._cancel_deferred_sleep_timer()
            else:
                self._last_tool_done_mono = time.monotonic()
                self._schedule_followup_expiry_check(0.8)

    async def _execute_local_tool(self, name: str, args: dict[str, Any]) -> str:
        if name == "r1_time":
            now = datetime.datetime.now()
            return now.strftime("%Y-%m-%d %H:%M:%S")
        if name == "r1_volume":
            mode = str(args.get("mode") or "absolute")
            val = args.get("value")
            if mode not in ("absolute", "delta") or type(val) is not int:
                return "无效的音量参数。"
            if mode == "absolute" and not 0 <= val <= 100:
                return "绝对音量需为 0 到 100。"
            if mode == "delta" and not -100 <= val <= 100:
                return "相对音量变化需在 -100 到 100 之间。"
            await self.session.emit("volume", mode=mode, value=val)
            return f"已调节音量（{mode}={val}）。"
        if name == "r1_music":
            act = str(args.get("action") or "")
            if self.session.browser:
                return "浏览器模拟器暂不支持本地 WAV 曲库播放。"
            if not self.rt.tracks:
                return "网关本地 music/ 目录暂无可播放的 WAV 曲目。"
            if act == "play":
                await self.session.emit("music.play", keys=list(self.rt.tracks))
                return f"已开始播放本地音乐（共 {len(self.rt.tracks)} 首）。"
            if act in ("resume", "pause", "next", "previous", "stop"):
                mapped = "play" if act == "resume" else act
                await self.session.emit("music.control", action=mapped)
                return f"已执行音乐控制：{mapped}。"
            return "不支持的音乐控制动作。"
        if name == "r1_exit":
            if not self.session.browser and not self.session.ws.closed:
                self.session._sleep_pending = True
                await self.session.emit("voice.exit", reason="tool_exit", immediate=False)
            return "好的，播完告别语后我会回到待机状态。"
        return f"未知工具：{name}"

    async def close(self, reason: str = "close") -> dict[str, Any]:
        if self._closing:
            return dict(self.client.usage) if self.client else {}
        self._closing = True
        if self._drain_timer_task and not self._drain_timer_task.done():
            self._drain_timer_task.cancel()
        self._cancel_deferred_sleep_timer()
        for t in list(self._tool_tasks):
            if not t.done():
                t.cancel()
        if self._tool_tasks:
            await asyncio.gather(*list(self._tool_tasks), return_exceptions=True)
        self._clear_active_playback()
        self._clear_draining_playback()
        setattr(self.session, "_last_tts_end_mono", 0.0)
        usage: dict[str, Any] = {}
        if self.client is not None:
            usage = await self.client.close()
        self.started = False
        self.starting = False
        return usage
