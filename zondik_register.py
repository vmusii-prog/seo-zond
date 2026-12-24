"""
Registers the ZONDik native messaging host with Chrome (and Edge) for the current user.

Called by SEO ZOND on every start, so the path stays right after the program folder is moved.
No administrator rights:
  Windows  HKCU\\Software\\Google\\Chrome\\NativeMessagingHosts\\ua.seozond.zondik  -> manifest file
  macOS    ~/Library/Application Support/Google/Chrome/NativeMessagingHosts/ua.seozond.zondik.json
Only the ZONDik extension ID(s) are allowed (allowed_origins).
"""
import json
import os
import re
import sys

HOST_NAME = "ua.seozond.zondik"
# ID of the ZONDik extension in the Chrome Web Store. Extra IDs (an unpacked development copy, ...) can be
# added in the program: Інтеграції -> ZONDik (setting "zondikExtensionIds").
DEFAULT_EXTENSION_IDS = ["fohkoapkmokiglglkchdidpcklkognpo"]   # ZONDik (Chrome Web Store / unpacked build)
_ID_RE = re.compile(r"^[a-p]{32}$")

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"


def clean_ids(ids):
    out = []
    for i in list(DEFAULT_EXTENSION_IDS) + list(ids or []):
        i = str(i).strip().lower()
        i = i.replace("chrome-extension://", "").strip("/")
        if _ID_RE.match(i) and i not in out:
            out.append(i)
    return out


def _app_folder():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def host_path():
    """Absolute path of the host program Chrome has to start."""
    import platform_utils
    if getattr(sys, "frozen", False):
        if IS_WIN:
            p = os.path.join(_app_folder(), "zondik_host.exe")
        elif IS_MAC:
            # SEO Zond.app/Contents/MacOS/SEO_ZOND -> SEO Zond.app/Contents/Helpers/zondik_host/zondik_host
            p = os.path.join(os.path.dirname(_app_folder()), "Helpers", "zondik_host", "zondik_host")
        else:
            p = os.path.join(_app_folder(), "zondik_host")
        return p if os.path.exists(p) else None
    # running from source: a small wrapper that starts zondik_host.py with this Python
    d = os.path.join(platform_utils.data_dir(), "zondik")
    os.makedirs(d, exist_ok=True)
    script = os.path.join(_app_folder(), "zondik_host.py")
    if IS_WIN:
        p = os.path.join(d, "zondik_host.bat")
        with open(p, "w", encoding="utf-8") as f:
            f.write(f'@echo off\r\n"{sys.executable}" -u "{script}" %*\r\n')
    else:
        p = os.path.join(d, "zondik_host.sh")
        with open(p, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\nexec "{sys.executable}" -u "{script}" "$@"\n')
        os.chmod(p, 0o755)
    return p


def _manifest(path, ids):
    return {"name": HOST_NAME, "description": "SEO ZOND - data of the last crawl for the ZONDik extension",
            "path": path, "type": "stdio", "allowed_origins": [f"chrome-extension://{i}/" for i in ids]}


def register(extension_ids=None):
    """-> {"status": "ok" | "no_extension_id" | "no_host" | "error", ...}"""
    import platform_utils
    ids = clean_ids(extension_ids)
    if not ids:
        unregister()
        return {"status": "no_extension_id"}
    path = host_path()
    if not path:
        return {"status": "no_host", "message": "zondik_host не знайдено поруч із програмою"}
    manifest = _manifest(path, ids)
    try:
        d = os.path.join(platform_utils.data_dir(), "zondik")
        os.makedirs(d, exist_ok=True)
        mpath = os.path.join(d, HOST_NAME + ".json")
        _write_json(mpath, manifest)
        targets = []
        if IS_WIN:
            import winreg
            for base in (r"Software\Google\Chrome\NativeMessagingHosts", r"Software\Microsoft\Edge\NativeMessagingHosts"):
                key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + "\\" + HOST_NAME)
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, mpath)
                winreg.CloseKey(key)
                targets.append("HKCU\\" + base)
        else:
            for folder in _mac_linux_folders():
                os.makedirs(folder, exist_ok=True)
                _write_json(os.path.join(folder, HOST_NAME + ".json"), manifest)
                targets.append(folder)
        return {"status": "ok", "host": path, "manifest": mpath, "ids": ids, "targets": targets}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def unregister():
    try:
        if IS_WIN:
            import winreg
            for base in (r"Software\Google\Chrome\NativeMessagingHosts", r"Software\Microsoft\Edge\NativeMessagingHosts"):
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, base + "\\" + HOST_NAME)
                except OSError:
                    pass
        else:
            for folder in _mac_linux_folders():
                try:
                    os.remove(os.path.join(folder, HOST_NAME + ".json"))
                except OSError:
                    pass
    except Exception:
        pass


def _mac_linux_folders():
    home = os.path.expanduser("~")
    if IS_MAC:
        base = os.path.join(home, "Library", "Application Support")
        return [os.path.join(base, "Google", "Chrome", "NativeMessagingHosts"),
                os.path.join(base, "Microsoft Edge", "NativeMessagingHosts")]
    return [os.path.join(home, ".config", "google-chrome", "NativeMessagingHosts")]


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
