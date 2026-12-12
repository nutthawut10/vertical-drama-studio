from __future__ import annotations

import httpx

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


def publish(platform: str, token: str, caption: str, video_url: str) -> tuple[bool, str]:
    """ยิงโพสต์เมื่อมีโทเคนจริง. ถ้าปลายทางไม่รับ จะคืนเหตุผลให้คิวเก็บลง log."""
    if not token:
        return False, "ยังไม่ได้เชื่อมบัญชี " + PLATFORM_LABELS.get(platform, platform)
    endpoints = {
        "youtube_shorts": "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        "tiktok": "https://open.tiktokapis.com/v2/post/publish/video/init/",
        "instagram_reels": "https://graph.facebook.com/v21.0/me/media",
        "facebook_reels": "https://graph.facebook.com/v21.0/me/video_reels",
    }
    url = endpoints.get(platform)
    if not url:
        return False, "ไม่รู้จักแพลตฟอร์ม"
    headers = {"Authorization": f"Bearer {token}"}
    payload = {"caption": caption, "description": caption, "video_url": video_url}
    try:
        response = httpx.post(url, headers=headers, json=payload, timeout=30)
    except httpx.HTTPError as exc:
        return False, f"เชื่อมต่อ {PLATFORM_LABELS.get(platform, platform)} ไม่สำเร็จ: {exc.__class__.__name__}"
    if response.status_code >= 400:
        return False, f"{PLATFORM_LABELS.get(platform, platform)} ตอบกลับ {response.status_code}"
    data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    link = ""
    if isinstance(data, dict):
        link = str(data.get("id") or data.get("publish_id") or "")
    return True, link


def key_name_for(platform: str) -> str:
    return _KEY_FOR_PLATFORM.get(platform, "meta")
