from __future__ import annotations

import base64
import io
import math
import shutil
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from app.services.ffmpeg_composer import stitch_shots_crossfade, upscale_and_match

GATEWAY_ORIGIN = "https://ai.nutthawut.dev"

QUALITY_STEPS = {
    "fast": 20,
    "production": 28,
    "ss_cinema": 40,
}

NEGATIVE_PROMPT_DEFAULT = (
    "cartoon, anime, 3d render, cgi, illustration, painting, plastic skin, wax figure, "
    "doll face, uncanny valley, deformed face, distorted anatomy, extra fingers, extra limbs, "
    "mutated hands, crossed eyes, blurry, low resolution, compression artifacts, flicker, "
    "watermark, text overlay, subtitles, caption, logo, oversaturated, neon glitch"
)

_SHOT_ANGLES = (
    "establishing medium-wide shot, gentle dolly push-in",
    "over-the-shoulder medium close-up, shallow depth of field",
    "intimate tight close-up focusing on real human facial emotion and eyes",
    "side-profile cinematic angle, subtle handheld breathing motion",
    "atmospheric slow tracking shot, natural filmic lighting shift",
)


def snap_wan_frames(duration_sec: float, fps: int = 16) -> int:
    """แปลงความยาว (วินาที) เป็น num_frames ของ Wan2.1 (17–81, snap 4k+1)."""
    raw = max(17, min(int(round(max(1.0, float(duration_sec or 4.0)) * fps)) + 1, 81))
    snapped = ((raw - 1) // 4) * 4 + 1
    return max(17, min(snapped, 81))


def split_scene_durations(total_sec: float, max_shot_sec: float = 5.0) -> list[float]:
    """แบ่งฉากยาว (สูงสุด 30 วิ) เป็นหลาย shot ย่อยที่แต่ละ shot ไม่เกิน max_shot_sec."""
    total = max(2.0, min(float(total_sec or 4), 30.0))
    if total <= max_shot_sec:
        return [total]
    count = int(math.ceil(total / max_shot_sec))
    per_shot = round(total / count, 2)
    return [per_shot for _ in range(count)]


def enhance_prompt_via_gateway(
    *,
    api_key: str,
    visual_prompt: str,
    appearance_notes: str = "",
    shot_hint: str = "",
    origin: str = GATEWAY_ORIGIN,
) -> str:
    """สร้าง SS-class photorealistic human cinema prompt ภาษาอังกฤษสำหรับ Wan2.1 ผ่าน AI Gateway."""
    base = visual_prompt.strip()
    if appearance_notes.strip():
        base = f"{base}\nCharacter consistency lock: {appearance_notes.strip()}"
    if shot_hint:
        base = f"{base}\nShot direction: {shot_hint}"
    if not api_key:
        return _cinema_suffix(base)[:1500]
    system_prompt = (
        "You are an elite Thai cinema director of photography writing prompts for realistic live-action "
        "vertical 9:16 drama video generation. Convert the scene description (Thai or English) into ONE "
        "vivid English prompt (90-120 words) depicting REAL LIVE-ACTION HUMAN ACTORS (never CGI, cartoon, "
        "or plastic skin). Explicitly include: natural human skin texture with subtle pores, authentic "
        "Thai facial features matching character lock, natural eye catchlights, realistic hair strands, "
        "natural fabric folds, emotional micro-expressions, shot framing, camera movement, lens look "
        "(ARRI Alexa 35, 85mm f/1.8 lens, natural bokeh, volumetric soft lighting), and subtle realistic motion. "
        "No subtitles, no text on screen, no markdown. Output the English prompt only."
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
                        {"role": "user", "content": base[:2200]},
                    ],
                    "temperature": 0.45,
                    "max_tokens": 1200,
                },
                timeout=45,
            )
            if resp.status_code == 200:
                data = resp.json() if resp.content else {}
                content = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                if content:
                    return _cinema_suffix(content)[:1500]
        except httpx.HTTPError:
            continue
    return _cinema_suffix(base)[:1500]


def _cinema_suffix(prompt: str) -> str:
    lower = prompt.lower()
    if "arri alexa" in lower or "live-action" in lower or "photorealistic" in lower:
        return prompt
    return (
        f"{prompt}. Live-action photorealistic cinema, real human actors, natural skin pores and texture, "
        "shot on ARRI Alexa 35, 85mm f/1.8, soft filmic lighting, shallow depth of field, 4k film grain."
    )


def _allowed_url(url: str, origin: str) -> bool:
    parsed = urlparse(url)
    expected = urlparse(origin)
    return parsed.scheme in {"https", "http"} and parsed.hostname == expected.hostname


def _encode_reference_image(image_path: Path | None, aspect_ratio: str = "9:16") -> str:
    """แปลงรูป Avatar ตัวละครให้พอดีสัดส่วน (เช่น 480×832) และเข้ารหัสเป็น JPEG base64 สำหรับ I2V."""
    if image_path is None or not image_path.is_file():
        return ""
    target = {"16:9": (832, 480), "1:1": (640, 640)}.get(aspect_ratio, (480, 832))
    try:
        from PIL import Image, ImageOps

        with Image.open(image_path) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im = ImageOps.fit(im, target, method=Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=92)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def _generate_single_shot(
    *,
    api_key: str,
    prompt: str,
    duration_sec: float,
    destination: Path,
    aspect_ratio: str,
    num_steps: int,
    origin: str,
    max_wait_sec: int,
    poll_interval_sec: int,
    reference_image_b64: str = "",
) -> tuple[bool, str, str]:
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    num_frames = snap_wan_frames(duration_sec)
    payload = {
        "model": "wan2.1-i2v" if reference_image_b64 else "wan2.1-t2v-1.3b",
        "prompt": prompt,
        "aspect_ratio": aspect_ratio if aspect_ratio in {"9:16", "16:9", "1:1"} else "9:16",
        "num_frames": num_frames,
        "num_steps": max(12, min(int(num_steps or 40), 50)),
        "negative_prompt": NEGATIVE_PROMPT_DEFAULT,
        "enhance_prompt": False,
    }
    if reference_image_b64:
        payload["reference_image_base64"] = reference_image_b64
    try:
        submitted = httpx.post(f"{origin}/v1/videos", headers=headers, json=payload, timeout=45)
    except httpx.HTTPError as exc:
        return False, f"ติดต่อ AI Gateway ไม่สำเร็จ ({exc.__class__.__name__})", ""

    if submitted.status_code == 503:
        detail = ""
        try:
            detail = str((submitted.json() or {}).get("detail") or "")
        except Exception:
            pass
        return False, f"Colab Video Node ออฟไลน์ ({detail or 'กำลังปลุกเครื่อง'})", ""
    if submitted.status_code >= 400:
        return False, f"AI Gateway ตอบ {submitted.status_code}", ""

    job = submitted.json() if submitted.content else {}
    job_id = str(job.get("id") or "")
    polling_url = str(job.get("polling_url") or "")
    if polling_url.startswith("/"):
        polling_url = f"{origin}{polling_url}"
    if not polling_url or not _allowed_url(polling_url, origin):
        return False, "AI Gateway ไม่คืนที่อยู่ติดตามงาน", job_id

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
            return False, f"Colab L4 จบงานไม่สำเร็จ ({err})", job_id
        if status != "completed":
            continue

        video_url = str(body.get("video_url") or "")
        if video_url.startswith("/"):
            video_url = f"{origin}{video_url}"
        if not video_url or not _allowed_url(video_url, origin):
            return False, "AI Gateway ไม่คืนลิงก์วิดีโอ", job_id
        try:
            dl = httpx.get(video_url, headers=headers, timeout=180, follow_redirects=True)
            dl.raise_for_status()
        except httpx.HTTPError:
            return False, "ดาวน์โหลดไฟล์จาก AI Gateway ไม่สำเร็จ", job_id
        if len(dl.content) < 1000:
            return False, "ไฟล์วิดีโอจาก AI Gateway มีขนาดผิดปกติ", job_id

        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(dl.content)
        dur = body.get("duration_s")
        node = body.get("node_name") or "colab-video-ads"
        mode_tag = "I2V" if body.get("mode") == "i2v" else "T2V"
        return True, f"{node} [{mode_tag}] ({dur or duration_sec}s)", job_id

    return False, f"รอผลจาก Colab L4 เกินเวลา ({max_wait_sec // 60} นาที)", job_id


def try_generate_colab_video(
    *,
    api_key: str,
    prompt: str,
    duration_sec: float,
    destination: Path,
    appearance_notes: str = "",
    reference_image_path: Path | None = None,
    aspect_ratio: str = "9:16",
    num_steps: int | None = None,
    quality: str = "ss_cinema",
    origin: str = GATEWAY_ORIGIN,
    max_wait_sec: int = 1800,
    poll_interval_sec: int = 12,
    retries: int = 2,
) -> tuple[bool, str]:
    """สร้างวิดีโอระดับ SS-class ผ่าน ai.nutthawut.dev พร้อม Image-to-Video (ล็อกหน้าตัวละคร) และ Multi-shot chaining."""
    api_key = api_key.strip()
    if not api_key:
        return False, "ยังไม่มีคีย์ AI Gateway (ai.nutthawut.dev) จึงเรนเดอร์พรีวิวในเครื่อง"

    origin = origin.rstrip("/")
    steps = num_steps if num_steps is not None else QUALITY_STEPS.get(quality, 40)
    ref_b64 = _encode_reference_image(reference_image_path, aspect_ratio=aspect_ratio)
    shot_durations = split_scene_durations(duration_sec, max_shot_sec=5.0)
    if len(shot_durations) == 1:
        en_prompt = enhance_prompt_via_gateway(
            api_key=api_key,
            visual_prompt=prompt,
            appearance_notes=appearance_notes,
            origin=origin,
        )
        ok, info, job_id = False, "", ""
        for attempt in range(max(1, retries)):
            ok, info, job_id = _generate_single_shot(
                api_key=api_key,
                prompt=en_prompt,
                duration_sec=shot_durations[0],
                destination=destination,
                aspect_ratio=aspect_ratio,
                num_steps=steps,
                origin=origin,
                max_wait_sec=max_wait_sec,
                poll_interval_sec=poll_interval_sec,
                reference_image_b64=ref_b64,
            )
            if ok:
                break
            if attempt + 1 < retries:
                time.sleep(8)
        if not ok:
            return False, f"{info} ใช้พรีวิวในเครื่อง"
        return True, f"SS Cinema Wan2.1 ผ่าน {info} ({steps} steps · job {job_id[:8]})"

    # Multi-shot chaining สำหรับฉากยาว (> 5 วินาที)
    work_dir = destination.parent / f".shots_{destination.stem}"
    work_dir.mkdir(parents=True, exist_ok=True)
    shot_paths: list[Path] = []
    job_ids: list[str] = []
    try:
        for idx, dur in enumerate(shot_durations):
            angle = _SHOT_ANGLES[idx % len(_SHOT_ANGLES)]
            en_prompt = enhance_prompt_via_gateway(
                api_key=api_key,
                visual_prompt=prompt,
                appearance_notes=appearance_notes,
                shot_hint=f"Shot {idx + 1}/{len(shot_durations)}: {angle}",
                origin=origin,
            )
            shot_raw = work_dir / f"shot_{idx + 1:02d}_raw.mp4"
            shot_up = work_dir / f"shot_{idx + 1:02d}.mp4"
            ok, info, job_id = False, "", ""
            for attempt in range(max(1, retries)):
                ok, info, job_id = _generate_single_shot(
                    api_key=api_key,
                    prompt=en_prompt,
                    duration_sec=dur,
                    destination=shot_raw,
                    aspect_ratio=aspect_ratio,
                    num_steps=steps,
                    origin=origin,
                    max_wait_sec=max_wait_sec,
                    poll_interval_sec=poll_interval_sec,
                    reference_image_b64=ref_b64,
                )
                if ok:
                    break
                if attempt + 1 < retries:
                    time.sleep(8)
            if not ok:
                return False, f"Shot {idx + 1}/{len(shot_durations)} ไม่สำเร็จ ({info}) ใช้พรีวิวในเครื่อง"
            upscale_and_match(shot_raw, dur, shot_up, 720, 1280)
            shot_paths.append(shot_up)
            job_ids.append(job_id[:6])
        stitch_shots_crossfade(shot_paths, destination, fade_sec=0.35)
        return (
            True,
            f"Multi-Shot SS Cinema ({len(shot_paths)} shots · {duration_sec:.1f}s · {steps} steps · jobs {','.join(job_ids)})",
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
