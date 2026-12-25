"""Pinned outbound-only R1 ASR channel. Zero local GPU VRAM — proxies to localhost:9881.

Supports BOTH:
  - Legacy one-shot ASR1 frames (dispatched on a background task so they never block streaming)
  - True streaming STM1/JSON frames proxied to ws://127.0.0.1:9881/ws/stream with native SID binding
    and immediate stream.error + reconnect on local GPU engine drop.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import logging
import os
import ssl
import sys
from pathlib import Path
from typing import Any

import aiohttp

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
PRIVATE_DIR = REPO_ROOT / "private"

_DEFAULT_PORT = (os.environ.get("DESKTOP_ASR_PORT") or os.environ.get("QWEN3_ASR_PORT") or "9881").strip()
LOCAL_ASR_HTTP = os.environ.get("LOCAL_ASR_HTTP", f"http://127.0.0.1:{_DEFAULT_PORT}").rstrip("/")
LOCAL_ASR_WS = os.environ.get("LOCAL_ASR_WS", f"ws://127.0.0.1:{_DEFAULT_PORT}/ws/stream")
MAX_BYTES = 20 + 2 * 16000 * 30
BRIDGE_MUTEX_NAME = r"Local\VoiceAgentR1DesktopAsrBridge-v1"

_mutex_handle: Any = None


def resolve_endpoint(explicit: str | None = None, *, private_dir: Path = PRIVATE_DIR) -> str:
    raw = (explicit or os.environ.get("R1_ASR_ENDPOINT") or "").strip()
    if not raw:
        host_file = private_dir / "host.txt"
        if not host_file.is_file():
            raise RuntimeError(
                f"Missing R1_ASR_ENDPOINT and {host_file}; set R1_ASR_ENDPOINT=wss://<gateway-ip>:8443/pc/asr-v1"
            )
        host = host_file.read_text(encoding="utf-8").strip()
        if not host:
            raise RuntimeError(f"Empty host entry in {host_file}")
        raw = f"wss://{host}/pc/asr-v1"
    if not raw.startswith("wss://"):
        raise ValueError("R1_ASR_ENDPOINT must use wss:// (TLS required)")
    return raw


def resolve_ca_cert(explicit: str | None = None, *, private_dir: Path = PRIVATE_DIR) -> Path:
    raw = (explicit or os.environ.get("R1_CA_CERT") or "").strip()
    path = Path(raw) if raw else (private_dir / "gateway.pem")
    if not path.is_file():
        raise RuntimeError(f"Missing pinned gateway CA certificate: {path}")
    return path


def resolve_asr_token(
    explicit_file: str | None = None,
    *,
    private_dir: Path = PRIVATE_DIR,
) -> str:
    if not explicit_file:
        env_tok = (os.environ.get("R1_ASR_TOKEN") or "").strip()
        if env_tok:
            if len(env_tok) < 32:
                raise RuntimeError("R1_ASR_TOKEN must be at least 32 characters")
            return env_tok
    raw_file = (explicit_file or os.environ.get("R1_ASR_TOKEN_FILE") or "").strip()
    token_path = Path(raw_file) if raw_file else (private_dir / "asr")
    if not token_path.is_file():
        raise RuntimeError(f"Missing desktop ASR bearer token file: {token_path}")
    token = token_path.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise RuntimeError(f"Desktop ASR token in {token_path} is too short (expected >= 32 chars)")
    return token


async def reject_redirect(session, ctx, params):
    raise ConnectionError("No redirects permitted")


async def check_local_health(
    local_client: aiohttp.ClientSession,
    *,
    local_http: str | None = None,
) -> dict | None:
    base = (local_http or LOCAL_ASR_HTTP).rstrip("/")
    try:
        async with local_client.get(f"{base}/health", timeout=aiohttp.ClientTimeout(total=2)) as r:
            if r.status == 200:
                data = await r.json()
                if isinstance(data, dict) and data.get("available"):
                    return data
    except Exception:
        pass
    return None


async def oneshot_transcribe(
    local_client: aiohttp.ClientSession,
    pcm_i16: bytes,
    language: str = "Chinese",
    *,
    local_http: str | None = None,
) -> str:
    base = (local_http or LOCAL_ASR_HTTP).rstrip("/")
    params = {"fmt": "i16"}
    if language:
        params["language"] = language
    async with local_client.post(
        f"{base}/transcribe",
        params=params,
        data=pcm_i16,
        headers={"Content-Type": "application/octet-stream"},
        timeout=aiohttp.ClientTimeout(total=8),
    ) as r:
        if r.status != 200:
            return ""
        data = await r.json()
        text = " ".join(str(data.get("text") or "").split())
        return text if 0 < len(text) <= 640 else ""


async def connected(
    nas_ws: aiohttp.ClientWebSocketResponse,
    local_client: aiohttp.ClientSession,
    health: dict,
    *,
    local_http: str | None = None,
    local_ws_url: str | None = None,
):
    http_url = (local_http or LOCAL_ASR_HTTP).rstrip("/")
    ws_url = local_ws_url or LOCAL_ASR_WS
    supports_stream = bool(health.get("available", True) and health.get("streaming") and health.get("is_r2t2"))
    await nas_ws.send_str("ready:asr2" if supports_stream else "ready:asr1")

    local_ws: aiohttp.ClientWebSocketResponse | None = None
    active_sid: str = ""
    relay_task: asyncio.Task | None = None
    oneshot_sem = asyncio.Semaphore(2)
    bg_tasks: set[asyncio.Task] = set()
    ws_send_lock = asyncio.Lock()

    async def safe_send_json(payload: dict) -> None:
        if nas_ws.closed:
            return
        async with ws_send_lock:
            if not nas_ws.closed:
                await nas_ws.send_json(payload)

    await safe_send_json(
        {
            "op": "stream.hello",
            "model": str(health.get("model") or "")[:120],
            "is_r2t2": bool(health.get("is_r2t2")),
            "quant": str(health.get("quant") or "")[:32],
        }
    )

    async def close_local_stream():
        nonlocal local_ws, active_sid, relay_task
        active_sid = ""
        if relay_task is not None and not relay_task.done():
            relay_task.cancel()
            await asyncio.gather(relay_task, return_exceptions=True)
        relay_task = None
        if local_ws is not None and not local_ws.closed:
            try:
                await local_ws.close()
            except Exception:
                pass
        local_ws = None

    async def open_local_stream_for_sid(sid: str) -> aiohttp.ClientWebSocketResponse:
        """Open a dedicated local WS per SID (guarantees zero cross-utterance delta/final mixup)."""
        nonlocal local_ws, active_sid, relay_task
        await close_local_stream()
        lws = await local_client.ws_connect(
            ws_url,
            heartbeat=15,
            compress=0,
            timeout=aiohttp.ClientWSTimeout(ws_close=2.0),
        )
        local_ws = lws
        active_sid = sid
        bound_sid = sid  # Immutable closure binding — never reads mutable active_sid

        async def _pump_local_to_nas():
            got_final = False
            try:
                async for lmsg in lws:
                    if lmsg.type != aiohttp.WSMsgType.TEXT:
                        break
                    payload = json.loads(lmsg.data)
                    if not isinstance(payload, dict):
                        continue
                    resp_sid = str(payload.get("sid") or "")
                    if resp_sid and resp_sid != bound_sid:
                        continue
                    ptype = payload.get("type")
                    if ptype == "delta":
                        await safe_send_json(
                            {
                                "op": "stream.delta",
                                "sid": bound_sid,
                                "text": str(payload.get("text") or "")[:640],
                                "fixed": str(payload.get("fixed") or "")[:640],
                                "new_fixed": str(payload.get("new_fixed") or "")[:200],
                                "changed": bool(payload.get("changed")),
                                "trailing_silent_ms": int(payload.get("trailing_silent_ms") or 0),
                                "asr_ms": int(payload.get("asr_ms") or 0),
                            }
                        )
                    elif ptype == "final":
                        got_final = True
                        await safe_send_json(
                            {
                                "op": "stream.final",
                                "sid": bound_sid,
                                "text": str(payload.get("text") or "")[:640],
                                "asr_ms": int(payload.get("asr_ms") or 0),
                            }
                        )
                        return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.warning("Local ASR stream pump error: %s", type(exc).__name__)
            finally:
                # If local GPU WS died unexpectedly while this SID was still active, notify gateway
                # immediately AND tear down the channel if local health is gone.
                if not got_final and active_sid == bound_sid and not nas_ws.closed:
                    try:
                        await safe_send_json({"op": "stream.error", "sid": bound_sid, "reason": "local_closed"})
                    except Exception:
                        pass
                    if not await check_local_health(local_client, local_http=http_url):
                        try:
                            await nas_ws.close(code=1011)
                        except Exception:
                            pass

        relay_task = asyncio.create_task(_pump_local_to_nas())
        return lws

    async def handle_oneshot_frame(frame: bytes) -> None:
        ident = frame[4:20].hex()
        pcm = frame[20:]
        async with oneshot_sem:
            try:
                text = await oneshot_transcribe(local_client, pcm, local_http=http_url)
            except Exception:
                text = ""
            try:
                await safe_send_json({"id": ident, "text": text})
            except Exception:
                pass

    try:
        async for msg in nas_ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                frame = msg.data
                if frame.startswith(b"ASR1"):
                    if not 1620 <= len(frame) <= MAX_BYTES or len(frame) % 2:
                        return
                    task = asyncio.create_task(handle_oneshot_frame(frame))
                    bg_tasks.add(task)
                    task.add_done_callback(bg_tasks.discard)
                elif frame.startswith(b"STM1"):
                    if len(frame) < 22 or len(frame) % 2:
                        continue
                    sid = frame[4:20].hex()
                    if sid != active_sid:
                        continue
                    if local_ws is None or local_ws.closed or relay_task is None or relay_task.done():
                        await safe_send_json({"op": "stream.error", "sid": sid, "reason": "local_down"})
                        await close_local_stream()
                        if not await check_local_health(local_client, local_http=http_url):
                            return
                        continue
                    try:
                        await local_ws.send_bytes(frame[20:])
                    except Exception:
                        await safe_send_json({"op": "stream.error", "sid": sid, "reason": "send_failed"})
                        await close_local_stream()
                        return
                else:
                    return
            elif msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    cmd = json.loads(msg.data)
                except ValueError:
                    return
                if not isinstance(cmd, dict):
                    return
                op = cmd.get("op")
                sid = str(cmd.get("sid") or "")
                if op == "stream.start":
                    if not sid or len(sid) != 32:
                        continue
                    try:
                        lws = await open_local_stream_for_sid(sid)
                        chunk_ms = int(cmd["chunk_ms"]) if cmd.get("chunk_ms") is not None else 160
                        lookahead_ms = int(cmd["lookahead_ms"]) if cmd.get("lookahead_ms") is not None else 160
                        unfixed_n = int(cmd["unfixed_token_num"]) if cmd.get("unfixed_token_num") is not None else 1
                        await lws.send_json(
                            {
                                "type": "start",
                                "sid": sid,
                                "context": str(cmd.get("context") or "")[:1024],
                                "language": str(cmd.get("language") or "")[:32],
                                "chunk_ms": chunk_ms,
                                "lookahead_ms": lookahead_ms,
                                "unfixed_token_num": unfixed_n,
                            }
                        )
                    except Exception:
                        await safe_send_json({"op": "stream.error", "sid": sid, "reason": "start_failed"})
                        await close_local_stream()
                        return
                elif op == "stream.finish":
                    if sid == active_sid:
                        if local_ws is None or local_ws.closed or relay_task is None or relay_task.done():
                            await safe_send_json({"op": "stream.error", "sid": sid, "reason": "local_down"})
                            await close_local_stream()
                        else:
                            try:
                                await local_ws.send_json({"type": "finish", "sid": sid})
                            except Exception:
                                await safe_send_json({"op": "stream.error", "sid": sid, "reason": "finish_failed"})
                                await close_local_stream()
                elif op == "stream.cancel":
                    if sid == active_sid:
                        await close_local_stream()
            else:
                break
    finally:
        await close_local_stream()
        for t in list(bg_tasks):
            if not t.done():
                t.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)


async def launch(
    *,
    endpoint: str | None = None,
    ca_cert: str | None = None,
    token_file: str | None = None,
    local_http: str | None = None,
    local_ws_url: str | None = None,
) -> None:
    target_endpoint = resolve_endpoint(endpoint)
    cert_path = resolve_ca_cert(ca_cert)
    token = resolve_asr_token(token_file)
    http_url = (local_http or LOCAL_ASR_HTTP).rstrip("/")
    ws_url = local_ws_url or LOCAL_ASR_WS

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile=str(cert_path))
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(reject_redirect)

    async with aiohttp.ClientSession(trust_env=False) as local_client:
        async with aiohttp.ClientSession(
            trust_env=False,
            trace_configs=[trace],
            timeout=aiohttp.ClientTimeout(total=10, sock_connect=4),
        ) as nas_client:
            while True:
                health = await check_local_health(local_client, local_http=http_url)
                if health is not None:
                    try:
                        async with nas_client.ws_connect(
                            target_endpoint,
                            ssl=tls,
                            heartbeat=6,
                            max_msg_size=MAX_BYTES + 1,
                            compress=0,
                            autoclose=True,
                            headers={"Authorization": "Bearer " + token},
                        ) as ws:
                            logging.info(
                                "Paired desktop ASR online (%s -> %s)",
                                health.get("model", ""),
                                target_endpoint,
                            )
                            await connected(
                                ws,
                                local_client,
                                health,
                                local_http=http_url,
                                local_ws_url=ws_url,
                            )
                    except Exception as exc:
                        logging.warning("Desktop ASR channel reconnect: %s", type(exc).__name__)
                await asyncio.sleep(3)


def _acquire_single_instance_mutex() -> bool:
    """Acquire Windows named mutex to prevent duplicate desktop bridge processes."""
    global _mutex_handle
    if sys.platform != "win32":
        return True
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    _mutex_handle = kernel.CreateMutexW(None, 0, BRIDGE_MUTEX_NAME)
    if not _mutex_handle or ctypes.get_last_error() == 183:
        return False
    return True


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Zero-VRAM outbound desktop ASR bridge for VoiceAgent-R1")
    parser.add_argument("--endpoint", default=None, help="Gateway WSS endpoint (default: R1_ASR_ENDPOINT or private/host.txt)")
    parser.add_argument("--ca-cert", default=None, help="Pinned gateway CA certificate path (default: R1_CA_CERT or private/gateway.pem)")
    parser.add_argument("--token-file", default=None, help="Bearer token file path (default: R1_ASR_TOKEN_FILE or private/asr)")
    parser.add_argument("--local-http", default=None, help=f"Local GPU ASR HTTP URL (default: {LOCAL_ASR_HTTP})")
    parser.add_argument("--local-ws", default=None, help=f"Local GPU ASR WS URL (default: {LOCAL_ASR_WS})")
    return parser.parse_args(argv)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    args = _parse_args()
    if not _acquire_single_instance_mutex():
        sys.exit(0)
    asyncio.run(
        launch(
            endpoint=args.endpoint,
            ca_cert=args.ca_cert,
            token_file=args.token_file,
            local_http=args.local_http,
            local_ws_url=args.local_ws,
        )
    )
