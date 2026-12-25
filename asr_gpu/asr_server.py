"""Unified low-latency local GPU ASR microservice (Confucius4-R2T2 1.7B / Qwen3-ASR + CUDA Graph).

Supports BOTH:
  - One-shot HTTP POST /transcribe (backwards compatible, bounded body)
  - True stable-prefix streaming WebSocket /ws/stream (Confucius4-R2T2 LSP algorithm, native sid)

Runs as a single shared GPU engine on 127.0.0.1:9881 guarded by a Windows named mutex so
local clients and desktop_asr.py share ONE VRAM footprint and never double-load weights.
"""
from __future__ import annotations

import asyncio
import ctypes
import gc
import json
import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import torch
import uvicorn
from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from transformers import Qwen2TokenizerFast
from transformers.cache_utils import StaticCache

from qwen_asr import Qwen3ASRModel
from qwen_asr.inference.utils import (
    _ASR_TEXT_TAG,
    _LANG_PREFIX,
    normalize_language_name,
    parse_asr_output,
    validate_language,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("desktop-asr-gpu")

SAMPLE_RATE = 16000
MAX_CACHE = 1536
MAX_NEW_TOKENS_ONESHOT = 160
MAX_ONESHOT_SAMPLES = SAMPLE_RATE * 30
MAX_HTTP_BODY_BYTES = MAX_ONESHOT_SAMPLES * 4 + 64
MAX_WS_FRAME_BYTES = SAMPLE_RATE * 2 * 2  # max 2s PCM16 per WS frame
MAX_CONTEXT_CHARS = 1024
EOS_IDS = {151645, 151643}
SERVER_MUTEX_NAME = r"Local\VoiceAgentR1DesktopAsrServer-v1"

_EN2ZH_PUNCT = {",": "，", ".": "。", "!": "！", "?": "？", ";": "；", ":": "：", "(": "（", ")": "）"}
_ZH2EN_PUNCT = {v: k for k, v in _EN2ZH_PUNCT.items()}
_ALL_PUNCT_PAT = re.compile(r"[,\.!?;:()\uff0c\u3002\uff01\uff1f\uff1b\uff1a\uff08\uff09]")
_LANG_SHORT_MAP = {
    "zh": "Chinese",
    "zh-cn": "Chinese",
    "cn": "Chinese",
    "en": "English",
    "en-us": "English",
    "ja": "Japanese",
    "jp": "Japanese",
    "ko": "Korean",
    "kr": "Korean",
    "yue": "Cantonese",
    "auto": "",
}

_mutex_handle: Any = None


def _resolve_default_model_dir() -> str:
    env_dir = (os.environ.get("DESKTOP_ASR_DIR") or os.environ.get("QWEN3_ASR_DIR") or "").strip()
    if env_dir:
        return env_dir
    models_dir = Path(__file__).resolve().parent.parent / "models"
    r2t2_dir = models_dir / "confucius4-r2t2"
    if (r2t2_dir / "model.safetensors").is_file():
        return str(r2t2_dir)
    return str(models_dir / "qwen3-asr-0.6b")


def _resolve_listen_port() -> int:
    raw = (os.environ.get("DESKTOP_ASR_PORT") or os.environ.get("QWEN3_ASR_PORT") or "9881").strip()
    return int(raw)


def _normalize_punct_by_context(text: str) -> str:
    def _replace(m: re.Match[str]) -> str:
        punct = m.group()
        pos = m.start()
        prev_char = ""
        for i in range(pos - 1, -1, -1):
            if not text[i].isspace():
                prev_char = text[i]
                break
        if not prev_char:
            return punct
        if "\u4e00" <= prev_char <= "\u9fff":
            return _EN2ZH_PUNCT.get(punct, punct)
        if prev_char.isascii() and (prev_char.isalnum() or prev_char in "\"'"):
            return _ZH2EN_PUNCT.get(punct, punct)
        return punct

    return _ALL_PUNCT_PAT.sub(_replace, text)


def _normalize_compare_text(text: str) -> str:
    norm = _normalize_punct_by_context(text or "")
    norm = re.sub(r"\s+", "", norm)
    return norm.strip("，。！？；：、,.!?;: ")


def _is_context_echo(text: str, context: str) -> bool:
    if not text or not context:
        return False
    t_norm = _normalize_compare_text(text)
    c_norm = _normalize_compare_text(context)
    if not t_norm or not c_norm:
        return False
    # Exact match or any >=3-char contiguous prefix/substring echo of the hotword prompt
    if t_norm == c_norm or (len(t_norm) >= 3 and t_norm in c_norm):
        return True
    # Partial list echo (e.g. "客厅, 卧室， 书房， 厨房，" echoing a subset of a hotword list)
    c_terms = {
        _normalize_compare_text(p)
        for p in re.split(r"[,，、;；\s]+", context)
        if _normalize_compare_text(p)
    }
    t_terms = [
        _normalize_compare_text(p)
        for p in re.split(r"[,，、;；\s]+", text)
        if _normalize_compare_text(p)
    ]
    if len(t_terms) >= 2 and c_terms:
        hits = sum(1 for tok in t_terms if tok in c_terms)
        if hits >= 2 and (hits / len(t_terms)) >= 0.70:
            return True
    return False


def _normalize_force_language(raw_lang: str | None) -> str | None:
    if not raw_lang:
        return None
    s = raw_lang.strip()
    if not s:
        return None
    mapped = _LANG_SHORT_MAP.get(s.lower(), s)
    if not mapped:
        return None
    try:
        ln = normalize_language_name(mapped)
        validate_language(ln)
        return ln
    except Exception:
        return None


def _parse_language_output(raw: str, user_language: str | None = None) -> tuple[str, str]:
    if not raw:
        return "", ""
    s = str(raw).rstrip() if user_language == "English" else str(raw).strip()
    if not s:
        return "", ""
    if user_language:
        return user_language, s
    if _ASR_TEXT_TAG not in s:
        return "", s.strip()
    meta_part, text_part = s.split(_ASR_TEXT_TAG, 1)
    if "language none" in meta_part.lower():
        t = text_part.strip()
        return ("", t) if t else ("", "")
    lang = ""
    for line in meta_part.splitlines():
        line = line.strip()
        if line.lower().startswith(_LANG_PREFIX):
            val = line[len(_LANG_PREFIX):].strip()
            if val:
                lang = normalize_language_name(val)
            break
    return lang, text_part.strip()


def _last_unit_is_chinese(text: str) -> bool:
    for ch in reversed(text or ""):
        if ch.isspace() or ch in "，。！？、；：,.!?;:|":
            continue
        return "\u4e00" <= ch <= "\u9fff"
    return False


@dataclass
class R2T2StreamState:
    sid: str
    context: str
    force_language: str | None
    prompt_raw: str
    chunk_ms: int = 160
    lookahead_ms: int = 160
    unfixed_token_num: int = 1
    chunk_id: int = 0
    buffer: np.ndarray = field(default_factory=lambda: np.zeros((0,), dtype=np.float32))
    audio_accum: np.ndarray = field(default_factory=lambda: np.zeros((0,), dtype=np.float32))
    language: str = ""
    text: str = ""
    _raw_decoded: str = ""
    chunk_text: list[str] = field(default_factory=list)
    chunk_samples: list[int] = field(default_factory=list)
    last_fixed_text: str = ""
    _prev_full_text: str = ""
    _prev_chunk_text: str = ""
    trailing_silent_ms: int = 0
    _max_new_tokens: int = 4


class CudaGraphQwen3Asr:
    """CUDA-Graph accelerated Qwen3-ASR / Confucius4-R2T2 engine (one-shot + true streaming)."""

    def __init__(self, model_dir: str) -> None:
        self.model_dir = str(model_dir)
        self.is_r2t2 = "r2t2" in Path(self.model_dir).name.lower() or "confucius" in Path(self.model_dir).name.lower()
        want_quant = os.environ.get("DESKTOP_ASR_QUANT", "bf16").strip().lower()
        self.quant_mode = "bf16"
        self.device = torch.device("cuda:0")
        self.dtype = torch.bfloat16
        self._lock = threading.Lock()

        t0 = time.perf_counter()
        use_int8 = False
        if want_quant == "int8":
            try:
                from torchao.quantization import Int8WeightOnlyConfig, quantize_
                use_int8 = True
            except Exception as exc:
                log.warning("torchao INT8 unavailable (%s), falling back to bf16", exc)

        if use_int8:
            # Stage on CPU -> quantize decoder layers only (keep BF16 audio_tower for quiet onsets) -> move to GPU
            # so PyTorch allocator never reserves a 4GB BF16 peak pool on VRAM.
            self.wrapper = Qwen3ASRModel.from_pretrained(
                self.model_dir,
                dtype=self.dtype,
                device_map="cpu",
                attn_implementation="sdpa",
                max_inference_batch_size=1,
                max_new_tokens=MAX_NEW_TOKENS_ONESHOT,
            )
            quantize_(self.wrapper.model.thinker.model.layers, Int8WeightOnlyConfig())
            self.wrapper.model.to(self.device)
            gc.collect()
            torch.cuda.empty_cache()
            self.quant_mode = "int8"
        else:
            self.wrapper = Qwen3ASRModel.from_pretrained(
                self.model_dir,
                dtype=self.dtype,
                device_map="cuda:0",
                attn_implementation="sdpa",
                max_inference_batch_size=1,
                max_new_tokens=MAX_NEW_TOKENS_ONESHOT,
            )

        self.model_label = (
            f"Confucius4-R2T2-1.7B (CUDA Graph {self.quant_mode})"
            if self.is_r2t2
            else f"{Path(self.model_dir).name} (CUDA Graph {self.quant_mode})"
        )
        # Match official R2T2ASRModel tokenizer splitting rules for exact prefix rollback
        if self.is_r2t2:
            try:
                tok = Qwen2TokenizerFast.from_pretrained(
                    self.model_dir,
                    from_slow=True,
                    fix_mistral_regex=False,
                )
                self.wrapper.processor.tokenizer = tok
            except Exception as exc:
                log.warning("Fallback to default tokenizer for R2T2: %s", exc)

        self.tokenizer = self.wrapper.processor.tokenizer
        self.wait_token_ids: set[int] = set()
        for sym in ("|", " |", "| "):
            ids = self.tokenizer.encode(sym, add_special_tokens=False)
            if len(ids) == 1:
                self.wait_token_ids.add(int(ids[0]))

        self.thinker = self.wrapper.model.thinker
        self.thinker.eval()

        # Pre-allocate StaticCache + decode step tensors for CUDA Graph capture
        self.cache = StaticCache(
            config=self.thinker.config.text_config,
            max_batch_size=1,
            max_cache_len=MAX_CACHE,
            device=self.device,
            dtype=self.dtype,
        )
        self.g_input_ids = torch.zeros((1, 1), dtype=torch.long, device=self.device)
        self.g_cache_pos = torch.zeros((1,), dtype=torch.long, device=self.device)
        self.g_pos_ids = torch.zeros((3, 1, 1), dtype=torch.long, device=self.device)
        self.g_attn_mask = torch.full(
            (1, 1, 1, MAX_CACHE), torch.finfo(self.dtype).min, dtype=self.dtype, device=self.device
        )
        self.g_next_tok = torch.zeros((1,), dtype=torch.long, device=self.device)
        self.graph = self._capture_decode_graph()

        # Warmup end-to-end prefill + decode so first real request is instant
        self.transcribe_f32(np.zeros(SAMPLE_RATE, dtype=np.float32))
        torch.cuda.synchronize()
        if self.quant_mode == "int8":
            torch.cuda.empty_cache()
        self.vram_mb = int(torch.cuda.memory_allocated() / 1024 / 1024)
        self.vram_reserved_mb = int(torch.cuda.memory_reserved() / 1024 / 1024)
        log.info(
            "%s ready in %.0f ms | GPU=%s | VRAM=%d MB (reserved=%d MB) | wait_ids=%s",
            self.model_label,
            (time.perf_counter() - t0) * 1000,
            torch.cuda.get_device_name(0),
            self.vram_mb,
            self.vram_reserved_mb,
            sorted(self.wait_token_ids),
        )

    @torch.inference_mode()
    def _decode_step(self) -> None:
        emb = self.thinker.get_input_embeddings()(self.g_input_ids)
        out = self.thinker.model(
            attention_mask=self.g_attn_mask,
            position_ids=self.g_pos_ids,
            past_key_values=self.cache,
            inputs_embeds=emb,
            use_cache=True,
            cache_position=self.g_cache_pos,
        )
        self.g_next_tok.copy_(self.thinker.lm_head(out[0][:, -1:, :]).argmax(dim=-1).view(-1))

    def _capture_decode_graph(self) -> torch.cuda.CUDAGraph:
        self.g_cache_pos.fill_(10)
        self.g_pos_ids.fill_(10)
        self.g_attn_mask.fill_(torch.finfo(self.dtype).min)
        self.g_attn_mask[:, :, :, :11] = 0

        stream = torch.cuda.Stream()
        stream.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(stream):
            for _ in range(3):
                self._decode_step()
        torch.cuda.current_stream().wait_stream(stream)

        graph = torch.cuda.CUDAGraph()
        with torch.cuda.graph(graph):
            self._decode_step()
        torch.cuda.synchronize()
        return graph

    @torch.inference_mode()
    def _generate_raw_locked(
        self,
        samples_f32: np.ndarray,
        prompt: str,
        *,
        max_new_tokens: int = MAX_NEW_TOKENS_ONESHOT,
        stop_on_wait: bool = False,
    ) -> str:
        inputs = self.wrapper.processor(text=[prompt], audio=[samples_f32], return_tensors="pt", padding=True)
        input_ids = inputs["input_ids"].to(self.device)
        seq_len = int(input_ids.shape[1])
        stop_ids = EOS_IDS | self.wait_token_ids if stop_on_wait else EOS_IDS

        if seq_len + max_new_tokens >= MAX_CACHE:
            # Eager fallback: explicitly pass EOS + wait stop IDs (thinker config has eos_token_id=None)
            attn_2d = inputs["attention_mask"].to(self.device)
            input_features = inputs["input_features"].to(self.device, dtype=self.dtype)
            feat_mask = inputs["feature_attention_mask"].to(self.device)
            gen_ids = self.thinker.generate(
                input_ids=input_ids,
                input_features=input_features,
                attention_mask=attn_2d,
                feature_attention_mask=feat_mask,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                eos_token_id=sorted(stop_ids),
            )
            out_tokens: list[int] = []
            for tid in gen_ids[0, seq_len:].tolist():
                if int(tid) in stop_ids:
                    break
                out_tokens.append(int(tid))
            return self.tokenizer.decode(out_tokens, skip_special_tokens=True)

        attn_2d = inputs["attention_mask"].to(self.device)
        input_features = inputs["input_features"].to(self.device, dtype=self.dtype)
        feat_mask = inputs["feature_attention_mask"].to(self.device)

        for layer in self.cache.layers:
            if layer.keys is not None:
                layer.keys.zero_()
                layer.values.zero_()

        out = self.thinker(
            input_ids=input_ids,
            input_features=input_features,
            attention_mask=attn_2d,
            feature_attention_mask=feat_mask,
            past_key_values=self.cache,
            use_cache=True,
            cache_position=torch.arange(seq_len, device=self.device),
        )
        first_tok = out.logits[:, -1, :].argmax(dim=-1)
        generated: list[int] = []
        tok_id = int(first_tok.item())
        if tok_id not in stop_ids:
            generated.append(tok_id)
            if max_new_tokens > 1:
                self.g_attn_mask.fill_(torch.finfo(self.dtype).min)
                self.g_attn_mask[:, :, :, :seq_len] = 0
                cur_pos = seq_len
                cur_tok = first_tok
                for _ in range(max_new_tokens - 1):
                    if cur_pos >= MAX_CACHE - 1:
                        break
                    self.g_input_ids[0, 0] = cur_tok
                    self.g_cache_pos[0] = cur_pos
                    self.g_pos_ids.fill_(cur_pos)
                    self.g_attn_mask[0, 0, 0, cur_pos] = 0
                    self.graph.replay()
                    tok_id = int(self.g_next_tok.item())
                    if tok_id in stop_ids:
                        break
                    generated.append(tok_id)
                    cur_tok = self.g_next_tok
                    cur_pos += 1

        torch.cuda.synchronize()
        return self.tokenizer.decode(generated, skip_special_tokens=True)

    @torch.inference_mode()
    def transcribe_f32(
        self,
        samples_f32: np.ndarray,
        *,
        context: str = "",
        force_language: str | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if samples_f32.size < 800:
            return {"text": "", "language": "", "elapsed_ms": 0}
        if samples_f32.size > MAX_ONESHOT_SAMPLES:
            samples_f32 = samples_f32[:MAX_ONESHOT_SAMPLES]
        context = (context or "")[:MAX_CONTEXT_CHARS]
        norm_lang = _normalize_force_language(force_language)

        with self._lock:
            prompt = self.wrapper._build_text_prompt(context=context, force_language=norm_lang)
            raw = self._generate_raw_locked(
                samples_f32,
                prompt,
                max_new_tokens=MAX_NEW_TOKENS_ONESHOT,
                stop_on_wait=self.is_r2t2,
            )
            raw = _normalize_punct_by_context(raw).replace("\ufffd", "").split("|")[0]
            lang, text = parse_asr_output(raw, user_language=norm_lang)
            text = (text or "").strip()
            lang = (lang or "").strip()
            if not lang or _is_context_echo(text, context):
                text = ""
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return {"text": text, "language": lang, "elapsed_ms": elapsed_ms}

    # --- Confucius4-R2T2 True Stable-Prefix Streaming API ---

    def init_stream(
        self,
        *,
        sid: str = "",
        context: str = "",
        force_language: str | None = None,
        chunk_ms: int = 160,
        lookahead_ms: int = 160,
        unfixed_token_num: int = 1,
    ) -> R2T2StreamState:
        norm_lang = _normalize_force_language(force_language)
        context = (context or "")[:MAX_CONTEXT_CHARS]
        chunk_ms = max(80, min(2000, int(chunk_ms)))
        lookahead_ms = max(0, min(1000, int(lookahead_ms)))
        step_samples = int(round(chunk_ms / 1000.0 * SAMPLE_RATE))
        look_samples = int(round(lookahead_ms / 1000.0 * SAMPLE_RATE))
        prompt_raw = self.wrapper._build_text_prompt(context=context, force_language=norm_lang)
        init_tokens = max(2, int((step_samples + look_samples) / 1280))
        if norm_lang is None:
            # Auto-language mode must fit "language <Lang><asr_text>" (3-4 tokens) + first word
            init_tokens = max(8, init_tokens)
        return R2T2StreamState(
            sid=str(sid or ""),
            context=context,
            force_language=norm_lang,
            prompt_raw=prompt_raw,
            chunk_ms=chunk_ms,
            lookahead_ms=lookahead_ms,
            unfixed_token_num=max(0, int(unfixed_token_num)),
            _max_new_tokens=init_tokens,
        )

    def _trim_rolling_window(self, state: R2T2StreamState) -> None:
        has_text = bool(state.last_fixed_text or state.text)
        if not has_text:
            # Keep a compact <=2.4s rolling audio window (~1.6s retained) while waiting in silence
            # before the first speech token so GPU latency stays low and noise never locks language.
            max_samples = int(2.4 * SAMPLE_RATE)
            keep_samples = int(1.6 * SAMPLE_RATE)
            if state.audio_accum.shape[0] <= max_samples or not state.chunk_samples:
                return
            target_drop = state.audio_accum.shape[0] - keep_samples
            dropped = 0
            drop_chunks = 0
            while drop_chunks < len(state.chunk_samples) - 1 and dropped < target_drop:
                dropped += state.chunk_samples[drop_chunks]
                drop_chunks += 1
            if dropped > 0 and dropped < state.audio_accum.shape[0]:
                state.audio_accum = state.audio_accum[dropped:]
                state.chunk_samples = state.chunk_samples[drop_chunks:]
                state.chunk_text = state.chunk_text[drop_chunks:]
                if state.force_language is None:
                    state.language = ""
            return

        max_samples = 16 * SAMPLE_RATE
        target_drop = 8 * SAMPLE_RATE
        if state.audio_accum.shape[0] <= max_samples or not state.chunk_samples:
            return
        dropped = 0
        drop_chunks = 0
        # Keep exact sample-to-chunk parity regardless of chunk_ms / lookahead_ms
        while drop_chunks < len(state.chunk_samples) - 1 and dropped < target_drop:
            dropped += state.chunk_samples[drop_chunks]
            drop_chunks += 1
        if dropped > 0 and dropped < state.audio_accum.shape[0]:
            state.audio_accum = state.audio_accum[dropped:]
            state.chunk_samples = state.chunk_samples[drop_chunks:]
            state.chunk_text = state.chunk_text[drop_chunks:]

    def _compute_fixed_prefix(self, raw_decoded: str, k_init: int, force_language: str | None) -> str:
        # Roll back ONLY the transcription body AFTER <asr_text>; never roll back into language metadata
        if force_language is None:
            if _ASR_TEXT_TAG not in raw_decoded:
                return ""
            _, body = raw_decoded.split(_ASR_TEXT_TAG, 1)
        else:
            body = raw_decoded.split(_ASR_TEXT_TAG, 1)[1] if _ASR_TEXT_TAG in raw_decoded else raw_decoded
        body = body.split("|")[0]
        if not body:
            return ""
        cur_ids = self.tokenizer.encode(body, add_special_tokens=False)
        if not cur_ids:
            return ""
        k = max(0, int(k_init))
        while True:
            end_idx = max(0, len(cur_ids) - k)
            fixed = self.tokenizer.decode(cur_ids[:end_idx]) if end_idx > 0 else ""
            if "\ufffd" not in fixed:
                return fixed.split("|")[0]
            if end_idx == 0:
                return ""
            k += 1

    @torch.inference_mode()
    def stream_feed(self, state: R2T2StreamState, pcm_f32: np.ndarray) -> dict[str, Any]:
        """Feed 16kHz float32 PCM into R2T2 stream; acquires GPU lock per single chunk step."""
        t0 = time.perf_counter()
        if pcm_f32.size > 0:
            x = pcm_f32.reshape(-1).astype(np.float32, copy=False)
            state.buffer = np.concatenate([state.buffer, x], axis=0) if state.buffer.size else x.copy()

        step_samples = max(1, int(round(state.chunk_ms / 1000.0 * SAMPLE_RATE)))
        first_samples = max(1, int(round((state.chunk_ms + state.lookahead_ms) / 1000.0 * SAMPLE_RATE)))
        max_floor = min(32, max(8, 2 * int(step_samples / 1280)))

        prev_full = state._prev_full_text
        prev_fixed = state.last_fixed_text
        decoded_any = False

        while True:
            need = first_samples if state.chunk_id == 0 else step_samples
            if state.buffer.shape[0] < need:
                break
            chunk = state.buffer[:need]
            state.buffer = state.buffer[need:]
            state.audio_accum = (
                chunk.copy()
                if state.audio_accum.size == 0
                else np.concatenate([state.audio_accum, chunk], axis=0)
            )
            self._trim_rolling_window(state)

            prefix_text = "".join(state.chunk_text)
            if state.force_language is None and state.language:
                prefix = f"language {state.language}{_ASR_TEXT_TAG}" + prefix_text
            else:
                prefix = prefix_text
            prefix = prefix.split("|")[0]
            prompt = state.prompt_raw + prefix

            # Reserve enough token budget for language header when auto-detecting language
            step_budget = state._max_new_tokens
            if state.force_language is None and not state.language:
                step_budget = max(8, step_budget)

            with self._lock:
                gen_text = self._generate_raw_locked(
                    state.audio_accum,
                    prompt,
                    max_new_tokens=step_budget,
                    stop_on_wait=True,
                )

            gen_text = _normalize_punct_by_context(gen_text).replace("\ufffd", "")
            state._raw_decoded = (prefix + gen_text) if prefix else gen_text

            lang = state.force_language
            if lang is None:
                lang, _ = _parse_language_output(state._raw_decoded, user_language=None)
            if state.force_language == "Chinese" or lang == "Chinese":
                state._raw_decoded = re.sub(
                    r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", state._raw_decoded
                )

            lang, txt = parse_asr_output(state._raw_decoded, user_language=state.force_language)
            if _ASR_TEXT_TAG in state._raw_decoded:
                state._raw_decoded = state._raw_decoded.split(_ASR_TEXT_TAG, 1)[0] + _ASR_TEXT_TAG + txt
            else:
                state._raw_decoded = txt
            state._raw_decoded = state._raw_decoded.split("|")[0]

            if _ASR_TEXT_TAG not in state._raw_decoded and state.force_language is None:
                # Still wait/header phase: 6-8 tokens fits language tag + 1st token without silence loops
                state._max_new_tokens = min(8, max(6, state._max_new_tokens))
                state.chunk_id += 1
                state.chunk_text.append("")
                state.chunk_samples.append(int(chunk.shape[0]))
                decoded_any = True
                if state._prev_chunk_text:
                    state.trailing_silent_ms += int(round(chunk.shape[0] / SAMPLE_RATE * 1000))
                else:
                    state.trailing_silent_ms = 0
                continue

            fixed_text = self._compute_fixed_prefix(
                state._raw_decoded, state.unfixed_token_num, state.force_language
            )
            if lang and (txt.strip() or fixed_text.strip() or state.last_fixed_text):
                state.language = lang
            state.text = txt.split("|")[0]
            state.chunk_id += 1
            decoded_any = True

            prefix_stripped = prefix_text.strip()
            fixed_stripped = fixed_text.strip()
            if fixed_stripped.startswith(prefix_stripped):
                new_part = fixed_stripped[len(prefix_stripped):].split("|")[0]
            else:
                new_part = ""
            state.chunk_text.append(new_part)
            state.chunk_samples.append(int(chunk.shape[0]))
            state.last_fixed_text = state.last_fixed_text + new_part

            base_tok = max(2, int(step_samples / 1280))
            if new_part:
                next_max = base_tok
            else:
                next_max = state._max_new_tokens + 1 if not _last_unit_is_chinese(state.text) else base_tok
            if _last_unit_is_chinese(state.text):
                next_max = max(base_tok, 2 * next_max)
            state._max_new_tokens = min(max_floor, max(base_tok, next_max))

            # Track model-native audio-time trailing silence ignoring trailing punctuation flicker
            step_full = state.last_fixed_text
            step_win_prefix = "".join(state.chunk_text).strip()
            step_cur_txt = state.text.strip()
            if step_cur_txt.startswith(step_win_prefix):
                step_full = state.last_fixed_text + step_cur_txt[len(step_win_prefix):]
            elif not state.last_fixed_text:
                step_full = step_cur_txt
            step_full = step_full.strip()
            if _is_context_echo(step_full, state.context):
                step_full = ""
            step_content = re.sub(r"[\s，。！？；：、,.!?;:\-—…]+", "", step_full)
            if not step_content:
                state.trailing_silent_ms = 0
            elif step_content != state._prev_chunk_text:
                state.trailing_silent_ms = 0
                state._prev_chunk_text = step_content
            else:
                state.trailing_silent_ms += int(round(chunk.shape[0] / SAMPLE_RATE * 1000))

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        new_fixed = state.last_fixed_text[len(prev_fixed):] if state.last_fixed_text.startswith(prev_fixed) else ""

        full_text = state.last_fixed_text
        cur_window_prefix = "".join(state.chunk_text).strip()
        cur_txt = state.text.strip()
        if cur_txt.startswith(cur_window_prefix):
            tail_unfixed = cur_txt[len(cur_window_prefix):]
            full_text = state.last_fixed_text + tail_unfixed
        elif not state.last_fixed_text:
            full_text = cur_txt

        # Guard against context echo on partial output too (before barge-in checks)
        if _is_context_echo(full_text, state.context):
            full_text = ""
            new_fixed = ""

        changed = (full_text != prev_full) or bool(new_fixed)
        state._prev_full_text = full_text
        return {
            "sid": state.sid,
            "decoded": decoded_any,
            "text": full_text,
            "fixed": "" if not full_text else state.last_fixed_text,
            "new_fixed": new_fixed,
            "language": state.language,
            "changed": changed,
            "trailing_silent_ms": int(state.trailing_silent_ms) if full_text else 0,
            "asr_ms": elapsed_ms,
        }

    @torch.inference_mode()
    def stream_finish(self, state: R2T2StreamState) -> dict[str, Any]:
        """Flush tail buffer & commit remaining unfixed token(s) at end-of-utterance."""
        t0 = time.perf_counter()
        if state.buffer.size > 0:
            tail = state.buffer
            state.buffer = np.zeros((0,), dtype=np.float32)
            state.audio_accum = (
                tail.copy()
                if state.audio_accum.size == 0
                else np.concatenate([state.audio_accum, tail], axis=0)
            )
            state.chunk_samples.append(int(tail.shape[0]))
            state.chunk_text.append("")

        if state.audio_accum.size >= 800:
            self._trim_rolling_window(state)
            prefix_text = "".join(state.chunk_text)
            if state.force_language is None and state.language:
                prefix = f"language {state.language}{_ASR_TEXT_TAG}" + prefix_text
            else:
                prefix = prefix_text
            prefix = prefix.split("|")[0]
            prompt = state.prompt_raw + prefix

            with self._lock:
                gen_text = self._generate_raw_locked(
                    state.audio_accum,
                    prompt,
                    max_new_tokens=16,
                    stop_on_wait=True,
                )
            gen_text = _normalize_punct_by_context(gen_text).replace("\ufffd", "")
            raw_dec = ((prefix + gen_text) if prefix else gen_text).split("|")[0]
            if state.force_language == "Chinese" or state.language == "Chinese":
                raw_dec = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", raw_dec)
            lang, txt = parse_asr_output(raw_dec, user_language=state.force_language)
            txt = txt.split("|")[0].strip()
            if lang:
                state.language = lang
            prefix_stripped = prefix_text.strip()
            if txt.startswith(prefix_stripped):
                new_part = txt[len(prefix_stripped):]
            elif not state.last_fixed_text:
                new_part = txt
            else:
                new_part = ""
            state.chunk_text.append(new_part)
            state.chunk_samples.append(0)
            state.last_fixed_text = (state.last_fixed_text + new_part).strip()
            state.text = state.last_fixed_text

        final_text = (state.last_fixed_text or state.text).strip()
        if _is_context_echo(final_text, state.context):
            final_text = ""
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return {
            "sid": state.sid,
            "text": final_text,
            "language": state.language,
            "asr_ms": elapsed_ms,
        }


MODEL_DIR = _resolve_default_model_dir()
engine: CudaGraphQwen3Asr | None = None
app = FastAPI(title="Desktop GPU ASR Server (Confucius4-R2T2 / Qwen3-ASR)")


@app.on_event("startup")
def _startup() -> None:
    global engine
    engine = CudaGraphQwen3Asr(_resolve_default_model_dir())


@app.get("/health")
def health() -> JSONResponse:
    if engine is None:
        return JSONResponse({"available": False}, status_code=503)
    return JSONResponse(
        {
            "available": True,
            "model": engine.model_label,
            "is_r2t2": engine.is_r2t2,
            "streaming": bool(engine.is_r2t2),
            "gpu": torch.cuda.get_device_name(0),
            "vram_mb": engine.vram_mb,
            "vram_reserved_mb": getattr(engine, "vram_reserved_mb", engine.vram_mb),
            "quant": getattr(engine, "quant_mode", "bf16"),
        }
    )


@app.post("/transcribe")
async def transcribe(
    request: Request,
    context: str = Query(default=""),
    language: str = Query(default=""),
    fmt: str = Query(default="f32"),
) -> JSONResponse:
    if engine is None:
        return JSONResponse({"error": "Engine not initialized"}, status_code=503)
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_HTTP_BODY_BYTES:
        return JSONResponse({"error": "Payload too large"}, status_code=413)
    raw = await request.body()
    if len(raw) > MAX_HTTP_BODY_BYTES:
        return JSONResponse({"error": "Payload too large"}, status_code=413)
    if not raw:
        return JSONResponse({"text": "", "language": "", "elapsed_ms": 0})
    if fmt == "i16":
        even = len(raw) - (len(raw) % 2)
        arr = np.frombuffer(raw[:even], dtype=np.int16).astype(np.float32) / 32768.0
    else:
        rem = len(raw) - (len(raw) % 4)
        arr = np.frombuffer(raw[:rem], dtype=np.float32).copy()
    force_lang = language.strip() or None
    res = await asyncio.to_thread(
        engine.transcribe_f32, arr, context=context[:MAX_CONTEXT_CHARS].strip(), force_language=force_lang
    )
    return JSONResponse(res)


@app.websocket("/ws/stream")
async def ws_stream(ws: WebSocket) -> None:
    await ws.accept()
    if engine is None or not engine.is_r2t2:
        await ws.close(code=1013)
        return
    state: R2T2StreamState | None = None
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("text") is not None:
                try:
                    cmd = json.loads(msg["text"])
                except ValueError:
                    continue
                if not isinstance(cmd, dict):
                    continue
                ctype = cmd.get("type")
                req_sid = str(cmd.get("sid") or "")
                if ctype == "start":
                    chunk_ms = int(cmd["chunk_ms"]) if cmd.get("chunk_ms") is not None else 160
                    lookahead_ms = int(cmd["lookahead_ms"]) if cmd.get("lookahead_ms") is not None else 160
                    unfixed_n = int(cmd["unfixed_token_num"]) if cmd.get("unfixed_token_num") is not None else 1
                    state = engine.init_stream(
                        sid=req_sid,
                        context=str(cmd.get("context") or "")[:MAX_CONTEXT_CHARS],
                        force_language=str(cmd.get("language") or "").strip() or None,
                        chunk_ms=chunk_ms,
                        lookahead_ms=lookahead_ms,
                        unfixed_token_num=unfixed_n,
                    )
                    await ws.send_json({"type": "started", "sid": state.sid, "model": engine.model_label})
                elif ctype == "finish":
                    if state is None or (req_sid and state.sid and req_sid != state.sid):
                        await ws.send_json({"type": "final", "sid": req_sid, "text": "", "language": "", "asr_ms": 0})
                    else:
                        cur = state
                        state = None
                        res = await asyncio.to_thread(engine.stream_finish, cur)
                        await ws.send_json({"type": "final", **res})
                elif ctype == "reset":
                    if state is not None and (not req_sid or not state.sid or req_sid == state.sid):
                        state = None
                    await ws.send_json({"type": "reset", "sid": req_sid})
            elif msg.get("bytes") is not None:
                raw = msg["bytes"]
                if not raw or state is None:
                    continue
                if len(raw) > MAX_WS_FRAME_BYTES:
                    raw = raw[:MAX_WS_FRAME_BYTES]
                even = len(raw) - (len(raw) % 2)
                if even <= 0:
                    continue
                arr = np.frombuffer(raw[:even], dtype="<i2").astype(np.float32) / 32768.0
                res = await asyncio.to_thread(engine.stream_feed, state, arr)
                if res["decoded"]:
                    await ws.send_json({"type": "delta", **res})
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log.warning("ws_stream error: %s", exc)


def _acquire_single_instance_mutex() -> bool:
    """Acquire cross-launcher Windows named mutex before loading GPU weights."""
    global _mutex_handle
    if sys.platform != "win32":
        return True
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    _mutex_handle = kernel.CreateMutexW(None, 0, SERVER_MUTEX_NAME)
    if not _mutex_handle or ctypes.get_last_error() == 183:
        return False
    return True


if __name__ == "__main__":
    if not _acquire_single_instance_mutex():
        log.info("Desktop ASR Server already running (mutex busy), exiting.")
        sys.exit(0)
    # Bind strictly to loopback to prevent unauthenticated LAN access
    uvicorn.run(app, host="127.0.0.1", port=_resolve_listen_port(), log_level="warning")
