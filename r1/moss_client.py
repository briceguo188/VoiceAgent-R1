"""Async WebSocket client for MOSS-Live-1.1 (`/v1/realtime`).

Uses `websockets` directly (works identically on Windows, Linux, and macOS)
and `aiohttp` for optional voice listing so no extra HTTP client is needed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import aiohttp
import websockets
from websockets.exceptions import ConnectionClosed

log = logging.getLogger("voice-r1.moss-client")

DEFAULT_MOSS_API_BASE = "https://api.mosi.cn"
DEFAULT_MOSS_WS_BASE = "wss://api.mosi.cn"
DEFAULT_MOSS_MODEL = "moss-live-1.1"
DEFAULT_MOSS_VOICE_ID = "6c3152b1-1d4f-4e49-ade3-09f447712fec"

BUILTIN_MOSS_VOICES: list[dict[str, str]] = [
    {"id": "6c3152b1-1d4f-4e49-ade3-09f447712fec", "name": "暖暖（内置女声）"},
    {"id": "6cc93520-3207-4f7a-bca9-2d560b9c306b", "name": "沐沐（内置男声）"},
]

_voices_cache: tuple[float, str, list[dict[str, str]]] = (0.0, "", [])


async def fetch_moss_voices(
    api_key: str,
    api_base: str = DEFAULT_MOSS_API_BASE,
    *,
    force: bool = False,
) -> list[dict[str, str]]:
    """Return built-in voices plus any custom voices available to the configured API key."""
    global _voices_cache
    key = (api_key or "").strip()
    base = (api_base or DEFAULT_MOSS_API_BASE).rstrip("/")
    now = time.monotonic()
    if not force and _voices_cache[2] and _voices_cache[1] == base and now - _voices_cache[0] < 300.0:
        return [dict(v) for v in _voices_cache[2]]

    merged: list[dict[str, str]] = [dict(v) for v in BUILTIN_MOSS_VOICES]
    seen = {v["id"] for v in merged}
    if not key:
        return merged
    try:
        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as client:
            async with client.get(
                f"{base}/v1/audio/voices",
                headers={"Authorization": f"Bearer {key}"},
                allow_redirects=False,
            ) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    for row in payload.get("data") or []:
                        vid = str(row.get("id") or "").strip()
                        name = str(row.get("name") or vid).strip()
                        if vid and vid not in seen:
                            seen.add(vid)
                            merged.append({"id": vid, "name": name})
                    _voices_cache = (now, base, merged)
    except Exception as exc:  # noqa: BLE001
        log.debug("MOSS voice list refresh skipped: %s", exc)
    return merged


@dataclass
class MossSessionConfig:
    api_key: str
    ws_base: str = DEFAULT_MOSS_WS_BASE
    model: str = DEFAULT_MOSS_MODEL
    voice_id: str = DEFAULT_MOSS_VOICE_ID
    output_sample_rate: int = 24000
    playback: str = "client"
    delegation_type: str = "none"
    memory_scope: str = "session"
    reply_language: str = "zh"
    scenario_preset: str = "normal"  # eager | normal | cautious
    scenario_description: str = (
        "用户刚通过唤醒词主动叫醒了智能音箱语音助手，正处于主动对话或 10 秒追问窗口中。"
        "请积极、稳妥地回应用户对助手的提问和指令；仅忽略纯背景音乐、环境杂音或明显无关的旁人闲聊。"
    )
    persona_name: str = "小智"
    persona_aliases: list[str] = field(default_factory=lambda: ["你好小智", "小智小智"])
    persona_prompt: str = (
        "你是简洁、自然的实时语音助手。用一到三句口语化中文回答，"
        "不朗读 Markdown 符号、编号或链接。"
    )
    instructions: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)
    time_zone: str = "Asia/Shanghai"
    delivery_lead_ms: int = 1200
    volume_db: float = 0.0
    idle_timeout_s: int | None = None
    session_id: str | None = None


EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]
AudioCallback = Callable[[str, str, str, float, bytes], Awaitable[None]]


class MossLiveError(RuntimeError):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def _parse_retry_after(exc: Exception, *, lo: float = 0.2, hi: float = 4.0) -> float | None:
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) if resp is not None else None
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return max(lo, min(hi, val))


class MossLiveClient:
    """Manages one `/v1/realtime` full-duplex session with MOSS-Live-1.1."""

    MAX_SESSION_SECONDS = 55 * 60

    def __init__(
        self,
        config: MossSessionConfig,
        *,
        on_event: EventCallback | None = None,
        on_audio: AudioCallback | None = None,
    ) -> None:
        self.config = config
        self._on_event = on_event
        self._on_audio = on_audio

        self._ws: Any = None
        self._send_lock = asyncio.Lock()
        self._recv_task: asyncio.Task | None = None
        self._closed = False
        self._closing = False

        self.session_id: str = ""
        self.actual_model_id: str = ""
        self.delegation: str = "none"
        self.attached_mono: float = 0.0
        self.last_activity_mono: float = 0.0
        self.usage: dict[str, Any] = {}
        self.output_sample_rate: int = config.output_sample_rate

        self._ready_event = asyncio.Event()
        self._ready_error: Exception | None = None
        self._closed_event = asyncio.Event()

        self._pending_audio_ctx: dict[str, Any] | None = None
        self._seen_call_ids: set[str] = set()
        self._cancelled_call_ids: set[str] = set()
        self._pending_item_futures: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._pending_call_output_futures: dict[str, asyncio.Future[dict[str, Any]]] = {}

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._closed and self._ready_event.is_set()

    @property
    def age_seconds(self) -> float:
        return (time.monotonic() - self.attached_mono) if self.attached_mono else 0.0

    def _build_ws_url(self) -> str:
        base = (self.config.ws_base or DEFAULT_MOSS_WS_BASE).rstrip("/")
        return f"{base}/v1/realtime?{urllib.parse.urlencode({'model': self.config.model})}"

    async def _send_json(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None or self._closed:
            raise MossLiveError("MOSS Live WebSocket is not connected", code="not_connected")
        raw = json.dumps(payload, ensure_ascii=False)
        async with self._send_lock:
            if self._ws is None or self._closed:
                raise MossLiveError("MOSS Live WebSocket is closed", code="closed")
            await self._ws.send(raw)

    async def send_audio_pcm16(self, pcm_bytes: bytes) -> None:
        """Send raw 16kHz mono PCM S16LE audio frames upstream."""
        if not pcm_bytes or self._ws is None or self._closed or self._closing:
            return
        async with self._send_lock:
            if self._ws is None or self._closed or self._closing:
                return
            await self._ws.send(pcm_bytes)

    async def connect(self, *, timeout_s: float = 15.0) -> dict[str, Any]:
        if not self.config.api_key:
            raise MossLiveError("未配置 MOSS_API_KEY 环境变量", code="missing_key")

        url = self._build_ws_url()
        headers = {"Authorization": f"Bearer {self.config.api_key}"}
        retry_delays = (0.5, 1.0, 1.8, 2.8)
        per_attempt_timeout = min(timeout_s, 8.0)
        ws = None
        for attempt in range(len(retry_delays) + 1):
            try:
                ws = await asyncio.wait_for(
                    websockets.connect(
                        url,
                        additional_headers=headers,
                        ping_interval=20,
                        ping_timeout=20,
                        max_size=8 * 1024 * 1024,
                    ),
                    timeout=per_attempt_timeout,
                )
                break
            except Exception as exc:
                status = (
                    getattr(getattr(exc, "response", None), "status_code", None)
                    or getattr(exc, "status_code", None)
                )
                transient = (
                    status in (429, 502, 503, 504)
                    or "429" in str(exc)
                    or isinstance(exc, (TimeoutError, asyncio.TimeoutError, OSError))
                )
                if attempt >= len(retry_delays) or not transient:
                    raise
                retry_after = _parse_retry_after(exc)
                if retry_after is not None:
                    delay = retry_after
                else:
                    base = retry_delays[attempt]
                    delay = base + random.uniform(0.0, min(0.35, base * 0.25))
                log.warning("MOSS Live connect attempt %d failed (%s); retrying in %.2fs", attempt + 1, exc, delay)
                await asyncio.sleep(delay)

        self._ws = ws
        self._closed = False
        self._closing = False
        self._ready_event.clear()
        self._ready_error = None
        self._closed_event.clear()

        self._recv_task = asyncio.create_task(self._recv_loop(), name="moss-live-recv")

        attach_payload: dict[str, Any] = {
            "action": "attach_session",
            "session_id": self.config.session_id or None,
            "memory_scope": self.config.memory_scope,
        }
        if self.config.delegation_type and self.config.delegation_type != "none":
            attach_payload["delegation"] = {"type": self.config.delegation_type}
        await self._send_json(attach_payload)

        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            await self.close()
            raise MossLiveError("MOSS Live 握手超时", code="handshake_timeout") from exc

        if self._ready_error is not None:
            err = self._ready_error
            await self.close()
            raise err

        requested = (self.config.session_id or "").strip()
        return {
            "session_id": self.session_id,
            "resumed": bool(requested and self.session_id == requested),
            "actual_model_id": self.actual_model_id,
            "delegation": self.delegation,
            "output_sample_rate": self.output_sample_rate,
            "voice_id": self.config.voice_id,
        }

    async def _send_handshake_step(self, stage: str) -> None:
        if stage == "voice":
            if self.config.voice_id:
                await self._send_json({"action": "change_voice", "voice_name": self.config.voice_id})
            else:
                await self._send_handshake_step("media")
        elif stage == "media":
            await self._send_json({
                "action": "media.configure",
                "output_audio": {"format": "pcm16", "sample_rate": self.config.output_sample_rate},
                "input_audio": {"format": "pcm16"},
                "playback": self.config.playback,
            })
        elif stage == "session_update":
            session_obj: dict[str, Any] = {
                "reply_language": self.config.reply_language,
                "persona": {
                    "name": self.config.persona_name,
                    "aliases": list(self.config.persona_aliases),
                    "prompt": self.config.persona_prompt[:8000],
                },
                "instructions": self.config.instructions[:15500],
                "scenario": {
                    "preset": self.config.scenario_preset,
                    "description": self.config.scenario_description[:3800],
                },
                "tools": list(self.config.tools[:128]),
            }
            if self.config.idle_timeout_s is not None and 5 <= self.config.idle_timeout_s <= 60:
                session_obj["idle_timeout_s"] = self.config.idle_timeout_s
            await self._send_json({"action": "session.update", "session": session_obj})
        elif stage == "finalize":
            await self._send_json({
                "action": "client_context.update",
                "context": {"time_zone": self.config.time_zone},
            })
            out_cfg: dict[str, Any] = {"action": "media.output.configure"}
            if self.config.delivery_lead_ms and 300 <= self.config.delivery_lead_ms <= 10000:
                out_cfg["delivery_lead_ms"] = int(self.config.delivery_lead_ms)
            if self.config.volume_db and abs(float(self.config.volume_db)) > 1e-6:
                out_cfg["volume_db"] = round(max(-20.0, min(16.0, float(self.config.volume_db))), 1)
            if len(out_cfg) > 1:
                await self._send_json(out_cfg)
            await self._send_json({"action": "mic_state", "enabled": True})
            self._ready_event.set()

    async def _recv_loop(self) -> None:
        handshake_done = False
        try:
            async for packet in self._ws:
                self.last_activity_mono = time.monotonic()
                if isinstance(packet, bytes):
                    ctx = self._pending_audio_ctx
                    self._pending_audio_ctx = None
                    if ctx and self._on_audio is not None:
                        try:
                            await self._on_audio(
                                str(ctx.get("run_id") or ""),
                                str(ctx.get("turn_id") or ""),
                                str(ctx.get("chunk_id") or ""),
                                float(ctx.get("duration_ms") or 0.0),
                                packet,
                            )
                        except Exception:
                            log.exception("on_audio callback failed")
                    continue

                try:
                    msg = json.loads(packet)
                except ValueError:
                    continue
                action = str(msg.get("action") or "")
                data = msg.get("data") if isinstance(msg.get("data"), dict) else {}

                if not handshake_done:
                    if action == "session_attached":
                        self.session_id = str(data.get("session_id") or "")
                        self.actual_model_id = str(data.get("actual_model_id") or self.config.model)
                        self.delegation = str(data.get("delegation") or "none")
                        self.attached_mono = time.monotonic()
                        self.last_activity_mono = self.attached_mono
                        await self._send_handshake_step("voice")
                        continue
                    if action == "voice_changed":
                        await self._send_handshake_step("media")
                        continue
                    if action == "media.configured":
                        err = str(data.get("error") or "")
                        if err:
                            self._ready_error = MossLiveError(f"media.configure failed: {err}", code="media_error")
                            self._ready_event.set()
                            return
                        out_cfg = data.get("output_audio") or {}
                        if isinstance(out_cfg.get("sample_rate"), int):
                            self.output_sample_rate = out_cfg["sample_rate"]
                        await self._send_handshake_step("session_update")
                        continue
                    if action == "session.updated":
                        err = str(data.get("error") or "")
                        if err:
                            self._ready_error = MossLiveError(f"session.update failed: {err}", code="session_update_error")
                            self._ready_event.set()
                            return
                        handshake_done = True
                        await self._send_handshake_step("finalize")
                        if self._on_event:
                            await self._emit_safe("session.ready", {
                                "session_id": self.session_id,
                                "actual_model_id": self.actual_model_id,
                                "delegation": self.delegation,
                                "output_sample_rate": self.output_sample_rate,
                            })
                        continue
                    if action == "error":
                        err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
                        code = str(err_obj.get("code") or "error")
                        message = str(err_obj.get("message") or str(data))
                        self._ready_error = MossLiveError(f"MOSS Live handshake error ({code}): {message}", code=code)
                        self._ready_event.set()
                        return

                if action == "response.audio.context":
                    self._pending_audio_ctx = data
                    continue

                if action == "conversation.item.created":
                    item = data.get("item") if isinstance(data.get("item"), dict) else {}
                    item_id = str(item.get("id") or "")
                    call_id = str(item.get("call_id") or "")
                    if item_id and item_id in self._pending_item_futures:
                        fut = self._pending_item_futures.pop(item_id)
                        if not fut.done():
                            fut.set_result(data)
                    if call_id and call_id in self._pending_call_output_futures:
                        fut = self._pending_call_output_futures.pop(call_id)
                        if not fut.done():
                            fut.set_result(data)
                    await self._emit_safe(action, data)
                    continue

                if action == "response.function_call_arguments.done":
                    call_id = str(data.get("call_id") or "")
                    if call_id and call_id not in self._seen_call_ids:
                        self._seen_call_ids.add(call_id)
                        await self._emit_safe("tool.call", data)
                    continue

                if action == "response.done":
                    resp_obj = data.get("response") if isinstance(data.get("response"), dict) else {}
                    for item in resp_obj.get("output") or []:
                        if isinstance(item, dict) and item.get("type") == "function_call":
                            cid = str(item.get("call_id") or "")
                            if cid and cid not in self._seen_call_ids:
                                self._seen_call_ids.add(cid)
                                await self._emit_safe("tool.call", item)
                    continue

                if action == "response.function_call.cancel_requested":
                    cid = str(data.get("call_id") or "")
                    if cid:
                        self._cancelled_call_ids.add(cid)
                    await self._emit_safe(action, data)
                    continue

                if action == "session.closed":
                    self.usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                    await self._emit_safe(action, data)
                    break

                if action == "error":
                    err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
                    if str(err_obj.get("code") or "") == "unsupported_control":
                        continue
                    await self._emit_safe(action, data)
                    continue

                await self._emit_safe(action, data)
        except ConnectionClosed as exc:
            if not handshake_done and self._ready_error is None:
                self._ready_error = MossLiveError(f"MOSS Live 连接提前关闭 ({exc.code})", code=str(exc.code))
                self._ready_event.set()
            elif not self._closing:
                await self._emit_safe("connection.closed", {"code": exc.code, "reason": exc.reason})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("MOSS Live recv loop error")
            if not handshake_done and self._ready_error is None:
                self._ready_error = exc
                self._ready_event.set()
            elif not self._closing:
                await self._emit_safe("connection.error", {"message": str(exc)})
        finally:
            self._closed = True
            self._fail_pending_futures("MOSS Live connection closed")
            self._closed_event.set()

    def _fail_pending_futures(self, reason: str) -> None:
        for pool in (self._pending_item_futures, self._pending_call_output_futures):
            for fut in list(pool.values()):
                if not fut.done():
                    fut.set_exception(MossLiveError(reason, code="closed"))
            pool.clear()

    async def _emit_safe(self, action: str, data: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            await self._on_event(action, data)
        except Exception:
            log.exception("MOSS Live on_event(%s) failed", action)

    def is_call_cancelled(self, call_id: str) -> bool:
        return call_id in self._cancelled_call_ids

    async def set_mic_state(self, enabled: bool) -> None:
        await self._send_json({"action": "mic_state", "enabled": bool(enabled)})

    async def change_voice(self, voice_id: str) -> None:
        self.config.voice_id = voice_id
        await self._send_json({"action": "change_voice", "voice_name": voice_id})

    async def update_scenario(self, preset: str, description: str | None = None) -> None:
        self.config.scenario_preset = preset
        if description is not None:
            self.config.scenario_description = description
        await self._send_json({
            "action": "session.update",
            "session": {
                "scenario": {
                    "preset": self.config.scenario_preset,
                    "description": self.config.scenario_description[:3800],
                },
            },
        })

    async def send_user_text(self, text: str) -> str:
        """Inject a user text message and trigger a spoken + text reply."""
        content = text.strip()[:7900]
        if not content:
            return ""
        item_id = f"u_{uuid.uuid4().hex[:20]}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_item_futures[item_id] = fut
        try:
            await self._send_json({
                "action": "conversation.item.create",
                "item": {"id": item_id, "type": "message", "role": "user", "content": content},
            })
            await asyncio.wait_for(fut, timeout=8.0)
        finally:
            self._pending_item_futures.pop(item_id, None)

        ev_id = f"txt_{uuid.uuid4().hex[:16]}"
        await self._send_json({
            "action": "response.create",
            "event_id": ev_id,
            "response": {
                "instructions": (
                    f"请简洁自然地回答用户刚刚发送的最新指令：「{content}」。"
                    "需要查询时间、调节音量或控制本地音乐时，必须先调用对应工具并按回执回复。"
                ),
                "interrupt": True,
            },
        })
        return ev_id

    async def submit_tool_result(
        self,
        call_id: str,
        output: str | dict[str, Any],
        *,
        trigger_response: bool = True,
    ) -> bool:
        if self.is_call_cancelled(call_id):
            return False
        serialized = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_call_output_futures[call_id] = fut
        try:
            await self._send_json({
                "action": "conversation.item.create",
                "item": {"type": "function_call_output", "call_id": call_id, "output": serialized[:7900]},
            })
            await asyncio.wait_for(fut, timeout=8.0)
        finally:
            self._pending_call_output_futures.pop(call_id, None)

        if trigger_response and not self.is_call_cancelled(call_id):
            await self._send_json({"action": "response.create", "response": {"call_ids": [call_id]}})
        return True

    async def cancel_response(self, *, run_id: str | None = None, event_id: str | None = None) -> None:
        payload: dict[str, Any] = {"action": "response.cancel"}
        if run_id:
            payload["run_id"] = run_id
        elif event_id:
            payload["event_id"] = event_id
        try:
            await self._send_json(payload)
        except MossLiveError:
            pass

    async def report_chunk_completed(self, run_id: str, turn_id: str, chunk_id: str) -> None:
        if self.config.playback != "client" or not run_id or not turn_id or not chunk_id:
            return
        try:
            await self._send_json({
                "action": "playback.chunk.completed",
                "run_id": run_id,
                "turn_id": turn_id,
                "chunk_id": chunk_id,
            })
        except MossLiveError:
            pass

    async def report_playback_completed(self, run_id: str, turn_id: str) -> None:
        if self.config.playback != "client" or not run_id or not turn_id:
            return
        try:
            await self._send_json({"action": "playback.completed", "run_id": run_id, "turn_id": turn_id})
        except MossLiveError:
            pass

    async def report_playback_stopped(
        self,
        run_id: str,
        turn_id: str,
        played_audio_ms: int,
        reason: str = "interrupted",
    ) -> None:
        if self.config.playback != "client" or not run_id or not turn_id:
            return
        try:
            await self._send_json({
                "action": "playback.stopped",
                "run_id": run_id,
                "turn_id": turn_id,
                "played_audio_ms": max(0, int(played_audio_ms)),
                "reason": reason,
            })
        except MossLiveError:
            pass

    async def close(self) -> dict[str, Any]:
        if self._closing and self._closed:
            return dict(self.usage)
        self._closing = True
        ws = self._ws
        if ws is not None and not self._closed:
            try:
                await self._send_json({"action": "session.close"})
                await asyncio.wait_for(self._closed_event.wait(), timeout=5.0)
            except Exception:  # noqa: BLE001
                pass
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self._recv_task is not None and not self._recv_task.done():
            self._recv_task.cancel()
            try:
                await self._recv_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._ws = None
        self._closed = True
        self._fail_pending_futures("closed")
        return dict(self.usage)
