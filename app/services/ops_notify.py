from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from app.config import settings


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def disk_usage_summary() -> dict:
    """Return server disk usage plus storage and temporary/checkpoint usage."""
    root = settings.storage_path
    root.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(root)
    gb = 1024 ** 3
    mb = 1024 ** 2

    storage_bytes = 0
    temp_bytes = 0
    try:
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            storage_bytes += sz
            parts = p.relative_to(root).parts
            name = p.name
            is_temp = (
                ".tmp" in name
                or name.endswith(".tmp")
                or any(part.startswith(".shots_") or part == "versions" for part in parts[:-1])
            )
            if is_temp:
                temp_bytes += sz
    except OSError:
        pass

    total_gb = round(usage.total / gb, 2)
    used_gb = round(usage.used / gb, 2)
    free_gb = round(usage.free / gb, 2)
    pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0
    return {
        "used_gb": used_gb,
        "total_gb": total_gb,
        "free_gb": free_gb,
        "pct": pct,
        "storage_gb": round(storage_bytes / gb, 3),
        "temp_mb": round(temp_bytes / mb, 2),
    }


def cleanup_temp_files(max_age_hours: int = 24) -> dict:
    """Safely delete stale .tmp* files and .shots_* checkpoint directories older than max_age_hours.

    Never deletes final videos (final_*.mp4) or scene clips (scene_*.mp4).
    """
    root = settings.storage_path
    if not root.exists():
        return {"removed_count": 0, "freed_mb": 0.0}

    cutoff = time.time() - max(0, int(max_age_hours)) * 3600
    removed = 0
    freed_bytes = 0

    # 1. Stale .shots_* checkpoint directories
    shots_dirs: list[Path] = []
    try:
        for p in root.rglob(".shots_*"):
            if p.is_dir():
                shots_dirs.append(p)
    except OSError:
        pass

    for d in shots_dirs:
        try:
            # Check newest mtime inside directory so active/recent checkpoints are preserved
            newest = d.stat().st_mtime
            for child in d.rglob("*"):
                try:
                    mt = child.stat().st_mtime
                    if mt > newest:
                        newest = mt
                except OSError:
                    pass
            if newest <= cutoff:
                sz = _dir_size_bytes(d)
                shutil.rmtree(d, ignore_errors=True)
                if not d.exists():
                    removed += 1
                    freed_bytes += sz
        except OSError:
            pass

    # 2. Stale *.tmp* / .tmp* files (excluding final/scene clips)
    try:
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            name = p.name
            if not (name.startswith(".tmp") or ".tmp" in name or name.endswith(".upload.bin") or name.endswith(".conv.wav")):
                continue
            if name.startswith("final_") and name.endswith(".mp4"):
                continue
            try:
                st = p.stat()
                if st.st_mtime <= cutoff:
                    sz = st.st_size
                    p.unlink(missing_ok=True)
                    removed += 1
                    freed_bytes += sz
            except OSError:
                pass
    except OSError:
        pass

    return {
        "removed_count": removed,
        "freed_mb": round(freed_bytes / (1024 ** 2), 2),
    }


def _notify_path(user_id: int) -> Path:
    return settings.storage_path / f"notify_user_{int(user_id)}.json"


DEFAULT_NOTIFY_SETTINGS: dict = {
    "enabled": False,
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "webhook_url": "",
}


def load_notify_settings(user_id: int) -> dict:
    p = _notify_path(user_id)
    out = dict(DEFAULT_NOTIFY_SETTINGS)
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                out["enabled"] = bool(data.get("enabled", False))
                out["telegram_bot_token"] = str(data.get("telegram_bot_token") or "").strip()
                out["telegram_chat_id"] = str(data.get("telegram_chat_id") or "").strip()
                out["webhook_url"] = str(data.get("webhook_url") or "").strip()
        except Exception:
            pass
    return out


def save_notify_settings(
    user_id: int,
    *,
    enabled: bool = False,
    telegram_bot_token: str = "",
    telegram_chat_id: str = "",
    webhook_url: str = "",
) -> dict:
    webhook_clean = webhook_url.strip()
    if webhook_clean:
        parsed = urlparse(webhook_clean)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            webhook_clean = ""
    cfg = {
        "enabled": bool(enabled),
        "telegram_bot_token": telegram_bot_token.strip()[:256],
        "telegram_chat_id": telegram_chat_id.strip()[:128],
        "webhook_url": webhook_clean[:512],
    }
    p = _notify_path(user_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


def send_notification(
    user_id: int,
    title: str,
    message: str,
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """Send Telegram and/or generic webhook notification for a user. Non-raising, 8s timeout."""
    cfg = load_notify_settings(user_id)
    if not force and not cfg.get("enabled"):
        return False, "ปิดการแจ้งเตือนอยู่"

    bot_token = cfg.get("telegram_bot_token") or ""
    chat_id = cfg.get("telegram_chat_id") or ""
    webhook_url = cfg.get("webhook_url") or ""

    if not ((bot_token and chat_id) or webhook_url):
        return False, "ยังไม่ได้ตั้งค่า Telegram Bot หรือ Webhook URL"

    sent_channels: list[str] = []
    errors: list[str] = []
    full_text = f"{title}\n{message}".strip()

    if bot_token and chat_id:
        try:
            r = httpx.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": chat_id, "text": full_text[:3900]},
                timeout=8,
            )
            if r.status_code == 200:
                sent_channels.append("Telegram")
            else:
                errors.append(f"Telegram HTTP {r.status_code}")
        except httpx.HTTPError as exc:
            errors.append(f"Telegram ({exc.__class__.__name__})")

    if webhook_url:
        try:
            r = httpx.post(
                webhook_url,
                json={"title": title, "message": message, "text": full_text, "content": full_text},
                timeout=8,
            )
            if 200 <= r.status_code < 300:
                sent_channels.append("Webhook")
            else:
                errors.append(f"Webhook HTTP {r.status_code}")
        except httpx.HTTPError as exc:
            errors.append(f"Webhook ({exc.__class__.__name__})")

    if sent_channels:
        detail = f"ส่งแจ้งเตือนผ่าน {', '.join(sent_channels)} แล้ว"
        if errors:
            detail += f" (ไม่สำเร็จ: {', '.join(errors)})"
        return True, detail
    return False, f"ส่งแจ้งเตือนไม่สำเร็จ ({', '.join(errors) or 'unknown'})"
