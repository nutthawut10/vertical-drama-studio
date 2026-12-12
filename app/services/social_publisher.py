from __future__ import annotations

import hashlib
import hmac
import math
import time
from pathlib import Path

import httpx

from app.config import settings

PLATFORM_LABELS = {
    "tiktok": "TikTok",
    "youtube_shorts": "YouTube Shorts",
    "instagram_reels": "Instagram Reels",
    "facebook_reels": "Facebook Reels",
}

_KEY_FOR_PLATFORM = {
    "tiktok": "tiktok",
    "youtube_shorts": "youtube",
    "instagram_reels": "meta",
    "facebook_reels": "meta",
}


def build_caption(title: str, hook: str, platform: str) -> tuple[str, str]:
    label = PLATFORM_LABELS.get(platform, platform)
    caption = (
        f"{title}\n{hook}\n\n"
        f"ดูตอนต่อไป แล้วกดติดตามไว้ เผื่อพลาดตอนที่ปมคลี่\n"
        f"#ซีรีย์สั้น #verticaldrama #microdrama #{label.replace(' ', '')}"
    )
    pinned = "ปักหมุด: ตอนต่อไปจะมาตามเวลาที่ตั้งไว้ กดติดตามช่องแล้วจะไม่พลาด"
    return caption, pinned


def key_name_for(platform: str) -> str:
    return _KEY_FOR_PLATFORM.get(platform, "meta")


def schedule_block_reason(*, status: str, video_path: str, platform: str, token: str) -> str:
    """เหตุที่ยังใส่คิวโพสต์ไม่ได้. ค่าว่างแปลว่าตั้งเวลาได้."""
    label = PLATFORM_LABELS.get(platform, platform)
    path = Path(video_path) if video_path else None
    if status not in {"ready", "published"} or path is None or not path.is_file():
        return "ยังไม่มีคลิปที่เรนเดอร์เสร็จ จึงยังใส่คิวโพสต์ไม่ได้"
    if platform == "youtube_shorts" and token.startswith("AIza"):
        return "คีย์ YouTube นี้โพสต์ Shorts ไม่ได้ ให้กดเชื่อมช่อง YouTube ในคลังคีย์"
    if not token:
        if platform == "youtube_shorts":
            return "ยังไม่ได้เชื่อมช่อง YouTube"
        return f"ยังไม่มีโทเคน {label} ในคลังคีย์"
    return ""


def _sign(rel: str, exp: int) -> str:
    message = f"{rel}:{exp}".encode()
    return hmac.new(settings.secret_key.encode(), message, hashlib.sha256).hexdigest()


def verify_public_media(rel: str, exp: int, sig: str) -> bool:
    if exp < int(time.time()) or not sig:
        return False
    expected = _sign(rel, exp)
    return hmac.compare_digest(expected, sig)


def public_video_url(video_path: str, ttl_sec: int = 7200) -> str:
    root = settings.storage_path.resolve()
    target = Path(video_path).resolve()
    rel = target.relative_to(root).as_posix()
    exp = int(time.time()) + ttl_sec
    return f"{settings.base_url.rstrip('/')}/media/public/{exp}/{_sign(rel, exp)}/{rel}"


def publish(platform: str, token: str, caption: str, video_path: str) -> tuple[bool, str]:
    """โพสต์ไฟล์จริงเมื่อมีโทเคนที่ใช้ได้. คืนเหตุผลให้คิวเก็บเมื่อปลายทางไม่รับ."""
    label = PLATFORM_LABELS.get(platform, platform)
    if not token:
        return False, "ยังไม่ได้เชื่อมบัญชี " + label
    path = Path(video_path) if video_path else Path()
    if platform == "youtube_shorts":
        return _youtube(token.strip(), caption, path)
    if platform == "tiktok":
        return _tiktok(token.strip(), caption, path)
    if platform in {"instagram_reels", "facebook_reels"}:
        return _meta(platform, token.strip(), caption, path)
    return False, "ไม่รู้จักแพลตฟอร์ม"


def resolve_google_access(token: str) -> str:
    token = token.strip()
    if not token or token.startswith("AIza"):
        return ""
    if token.startswith("ya29."):
        return token
    if not settings.google_client_id or not settings.google_client_secret:
        return ""
    try:
        response = httpx.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "refresh_token": token,
                "grant_type": "refresh_token",
            },
            timeout=20,
        )
    except httpx.HTTPError:
        return ""
    if response.status_code != 200:
        return ""
    return str(response.json().get("access_token") or "")


def _youtube(token: str, caption: str, path: Path) -> tuple[bool, str]:
    if token.startswith("AIza"):
        return False, "คีย์ YouTube นี้ใช้ตรวจ Data API ได้ แต่โพสต์ Shorts ต้องใช้โทเคน OAuth ของช่อง"
    access = resolve_google_access(token)
    if not access:
        return False, "โทเคน YouTube หมดอายุหรือยังไม่ได้เชื่อมช่อง"
    token = access
    if not path.is_file():
        return False, "ยังไม่มีไฟล์วิดีโอให้โพสต์"
    title = (caption.split("\n", 1)[0] or "Vertical Drama")[:100]
    size = path.stat().st_size
    try:
        start = httpx.post(
            "https://www.googleapis.com/upload/youtube/v3/videos",
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(size),
            },
            json={
                "snippet": {"title": title, "description": caption[:5000], "categoryId": "24"},
                "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
            },
            timeout=30,
        )
    except httpx.HTTPError:
        return False, "เชื่อมต่อ YouTube ไม่สำเร็จ"
    if start.status_code >= 400:
        return False, f"YouTube ตอบกลับ {start.status_code}"
    location = start.headers.get("Location")
    if not location:
        return False, "YouTube ไม่ได้ส่งที่อัปโหลดกลับมา"
    try:
        with path.open("rb") as handle:
            uploaded = httpx.put(
                location,
                headers={"Content-Type": "video/mp4", "Content-Length": str(size)},
                content=handle,
                timeout=180,
            )
    except httpx.HTTPError:
        return False, "อัปโหลดไฟล์ขึ้น YouTube ไม่สำเร็จ"
    if uploaded.status_code >= 400:
        return False, f"YouTube ตอบกลับ {uploaded.status_code}"
    data = uploaded.json() if "json" in uploaded.headers.get("content-type", "") else {}
    video_id = str(data.get("id") or "")
    if not video_id:
        return False, "YouTube รับไฟล์แล้วแต่ไม่ได้ส่งรหัสวิดีโอ"
    return True, f"https://www.youtube.com/shorts/{video_id}"


def _tiktok(token: str, caption: str, path: Path) -> tuple[bool, str]:
    if not path.is_file():
        return False, "ยังไม่มีไฟล์วิดีโอให้โพสต์"
    size = path.stat().st_size
    chunk = size if size <= 5 * 1024 * 1024 else 5 * 1024 * 1024
    count = max(1, math.ceil(size / chunk))
    try:
        init = httpx.post(
            "https://open.tiktokapis.com/v2/post/publish/video/init/",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"},
            json={
                "post_info": {
                    "title": caption.replace("\n", " ")[:150],
                    "privacy_level": "SELF_ONLY",
                    "disable_duet": False,
                    "disable_comment": False,
                    "disable_stitch": False,
                },
                "source_info": {
                    "source": "FILE_UPLOAD",
                    "video_size": size,
                    "chunk_size": chunk,
                    "total_chunk_count": count,
                },
            },
            timeout=30,
        )
    except httpx.HTTPError:
        return False, "เชื่อมต่อ TikTok ไม่สำเร็จ"
    if init.status_code >= 400:
        return False, f"TikTok ตอบกลับ {init.status_code}"
    body = init.json() if "json" in init.headers.get("content-type", "") else {}
    data = body.get("data") if isinstance(body, dict) else None
    upload_url = str((data or {}).get("upload_url") or "")
    publish_id = str((data or {}).get("publish_id") or "")
    if not upload_url:
        error = body.get("error") if isinstance(body, dict) else None
        message = str((error or {}).get("message") or "TikTok ไม่ได้เปิดช่องอัปโหลด")
        return False, message[:300]
    try:
        with path.open("rb") as handle:
            for index in range(count):
                start = index * chunk
                blob = handle.read(chunk)
                end = start + len(blob) - 1
                sent = httpx.put(
                    upload_url,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(len(blob)),
                        "Content-Range": f"bytes {start}-{end}/{size}",
                    },
                    content=blob,
                    timeout=180,
                )
                if sent.status_code >= 400:
                    return False, f"TikTok ตอบกลับ {sent.status_code}"
    except httpx.HTTPError:
        return False, "อัปโหลดไฟล์ขึ้น TikTok ไม่สำเร็จ"
    return True, publish_id or "tiktok-private"


def _meta(platform: str, token: str, caption: str, path: Path) -> tuple[bool, str]:
    try:
        me = httpx.get(
            "https://graph.facebook.com/v21.0/me",
            params={"fields": "id", "access_token": token},
            timeout=20,
        )
    except httpx.HTTPError:
        return False, "เชื่อมต่อ Meta ไม่สำเร็จ"
    if me.status_code >= 400:
        return False, f"Meta ตอบกลับ {me.status_code}"
    if not path.is_file():
        return False, "ยังไม่มีไฟล์วิดีโอให้โพสต์"
    try:
        video_url = public_video_url(str(path))
    except ValueError:
        return False, "ไฟล์วิดีโออยู่นอกคลังของสตูดิโอ"
    try:
        pages = httpx.get(
            "https://graph.facebook.com/v21.0/me/accounts",
            params={"fields": "id,access_token,instagram_business_account", "access_token": token},
            timeout=20,
        )
    except httpx.HTTPError:
        return False, "เชื่อมต่อเพจ Meta ไม่สำเร็จ"
    if pages.status_code >= 400:
        return False, f"Meta ตอบกลับ {pages.status_code}"
    rows = pages.json().get("data") or []
    if platform == "instagram_reels":
        return _instagram(rows, caption, video_url)
    return _facebook(rows, caption, video_url)


def _instagram(pages: list, caption: str, video_url: str) -> tuple[bool, str]:
    page = next((row for row in pages if isinstance(row, dict) and row.get("instagram_business_account")), None)
    if page is None:
        return False, "โทเคน Meta ใช้ได้ แต่ยังไม่พบบัญชี Instagram ธุรกิจที่ผูกกับเพจ"
    ig_id = str(page["instagram_business_account"].get("id") or "")
    page_token = str(page.get("access_token") or "")
    try:
        created = httpx.post(
            f"https://graph.facebook.com/v21.0/{ig_id}/media",
            data={
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption[:2200],
                "access_token": page_token,
            },
            timeout=30,
        )
    except httpx.HTTPError:
        return False, "เชื่อมต่อ Instagram ไม่สำเร็จ"
    if created.status_code >= 400:
        return False, f"Instagram ตอบกลับ {created.status_code}"
    creation_id = str(created.json().get("id") or "")
    if not creation_id:
        return False, "Instagram ไม่ได้ส่งรหัสคลิปกลับมา"
    for _ in range(4):
        time.sleep(5)
        status = httpx.get(
            f"https://graph.facebook.com/v21.0/{creation_id}",
            params={"fields": "status_code", "access_token": page_token},
            timeout=20,
        )
        code = str(status.json().get("status_code") or "")
        if code == "FINISHED":
            break
        if code == "ERROR":
            return False, "Instagram ประมวลผลคลิปไม่สำเร็จ"
    published = httpx.post(
        f"https://graph.facebook.com/v21.0/{ig_id}/media_publish",
        data={"creation_id": creation_id, "access_token": page_token},
        timeout=30,
    )
    if published.status_code >= 400:
        return False, f"Instagram ตอบกลับ {published.status_code}"
    post_id = str(published.json().get("id") or creation_id)
    return True, post_id


def _facebook(pages: list, caption: str, video_url: str) -> tuple[bool, str]:
    page = next((row for row in pages if isinstance(row, dict) and row.get("id") and row.get("access_token")), None)
    if page is None:
        return False, "โทเคน Meta ใช้ได้ แต่ยังไม่พบเพจที่จะโพสต์ Reels"
    try:
        started = httpx.post(
            f"https://graph.facebook.com/v21.0/{page['id']}/video_reels",
            data={"upload_phase": "start", "access_token": page["access_token"]},
            timeout=30,
        )
    except httpx.HTTPError:
        return False, "เชื่อมต่อ Facebook ไม่สำเร็จ"
    if started.status_code >= 400:
        return False, f"Facebook ตอบกลับ {started.status_code}"
    payload = started.json()
    video_id = str(payload.get("video_id") or "")
    upload_url = str(payload.get("upload_url") or "")
    if not video_id or not upload_url:
        return False, "Facebook ไม่ได้เปิดช่องอัปโหลด"
    hosted = httpx.post(
        upload_url,
        headers={"Authorization": f"OAuth {page['access_token']}", "file_url": video_url},
        timeout=60,
    )
    if hosted.status_code >= 400:
        return False, f"Facebook ตอบกลับ {hosted.status_code}"
    finished = httpx.post(
        f"https://graph.facebook.com/v21.0/{page['id']}/video_reels",
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": caption[:5000],
            "access_token": page["access_token"],
        },
        timeout=30,
    )
    if finished.status_code >= 400:
        return False, f"Facebook ตอบกลับ {finished.status_code}"
    return True, video_id
