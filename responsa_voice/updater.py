# -*- coding: utf-8 -*-
"""
updater.py — בדיקה והתקנה של עדכונים ישירות מתוך האפליקציה דרך GitHub Releases.

ללא תלויות חיצוניות (urllib + json מהספרייה הסטנדרטית בלבד).
שומר על הגדרות המשתמש (%APPDATA%\\ResponsaVoice) ועל מודל Whisper שכבר הורד.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from app_settings import APP_NAME, APP_VERSION

GITHUB_REPO = "TGRre/responsa-voice-assistant"
RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases"


class UpdateError(RuntimeError):
    """שגיאה בבדיקה או הורדה של עדכון."""


@dataclass
class UpdateInfo:
    version: str
    tag: str
    release_url: str
    notes: str
    installer_url: Optional[str]
    installer_name: str
    installer_size: int


def parse_version(raw: str) -> tuple[int, ...]:
    """ממיר 'v1.2.3' או '1.2.3-beta' לטאפל (1, 2, 3) להשוואה בטוחה."""
    cleaned = raw.strip().lstrip("vV")
    nums = [int(m) for m in re.findall(r"\d+", cleaned)]
    return tuple(nums) if nums else (0,)


def is_newer_version(remote: str, local: str = APP_VERSION) -> bool:
    """מחזיר True רק אם גרסת השרת חדשה מהגרסה המותקנת."""
    r = parse_version(remote)
    l = parse_version(local)
    max_len = max(len(r), len(l))
    r_pad = r + (0,) * (max_len - len(r))
    l_pad = l + (0,) * (max_len - len(l))
    return r_pad > l_pad


def _pick_installer_asset(assets: list[dict]) -> tuple[Optional[str], str, int]:
    """בוחר את קובץ ההתקנה ResponsaVoice-Setup-*.exe מתוך נכסי ה-Release."""
    fallback: Optional[tuple[str, str, int]] = None
    for asset in assets:
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        size = int(asset.get("size") or 0)
        low = name.lower()
        if not url or not low.endswith(".exe"):
            continue
        if "setup" in low:
            return url, name, size
        if fallback is None:
            fallback = (url, name, size)
    if fallback is not None:
        return fallback
    return None, "", 0


def check_for_update(
    current_version: str = APP_VERSION,
    *,
    timeout: float = 8.0,
) -> Optional[UpdateInfo]:
    """
    בודק מול GitHub Releases אם קיימת גרסה חדשה יותר.

    Returns:
        UpdateInfo אם יש עדכון זמין, או None אם הגרסה עדכנית.
    Raises:
        UpdateError אם הבדיקה נכשלה (אין אינטרנט, שגיאת שרת וכו').
    """
    req = urllib.request.Request(
        RELEASES_API_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"{APP_NAME}/{current_version}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            # עדיין לא פורסם Release ב-GitHub
            return None
        raise UpdateError(f"שגיאת שרת (HTTP {e.code})") from e
    except Exception as e:
        raise UpdateError(f"לא ניתן להתחבר לשרת העדכונים: {e}") from e

    if not isinstance(data, dict):
        raise UpdateError("תגובה לא תקינה משרת העדכונים")

    tag = str(data.get("tag_name") or "").strip()
    if not tag:
        return None

    remote_ver = tag.lstrip("vV")
    if not is_newer_version(remote_ver, current_version):
        return None

    assets = data.get("assets") if isinstance(data.get("assets"), list) else []
    inst_url, inst_name, inst_size = _pick_installer_asset(assets)
    return UpdateInfo(
        version=remote_ver,
        tag=tag,
        release_url=str(data.get("html_url") or RELEASES_PAGE_URL),
        notes=str(data.get("body") or "").strip(),
        installer_url=inst_url,
        installer_name=inst_name or f"ResponsaVoice-Setup-{remote_ver}.exe",
        installer_size=inst_size,
    )


def download_installer(
    info: UpdateInfo,
    *,
    on_progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    timeout: float = 30.0,
) -> Path:
    """
    מוריד את קובץ ההתקנה לתיקיית Temp ומאמת שהוא קובץ EXE תקין.
    """
    if not info.installer_url:
        raise UpdateError("לא נמצא קובץ התקנה (.exe) בגרסה זו")

    out_dir = Path(tempfile.gettempdir()) / f"{APP_NAME}-Update"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9._\-]", "_", info.installer_name)
    if not safe_name.lower().endswith(".exe"):
        safe_name += ".exe"
    target = out_dir / safe_name
    part = out_dir / (safe_name + ".part")

    req = urllib.request.Request(
        info.installer_url,
        headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"},
    )
    downloaded = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length") or info.installer_size or 0)
            with open(part, "wb") as f:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise UpdateError("ההורדה בוטלה")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if on_progress is not None:
                        on_progress(downloaded, total)
    except UpdateError:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except Exception as e:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise UpdateError(f"שגיאה בהורדת העדכון: {e}") from e

    # אימות בסיסי שמדובר בקובץ PE/EXE ולא דף שגיאה HTML
    try:
        with open(part, "rb") as f:
            magic = f.read(2)
        if magic != b"MZ":
            part.unlink(missing_ok=True)
            raise UpdateError("הקובץ שהורד אינו קובץ התקנה תקין")
        os.replace(part, target)
    except UpdateError:
        raise
    except Exception as e:
        raise UpdateError(f"שגיאה בשמירת קובץ ההתקנה: {e}") from e

    return target


def launch_installer(installer_path: Path, *, silent: bool = True) -> None:
    """מפעיל את קובץ ההתקנה בתהליך נפרד כדי שיוכל להחליף את האפליקציה ולהפעיל אותה מחדש."""
    args = [str(installer_path)]
    if silent:
        args.extend(["/SILENT", "/CLOSEAPPLICATIONS", "/NORESTART"])

    creation_flags = 0
    if os.name == "nt":
        creation_flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )

    subprocess.Popen(
        args,
        close_fds=True,
        creationflags=creation_flags,
    )
