from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from app.services import cancel_registry
from app.services.video_providers import VIDEO_PROVIDERS

_ORIGIN = "https://openrouter.ai"


def try_download_remote(
    *,
    provider: str,
    api_key: str,
    prompt: str,
    duration_sec: int,
    destination: Path,
    aspect_ratio: str = "9:16",
) -> tuple[bool, str]:
    """ขอคลิปจาก OpenRouter ถ้ามีคีย์. ไม่มีคีย์หรืองานไม่เสร็จในรอบนี้ ให้พรีวิวในเครื่องทำงานแทน."""
    spec = VIDEO_PROVIDERS.get(provider)
    if not (prompt or "").strip():
        return False, "พรอมป์ฉากว่าง ไม่ส่งให้โมเดลวิดีโอ ใช้พรีวิวในเครื่อง"
    cancel_registry.check()
    if not api_key:
        return False, "ยังไม่มีคีย์ OpenRouter จึงเรนเดอร์พรีวิวในเครื่อง"
    if spec is None or spec.key_provider != "openrouter":
        return False, "โมเดลนี้ไม่ได้ผูกกับ OpenRouter จึงเรนเดอร์พรีวิวในเครื่อง"
    duration = min(spec.allowed_durations, key=lambda item: (abs(item - duration_sec), -item))
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": spec.router_model,
        "prompt": prompt[:4000],
        "duration": duration,
        "aspect_ratio": aspect_ratio if aspect_ratio in {"9:16", "16:9", "1:1"} else "9:16",
        "resolution": "720p",
        "generate_audio": False,
    }
    try:
        submitted = httpx.post(f"{_ORIGIN}/api/v1/videos", headers=headers, json=payload, timeout=40)
    except httpx.HTTPError as exc:
        return False, f"ติดต่อ OpenRouter ไม่สำเร็จ ({exc.__class__.__name__}) ใช้พรีวิวในเครื่อง"
    if submitted.status_code >= 400:
        return False, f"OpenRouter ตอบ {submitted.status_code} ใช้พรีวิวในเครื่อง"
    job = submitted.json() if submitted.content else {}
    polling_url = str(job.get("polling_url") or "")
    if not _openrouter_url(polling_url):
        return False, "OpenRouter ไม่คืนที่อยู่ติดตามงาน ใช้พรีวิวในเครื่อง"
    for _ in range(15):
        for _tick in range(16):
            cancel_registry.check()
            time.sleep(0.5)
        try:
            polled = httpx.get(polling_url, headers=headers, timeout=30)
        except httpx.HTTPError:
            continue
        if polled.status_code >= 400:
            continue
        body = polled.json() if polled.content else {}
        status = str(body.get("status") or "")
        if status in {"failed", "cancelled", "expired"}:
            return False, f"OpenRouter จบงานเป็น {status} ใช้พรีวิวในเครื่อง"
        if status != "completed":
            continue
        saved = _save_completed(body, headers, destination)
        if saved:
            cost = ""
            usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
            if usage.get("cost") is not None:
                cost = f" ค่าที่ OpenRouter แจ้ง ${usage['cost']}"
            return True, f"เรนเดอร์ {spec.router_model} ผ่าน OpenRouter{cost}"
        return False, "ดาวน์โหลดไฟล์จาก OpenRouter ไม่สำเร็จ ใช้พรีวิวในเครื่อง"
    return False, "OpenRouter รับงานแล้วแต่ยังไม่ส่งไฟล์ในรอบนี้ ใช้พรีวิวในเครื่อง"


def _save_completed(body: dict, headers: dict, destination: Path) -> bool:
    urls = body.get("urls") if isinstance(body.get("urls"), list) else []
    unsigned = body.get("unsigned_urls") if isinstance(body.get("unsigned_urls"), list) else []
    for url in urls:
        if isinstance(url, str) and _openrouter_url(url) and _write_download(url, {}, destination):
            return True
    for url in unsigned:
        if isinstance(url, str) and _openrouter_url(url) and _write_download(url, headers, destination):
            return True
    return False


def _write_download(url: str, headers: dict, destination: Path) -> bool:
    try:
        download = httpx.get(url, headers=headers, timeout=120, follow_redirects=True)
        download.raise_for_status()
    except httpx.HTTPError:
        return False
    if len(download.content) < 1000:
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(download.content)
    return True


def _openrouter_url(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return url.startswith("https://") and (host == "openrouter.ai" or host.endswith(".openrouter.ai"))
