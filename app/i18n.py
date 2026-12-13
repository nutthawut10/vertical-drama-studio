"""Bilingual i18n engine for Vertical Drama Studio (English default, Thai supported)."""
from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from fastapi import Request

SUPPORTED_LANGS = ("en", "th")
DEFAULT_LANG = "en"

GENRE_LABELS_EN: dict[str, str] = {
    "romance": "Romance",
    "revenge": "Revenge",
    "thriller": "Thriller",
    "mystery": "Mystery",
    "ceo": "CEO Drama",
    "family": "Family",
    "fantasy": "Fantasy",
    "comedy": "Comedy",
    "drama": "Drama",
}

STATUS_LABELS_EN: dict[str, str] = {
    "draft": "Draft",
    "queued": "Queued",
    "rendering": "Rendering",
    "ready": "Ready",
    "published": "Published",
    "failed": "Failed",
    "pending": "Pending",
    "processing": "Processing",
    "completed": "Completed",
    "scheduled": "Scheduled",
    "posting": "Posting",
}

STATUS_LABELS_TH: dict[str, str] = {
    "draft": "ร่าง",
    "queued": "รอคิว",
    "rendering": "กำลังเรนเดอร์",
    "ready": "พร้อมโพสต์",
    "published": "โพสต์แล้ว",
    "failed": "ไม่สำเร็จ",
    "pending": "รอทำ",
    "processing": "กำลังทำ",
    "completed": "เสร็จแล้ว",
    "scheduled": "รอถึงเวลา",
    "posting": "กำลังโพสต์",
}

ROLE_LABELS_EN: dict[str, str] = {
    "protagonist": "Lead",
    "antagonist": "Antagonist",
    "supporting": "Supporting",
}

ROLE_LABELS_TH: dict[str, str] = {
    "protagonist": "ตัวละครหลัก",
    "antagonist": "ตัวร้าย",
    "supporting": "ตัวละครสมทบ",
}

MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "nav.dashboard": "Dashboard",
        "nav.series": "Series",
        "nav.videos": "Library",
        "nav.queue": "Queue",
        "nav.settings": "Settings",
        "nav.settings_group": "Connections & System",
        "nav.vault": "API & Notifications",
        "nav.nas": "NAS Storage",
        "nav.account": "Account",
        "nav.admin": "Admin",
        "nav.sign_in": "Sign in",
        "nav.sign_out": "Sign out",
        "nav.more": "More",
        "nav.theme": "Toggle appearance",
        "nav.skip": "Skip to content",
        "footer.tagline": "Private vertical drama production studio",
        "common.save": "Save",
        "common.delete": "Delete",
        "common.cancel": "Cancel",
        "common.back": "Back",
        "common.copy": "Copy",
        "common.copied": "Copied",
    },
    "th": {
        "nav.dashboard": "แดชบอร์ด",
        "nav.series": "ซีรีส์",
        "nav.videos": "คลังวิดีโอ",
        "nav.queue": "คิวงาน",
        "nav.settings": "ตั้งค่า",
        "nav.settings_group": "การเชื่อมต่อ & ระบบ",
        "nav.vault": "เชื่อมต่อ API & แจ้งเตือน",
        "nav.nas": "จัดเก็บ NAS",
        "nav.account": "บัญชีของฉัน",
        "nav.admin": "จัดการระบบ",
        "nav.sign_in": "เข้าสตูดิโอ",
        "nav.sign_out": "ออกจากระบบ",
        "nav.more": "เพิ่มเติม",
        "nav.theme": "สลับโหมดมืด / สว่าง",
        "nav.skip": "ข้ามไปที่เนื้อหา",
        "footer.tagline": "สตูดิโอสร้างซีรีส์แนวตั้งส่วนตัว",
        "common.save": "บันทึก",
        "common.delete": "ลบ",
        "common.cancel": "ยกเลิก",
        "common.back": "ย้อนกลับ",
        "common.copy": "คัดลอก",
        "common.copied": "คัดลอกแล้ว",
    },
}


def get_lang(request: Request) -> str:
    raw = (request.cookies.get("lang") or "").strip().lower()
    if raw in SUPPORTED_LANGS:
        return raw
    return DEFAULT_LANG


def make_translator(lang: str):
    code = lang if lang in SUPPORTED_LANGS else DEFAULT_LANG
    table = MESSAGES.get(code, MESSAGES[DEFAULT_LANG])
    fallback = MESSAGES[DEFAULT_LANG]

    def _t(key: str, **kwargs: Any) -> str:
        val = table.get(key) or fallback.get(key) or key
        if kwargs:
            try:
                return val.format(**kwargs)
            except Exception:
                return val
        return val

    return _t


def make_inline_l(lang: str):
    is_th = lang == "th"

    def _l(en_text: str, th_text: str) -> str:
        return th_text if is_th else en_text

    return _l


def safe_redirect_target(raw_next: str | None) -> str:
    """Allow only relative internal paths to prevent open redirects."""
    if not raw_next:
        return "/"
    raw = raw_next.strip()
    if not raw.startswith("/") or raw.startswith("//"):
        return "/"
    parsed = urlparse(raw)
    if parsed.scheme or parsed.netloc:
        return "/"
    return raw
