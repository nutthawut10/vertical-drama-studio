from __future__ import annotations

import shutil
from pathlib import Path, PurePosixPath
from typing import Iterable

import httpx

from app.config import settings


def _clean_base(base: str) -> str:
    cleaned = "/" + "/".join(p for p in (base or "/video/drama-studio").replace("\\", "/").split("/") if p)
    return cleaned if cleaned != "/" else "/video/drama-studio"


def _origin() -> str:
    raw = (settings.nas_webdav_url or "").strip().rstrip("/")
    if raw:
        return raw
    host = (settings.nas_host or "nas.que-home.com").strip()
    return host if host.startswith("http") else f"https://{host}"


def nas_config_summary() -> dict:
    protocol = (settings.nas_protocol or "synology").strip().lower()
    configured = bool(
        settings.nas_mount_path.strip()
        or (settings.nas_user.strip() and settings.nas_password.strip())
    )
    return {
        "enabled": bool(settings.nas_enabled),
        "protocol": protocol,
        "host": (settings.nas_host or "nas.que-home.com").strip(),
        "origin": _origin(),
        "base_path": _clean_base(settings.nas_base_path),
        "configured": configured,
        "keep_local": bool(settings.nas_keep_local_copy),
    }


def _syno_login(client: httpx.Client) -> str:
    r = client.get(
        f"{_origin()}/webapi/auth.cgi",
        params={
            "api": "SYNO.API.Auth",
            "version": "3",
            "method": "login",
            "account": settings.nas_user.strip(),
            "passwd": settings.nas_password,
            "session": "FileStation",
            "format": "sid",
        },
        timeout=20,
    )
    r.raise_for_status()
    data = r.json()
    if not data.get("success"):
        err = (data.get("error") or {}).get("code")
        raise RuntimeError(f"Synology auth error {err}")
    return str(data["data"]["sid"])


def _syno_remote_path(rel_path: str) -> str:
    return f"{_clean_base(settings.nas_base_path)}/{rel_path.replace(chr(92), '/').lstrip('/')}"


def _mount_target(rel_path: str) -> Path | None:
    mp = settings.nas_mount_path.strip()
    if not mp:
        return None
    base = _clean_base(settings.nas_base_path).lstrip("/")
    return Path(mp) / base / rel_path.replace("\\", "/").lstrip("/")


def test_connection() -> tuple[bool, str]:
    info = nas_config_summary()
    if not info["enabled"]:
        return False, f"Synology NAS ({info['host']}) พร้อมใช้งาน — ใส่ NAS_USER/NAS_PASSWORD และ NAS_ENABLED=true ใน .env เพื่อเริ่มเก็บไฟล์อัตโนมัติ"
    mp = settings.nas_mount_path.strip()
    if mp:
        p = Path(mp)
        if p.exists() and p.is_dir():
            return True, f"เชื่อมต่อ NAS mount ({mp}) สำเร็จ"
        return False, f"ไม่พบโฟลเดอร์ NAS mount: {mp}"
    if not info["configured"]:
        return False, f"กรุณาใส่ NAS_USER และ NAS_PASSWORD สำหรับ {info['host']}"
    try:
        with httpx.Client(verify=False, timeout=20) as client:
            if info["protocol"] == "synology":
                sid = _syno_login(client)
                r = client.get(
                    f"{info['origin']}/webapi/entry.cgi",
                    params={"api": "SYNO.FileStation.Info", "version": "2", "method": "get", "_sid": sid},
                )
                data = r.json() if r.content else {}
                if data.get("success"):
                    host = (data.get("data") or {}).get("hostname") or info["host"]
                    return True, f"เชื่อมต่อ Synology NAS ({host}) ผ่าน File Station API สำเร็จ"
                return False, f"Synology File Station API ตอบ error: {data.get('error')}"
            target = f"{info['origin']}{info['base_path']}/"
            r = client.request("PROPFIND", target, auth=(settings.nas_user.strip(), settings.nas_password), headers={"Depth": "0"})
            if r.status_code in {200, 207, 404}:
                return True, f"เชื่อมต่อ NAS ({info['host']}) ผ่าน WebDAV สำเร็จ"
            return False, f"NAS ({info['host']}) ตอบ HTTP {r.status_code}"
    except Exception as exc:
        return False, f"ติดต่อ NAS ({info['host']}) ไม่สำเร็จ ({exc})"


def upload_file(local_path: Path, rel_path: str) -> tuple[bool, str]:
    info = nas_config_summary()
    if not info["enabled"] or not local_path.is_file():
        return False, "local"
    mt = _mount_target(rel_path)
    if mt is not None:
        try:
            mt.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_path, mt)
            if not settings.nas_keep_local_copy:
                local_path.unlink(missing_ok=True)
            return True, f"nas:{mt}"
        except OSError as exc:
            return False, f"mount_error:{exc.__class__.__name__}"
    if not info["configured"]:
        return False, "unconfigured"
    try:
        with httpx.Client(verify=False, timeout=240) as client:
            if info["protocol"] == "synology":
                sid = _syno_login(client)
                remote_full = PurePosixPath(_syno_remote_path(rel_path))
                remote_dir = str(remote_full.parent)
                with local_path.open("rb") as fh:
                    r = client.post(
                        f"{info['origin']}/webapi/entry.cgi",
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
                    if not settings.nas_keep_local_copy:
                        local_path.unlink(missing_ok=True)
                    return True, f"synology:{remote_full}"
                return False, f"syno_error:{data.get('error')}"
            url = f"{info['origin']}{_syno_remote_path(rel_path)}"
            with local_path.open("rb") as fh:
                r = client.put(url, content=fh, auth=(settings.nas_user.strip(), settings.nas_password))
            if r.status_code in {200, 201, 204}:
                if not settings.nas_keep_local_copy:
                    local_path.unlink(missing_ok=True)
                return True, url
            return False, f"http_{r.status_code}"
    except Exception as exc:
        return False, f"err_{exc.__class__.__name__}"


def upload_many(files: Iterable[tuple[Path, str]]) -> dict[str, str]:
    return {rel_path: ("nas" if upload_file(lp, rel_path)[0] else "local") for lp, rel_path in files}


def download_file(rel_path: str, local_path: Path) -> bool:
    info = nas_config_summary()
    if not info["enabled"]:
        return False
    mt = _mount_target(rel_path)
    if mt is not None and mt.is_file():
        local_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(mt, local_path)
        return True
    if not info["configured"]:
        return False
    try:
        with httpx.Client(verify=False, timeout=180, follow_redirects=True) as client:
            if info["protocol"] == "synology":
                sid = _syno_login(client)
                r = client.get(
                    f"{info['origin']}/webapi/entry.cgi",
                    params={
                        "api": "SYNO.FileStation.Download",
                        "version": "2",
                        "method": "download",
                        "path": _syno_remote_path(rel_path),
                        "mode": "download",
                        "_sid": sid,
                    },
                )
            else:
                r = client.get(f"{info['origin']}{_syno_remote_path(rel_path)}", auth=(settings.nas_user.strip(), settings.nas_password))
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
    info = nas_config_summary()
    if info["enabled"]:
        mt = _mount_target(rel_path)
        if mt is not None and mt.is_file():
            mt.unlink(missing_ok=True)
            removed = True
        elif info["configured"]:
            try:
                with httpx.Client(verify=False, timeout=30) as client:
                    if info["protocol"] == "synology":
                        sid = _syno_login(client)
                        r = client.get(
                            f"{info['origin']}/webapi/entry.cgi",
                            params={
                                "api": "SYNO.FileStation.Delete",
                                "version": "2",
                                "method": "start",
                                "path": _syno_remote_path(rel_path),
                                "_sid": sid,
                            },
                        )
                        if r.status_code == 200:
                            removed = True
                    else:
                        r = client.delete(
                            f"{info['origin']}{_syno_remote_path(rel_path)}",
                            auth=(settings.nas_user.strip(), settings.nas_password),
                        )
                        if r.status_code in {200, 204, 404}:
                            removed = True
            except Exception:
                pass
    return removed
