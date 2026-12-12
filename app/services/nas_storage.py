from __future__ import annotations

import json
import shutil
from pathlib import Path, PurePosixPath
from typing import Iterable

import httpx

from app.config import settings
from app.security import decrypt_secret, encrypt_secret


def _config_file() -> Path:
    return settings.storage_path / ".nas_config.json"


def _load_overrides() -> dict:
    path = _config_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _effective() -> dict:
    ov = _load_overrides()
    raw_pw = ""
    if ov.get("password_enc"):
        raw_pw = decrypt_secret(str(ov["password_enc"]))
    elif settings.nas_password:
        raw_pw = settings.nas_password
    return {
        "enabled": bool(ov["enabled"]) if "enabled" in ov else bool(settings.nas_enabled),
        "protocol": str(ov.get("protocol") or settings.nas_protocol or "synology").strip().lower(),
        "host": str(ov.get("host") or settings.nas_host or "nas.que-home.com").strip(),
        "origin": _clean_origin(str(ov.get("webdav_url") or settings.nas_webdav_url or ""), str(ov.get("host") or settings.nas_host or "nas.que-home.com")),
        "base_path": _clean_base(str(ov.get("base_path") or settings.nas_base_path or "/video/drama-studio")),
        "user": str(ov.get("user") if "user" in ov else (settings.nas_user or "")).strip(),
        "password": raw_pw,
        "mount_path": str(ov.get("mount_path") if "mount_path" in ov else (settings.nas_mount_path or "")).strip(),
        "keep_local": bool(ov["keep_local"]) if "keep_local" in ov else bool(settings.nas_keep_local_copy),
    }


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


def clear_nas_password() -> None:
    cur = _load_overrides()
    cur.pop("password_enc", None)
    path = _config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")


def _clean_base(base: str) -> str:
    cleaned = "/" + "/".join(p for p in (base or "/video/drama-studio").replace("\\", "/").split("/") if p)
    return cleaned if cleaned != "/" else "/video/drama-studio"


def _clean_origin(raw: str, host: str) -> str:
    r = (raw or "").strip().rstrip("/")
    if r:
        return r if r.startswith("http") else f"https://{r}"
    h = (host or "nas.que-home.com").strip()
    return h if h.startswith("http") else f"https://{h}"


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


def _syno_login(client: httpx.Client, cfg: dict) -> str:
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
    return str(data["data"]["sid"])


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
        with httpx.Client(verify=False, timeout=20) as client:
            if cfg["protocol"] == "synology":
                sid = _syno_login(client, cfg)
                r = client.get(
                    f"{cfg['origin']}/webapi/entry.cgi",
                    params={"api": "SYNO.FileStation.Info", "version": "2", "method": "get", "_sid": sid},
                )
                data = r.json() if r.content else {}
                if data.get("success"):
                    host = (data.get("data") or {}).get("hostname") or cfg["host"]
                    return True, f"เชื่อมต่อ Synology NAS ({host}) ผ่าน File Station API สำเร็จ"
                return False, f"Synology File Station API ตอบ error: {data.get('error')}"
            target = f"{cfg['origin']}{cfg['base_path']}/"
            r = client.request("PROPFIND", target, auth=(cfg["user"], cfg["password"]), headers={"Depth": "0"})
            if r.status_code in {200, 207, 404}:
                return True, f"เชื่อมต่อ NAS ({cfg['host']}) ผ่าน WebDAV สำเร็จ"
            return False, f"NAS ({cfg['host']}) ตอบ HTTP {r.status_code}"
    except Exception as exc:
        return False, f"ติดต่อ NAS ({cfg['host']}) ไม่สำเร็จ: {exc}"


def upload_file(local_path: Path, rel_path: str) -> tuple[bool, str]:
    cfg = _effective()
    if not cfg["enabled"] or not local_path.is_file():
        return False, "local"
    mt = _mount_target(cfg, rel_path)
    if mt is not None:
        try:
            mt.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_path, mt)
            if not cfg["keep_local"]:
                local_path.unlink(missing_ok=True)
            return True, f"nas:{mt}"
        except OSError as exc:
            return False, f"mount_error:{exc.__class__.__name__}"
    if not cfg["user"] or not cfg["password"]:
        return False, "unconfigured"
    try:
        with httpx.Client(verify=False, timeout=240) as client:
            if cfg["protocol"] == "synology":
                sid = _syno_login(client, cfg)
                remote_full = PurePosixPath(_syno_remote_path(cfg, rel_path))
                remote_dir = str(remote_full.parent)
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
                    if not cfg["keep_local"]:
                        local_path.unlink(missing_ok=True)
                    return True, f"synology:{remote_full}"
                return False, f"syno_error:{data.get('error')}"
            url = f"{cfg['origin']}{_syno_remote_path(cfg, rel_path)}"
            with local_path.open("rb") as fh:
                r = client.put(url, content=fh, auth=(cfg["user"], cfg["password"]))
            if r.status_code in {200, 201, 204}:
                if not cfg["keep_local"]:
                    local_path.unlink(missing_ok=True)
                return True, url
            return False, f"http_{r.status_code}"
    except Exception as exc:
        return False, f"err_{exc.__class__.__name__}"


def upload_many(files: Iterable[tuple[Path, str]]) -> dict[str, str]:
    return {rel_path: ("nas" if upload_file(lp, rel_path)[0] else "local") for lp, rel_path in files}


def download_file(rel_path: str, local_path: Path) -> bool:
    cfg = _effective()
    if not cfg["enabled"]:
        return False
    mt = _mount_target(cfg, rel_path)
    if mt is not None and mt.is_file():
        local_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(mt, local_path)
        return True
    if not cfg["user"] or not cfg["password"]:
        return False
    try:
        with httpx.Client(verify=False, timeout=180, follow_redirects=True) as client:
            if cfg["protocol"] == "synology":
                sid = _syno_login(client, cfg)
                r = client.get(
                    f"{cfg['origin']}/webapi/entry.cgi",
                    params={
                        "api": "SYNO.FileStation.Download",
                        "version": "2",
                        "method": "download",
                        "path": _syno_remote_path(cfg, rel_path),
                        "mode": "download",
                        "_sid": sid,
                    },
                )
            else:
                r = client.get(f"{cfg['origin']}{_syno_remote_path(cfg, rel_path)}", auth=(cfg["user"], cfg["password"]))
            if r.status_code == 200 and len(r.content) > 0:
                local_path.parent.mkdir(parents=True, exist_ok=True)
                local_path.write_bytes(r.content)
                return True
    except Exception:
        pass
    return False


def delete_file(rel_path: str) -> bool:
    removed = False
    local_target = settings.storage_path / rel_path.replace("\\", "/").lstrip("/")
    if local_target.is_file():
        local_target.unlink(missing_ok=True)
        removed = True
    cfg = _effective()
    if cfg["enabled"]:
        mt = _mount_target(cfg, rel_path)
        if mt is not None and mt.is_file():
            mt.unlink(missing_ok=True)
            removed = True
        elif cfg["user"] and cfg["password"]:
            try:
                with httpx.Client(verify=False, timeout=30) as client:
                    if cfg["protocol"] == "synology":
                        sid = _syno_login(client, cfg)
                        r = client.get(
                            f"{cfg['origin']}/webapi/entry.cgi",
                            params={
                                "api": "SYNO.FileStation.Delete",
                                "version": "2",
                                "method": "start",
                                "path": _syno_remote_path(cfg, rel_path),
                                "_sid": sid,
                            },
                        )
                        if r.status_code == 200:
                            removed = True
                    else:
                        r = client.delete(
                            f"{cfg['origin']}{_syno_remote_path(cfg, rel_path)}",
                            auth=(cfg["user"], cfg["password"]),
                        )
                        if r.status_code in {200, 204, 404}:
                            removed = True
            except Exception:
                pass
    return removed
