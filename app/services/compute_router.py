"""Compute Engine Router & Vast.ai GPU Cloud Controller for Drama Studio.

Lets the user choose seamlessly between:
- `auto`: Smart routing (Vast.ai A100/H100 if online -> Colab Pro+ fallback)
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

VALID_BACKENDS = ("auto", "colab", "vast")
_VAST_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _prefs_path(user_id: int) -> Path:
    d = settings.storage_path / ".prefs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"compute_u{int(user_id)}.json"


def load_compute_prefs(user_id: int | None) -> dict[str, Any]:
    default = {"backend": "auto", "upscale_4k": False}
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
        return {
            "backend": backend,
            "upscale_4k": bool(data.get("upscale_4k", False)),
        }
    except Exception:
        return default


def save_compute_prefs(user_id: int, backend: str = "auto", upscale_4k: bool = False) -> dict[str, Any]:
    b = str(backend or "auto").strip().lower()
    if b not in VALID_BACKENDS:
        b = "auto"
    saved = {"backend": b, "upscale_4k": bool(upscale_4k)}
    _prefs_path(user_id).write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
    return saved


def fetch_vast_status(ai_gateway_key: str, *, force_refresh: bool = False) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "configured": False,
        "vast_online": False,
        "vast_node": None,
        "vast_gpu": None,
        "colab_online": False,
        "colab_node": None,
        "colab_gpu": None,
        "usd_thb_rate": 34.0,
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
            fx = float(body.get("usd_thb_rate") or 34.0)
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
            labels = {"start": "สั่งเปิดเครื่อง", "stop": "สั่งหยุดพักเครื่อง", "destroy": "ลบเครื่อง (หยุดคิดเงิน)"}
            return True, f"{labels[act]} Vast.ai #{instance_id} เรียบร้อยแล้ว"
        return False, f"สั่งการ Vast.ai #{instance_id} ไม่สำเร็จ (HTTP {r.status_code})"
    except Exception as exc:
        return False, f"เชื่อมต่อไม่สำเร็จ ({exc.__class__.__name__})"
