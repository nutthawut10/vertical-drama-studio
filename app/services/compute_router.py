"""Compute Engine Router, Multi-Server Cluster & Unified Model Lock for Drama Studio.

Lets the user run on separate GPU servers, split queues/scenes across both servers
simultaneously, and lock the exact same LLM / Video / TTS model profile across all nodes:
- `auto`: Smart routing (Vast.ai A100/H100 if online -> Colab Pro+ fallback)
- `split`: Multi-Server Cluster (runs Colab Pro+ and Vast.ai simultaneously, splitting scenes & queue)
- `colab`: Colab Pro+ GPU (`colab-video-ads`)
- `vast`: Dedicated Vast.ai GPU Cloud via `https://ai.nutthawut.dev/#vast`
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx

from app.config import settings

VALID_BACKENDS = ("auto", "split", "colab", "vast")

LLM_MODEL_CHOICES: tuple[tuple[str, str], ...] = (
    ("gemini-3-flash-preview", "Gemini 3 Flash Preview (Recommended · Thai Drama)"),
    ("gemini-2.5-pro", "Gemini 2.5 Pro (Deep Script & Plot)"),
    ("gemini-2.5-flash", "Gemini 2.5 Flash (Fast)"),
    ("openai/gpt-oss-120b", "GPT-OSS 120B (Groq)"),
    ("auto", "Gateway Auto Failover"),
)
VALID_LLM_MODELS = {k for k, _ in LLM_MODEL_CHOICES}

VIDEO_MODEL_CHOICES: tuple[tuple[str, str], ...] = (
    ("wan2.1-i2v-14b-720p", "Wan2.1 I2V 14B 720P (Production · Face Lock)"),
    ("wan2.1-t2v-14b", "Wan2.1 T2V 14B (Cinema Text-to-Video)"),
    ("ltx-video-0.9.7", "LTX-Video 0.9.7 (Fast High-Motion)"),
    ("wan2.1-t2v-1.3b", "Wan2.1 1.3B (Fast Draft / L4)"),
)
VALID_VIDEO_MODELS = {k for k, _ in VIDEO_MODEL_CHOICES}

TTS_MODEL_CHOICES: tuple[tuple[str, str], ...] = (
    ("gemini-2.5-pro-preview-tts", "Gemini 2.5 Pro TTS (Expressive Thai Acting)"),
    ("gemini-2.5-flash-preview-tts", "Gemini 2.5 Flash TTS (Fast)"),
)
VALID_TTS_MODELS = {k for k, _ in TTS_MODEL_CHOICES}

_VAST_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def parse_render_task_id(task_id: str | None) -> tuple[bool, str, str]:
    """Parse RenderJob.celery_task_id -> (is_local, quality, target_backend_override).

    Supports both legacy `'colab-gpu:a100_cinema'` and cluster `'colab-gpu:a100_cinema@vast'`.
    """
    raw = str(task_id or "").strip()
    if raw == "local-preview":
        return True, "fast", "local"
    if raw.startswith("colab-gpu"):
        rest = raw.split(":", 1)[1] if ":" in raw else "a100_cinema"
        if "@" in rest:
            qual, bk = rest.split("@", 1)
            bk = bk.strip().lower()
            if bk not in VALID_BACKENDS:
                bk = ""
            return False, (qual.strip() or "a100_cinema"), bk
        return False, (rest.strip() or "a100_cinema"), ""
    return False, "ss_cinema", ""


def format_render_task_id(quality: str, backend: str = "") -> str:
    q = (quality or "a100_cinema").strip() or "a100_cinema"
    bk = (backend or "").strip().lower()
    if bk in VALID_BACKENDS:
        return f"colab-gpu:{q}@{bk}"
    return f"colab-gpu:{q}"


def _prefs_path(user_id: int) -> Path:
    d = settings.storage_path / ".prefs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"compute_u{int(user_id)}.json"


def load_compute_prefs(user_id: int | None) -> dict[str, Any]:
    default = {
        "backend": "auto",
        "llm_model": "gemini-3-flash-preview",
        "video_model": "wan2.1-i2v-14b-720p",
        "tts_model": "gemini-2.5-pro-preview-tts",
        "upscale_4k": False,
    }
    if not user_id:
        return default
    p = _prefs_path(user_id)
    if not p.is_file():
        return default
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        backend = str(data.get("backend") or "auto").strip().lower()
        if backend not in VALID_BACKENDS:
            backend = "auto"
        llm_m = str(data.get("llm_model") or default["llm_model"]).strip()
        if llm_m not in VALID_LLM_MODELS:
            llm_m = default["llm_model"]
        vid_m = str(data.get("video_model") or default["video_model"]).strip()
        if vid_m not in VALID_VIDEO_MODELS:
            vid_m = default["video_model"]
        tts_m = str(data.get("tts_model") or default["tts_model"]).strip()
        if tts_m not in VALID_TTS_MODELS:
            tts_m = default["tts_model"]
        return {
            "backend": backend,
            "llm_model": llm_m,
            "video_model": vid_m,
            "tts_model": tts_m,
            "upscale_4k": bool(data.get("upscale_4k", False)),
        }
    except Exception:
        return default


def save_compute_prefs(
    user_id: int,
    backend: str | None = None,
    *,
    llm_model: str | None = None,
    video_model: str | None = None,
    tts_model: str | None = None,
    upscale_4k: bool | None = None,
) -> dict[str, Any]:
    cur = load_compute_prefs(user_id)
    if backend is not None:
        b = str(backend).strip().lower()
        if b in VALID_BACKENDS:
            cur["backend"] = b
    if llm_model is not None:
        lm = str(llm_model).strip()
        if lm in VALID_LLM_MODELS:
            cur["llm_model"] = lm
    if video_model is not None:
        vm = str(video_model).strip()
        if vm in VALID_VIDEO_MODELS:
            cur["video_model"] = vm
    if tts_model is not None:
        tm = str(tts_model).strip()
        if tm in VALID_TTS_MODELS:
            cur["tts_model"] = tm
    if upscale_4k is not None:
        cur["upscale_4k"] = bool(upscale_4k)
    _prefs_path(user_id).write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return cur


def fetch_vast_status(ai_gateway_key: str, *, force_refresh: bool = False) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "configured": False,
        "vast_online": False,
        "vast_node": None,
        "vast_gpu": None,
        "colab_online": False,
        "colab_node": None,
        "colab_gpu": None,
        "cluster_nodes": [],
        "usd_thb_rate": 34.5,
        "balance_usd": None,
        "balance_thb": None,
        "target_gpu": "A100 SXM4",
        "cheapest_offer": None,
        "instances": [],
    }
    key = (ai_gateway_key or "").strip()
    if not key:
        return empty
    ck = key[-10:]
    now = time.monotonic()
    cached = _VAST_CACHE.get(ck)
    if not force_refresh and cached and (now - cached[0]) < 15.0:
        return cached[1]
    info = dict(empty)
    try:
        r = httpx.get(
            f"{settings.ai_gateway_url.rstrip('/')}/v1/vast/status",
            headers={"Authorization": f"Bearer {key}"},
            timeout=10,
        )
        if r.status_code == 200 and r.content:
            body = r.json()
            fx = float(body.get("usd_thb_rate") or 34.5)
            bal = body.get("balance_usd")
            bal_f = round(float(bal), 2) if bal is not None else None
            cheapest = body.get("cheapest_offer")
            if isinstance(cheapest, dict) and cheapest.get("dph_total") is not None:
                try:
                    dph = float(cheapest["dph_total"])
                    cheapest = {**cheapest, "dph_thb": round(dph * fx, 1)}
                except Exception:
                    pass
            info = {
                "configured": bool(body.get("configured")),
                "vast_online": bool(body.get("vast_online")),
                "vast_node": body.get("vast_node"),
                "vast_gpu": body.get("vast_gpu"),
                "colab_online": bool(body.get("colab_online")),
                "colab_node": body.get("colab_node"),
                "colab_gpu": body.get("colab_gpu"),
                "cluster_nodes": list(body.get("cluster_nodes") or []),
                "usd_thb_rate": fx,
                "balance_usd": bal_f,
                "balance_thb": round(bal_f * fx, 0) if bal_f is not None else None,
                "target_gpu": str(body.get("target_gpu") or "A100 SXM4"),
                "cheapest_offer": cheapest,
                "instances": list(body.get("instances") or []),
            }
    except Exception:
        pass
    _VAST_CACHE[ck] = (now, info)
    return info


def launch_vast_cheapest(ai_gateway_key: str, gpu_name: str = "") -> tuple[bool, str]:
    key = (ai_gateway_key or "").strip()
    if not key:
        return False, "ยังไม่ได้ตั้งค่าคีย์ AI Gateway"
    payload = {}
    if gpu_name.strip():
        payload["gpu_name"] = gpu_name.strip()
    try:
        r = httpx.post(
            f"{settings.ai_gateway_url.rstrip('/')}/v1/vast/launch-cheapest",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
            timeout=35,
        )
        _VAST_CACHE.pop(key[-10:], None)
        if r.status_code == 200:
            d = r.json()
            offer = d.get("offer") or {}
            gpu = offer.get("gpu_name") or "GPU"
            dph = offer.get("dph_total") or 0
            return True, f"เปิดเครื่อง Vast.ai ({gpu} · ${float(dph):.2f}/ชม.) แล้ว กำลังติดตั้ง Worker อัตโนมัติ (~2–3 นาที)"
        detail = ""
        try:
            detail = str((r.json() or {}).get("detail") or "")
        except Exception:
            pass
        return False, detail or f"เปิดเครื่อง Vast.ai ไม่สำเร็จ (HTTP {r.status_code})"
    except Exception as exc:
        return False, f"เชื่อมต่อ AI Gateway ไม่สำเร็จ ({exc.__class__.__name__})"


def control_vast_instance(ai_gateway_key: str, instance_id: int, action: str) -> tuple[bool, str]:
    key = (ai_gateway_key or "").strip()
    if not key:
        return False, "ยังไม่ได้ตั้งค่าคีย์ AI Gateway"
    act = (action or "").strip().lower()
    if act not in ("start", "stop", "destroy"):
        return False, "คำสั่งไม่ถูกต้อง"
    try:
        r = httpx.post(
            f"{settings.ai_gateway_url.rstrip('/')}/v1/vast/instances/{int(instance_id)}/action",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"action": act},
            timeout=25,
        )
        _VAST_CACHE.pop(key[-10:], None)
        if r.status_code == 200:
            labels = {"start": "สั่งเปิดเครื่อง", "stop": "สั่งหยุดเครื่อง", "destroy": "สั่งทำลายเครื่อง"}
            return True, f"{labels[act]} Vast.ai #{instance_id} เรียบร้อยแล้ว"
        return False, f"สั่ง {act} เครื่อง #{instance_id} ไม่สำเร็จ (HTTP {r.status_code})"
    except Exception as exc:
        return False, f"เชื่อมต่อ AI Gateway ไม่สำเร็จ ({exc.__class__.__name__})"
