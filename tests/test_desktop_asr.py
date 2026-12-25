"""Offline unit tests for desktop GPU ASR server and zero-VRAM reverse bridge."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import aiohttp
import numpy as np

from asr_gpu import desktop_asr


def _install_asr_server_stubs() -> tuple[dict[str, types.ModuleType | None], list[str]]:
    """Stub optional GPU-only deps (torch/transformers/qwen_asr/fastapi/uvicorn) if absent."""
    saved: dict[str, types.ModuleType | None] = {}
    added: list[str] = []

    def _put(name: str, mod: types.ModuleType) -> None:
        if name not in saved:
            saved[name] = sys.modules.get(name)
            added.append(name)
        sys.modules[name] = mod

    if "torch" not in sys.modules:
        try:
            importlib.import_module("torch")
        except ImportError:
            torch_mod = types.ModuleType("torch")
            torch_mod.bfloat16 = "bfloat16"
            torch_mod.long = "long"
            torch_mod.device = lambda s: s
            torch_mod.inference_mode = lambda: (lambda fn: fn)
            torch_mod.cuda = types.SimpleNamespace(
                CUDAGraph=object,
                get_device_name=lambda idx=0: "MockGPU",
                memory_allocated=lambda: 0,
                memory_reserved=lambda: 0,
                synchronize=lambda: None,
                empty_cache=lambda: None,
            )
            _put("torch", torch_mod)

    if "uvicorn" not in sys.modules:
        try:
            importlib.import_module("uvicorn")
        except ImportError:
            uvicorn_mod = types.ModuleType("uvicorn")
            uvicorn_mod.run = lambda *a, **kw: None
            _put("uvicorn", uvicorn_mod)

    if "fastapi" not in sys.modules:
        try:
            importlib.import_module("fastapi")
        except ImportError:
            fa_mod = types.ModuleType("fastapi")

            class _FastAPI:
                def __init__(self, **kw):
                    pass

                def on_event(self, _ev):
                    return lambda fn: fn

                def get(self, _path):
                    return lambda fn: fn

                def post(self, _path):
                    return lambda fn: fn

                def websocket(self, _path):
                    return lambda fn: fn

            fa_mod.FastAPI = _FastAPI
            fa_mod.Query = lambda default="": default
            fa_mod.Request = object
            fa_mod.WebSocket = object
            fa_mod.WebSocketDisconnect = type("WebSocketDisconnect", (Exception,), {})
            fa_resp = types.ModuleType("fastapi.responses")

            class _JSONResponse:
                def __init__(self, content, status_code=200):
                    self.content = content
                    self.status_code = status_code

            fa_resp.JSONResponse = _JSONResponse
            _put("fastapi", fa_mod)
            _put("fastapi.responses", fa_resp)

    if "transformers" not in sys.modules:
        try:
            importlib.import_module("transformers")
        except ImportError:
            tr_mod = types.ModuleType("transformers")
            tr_mod.Qwen2TokenizerFast = object
            tr_cache = types.ModuleType("transformers.cache_utils")
            tr_cache.StaticCache = object
            _put("transformers", tr_mod)
            _put("transformers.cache_utils", tr_cache)

    if "qwen_asr" not in sys.modules:
        try:
            importlib.import_module("qwen_asr")
        except ImportError:
            qa_mod = types.ModuleType("qwen_asr")
            qa_mod.Qwen3ASRModel = object
            qa_inf = types.ModuleType("qwen_asr.inference")
            qa_utils = types.ModuleType("qwen_asr.inference.utils")

            _supported = {"Chinese", "English", "Japanese", "Korean", "Cantonese"}
            qa_utils._ASR_TEXT_TAG = "<asr_text>"
            qa_utils._LANG_PREFIX = "language "

            def _norm_lang(name: str) -> str:
                s = name.strip()
                if not s:
                    raise ValueError("empty language")
                return s[:1].upper() + s[1:].lower()

            def _val_lang(name: str) -> None:
                if name not in _supported:
                    raise ValueError(f"Unsupported language: {name}")

            def _parse_asr(raw: str, user_language: str | None = None) -> tuple[str, str]:
                if not raw:
                    return "", ""
                s = str(raw).strip()
                if user_language:
                    return user_language, s
                if "<asr_text>" not in s:
                    return "", s
                meta, text = s.split("<asr_text>", 1)
                lang = ""
                for line in meta.splitlines():
                    line = line.strip()
                    if line.lower().startswith("language "):
                        lang = _norm_lang(line[len("language "):])
                        break
                return lang, text.strip()

            qa_utils.normalize_language_name = _norm_lang
            qa_utils.validate_language = _val_lang
            qa_utils.parse_asr_output = _parse_asr
            _put("qwen_asr", qa_mod)
            _put("qwen_asr.inference", qa_inf)
            _put("qwen_asr.inference.utils", qa_utils)

    return saved, added


def _restore_modules(saved: dict[str, types.ModuleType | None], added: list[str]) -> None:
    for name in reversed(added):
        orig = saved.get(name)
        if orig is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = orig


class _CharTokenizer:
    """Deterministic lightweight tokenizer for unit-testing token rollback and eager decode."""

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        return [ord(ch) for ch in text]

    def decode(self, ids: list[int], skip_special_tokens: bool = False) -> str:
        return "".join(chr(i) for i in ids if 0 <= i < 0x110000)


class _DummyTensor:
    def __init__(self, data):
        self._arr = np.asarray(data)

    @property
    def shape(self):
        return self._arr.shape

    def to(self, *args, **kwargs):
        return self

    def __getitem__(self, key):
        return _DummyTensor(self._arr[key])

    def tolist(self):
        return self._arr.tolist()


class TestAsrServerLogic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved_mods, cls._added_mods = _install_asr_server_stubs()
        sys.modules.pop("asr_gpu.asr_server", None)
        cls.mod = importlib.import_module("asr_gpu.asr_server")

    @classmethod
    def tearDownClass(cls):
        sys.modules.pop("asr_gpu.asr_server", None)
        _restore_modules(cls._saved_mods, cls._added_mods)

    def _make_bare_engine(self):
        eng = self.mod.CudaGraphQwen3Asr.__new__(self.mod.CudaGraphQwen3Asr)
        eng.is_r2t2 = True
        eng.quant_mode = "bf16"
        eng.device = "cuda:0"
        eng.dtype = "bfloat16"
        eng._lock = threading.Lock()
        eng.tokenizer = _CharTokenizer()
        eng.wait_token_ids = {124}
        eng.wrapper = types.SimpleNamespace(
            _build_text_prompt=lambda context="", force_language=None: f"<ctx:{context}><lang:{force_language or 'auto'}>",
        )
        return eng

    def test_default_model_dir_is_repo_relative(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DESKTOP_ASR_DIR", None)
            os.environ.pop("QWEN3_ASR_DIR", None)
            resolved = Path(self.mod._resolve_default_model_dir())
            expected_models = Path(self.mod.__file__).resolve().parent.parent / "models"
            self.assertEqual(resolved.parent, expected_models)
            self.assertIn(resolved.name, ("confucius4-r2t2", "qwen3-asr-0.6b"))

    def test_context_echo_guard_and_punct_normalization(self):
        ctx = "客厅灯, 卧室灯, 书房灯, 厨房灯, 空调温度"
        # P1-13: EN comma in context vs ZH comma in decoded text
        self.assertTrue(self.mod._is_context_echo("客厅灯， 卧室灯， 书房灯， 厨房灯， 空调温度", ctx))
        # Exact match & >=3-char contiguous substring
        self.assertTrue(self.mod._is_context_echo("客厅灯", ctx))
        self.assertTrue(self.mod._is_context_echo("客厅灯， 卧室灯， 书房灯", ctx))
        # Partial list echo (>=70% terms from context)
        self.assertTrue(self.mod._is_context_echo("卧室灯， 空调温度， 客厅灯", ctx))
        # Genuine user speech must NOT be dropped
        self.assertFalse(self.mod._is_context_echo("帮我把客厅灯打开一下", ctx))
        self.assertFalse(self.mod._is_context_echo("今天天气怎么样", ctx))
        # Empty context never filters
        self.assertFalse(self.mod._is_context_echo("客厅灯", ""))

    def test_language_short_code_map_and_zero_lookahead(self):
        # P2-02: short language codes resolve to valid full names
        self.assertEqual(self.mod._normalize_force_language("zh"), "Chinese")
        self.assertEqual(self.mod._normalize_force_language("zh-cn"), "Chinese")
        self.assertEqual(self.mod._normalize_force_language("cn"), "Chinese")
        self.assertEqual(self.mod._normalize_force_language("en"), "English")
        self.assertEqual(self.mod._normalize_force_language("en-us"), "English")
        self.assertEqual(self.mod._normalize_force_language("ja"), "Japanese")
        self.assertEqual(self.mod._normalize_force_language("ko"), "Korean")
        self.assertEqual(self.mod._normalize_force_language("yue"), "Cantonese")
        self.assertIsNone(self.mod._normalize_force_language("auto"))
        self.assertIsNone(self.mod._normalize_force_language(""))
        self.assertIsNone(self.mod._normalize_force_language("unknown-lang"))

        eng = self._make_bare_engine()
        st = eng.init_stream(sid="a" * 32, force_language="zh", chunk_ms=160, lookahead_ms=0, unfixed_token_num=1)
        self.assertEqual(st.force_language, "Chinese")
        self.assertEqual(st.lookahead_ms, 0)

    def test_compute_fixed_prefix_never_leaks_language_metadata(self):
        # P1-12: rolling back k=2 on "language Chinese<asr_text>打开" must NOT return "language Chinese"
        eng = self._make_bare_engine()
        self.assertEqual(eng._compute_fixed_prefix("language Chinese<asr_text>打开", 2, None), "")
        self.assertEqual(eng._compute_fixed_prefix("language Chinese", 1, None), "")
        self.assertEqual(eng._compute_fixed_prefix("language Chinese<asr_text>打开客厅", 1, None), "打开客")
        self.assertEqual(eng._compute_fixed_prefix("打开客厅", 1, "Chinese"), "打开客")

    def test_auto_language_header_budget_grows_for_small_chunks(self):
        # P1-11: chunk_ms=80, lookahead_ms=80, auto-language must start >= 8 and grow while waiting for <asr_text>
        eng = self._make_bare_engine()
        st = eng.init_stream(sid="b" * 32, force_language=None, chunk_ms=80, lookahead_ms=80)
        self.assertGreaterEqual(st._max_new_tokens, 8)

        seen_budgets: list[int] = []

        def fake_gen(samples, prompt, *, max_new_tokens=160, stop_on_wait=False):
            seen_budgets.append(max_new_tokens)
            return "language Chinese"

        eng._generate_raw_locked = fake_gen
        eng.stream_feed(st, np.zeros(160 * 16, dtype=np.float32))
        self.assertTrue(seen_budgets)
        self.assertGreaterEqual(seen_budgets[0], 8)
        self.assertGreaterEqual(st._max_new_tokens, 8)
        self.assertEqual(st.text, "")

    def test_trim_rolling_window_parity_and_changed_flag(self):
        # P2-01: non-default chunk_ms=300, lookahead_ms=160 keeps exact sample-to-chunk parity
        eng = self._make_bare_engine()
        st = eng.init_stream(sid="c" * 32, force_language="zh", chunk_ms=300, lookahead_ms=160, unfixed_token_num=0)

        first = int(round((300 + 160) / 1000.0 * 16000))  # 7360
        step = int(round(300 / 1000.0 * 16000))  # 4800
        # Populate > 16s of audio (55 chunks)
        sizes = [first] + [step] * 55
        st.audio_accum = np.zeros(sum(sizes), dtype=np.float32)
        st.chunk_samples = list(sizes)
        st.chunk_text = [f"w{i}" for i in range(len(sizes))]

        eng._trim_rolling_window(st)
        self.assertEqual(st.audio_accum.shape[0], sum(st.chunk_samples))
        self.assertEqual(len(st.chunk_samples), len(st.chunk_text))
        self.assertLess(st.audio_accum.shape[0], sum(sizes))

        # Verify _prev_full_text suppresses duplicate changed=True after rolling window trim
        st2 = eng.init_stream(sid="d" * 32, force_language="zh", chunk_ms=160, lookahead_ms=0, unfixed_token_num=0)
        eng._generate_raw_locked = lambda *a, **kw: "甲乙" if st2.chunk_id == 0 else ""
        r1 = eng.stream_feed(st2, np.zeros(2560, dtype=np.float32))
        r2 = eng.stream_feed(st2, np.zeros(2560, dtype=np.float32))
        self.assertEqual(r1["text"], "甲乙")
        self.assertTrue(r1["changed"])
        self.assertEqual(r2["text"], "甲乙")
        self.assertFalse(r2["changed"])

    def test_stream_feed_and_finish_suppress_context_echo(self):
        # P1-13: context echo filtered in BOTH partial stream_feed and stream_finish
        eng = self._make_bare_engine()
        ctx = "客厅灯, 卧室灯, 书房灯"
        st = eng.init_stream(sid="e" * 32, context=ctx, force_language="zh", chunk_ms=160, lookahead_ms=0, unfixed_token_num=0)
        eng._generate_raw_locked = lambda *a, **kw: "客厅灯， 卧室灯"
        partial = eng.stream_feed(st, np.zeros(2560, dtype=np.float32))
        self.assertEqual(partial["text"], "")
        self.assertEqual(partial["new_fixed"], "")
        eng._generate_raw_locked = lambda *a, **kw: ""
        final = eng.stream_finish(st)
        self.assertEqual(final["text"], "")

    def test_eager_fallback_passes_eos_and_wait_stop_ids(self):
        # P1-14: when seq_len + max_new_tokens >= MAX_CACHE, pass eos_token_id=sorted(stop_ids) & truncate
        eng = self._make_bare_engine()
        captured_kwargs: list[dict] = []

        class _FakeThinker:
            def generate(self, **kw):
                captured_kwargs.append(kw)
                seq_len = kw["input_ids"].shape[1]
                # Emit "A", "B", wait("|"=124), "C", EOS(151645)
                out = list(range(seq_len)) + [ord("A"), ord("B"), 124, ord("C"), 151645]
                return _DummyTensor([out])

        eng.thinker = _FakeThinker()
        eng.wrapper.processor = lambda **kw: {
            "input_ids": _DummyTensor([[1] * (self.mod.MAX_CACHE - 4)]),
            "attention_mask": _DummyTensor([[1] * (self.mod.MAX_CACHE - 4)]),
            "input_features": _DummyTensor([[[0.0]]]),
            "feature_attention_mask": _DummyTensor([[1]]),
        }

        out_wait = eng._generate_raw_locked(np.zeros(1600, dtype=np.float32), "p", max_new_tokens=16, stop_on_wait=True)
        self.assertEqual(out_wait, "AB")
        self.assertEqual(captured_kwargs[-1]["eos_token_id"], sorted(self.mod.EOS_IDS | eng.wait_token_ids))

        out_nowait = eng._generate_raw_locked(np.zeros(1600, dtype=np.float32), "p", max_new_tokens=16, stop_on_wait=False)
        self.assertEqual(out_nowait, "AB|C")
        self.assertEqual(captured_kwargs[-1]["eos_token_id"], sorted(self.mod.EOS_IDS))


class _FakeWS:
    """In-memory async WS supporting async-for iteration and send capture."""

    def __init__(self):
        self.in_q: asyncio.Queue[aiohttp.WSMessage | None] = asyncio.Queue()
        self.sent: list[tuple[str, object]] = []
        self.closed = False
        self.close_code: int | None = None

    def push_text(self, text: str) -> None:
        self.in_q.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, text, None))

    def push_json(self, obj: dict) -> None:
        self.push_text(json.dumps(obj))

    def push_bytes(self, data: bytes) -> None:
        self.in_q.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, data, None))

    def push_eof(self) -> None:
        self.in_q.put_nowait(None)

    async def send_str(self, data: str) -> None:
        self.sent.append(("str", data))

    async def send_json(self, data: dict) -> None:
        self.sent.append(("json", data))

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(("bytes", data))

    async def close(self, code: int = 1000) -> None:
        self.closed = True
        self.close_code = code
        self.in_q.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.in_q.get()
        if item is None:
            raise StopAsyncIteration
        return item


class _FakeResponse:
    def __init__(self, status: int, data: dict):
        self.status = status
        self._data = data

    async def json(self):
        return self._data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeLocalClient:
    def __init__(self, health_resp: dict | None = None, on_post=None):
        self.health_resp = health_resp
        self.on_post = on_post
        self.local_sockets: list[_FakeWS] = []

    def get(self, url, **kwargs):
        if self.health_resp is None:
            return _FakeResponse(503, {"available": False})
        return _FakeResponse(200, self.health_resp)

    def post(self, url, **kwargs):
        if self.on_post is not None:
            return self.on_post(url, **kwargs)
        return _FakeResponse(200, {"text": "ok"})

    async def ws_connect(self, url, **kwargs):
        ws = _FakeWS()
        self.local_sockets.append(ws)
        return ws


class TestDesktopBridge(unittest.IsolatedAsyncioTestCase):
    def test_config_resolution_and_tls_validation(self):
        with tempfile.TemporaryDirectory() as td:
            priv = Path(td)
            (priv / "host.txt").write_text("127.0.0.1:8443\n", encoding="utf-8")
            (priv / "gateway.pem").write_text("DUMMY", encoding="utf-8")
            tok = "a" * 64
            (priv / "asr").write_text(tok + "\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=False):
                for k in ("R1_ASR_ENDPOINT", "R1_CA_CERT", "R1_ASR_TOKEN", "R1_ASR_TOKEN_FILE"):
                    os.environ.pop(k, None)
                self.assertEqual(desktop_asr.resolve_endpoint(private_dir=priv), "wss://127.0.0.1:8443/pc/asr-v1")
                self.assertEqual(desktop_asr.resolve_ca_cert(private_dir=priv), priv / "gateway.pem")
                self.assertEqual(desktop_asr.resolve_asr_token(private_dir=priv), tok)
                with self.assertRaises(ValueError):
                    desktop_asr.resolve_endpoint("ws://127.0.0.1:8443/pc/asr-v1", private_dir=priv)

    async def test_handshake_ready_asr1_vs_asr2_and_stream_hello(self):
        # P2-05: ready:asr2 ONLY when streaming & is_r2t2; always send stream.hello metadata
        for health, expected_ready in (
            ({"available": True, "streaming": True, "is_r2t2": True, "model": "Confucius4-R2T2-1.7B", "quant": "bf16"}, "ready:asr2"),
            ({"available": True, "streaming": False, "is_r2t2": False, "model": "qwen3-asr-0.6b", "quant": "bf16"}, "ready:asr1"),
            ({"available": True, "streaming": True, "is_r2t2": False, "model": "qwen3-asr-0.6b", "quant": "bf16"}, "ready:asr1"),
        ):
            nas_ws = _FakeWS()
            nas_ws.push_eof()
            client = _FakeLocalClient(health_resp=health)
            await desktop_asr.connected(nas_ws, client, health)
            self.assertEqual(nas_ws.sent[0], ("str", expected_ready))
            self.assertEqual(nas_ws.sent[1][0], "json")
            hello = nas_ws.sent[1][1]
            self.assertEqual(hello["op"], "stream.hello")
            self.assertEqual(hello["model"], health["model"])
            self.assertEqual(hello["is_r2t2"], health["is_r2t2"])
            self.assertEqual(hello["quant"], health["quant"])

    async def test_per_sid_dedicated_ws_isolation_and_zero_lookahead(self):
        # P0-01 + P2-02: late final from SID A must NEVER be attributed to SID B; lookahead_ms=0 preserved
        health = {"available": True, "streaming": True, "is_r2t2": True, "model": "R2T2", "quant": "bf16"}
        nas_ws = _FakeWS()
        client = _FakeLocalClient(health_resp=health)
        sid_a = "11" * 16
        sid_b = "22" * 16

        task = asyncio.create_task(desktop_asr.connected(nas_ws, client, health))
        nas_ws.push_json({"op": "stream.start", "sid": sid_a, "chunk_ms": 160, "lookahead_ms": 0, "unfixed_token_num": 1})
        await asyncio.sleep(0.02)
        self.assertEqual(len(client.local_sockets), 1)
        ws_a = client.local_sockets[0]
        # Verify lookahead_ms=0 was preserved (P2-02)
        self.assertEqual(ws_a.sent[0][1]["lookahead_ms"], 0)

        # Start SID B before SID A finishes -> bridge closes ws_a and opens dedicated ws_b
        nas_ws.push_json({"op": "stream.start", "sid": sid_b, "chunk_ms": 160, "lookahead_ms": 160})
        await asyncio.sleep(0.02)
        self.assertEqual(len(client.local_sockets), 2)
        ws_b = client.local_sockets[1]
        self.assertTrue(ws_a.closed)

        # Even if ws_a pushes a late final, it cannot reach nas_ws as sid_b;
        # and if ws_b receives a mismatched sid_a payload, it is ignored
        ws_b.push_json({"type": "final", "sid": sid_a, "text": "stale from A", "asr_ms": 5})
        ws_b.push_json({"type": "final", "sid": sid_b, "text": "fresh from B", "asr_ms": 9})
        await asyncio.sleep(0.02)
        nas_ws.push_eof()
        await task

        finals = [msg for kind, msg in nas_ws.sent if kind == "json" and msg.get("op") == "stream.final"]
        errors = [msg for kind, msg in nas_ws.sent if kind == "json" and msg.get("op") == "stream.error"]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["sid"], sid_b)
        self.assertEqual(finals[0]["text"], "fresh from B")
        # Normal final must NOT emit a spurious stream.error
        self.assertEqual(errors, [])

    async def test_local_drop_emits_stream_error_and_closes_when_unhealthy(self):
        # P0-03: unexpected local WS EOF emits stream.error immediately and closes nas_ws(1011) if /health fails
        health = {"available": True, "streaming": True, "is_r2t2": True, "model": "R2T2", "quant": "bf16"}
        nas_ws = _FakeWS()
        client = _FakeLocalClient(health_resp=None)  # /health reports down when drop happens
        sid = "33" * 16

        task = asyncio.create_task(desktop_asr.connected(nas_ws, client, health))
        nas_ws.push_json({"op": "stream.start", "sid": sid})
        await asyncio.sleep(0.02)
        self.assertEqual(len(client.local_sockets), 1)

        # Simulate GPU server crash / unexpected EOF on local WS
        client.local_sockets[0].push_eof()
        await asyncio.sleep(0.05)
        await task

        errors = [msg for kind, msg in nas_ws.sent if kind == "json" and msg.get("op") == "stream.error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["sid"], sid)
        self.assertEqual(errors[0]["reason"], "local_closed")
        self.assertTrue(nas_ws.closed)
        self.assertEqual(nas_ws.close_code, 1011)

    async def test_oneshot_asr1_does_not_block_stm1_stream(self):
        # P1-07: slow ASR1 oneshot must NOT stall concurrent STM1 streaming
        health = {"available": True, "streaming": True, "is_r2t2": True, "model": "R2T2", "quant": "bf16"}
        release_oneshot = asyncio.Event()

        class _SlowPost:
            async def __aenter__(self):
                await release_oneshot.wait()
                return _FakeResponse(200, {"text": "oneshot done"})

            async def __aexit__(self, *args):
                return False

        nas_ws = _FakeWS()
        client = _FakeLocalClient(health_resp=health, on_post=lambda url, **kw: _SlowPost())
        req_id = bytes.fromhex("44" * 16)
        sid_bytes = bytes.fromhex("55" * 16)
        sid_hex = sid_bytes.hex()

        task = asyncio.create_task(desktop_asr.connected(nas_ws, client, health))
        # Send slow ASR1 frame (>= 1620 bytes)
        nas_ws.push_bytes(b"ASR1" + req_id + (b"\x00\x01" * 1000))
        await asyncio.sleep(0.01)

        # While ASR1 is still blocked, STM1 stream must start, forward PCM, and finish cleanly
        nas_ws.push_json({"op": "stream.start", "sid": sid_hex})
        await asyncio.sleep(0.02)
        self.assertEqual(len(client.local_sockets), 1)
        lws = client.local_sockets[0]

        pcm_chunk = b"\x02\x00" * 160
        nas_ws.push_bytes(b"STM1" + sid_bytes + pcm_chunk)
        nas_ws.push_json({"op": "stream.finish", "sid": sid_hex})
        await asyncio.sleep(0.02)

        self.assertIn(("bytes", pcm_chunk), lws.sent)
        self.assertIn(("json", {"type": "finish", "sid": sid_hex}), lws.sent)

        lws.push_json({"type": "final", "sid": sid_hex, "text": "stream ok", "asr_ms": 12})
        await asyncio.sleep(0.02)
        finals = [m for k, m in nas_ws.sent if k == "json" and m.get("op") == "stream.final"]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["text"], "stream ok")

        # Now release oneshot and verify its response arrives too
        release_oneshot.set()
        await asyncio.sleep(0.03)
        oneshots = [m for k, m in nas_ws.sent if k == "json" and m.get("id") == req_id.hex()]
        self.assertEqual(len(oneshots), 1)
        self.assertEqual(oneshots[0]["text"], "oneshot done")

        nas_ws.push_eof()
        await task


if __name__ == "__main__":
    unittest.main()
