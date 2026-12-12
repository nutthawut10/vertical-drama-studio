from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

GATEWAY_ORIGIN = "https://ai.nutthawut.dev"
NEGATIVE_PROMPT_DEFAULT = (
    "blurry, low quality, distorted face, extra limbs, watermark, text overlay, subtitles, "
    "logo, cartoon, deformed, flickering, oversaturated"
)


def snap_wan_frames(duration_sec: int, fps: int = 16) -> int:
    """แปลงความยาว (วินาที) เป็น num_frames ของ Wan2.1 (17–81, snap 4k+1)."""
    raw = max(17, min(int(duration_sec or 3) * fps + 1, 81))
    snapped = ((raw - 1) // 4) * 4 + 1
    return max(17, min(snapped, 81))


def enhance_prompt_via_gateway(
    *,
    api_key: str,
    visual_prompt: str,
    appearance_notes: str = "",
    origin: str = GATEWAY_ORIGIN,
) -> str:
    """แปลและเรียบเรียงพรอมป์ภาษาไทยเป็นภาษาอังกฤษสำหรับ Wan2.1 ผ่าน AI Gateway ฟรี."""
    base = visual_prompt.strip()
    if appearance_notes.strip():
        base = f"{base}\nCharacter consistency notes: {appearance_notes.strip()}"
    if not api_key:
        return base[:1500]
    system_prompt = (
        "You are a vertical short-drama cinematographer. Convert the user's scene description "
        "(which may be in Thai or English) into ONE concise, vivid English prompt (max 110 words) "
        "optimized for Wan2.1 text-to-video in 9:16 vertical format. Keep character appearance consistent "
        "if provided. Include camera framing, lighting, emotion, and natural motion. "
        "Do NOT include subtitles, captions, text on screen, or explanations. Output the prompt only."
    )
    for model_name in ("gemini-2.5-flash", "auto"):
        try:
            resp = httpx.post(
                f"{origin.rstrip('/')}/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": base[:2000]},
                    ],
                    "temperature": 0.5,
                    "max_tokens": 1200,
                },
                timeout=45,
            )
            if resp.status_code == 200:
                data = resp.json() if resp.content else {}
                content = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                if content:
                    return content[:1500]
        except httpx.HTTPError:
            continue
    return base[:1500]


def _allowed_url(url: str, origin: str) -> bool:
    parsed = urlparse(url)
    expected = urlparse(origin)
    return parsed.scheme in {"https", "http"} and parsed.hostname == expected.hostname


def try_generate_colab_video(
    *,
    api_key: str,
    prompt: str,
    duration_sec: int,
    destination: Path,
    appearance_notes: str = "",
    aspect_ratio: str = "9:16",
    num_steps: int = 20,
    origin: str = GATEWAY_ORIGIN,
    max_wait_sec: int = 660,
    poll_interval_sec: int = 10,
) -> tuple[bool, str]:
    """ส่งงานสร้างวิดีโอแบบ Async ไปที่ ai.nutthawut.dev (Colab L4 · Wan2.1-T2V-1.3B)."""
    api_key = api_key.strip()
    if not api_key:
        return False, "ยังไม่มีคีย์ AI Gateway (ai.nutthawut.dev) จึงเรนเดอร์พรีวิวในเครื่อง"

    origin = origin.rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    final_prompt = enhance_prompt_via_gateway(
        api_key=api_key,
        visual_prompt=prompt,
        appearance_notes=appearance_notes,
        origin=origin,
    )
    num_frames = snap_wan_frames(duration_sec)
    payload = {
        "model": "wan2.1-t2v-1.3b",
        "prompt": final_prompt,
        "aspect_ratio": aspect_ratio if aspect_ratio in {"9:16", "16:9", "1:1"} else "9:16",
        "num_frames": num_frames,
        "num_steps": max(12, min(int(num_steps or 20), 40)),
        "negative_prompt": NEGATIVE_PROMPT_DEFAULT,
        "enhance_prompt": False,
    }

    try:
        submitted = httpx.post(f"{origin}/v1/videos", headers=headers, json=payload, timeout=40)
    except httpx.HTTPError as exc:
        return False, f"ติดต่อ AI Gateway ไม่สำเร็จ ({exc.__class__.__name__}) ใช้พรีวิวในเครื่อง"

    if submitted.status_code == 503:
        detail = ""
        try:
            detail = str((submitted.json() or {}).get("detail") or "")
        except Exception:
            pass
        return False, f"Colab Video Node ออฟไลน์ ({detail or 'กำลังปลุกเครื่อง'}) ใช้พรีวิวในเครื่อง"
    if submitted.status_code >= 400:
        return False, f"AI Gateway ตอบ {submitted.status_code} ใช้พรีวิวในเครื่อง"

    job = submitted.json() if submitted.content else {}
    job_id = str(job.get("id") or "")
    polling_url = str(job.get("polling_url") or "")
    if polling_url.startswith("/"):
        polling_url = f"{origin}{polling_url}"
    if not polling_url or not _allowed_url(polling_url, origin):
        return False, "AI Gateway ไม่คืนที่อยู่ติดตามงาน ใช้พรีวิวในเครื่อง"

    deadline = time.monotonic() + max_wait_sec
    while time.monotonic() < deadline:
        time.sleep(poll_interval_sec)
        try:
            polled = httpx.get(polling_url, headers=headers, timeout=30)
        except httpx.HTTPError:
            continue
        if polled.status_code >= 400:
            continue
        body = polled.json() if polled.content else {}
        status = str(body.get("status") or "")
        if status in {"failed", "cancelled", "expired"}:
            err = str(body.get("error") or status)[:120]
            return False, f"Colab L4 จบงานไม่สำเร็จ ({err}) ใช้พรีวิวในเครื่อง"
        if status != "completed":
            continue

        video_url = str(body.get("video_url") or "")
        if video_url.startswith("/"):
            video_url = f"{origin}{video_url}"
        if not video_url or not _allowed_url(video_url, origin):
            return False, "AI Gateway ไม่คืนลิงก์วิดีโอ ใช้พรีวิวในเครื่อง"

        try:
            dl = httpx.get(video_url, headers=headers, timeout=120, follow_redirects=True)
            dl.raise_for_status()
        except httpx.HTTPError:
            return False, "ดาวน์โหลดไฟล์จาก AI Gateway ไม่สำเร็จ ใช้พรีวิวในเครื่อง"
        if len(dl.content) < 1000:
            return False, "ไฟล์วิดีโอจาก AI Gateway มีขนาดผิดปกติ ใช้พรีวิวในเครื่อง"

        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(dl.content)
        dur = body.get("duration_s")
        node = body.get("node_name") or "colab-video-ads"
        return True, f"เรนเดอร์ Wan2.1 ผ่าน {node} (job {job_id[:8]}{f' · {dur}s' if dur else ''})"

    return False, f"รอผลจาก Colab L4 เกินเวลา ({max_wait_sec // 60} นาที) ใช้พรีวิวในเครื่อง"
