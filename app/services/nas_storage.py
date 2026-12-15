from __future__ import annotations

import json
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

import httpx

from app.config import settings
from app.security import decrypt_secret, encrypt_secret

# ---------------------------------------------------------------------------
# Categorized NAS Media Architecture
# ---------------------------------------------------------------------------

NAS_CATEGORIES: dict[str, dict[str, str]] = {
    "episodes": {
        "key": "episodes",
        "folder": "episodes",
        "label_th": "วิดีโอตอน & คลิปฉาก",
        "label_en": "Episodes & Clips",
        "desc_th": "ไฟล์วิดีโอตอนเต็ม (9:16, 4:5, 16:9), คลิปฉาก และ Teaser",
        "desc_en": "Rendered episodes (9:16, 4:5, 16:9), scene clips & teasers",
    },
    "characters": {
        "key": "characters",
        "folder": "characters",
        "label_th": "คลังรูปตัวละคร",
        "label_en": "Character Cast",
        "desc_th": "ภาพอ้างอิงตัวละคร 26 มุม/ชุด/อารมณ์ สำหรับล็อกหน้า",
        "desc_en": "26-slot Multi-Ref portraits, outfits & expressions",
    },
    "storyboards": {
        "key": "storyboards",
        "folder": "storyboards",
        "label_th": "ภาพ Storyboard",
        "label_en": "Storyboards",
        "desc_th": "ภาพคีย์เฟรม Storyboard ประจำฉากก่อนเรนเดอร์วิดีโอ",
        "desc_en": "Per-scene keyframe storyboards used for I2V rendering",
    },
    "covers": {
        "key": "covers",
        "folder": "covers",
        "label_th": "ปกซีรีส์ & โลโก้",
        "label_en": "Covers & Branding",
        "desc_th": "ปกแนวตั้ง 9:16, ปกแนวนอน 16:9 และโลโก้ลายน้ำ",
        "desc_en": "9:16 / 16:9 series posters and channel watermarks",
    },
    "audio": {
        "key": "audio",
        "folder": "audio",
        "label_th": "เสียงพากย์ / SFX / BGM",
        "label_en": "Audio, SFX & BGM",
        "desc_th": "เสียงพากย์ตัวละคร, เสียงเอฟเฟกต์, เสียงบรรยากาศ และดนตรีประกอบ",
        "desc_en": "Dialogue voiceovers, SFX cues, ambience beds & BGM",
    },
    "bundles": {
        "key": "bundles",
        "folder": "bundles",
        "label_th": "แพ็กเกจสำรองซีรีส์",
        "label_en": "Series Bundles",
        "desc_th": "ไฟล์ส่งออก/สำรองข้อมูลซีรีส์ (.zip)",
        "desc_en": "Exported full series backup archives (.zip)",
    },
}

MEDIA_EXTENSIONS = {
    ".mp4", ".mov", ".webm", ".mkv",
    ".png", ".jpg", ".jpeg", ".webp",
    ".mp3", ".wav", ".m4a", ".ogg", ".flac",
    ".zip",
}

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac"}

_CONFIG_LOCK = threading.Lock()
_CONFIG_CACHE: tuple[float, dict] | None = None
_CONFIG_TTL = 15.0

_SYNO_LOCK = threading.Lock()
_SYNO_SID: dict[str, Any] = {"sid": "", "ts": 0.0, "key": ""}
_SYNO_SID_TTL = 1200.0  # 20 minutes

_MANIFEST_LOCK = threading.Lock()
_MANIFEST_CACHE: tuple[int, int, dict[str, dict[str, Any]]] | None = None
_UPLOAD_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="nas-offload")

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}
_LOCAL_PINS_LOCK = threading.Lock()
_LOCAL_PINS: dict[str, float] = {}
_DEFAULT_LOCAL_PIN_TTL = 300.0


def _path_lock(clean_rel: str) -> threading.Lock:
    with _PATH_LOCKS_GUARD:
        lk = _PATH_LOCKS.get(clean_rel)
        if lk is None:
            if len(_PATH_LOCKS) > 4096:
                _PATH_LOCKS.clear()
            lk = threading.Lock()
            _PATH_LOCKS[clean_rel] = lk
        return lk


def pin_local_file(rel_path: str, ttl_seconds: float = _DEFAULT_LOCAL_PIN_TTL) -> None:
    """Protect a locally-present media file from being unlinked by async NAS offload during active use."""
    clean = rel_path.replace("\\", "/").lstrip("/")
    if not clean:
        return
    exp = time.monotonic() + max(5.0, float(ttl_seconds))
    with _LOCAL_PINS_LOCK:
        now = time.monotonic()
        if len(_LOCAL_PINS) > 2048:
            expired = [k for k, v in _LOCAL_PINS.items() if v <= now]
            for k in expired:
                _LOCAL_PINS.pop(k, None)
        cur = _LOCAL_PINS.get(clean, 0.0)
        if exp > cur:
            _LOCAL_PINS[clean] = exp


def is_local_pinned(rel_path: str) -> bool:
    clean = rel_path.replace("\\", "/").lstrip("/")
    if not clean:
        return False
    now = time.monotonic()
    with _LOCAL_PINS_LOCK:
        exp = _LOCAL_PINS.get(clean)
        if exp is None:
            return False
        if exp <= now:
            _LOCAL_PINS.pop(clean, None)
            return False
        return True


def _safe_unlink_after_offload(local_path: Path, clean_rel: str, orig_mtime_ns: int, orig_size: int) -> None:
    """Unlink local file after NAS offload only if not pinned and not overwritten during upload."""
    with _path_lock(clean_rel):
        if is_local_pinned(clean_rel):
            return
        try:
            cur = local_path.stat()
        except OSError:
            return
        if cur.st_mtime_ns != orig_mtime_ns or cur.st_size != orig_size:
            return
        local_path.unlink(missing_ok=True)

_MIGRATION_LOCK = threading.Lock()
_MIGRATION_STATE: dict[str, Any] = {
    "running": False,
    "status": "idle",
    "total": 0,
    "done": 0,
    "skipped": 0,
    "failed": 0,
    "bytes_moved": 0,
    "bytes_freed": 0,
    "current_category": "",
    "current_file": "",
    "started_at": None,
    "finished_at": None,
    "last_error": "",
    "categories_done": {},
}

_HTTP_CLIENT: httpx.Client | None = None
_HTTP_CLIENT_LOCK = threading.Lock()


def _get_http_client() -> httpx.Client:
    global _HTTP_CLIENT
    with _HTTP_CLIENT_LOCK:
        if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
            _HTTP_CLIENT = httpx.Client(
                verify=False,
                timeout=httpx.Timeout(connect=15.0, read=240.0, write=240.0, pool=15.0),
                limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
                follow_redirects=True,
            )
        return _HTTP_CLIENT


def _config_file() -> Path:
    return settings.storage_path / ".nas_config.json"


def _manifest_file() -> Path:
    return settings.storage_path / ".nas_manifest.json"


def _invalidate_config_cache() -> None:
    global _CONFIG_CACHE
    with _CONFIG_LOCK:
        _CONFIG_CACHE = None
    with _SYNO_LOCK:
        _SYNO_SID["sid"] = ""
        _SYNO_SID["ts"] = 0.0


def _load_overrides() -> dict:
    path = _config_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _clean_base(base: str) -> str:
    cleaned = "/" + "/".join(p for p in (base or "/video/drama-studio").replace("\\", "/").split("/") if p)
    return cleaned if cleaned != "/" else "/video/drama-studio"


def _clean_origin(raw: str, host: str) -> str:
    r = (raw or "").strip().rstrip("/")
    if r:
        return r if r.startswith("http") else f"https://{r}"
    h = (host or "nas.que-home.com").strip()
    return h if h.startswith("http") else f"https://{h}"


def _effective() -> dict:
    global _CONFIG_CACHE
    now = time.monotonic()
    with _CONFIG_LOCK:
        if _CONFIG_CACHE is not None and (now - _CONFIG_CACHE[0]) < _CONFIG_TTL:
            return dict(_CONFIG_CACHE[1])
    ov = _load_overrides()
    raw_pw = ""
    if ov.get("password_enc"):
        raw_pw = decrypt_secret(str(ov["password_enc"]))
    elif settings.nas_password:
        raw_pw = settings.nas_password
    cfg = {
        "enabled": bool(ov["enabled"]) if "enabled" in ov else bool(settings.nas_enabled),
        "protocol": str(ov.get("protocol") or settings.nas_protocol or "synology").strip().lower(),
        "host": str(ov.get("host") or settings.nas_host or "nas.que-home.com").strip(),
        "origin": _clean_origin(
            str(ov.get("webdav_url") or settings.nas_webdav_url or ""),
            str(ov.get("host") or settings.nas_host or "nas.que-home.com"),
        ),
        "base_path": _clean_base(str(ov.get("base_path") or settings.nas_base_path or "/video/drama-studio")),
        "user": str(ov.get("user") if "user" in ov else (settings.nas_user or "")).strip(),
        "password": raw_pw,
        "mount_path": str(ov.get("mount_path") if "mount_path" in ov else (settings.nas_mount_path or "")).strip(),
        "keep_local": bool(ov["keep_local"]) if "keep_local" in ov else bool(settings.nas_keep_local_copy),
    }
    with _CONFIG_LOCK:
        _CONFIG_CACHE = (now, cfg)
    return dict(cfg)


def save_nas_config(
    *,
    enabled: bool,
    protocol: str,
    host: str,
    webdav_url: str,
    base_path: str,
    user: str,
    password: str,
    mount_path: str,
    keep_local: bool,
) -> None:
    cur = _load_overrides()
    proto = protocol.strip().lower()
    if proto not in {"synology", "webdav", "mount"}:
        proto = "synology"
    payload = {
        "enabled": bool(enabled),
        "protocol": proto,
        "host": (host or "nas.que-home.com").strip(),
        "webdav_url": _clean_origin(webdav_url, host or "nas.que-home.com"),
        "base_path": _clean_base(base_path),
        "user": user.strip(),
        "mount_path": mount_path.strip(),
        "keep_local": bool(keep_local),
    }
    if password.strip():
        payload["password_enc"] = encrypt_secret(password)
    elif cur.get("password_enc"):
        payload["password_enc"] = cur["password_enc"]
    path = _config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _invalidate_config_cache()


def clear_nas_password() -> None:
    cur = _load_overrides()
    cur.pop("password_enc", None)
    path = _config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    _invalidate_config_cache()


def nas_config_summary() -> dict:
    cfg = _effective()
    configured = bool(cfg["mount_path"] or (cfg["user"] and cfg["password"]))
    return {
        "enabled": cfg["enabled"],
        "protocol": cfg["protocol"],
        "host": cfg["host"],
        "origin": cfg["origin"],
        "base_path": cfg["base_path"],
        "user": cfg["user"],
        "has_password": bool(cfg["password"]),
        "mount_path": cfg["mount_path"],
        "configured": configured,
        "keep_local": cfg["keep_local"],
    }


# ---------------------------------------------------------------------------
# Categorization Logic (Maps local storage rel_path -> NAS category folder)
# ---------------------------------------------------------------------------

def is_media_rel_path(rel_path: str) -> bool:
    clean = rel_path.replace("\\", "/").lstrip("/")
    if not clean:
        return False
    parts = clean.split("/")
    if any(p.startswith(".") for p in parts):
        return False
    ext = Path(clean).suffix.lower()
    return ext in MEDIA_EXTENSIONS


def categorize_rel_path(rel_path: str) -> tuple[str, str]:
    """Return `(category_key, categorized_nas_rel_path)` for any media `rel_path`."""
    clean = rel_path.replace("\\", "/").lstrip("/")
    parts = [p for p in clean.split("/") if p]
    if not parts:
        return "episodes", clean
    # Already categorized?
    if parts[0] in NAS_CATEGORIES:
        return parts[0], clean

    ext = Path(clean).suffix.lower()
    top = parts[0].lower()

    # Global audio pools: sfx/, bgm/, ambience/
    if top in {"sfx", "bgm", "ambience"}:
        return "audio", f"audio/{clean}"

    # Bundles / exports
    if ext == ".zip" or top in {"bundles", "exports"}:
        return "bundles", f"bundles/{clean}"

    # Series-scoped media: series_<id>/...
    if top.startswith("series_") and len(parts) >= 2:
        series_seg = parts[0]
        sub = parts[1].lower()
        rest = "/".join(parts[2:])

        # Character reference images & 26-slot multi-ref sheets
        if sub == "characters":
            return "characters", f"characters/{series_seg}/{rest}" if rest else f"characters/{series_seg}/{parts[-1]}"

        # Covers & channel watermark/logo
        if sub in {"covers", "branding"} or (
            len(parts) == 2 and ("cover" in parts[1].lower() or "logo" in parts[1].lower() or "watermark" in parts[1].lower())
        ):
            return "covers", f"covers/{series_seg}/{parts[-1]}"

        # Episode assets: covers, videos, storyboards, voiceovers
        if sub == "episodes":
            ep_seg = f"ep_{parts[2]}" if len(parts) >= 3 else "ep_misc"
            tail = "/".join(parts[3:]) if len(parts) >= 4 else parts[-1]
            if ext in IMAGE_EXTENSIONS and "cover_" in tail.lower():
                return "covers", f"covers/{series_seg}/{ep_seg}_{tail}"
            if ext in VIDEO_EXTENSIONS:
                return "episodes", f"episodes/{series_seg}/{ep_seg}/{tail}"
            if ext in IMAGE_EXTENSIONS:
                return "storyboards", f"storyboards/{series_seg}/{ep_seg}/{tail}"
            if ext in AUDIO_EXTENSIONS:
                return "audio", f"audio/voiceovers/{series_seg}/{ep_seg}/{tail}"
            return "episodes", f"episodes/{series_seg}/{ep_seg}/{tail}"

        # Trailer / teaser clips
        if sub in {"trailers", "teasers"}:
            return "episodes", f"episodes/{series_seg}/{sub}/{rest}" if rest else f"episodes/{series_seg}/{parts[-1]}"

    # Fallback by file extension
    if ext in VIDEO_EXTENSIONS:
        return "episodes", f"episodes/{clean}"
    if ext in AUDIO_EXTENSIONS:
        return "audio", f"audio/{clean}"
    if ext in IMAGE_EXTENSIONS:
        if "cover" in clean.lower() or "logo" in clean.lower():
            return "covers", f"covers/{clean}"
        if "char" in clean.lower():
            return "characters", f"characters/{clean}"
        return "storyboards", f"storyboards/{clean}"
    return "bundles", f"bundles/{clean}"


def media_kind_for(rel_path: str) -> str:
    ext = Path(rel_path).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in AUDIO_EXTENSIONS:
        return "audio"
    return "file"


# ---------------------------------------------------------------------------
# Manifest Index (fast local index of offloaded NAS assets)
# ---------------------------------------------------------------------------

def _load_manifest() -> dict[str, dict[str, Any]]:
    global _MANIFEST_CACHE
    path = _manifest_file()
    try:
        st = path.stat()
    except OSError:
        _MANIFEST_CACHE = None
        return {}
    cached = _MANIFEST_CACHE
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return dict(cached[2])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        files = data.get("files", {}) if isinstance(data, dict) else {}
        if not isinstance(files, dict):
            files = {}
        _MANIFEST_CACHE = (st.st_mtime_ns, st.st_size, files)
        return dict(files)
    except Exception:
        return {}


def _save_manifest(files_map: dict[str, dict[str, Any]]) -> None:
    global _MANIFEST_CACHE
    path = _manifest_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".nas_manifest.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(files_map),
        "files": files_map,
    }
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        try:
            st = path.stat()
            _MANIFEST_CACHE = (st.st_mtime_ns, st.st_size, dict(files_map))
        except OSError:
            _MANIFEST_CACHE = None
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _record_manifest_entry(rel_path: str, category: str, nas_rel: str, size: int, mtime: float) -> None:
    clean = rel_path.replace("\\", "/").lstrip("/")
    with _MANIFEST_LOCK:
        m = _load_manifest()
        m[clean] = {
            "rel_path": clean,
            "category": category,
            "nas_rel": nas_rel,
            "size": int(size),
            "mtime": float(mtime),
            "synced_at": datetime.now(timezone.utc).isoformat(),
        }
        _save_manifest(m)


def _remove_manifest_entry(rel_path: str) -> None:
    clean = rel_path.replace("\\", "/").lstrip("/")
    with _MANIFEST_LOCK:
        m = _load_manifest()
        if clean in m:
            m.pop(clean, None)
            _save_manifest(m)


def has_nas_file(rel_path: str) -> dict[str, Any] | None:
    """Return manifest entry if `rel_path` is archived on NAS (fast local index lookup)."""
    clean = rel_path.replace("\\", "/").lstrip("/")
    return _load_manifest().get(clean)


def ensure_local_file(rel_path: str, local_path: Path | None = None) -> Path | None:
    """Ensure `rel_path` exists locally, fetching from NAS automatically if archived, and pin it against immediate offload deletion."""
    clean = rel_path.replace("\\", "/").lstrip("/")
    target = local_path if local_path is not None else (settings.storage_path / clean)
    pin_local_file(clean)
    with _path_lock(clean):
        try:
            if target.is_file() and target.stat().st_size > 0:
                return target
        except OSError:
            pass
        if download_file(clean, target):
            try:
                if target.is_file() and target.stat().st_size > 0:
                    pin_local_file(clean)
                    return target
            except OSError:
                pass
    return None


# ---------------------------------------------------------------------------
# Synology File Station API (with SID caching & auto-retry)
# ---------------------------------------------------------------------------

_SYNO_ERRORS = {
    400: "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง (400)",
    401: "บัญชีนี้ถูกปิดใช้งาน (401)",
    402: "ไม่มีสิทธิ์ใช้งาน File Station (402)",
    403: "บัญชีนี้เปิด 2FA / OTP ไว้ — แนะนำให้สร้างบัญชีแยกเช่น drama-bot ที่ปิด OTP และให้สิทธิ์เฉพาะโฟลเดอร์",
    404: "รหัส OTP ไม่ถูกต้อง (404)",
    406: "ระบบบังคับเปิด 2FA สำหรับบัญชีนี้ (406)",
    407: "IP นี้ถูกบล็อกชั่วคราว (407)",
    409: "รหัสผ่านหมดอายุ (409)",
    410: "ต้องเปลี่ยนรหัสผ่านก่อนใช้งาน (410)",
}


def _syno_login(client: httpx.Client, cfg: dict, *, force_refresh: bool = False) -> str:
    cache_key = f"{cfg['origin']}|{cfg['user']}"
    now = time.monotonic()
    if force_refresh:
        with _SYNO_LOCK:
            if _SYNO_SID["key"] == cache_key:
                _SYNO_SID["sid"] = ""
                _SYNO_SID["ts"] = 0.0
    else:
        with _SYNO_LOCK:
            if _SYNO_SID["sid"] and _SYNO_SID["key"] == cache_key and (now - _SYNO_SID["ts"]) < _SYNO_SID_TTL:
                return str(_SYNO_SID["sid"])

    r = client.post(
        f"{cfg['origin']}/webapi/auth.cgi",
        data={
            "api": "SYNO.API.Auth",
            "version": "6",
            "method": "login",
            "account": cfg["user"],
            "passwd": cfg["password"],
            "session": "FileStation",
            "format": "sid",
        },
        timeout=20,
    )
    r.raise_for_status()
    data = r.json()
    if not data.get("success"):
        err = data.get("error") or {}
        code = int(err.get("code") or 0)
        types = [t.get("type") for t in (err.get("errors") or {}).get("types") or [] if isinstance(t, dict)]
        if code == 403 and "otp" in types:
            raise RuntimeError(_SYNO_ERRORS[403])
        raise RuntimeError(_SYNO_ERRORS.get(code, f"Synology auth error {code}"))
    sid = str(data["data"]["sid"])
    with _SYNO_LOCK:
        _SYNO_SID["sid"] = sid
        _SYNO_SID["ts"] = time.monotonic()
        _SYNO_SID["key"] = cache_key
    return sid


def _syno_remote_path(cfg: dict, rel_path: str) -> str:
    return f"{cfg['base_path']}/{rel_path.replace(chr(92), '/').lstrip('/')}"


def _mount_target(cfg: dict, rel_path: str) -> Path | None:
    mp = cfg["mount_path"]
    if not mp:
        return None
    base = cfg["base_path"].lstrip("/")
    return Path(mp) / base / rel_path.replace("\\", "/").lstrip("/")


def test_connection() -> tuple[bool, str]:
    cfg = _effective()
    mp = cfg["mount_path"]
    if cfg["protocol"] == "mount" or mp:
        p = Path(mp)
        if mp and p.exists() and p.is_dir():
            return True, f"เชื่อมต่อ NAS mount ({mp}) สำเร็จ"
        return False, f"ไม่พบโฟลเดอร์ NAS mount: {mp or '(ยังไม่ได้ระบุ)'}"
    if not cfg["user"] or not cfg["password"]:
        return False, f"กรุณากรอกชื่อผู้ใช้และรหัสผ่านของ {cfg['host']} แล้วกดบันทึกก่อนทดสอบ"
    try:
        client = _get_http_client()
        if cfg["protocol"] == "synology":
            sid = _syno_login(client, cfg, force_refresh=True)
            r = client.get(
                f"{cfg['origin']}/webapi/entry.cgi",
                params={"api": "SYNO.FileStation.Info", "version": "2", "method": "get", "_sid": sid},
                timeout=20,
            )
            data = r.json() if r.content else {}
            if data.get("success"):
                host = (data.get("data") or {}).get("hostname") or cfg["host"]
                return True, f"เชื่อมต่อ Synology NAS ({host}) ผ่าน File Station API สำเร็จ"
            return False, f"Synology File Station API ตอบ error: {data.get('error')}"
        target = f"{cfg['origin']}{cfg['base_path']}/"
        r = client.request("PROPFIND", target, auth=(cfg["user"], cfg["password"]), headers={"Depth": "0"}, timeout=20)
        if r.status_code in {200, 207, 404}:
            return True, f"เชื่อมต่อ NAS ({cfg['host']}) ผ่าน WebDAV สำเร็จ"
        return False, f"NAS ({cfg['host']}) ตอบ HTTP {r.status_code}"
    except Exception as exc:
        return False, f"ติดต่อ NAS ({cfg['host']}) ไม่สำเร็จ: {exc}"


def upload_file(local_path: Path, rel_path: str, *, keep_local_override: bool | None = None) -> tuple[bool, str]:
    """Upload a local media file to its categorized folder on NAS."""
    cfg = _effective()
    if not cfg["enabled"] or not local_path.is_file():
        return False, "local"

    keep_local = cfg["keep_local"] if keep_local_override is None else bool(keep_local_override)
    clean_rel = rel_path.replace("\\", "/").lstrip("/")
    cat, nas_rel = categorize_rel_path(clean_rel)
    try:
        st = local_path.stat()
    except OSError:
        return False, "missing"
    file_size, file_mtime, file_mtime_ns = st.st_size, st.st_mtime, st.st_mtime_ns

    mt = _mount_target(cfg, nas_rel)
    if mt is not None:
        try:
            mt.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_path, mt)
            _record_manifest_entry(clean_rel, cat, nas_rel, file_size, file_mtime)
            if not keep_local:
                _safe_unlink_after_offload(local_path, clean_rel, file_mtime_ns, file_size)
            return True, f"nas:{mt}"
        except OSError as exc:
            return False, f"mount_error:{exc.__class__.__name__}"

    if not cfg["user"] or not cfg["password"]:
        return False, "unconfigured"

    try:
        client = _get_http_client()
        if cfg["protocol"] == "synology":
            remote_full = PurePosixPath(_syno_remote_path(cfg, nas_rel))
            remote_dir = str(remote_full.parent)
            for attempt in range(2):
                sid = _syno_login(client, cfg, force_refresh=(attempt == 1))
                with local_path.open("rb") as fh:
                    r = client.post(
                        f"{cfg['origin']}/webapi/entry.cgi",
                        params={"api": "SYNO.FileStation.Upload", "version": "2", "method": "upload", "_sid": sid},
                        data={
                            "path": remote_dir,
                            "create_parents": "true",
                            "overwrite": "true",
                        },
                        files={"file": (remote_full.name, fh, "application/octet-stream")},
                    )
                data = r.json() if r.content else {}
                if data.get("success"):
                    _record_manifest_entry(clean_rel, cat, nas_rel, file_size, file_mtime)
                    if not keep_local:
                        _safe_unlink_after_offload(local_path, clean_rel, file_mtime_ns, file_size)
                    return True, f"synology:{remote_full}"
                err_code = int((data.get("error") or {}).get("code") or 0)
                if err_code in {105, 106, 107, 119} and attempt == 0:
                    continue
                return False, f"syno_error:{data.get('error')}"

        url = f"{cfg['origin']}{_syno_remote_path(cfg, nas_rel)}"
        with local_path.open("rb") as fh:
            r = client.put(url, content=fh, auth=(cfg["user"], cfg["password"]))
        if r.status_code in {200, 201, 204}:
            _record_manifest_entry(clean_rel, cat, nas_rel, file_size, file_mtime)
            if not keep_local:
                _safe_unlink_after_offload(local_path, clean_rel, file_mtime_ns, file_size)
            return True, url
        return False, f"http_{r.status_code}"
    except Exception as exc:
        return False, f"err_{exc.__class__.__name__}"


def upload_file_async(local_path: Path, rel_path: str, *, keep_local_override: bool | None = None) -> None:
    """Schedule non-blocking NAS upload in the background worker pool."""
    cfg = _effective()
    if not cfg["enabled"] or not local_path.is_file():
        return

    def _job() -> None:
        try:
            upload_file(local_path, rel_path, keep_local_override=keep_local_override)
        except Exception:
            pass

    _UPLOAD_POOL.submit(_job)


def upload_many(files: Iterable[tuple[Path, str]]) -> dict[str, str]:
    return {rel_path: ("nas" if upload_file(lp, rel_path)[0] else "local") for lp, rel_path in files}


def _candidate_remote_rels(rel_path: str) -> list[str]:
    """Return categorized NAS rel_path first, then legacy uncategorized path as fallback."""
    clean = rel_path.replace("\\", "/").lstrip("/")
    _, nas_rel = categorize_rel_path(clean)
    if nas_rel != clean:
        return [nas_rel, clean]
    return [clean]


def _parse_syno_error_bytes(content: bytes) -> tuple[bool, int]:
    """Detect Synology JSON error payloads even when DSM responds with text/plain Content-Type."""
    if not content or len(content) > 4096:
        return False, 0
    stripped = content.lstrip()
    if not stripped.startswith(b"{"):
        return False, 0
    try:
        j = json.loads(stripped.decode("utf-8", errors="ignore"))
        if isinstance(j, dict) and j.get("success") is False:
            return True, int((j.get("error") or {}).get("code") or 0)
    except Exception:
        pass
    return False, 0


def _atomic_write_download(local_path: Path, data: bytes) -> None:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = local_path.with_name(f".{local_path.name}.{os.getpid()}.{threading.get_ident()}.dl.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, local_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def download_file(rel_path: str, local_path: Path) -> bool:
    """Fetch a file from NAS (checking categorized path first, then legacy path)."""
    cfg = _effective()
    if not cfg["enabled"]:
        return False

    candidates = _candidate_remote_rels(rel_path)

    for cand in candidates:
        mt = _mount_target(cfg, cand)
        if mt is not None and mt.is_file():
            local_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = local_path.with_name(f".{local_path.name}.{os.getpid()}.{threading.get_ident()}.dl.tmp")
            try:
                shutil.copy2(mt, tmp)
                os.replace(tmp, local_path)
                return True
            except OSError:
                tmp.unlink(missing_ok=True)

    if not cfg["user"] or not cfg["password"]:
        return False

    try:
        client = _get_http_client()
        for cand in candidates:
            if cfg["protocol"] == "synology":
                for attempt in range(2):
                    sid = _syno_login(client, cfg, force_refresh=(attempt == 1))
                    r = client.get(
                        f"{cfg['origin']}/webapi/entry.cgi",
                        params={
                            "api": "SYNO.FileStation.Download",
                            "version": "2",
                            "method": "download",
                            "path": _syno_remote_path(cfg, cand),
                            "mode": "download",
                            "_sid": sid,
                        },
                    )
                    ct = (r.headers.get("content-type") or "").lower()
                    is_syno_err, err_code = _parse_syno_error_bytes(r.content)
                    if r.status_code == 200 and len(r.content) > 0 and "application/json" not in ct and not is_syno_err:
                        _atomic_write_download(local_path, r.content)
                        return True
                    # Check if SID expired (whether Content-Type is application/json or text/plain)
                    if attempt == 0:
                        if is_syno_err and err_code in {105, 106, 107, 119}:
                            continue
                        if "application/json" in ct:
                            try:
                                j = r.json()
                                if int((j.get("error") or {}).get("code") or 0) in {105, 106, 107, 119}:
                                    continue
                            except Exception:
                                pass
                    break
            else:
                r = client.get(
                    f"{cfg['origin']}{_syno_remote_path(cfg, cand)}",
                    auth=(cfg["user"], cfg["password"]),
                )
                if r.status_code == 200 and len(r.content) > 0:
                    _atomic_write_download(local_path, r.content)
                    return True
    except Exception:
        pass
    return False


def delete_file(rel_path: str) -> bool:
    removed = False
    clean = rel_path.replace("\\", "/").lstrip("/")
    local_target = settings.storage_path / clean
    if local_target.is_file():
        local_target.unlink(missing_ok=True)
        removed = True
    _remove_manifest_entry(clean)

    cfg = _effective()
    if cfg["enabled"]:
        for cand in _candidate_remote_rels(clean):
            mt = _mount_target(cfg, cand)
            if mt is not None and mt.is_file():
                mt.unlink(missing_ok=True)
                removed = True
                continue
            if cfg["user"] and cfg["password"]:
                try:
                    client = _get_http_client()
                    if cfg["protocol"] == "synology":
                        for attempt in range(2):
                            sid = _syno_login(client, cfg, force_refresh=(attempt == 1))
                            r = client.get(
                                f"{cfg['origin']}/webapi/entry.cgi",
                                params={
                                    "api": "SYNO.FileStation.Delete",
                                    "version": "2",
                                    "method": "start",
                                    "path": _syno_remote_path(cfg, cand),
                                    "_sid": sid,
                                },
                                timeout=30,
                            )
                            data = r.json() if r.content else {}
                            if data.get("success"):
                                removed = True
                                break
                            err_code = int((data.get("error") or {}).get("code") or 0)
                            if err_code in {105, 106, 107, 119} and attempt == 0:
                                continue
                            break
                    else:
                        r = client.delete(
                            f"{cfg['origin']}{_syno_remote_path(cfg, cand)}",
                            auth=(cfg["user"], cfg["password"]),
                            timeout=30,
                        )
                        if r.status_code in {200, 204, 404}:
                            removed = True
                except Exception:
                    pass
    return removed


# ---------------------------------------------------------------------------
# Bulk Offload / Migration Engine (Move all local media to categorized NAS)
# ---------------------------------------------------------------------------

def get_migration_status() -> dict[str, Any]:
    with _MIGRATION_LOCK:
        return dict(_MIGRATION_STATE)


def _iter_local_media_files() -> list[tuple[Path, str, str]]:
    root = settings.storage_path.resolve()
    items: list[tuple[Path, str, str]] = []
    if not root.exists():
        return items
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if not is_media_rel_path(rel):
            continue
        cat, _ = categorize_rel_path(rel)
        items.append((p, rel, cat))
    # Sort so covers/characters/storyboards/audio/episodes migrate cleanly by category
    order = {"covers": 0, "characters": 1, "storyboards": 2, "audio": 3, "episodes": 4, "bundles": 5}
    items.sort(key=lambda x: (order.get(x[2], 9), x[1]))
    return items


def run_full_migration_sync(*, keep_local_override: bool | None = None, only_unsynced: bool = False) -> dict[str, Any]:
    """Synchronously migrate all local media files to categorized folders on NAS."""
    cfg = _effective()
    if not cfg["enabled"]:
        return {"ok": False, "error": "NAS ยังไม่ได้เปิดใช้งาน"}

    items = _iter_local_media_files()
    manifest = _load_manifest()

    with _MIGRATION_LOCK:
        _MIGRATION_STATE.update({
            "running": True,
            "status": "migrating",
            "total": len(items),
            "done": 0,
            "skipped": 0,
            "failed": 0,
            "bytes_moved": 0,
            "bytes_freed": 0,
            "current_category": "",
            "current_file": "",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "last_error": "",
            "categories_done": {k: 0 for k in NAS_CATEGORIES},
        })

    keep_local = cfg["keep_local"] if keep_local_override is None else bool(keep_local_override)
    for lp, rel, cat in items:
        try:
            st = lp.stat()
            size = st.st_size
        except OSError:
            continue

        with _MIGRATION_LOCK:
            _MIGRATION_STATE["current_category"] = cat
            _MIGRATION_STATE["current_file"] = rel

        existing = manifest.get(rel)
        if only_unsynced and existing and int(existing.get("size") or 0) == size:
            if not keep_local and lp.is_file():
                lp.unlink(missing_ok=True)
                with _MIGRATION_LOCK:
                    _MIGRATION_STATE["bytes_freed"] += size
            with _MIGRATION_LOCK:
                _MIGRATION_STATE["skipped"] += 1
                _MIGRATION_STATE["done"] += 1
                _MIGRATION_STATE["categories_done"][cat] = _MIGRATION_STATE["categories_done"].get(cat, 0) + 1
            continue

        ok, detail = upload_file(lp, rel, keep_local_override=keep_local)
        with _MIGRATION_LOCK:
            if ok:
                _MIGRATION_STATE["done"] += 1
                _MIGRATION_STATE["bytes_moved"] += size
                if not keep_local:
                    _MIGRATION_STATE["bytes_freed"] += size
                _MIGRATION_STATE["categories_done"][cat] = _MIGRATION_STATE["categories_done"].get(cat, 0) + 1
            else:
                _MIGRATION_STATE["failed"] += 1
                _MIGRATION_STATE["last_error"] = f"{rel}: {detail}"

    with _MIGRATION_LOCK:
        _MIGRATION_STATE["running"] = False
        _MIGRATION_STATE["status"] = "done" if _MIGRATION_STATE["failed"] == 0 else "done_with_errors"
        _MIGRATION_STATE["current_file"] = ""
        _MIGRATION_STATE["finished_at"] = datetime.now(timezone.utc).isoformat()
        return dict(_MIGRATION_STATE)


def start_full_migration(*, keep_local_override: bool | None = None, only_unsynced: bool = False) -> tuple[bool, str]:
    cfg = _effective()
    if not cfg["enabled"]:
        return False, "กรุณาเปิดใช้งาน NAS และบันทึกการตั้งค่าก่อนย้ายไฟล์"
    with _MIGRATION_LOCK:
        if _MIGRATION_STATE["running"]:
            return False, "กำลังย้ายไฟล์ขึ้น NAS อยู่แล้ว"
    t = threading.Thread(
        target=run_full_migration_sync,
        kwargs={"keep_local_override": keep_local_override, "only_unsynced": only_unsynced},
        daemon=True,
        name="nas-bulk-migrate",
    )
    t.start()
    return True, "เริ่มย้าย Media ทั้งหมดขึ้น NAS ตามหมวดหมู่แล้ว"


# ---------------------------------------------------------------------------
# Media Catalog & Storage Analytics (Powers the Modern NAS Media Hub UI)
# ---------------------------------------------------------------------------

def _extract_series_id(rel_path: str) -> int | None:
    for seg in rel_path.replace("\\", "/").split("/"):
        if seg.startswith("series_"):
            try:
                return int(seg.split("_", 1)[1])
            except ValueError:
                pass
    return None


def list_media_catalog(
    *,
    category: str = "all",
    series_id: str = "all",
    q: str = "",
    location: str = "all",
    page: int = 1,
    per_page: int = 48,
) -> dict[str, Any]:
    """Return fast merged catalog of all NAS + Local media items with per-series & per-category stats."""
    root = settings.storage_path.resolve()
    manifest = _load_manifest()
    merged: dict[str, dict[str, Any]] = {}

    # 1. Seed from NAS manifest
    for rel, info in manifest.items():
        if not is_media_rel_path(rel):
            continue
        cat = str(info.get("category") or categorize_rel_path(rel)[0])
        nas_rel = str(info.get("nas_rel") or categorize_rel_path(rel)[1])
        merged[rel] = {
            "rel_path": rel,
            "name": Path(rel).name,
            "category": cat,
            "nas_rel": nas_rel,
            "kind": media_kind_for(rel),
            "size": int(info.get("size") or 0),
            "mtime": float(info.get("mtime") or 0),
            "on_nas": True,
            "on_local": False,
            "series_id": _extract_series_id(rel),
        }

    # 2. Overlay local files
    if root.exists():
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if not is_media_rel_path(rel):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            cat, nas_rel = categorize_rel_path(rel)
            if rel in merged:
                merged[rel]["on_local"] = True
                merged[rel]["size"] = st.st_size
                merged[rel]["mtime"] = st.st_mtime
            else:
                merged[rel] = {
                    "rel_path": rel,
                    "name": p.name,
                    "category": cat,
                    "nas_rel": nas_rel,
                    "kind": media_kind_for(rel),
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "on_nas": False,
                    "on_local": True,
                    "series_id": _extract_series_id(rel),
                }

    # 3. Compute series groups + global storage stats
    series_filter = (series_id or "all").strip().lower()
    series_buckets: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    nas_bytes = 0
    local_bytes = 0
    nas_files = 0
    local_only_files = 0

    for item in merged.values():
        c = item["category"]
        sz = item["size"]
        total_bytes += sz
        if item["on_nas"]:
            nas_bytes += sz
            nas_files += 1
        if item["on_local"]:
            local_bytes += sz
            if not item["on_nas"]:
                local_only_files += 1

        s_key = str(item["series_id"]) if item["series_id"] is not None else "global"
        b = series_buckets.get(s_key)
        if b is None:
            b = {
                "key": s_key,
                "series_id": item["series_id"],
                "count": 0,
                "nas_count": 0,
                "bytes": 0,
                "size_mb": 0.0,
                "cats": {k: 0 for k in NAS_CATEGORIES},
                "cover_url": "",
            }
            series_buckets[s_key] = b
        b["count"] += 1
        b["bytes"] += sz
        if item["on_nas"]:
            b["nas_count"] += 1
        if c in b["cats"]:
            b["cats"][c] += 1
        if not b["cover_url"] and item["kind"] == "image" and ("cover_9x16" in item["name"] or "cover_" in item["name"]):
            v_c = int(item["mtime"]) if item["mtime"] else 1
            b["cover_url"] = f"/media/{item['rel_path']}?w=360&v={v_c}"

    # Fallback cover from first character image if series has no cover yet
    for item in merged.values():
        s_key = str(item["series_id"]) if item["series_id"] is not None else "global"
        b = series_buckets.get(s_key)
        if b and not b["cover_url"] and item["kind"] == "image" and item["category"] == "characters":
            v_c = int(item["mtime"]) if item["mtime"] else 1
            b["cover_url"] = f"/media/{item['rel_path']}?w=360&v={v_c}"

    for b in series_buckets.values():
        b["size_mb"] = round(b["bytes"] / 1048576, 2)

    series_groups = sorted(
        series_buckets.values(),
        key=lambda x: (1 if x["key"] == "global" else 0, -(x["series_id"] or 0)),
    )

    # Compute category stats scoped to active series_filter so tab counts match selected series!
    cat_stats: dict[str, dict[str, Any]] = {
        k: {**meta, "count": 0, "nas_count": 0, "local_count": 0, "bytes": 0, "size_mb": 0.0}
        for k, meta in NAS_CATEGORIES.items()
    }
    scoped_items: list[dict[str, Any]] = []
    for item in merged.values():
        s_key = str(item["series_id"]) if item["series_id"] is not None else "global"
        if series_filter != "all" and s_key != series_filter:
            continue
        scoped_items.append(item)
        c = item["category"]
        if c in cat_stats:
            cat_stats[c]["count"] += 1
            cat_stats[c]["bytes"] += item["size"]
            if item["on_nas"]:
                cat_stats[c]["nas_count"] += 1
            if item["on_local"]:
                cat_stats[c]["local_count"] += 1

    for st_obj in cat_stats.values():
        st_obj["size_mb"] = round(st_obj["bytes"] / 1048576, 2)

    # 4. Filter & paginate
    q_low = q.strip().lower()
    cat_filter = category.strip().lower() if category else "all"
    loc_filter = location.strip().lower() if location else "all"

    filtered: list[dict[str, Any]] = []
    for item in scoped_items:
        if cat_filter != "all" and item["category"] != cat_filter:
            continue
        if loc_filter == "nas" and not item["on_nas"]:
            continue
        if loc_filter == "local_only" and (item["on_nas"] or not item["on_local"]):
            continue
        if q_low and (q_low not in item["name"].lower() and q_low not in item["rel_path"].lower() and q_low not in item["nas_rel"].lower()):
            continue
        filtered.append(item)

    filtered.sort(key=lambda x: (1 if x["series_id"] is None else 0, -(x["series_id"] or 0), -x["mtime"], x["rel_path"]))
    total_filtered = len(filtered)
    per_page = max(12, min(120, int(per_page)))
    total_pages = max(1, (total_filtered + per_page - 1) // per_page)
    page = max(1, min(total_pages, int(page)))
    start = (page - 1) * per_page
    page_items = filtered[start : start + per_page]

    for it in page_items:
        v = int(it["mtime"]) if it["mtime"] else 1
        it["url"] = f"/media/{it['rel_path']}?v={v}"
        it["thumb_url"] = f"/media/{it['rel_path']}?w=360&v={v}" if it["kind"] == "image" else it["url"]
        it["size_kb"] = round(it["size"] / 1024, 1)
        it["size_mb"] = round(it["size"] / 1048576, 2)
        it["series_key"] = str(it["series_id"]) if it["series_id"] is not None else "global"

    # Thumbnail cache stats
    thumb_dir = root / ".thumb_cache"
    thumb_count = 0
    thumb_bytes = 0
    if thumb_dir.is_dir():
        for tp in thumb_dir.iterdir():
            if tp.is_file():
                thumb_count += 1
                try:
                    thumb_bytes += tp.stat().st_size
                except OSError:
                    pass

    return {
        "items": page_items,
        "total_filtered": total_filtered,
        "scoped_total": len(scoped_items),
        "scoped_mb": round(sum(x["size"] for x in scoped_items) / 1048576, 2),
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
        "categories": list(cat_stats.values()),
        "series_groups": series_groups,
        "summary": {
            "total_files": len(merged),
            "nas_files": nas_files,
            "local_only_files": local_only_files,
            "total_mb": round(total_bytes / 1048576, 2),
            "nas_mb": round(nas_bytes / 1048576, 2),
            "local_mb": round(local_bytes / 1048576, 2),
            "thumb_cache_files": thumb_count,
            "thumb_cache_mb": round(thumb_bytes / 1048576, 2),
            "offload_pct": round((nas_files / len(merged)) * 100, 1) if merged else 0.0,
        },
        "migration": get_migration_status(),
    }


def clear_thumb_cache() -> tuple[int, float]:
    thumb_dir = settings.storage_path / ".thumb_cache"
    count = 0
    freed = 0
    if thumb_dir.is_dir():
        for tp in thumb_dir.iterdir():
            if tp.is_file():
                try:
                    freed += tp.stat().st_size
                    tp.unlink(missing_ok=True)
                    count += 1
                except OSError:
                    pass
    return count, round(freed / 1048576, 2)
