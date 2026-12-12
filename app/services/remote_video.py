from __future__ import annotations

from pathlib import Path

import httpx

from app.services.video_providers import VIDEO_PROVIDERS


def try_download_remote(
    *,
    provider: str,
    api_key: str,
    prompt: str,
    duration_sec: int,
    destination: Path,
) -> tuple[bool, str]:
    """พยายามขอไฟล์จากผู้ให้บริการ. ถ้าไม่ได้ไฟล์กลับมาในรอบนี้ จะให้พรีวิวในเครื่องทำงานแทน."""
    if not api_key:
        spec = VIDEO_PROVIDERS.get(provider)
        owner = spec.key_provider if spec else provider
        return False, f"ยังไม่มีคีย์ {owner} จึงเรนเดอร์พรีวิวในเครื่อง"
    spec = VIDEO_PROVIDERS.get(provider)
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if spec and spec.key_provider == "gemini":
        url = "https://generativelanguage.googleapis.com/v1beta/models/veo-3.1-generate-preview:predictLongRunning"
        payload = {
            "instances": [{"prompt": prompt}],
            "parameters": {"durationSeconds": duration_sec, "aspectRatio": "9:16"},
        }
        request = lambda: httpx.post(url, params={"key": api_key}, json=payload, timeout=40)
    elif provider == "kling_omni":
        request = lambda: httpx.post(
            "https://api.klingai.com/v1/videos/text2video",
            headers=headers,
            json={"model": "kling-v2", "prompt": prompt, "duration": str(duration_sec), "aspect_ratio": "9:16"},
            timeout=40,
        )
    else:
        request = lambda: httpx.post(
            "https://api.dev.runwayml.com/v1/image_to_video",
            headers={**headers, "X-Runway-Version": "2024-11-06"},
            json={"model": "gen4_turbo", "promptText": prompt, "duration": duration_sec, "ratio": "720:1280"},
            timeout=40,
        )
    try:
        response = request()
    except httpx.HTTPError as exc:
        return False, f"ติดต่อ API ไม่สำเร็จ ({exc.__class__.__name__}) ใช้พรีวิวในเครื่อง"
    if response.status_code >= 400:
        return False, f"API ตอบ {response.status_code} ใช้พรีวิวในเครื่อง"
    video_url = _find_video_url(response.json() if response.content else {})
    if not video_url:
        return False, "API รับงานแล้วแต่ยังไม่ส่งไฟล์ในรอบนี้ ใช้พรีวิวในเครื่อง"
    try:
        download = httpx.get(video_url, timeout=120, follow_redirects=True)
        download.raise_for_status()
    except httpx.HTTPError:
        return False, "ดาวน์โหลดไฟล์จาก API ไม่สำเร็จ ใช้พรีวิวในเครื่อง"
    if len(download.content) < 1000:
        return False, "ไฟล์จาก API สั้นผิดปกติ ใช้พรีวิวในเครื่อง"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(download.content)
    return True, "เรนเดอร์จาก API"


def _find_video_url(payload: object) -> str:
    if isinstance(payload, dict):
        for key in ("video_url", "url", "output"):
            value = payload.get(key)
            if isinstance(value, str) and value.startswith("http"):
                return value
        for value in payload.values():
            found = _find_video_url(value)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = _find_video_url(item)
            if found:
                return found
    return ""
