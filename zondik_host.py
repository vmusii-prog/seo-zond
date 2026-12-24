"""
zondik_host - native messaging host for the ZONDik Chrome extension.

Chrome starts this small program by itself (it is registered by SEO ZOND, see zondik_register.py) and talks to it
over stdin / stdout: every message is a 4-byte little-endian length + UTF-8 JSON. It reads the crawl files
read-only, so it works while the SEO ZOND window is closed. No Qt, no Playwright: it starts in a moment.

Requests (see zondik_core.handle):
  ping · page · links · inlinks · open · recrawl · crawl_start · crawl_status
Only these are accepted; nothing else (no commands, no paths) is ever executed.
"""
import json
import os
import struct
import subprocess
import sys
import time

if getattr(sys, "frozen", False):
    sys.path.insert(0, getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)))
else:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import platform_utils  # noqa: E402
import zondik_core      # noqa: E402
try:
    from version import VERSION  # noqa: E402
except Exception:
    VERSION = ""

MAX_IN = 4 * 1024 * 1024
MAX_OUT = 1024 * 1024 - 1024           # Chrome's limit for host -> extension messages is 1 MB
IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
UI_MUTEX = "SEOZond.UI.Instance"


def _log(msg):
    try:
        p = os.path.join(platform_utils.data_dir(), "zondik_host.log")
        if os.path.exists(p) and os.path.getsize(p) > 512 * 1024:
            os.replace(p, p + ".old")
        with open(p, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass


# ------------------------------------------------------------------ starting SEO ZOND

def app_command():
    """Command that starts SEO ZOND itself."""
    if getattr(sys, "frozen", False):
        here = os.path.dirname(sys.executable)
        if IS_WIN:
            return [os.path.join(here, "SEO_ZOND.exe")]
        if IS_MAC:
            # .../SEO Zond.app/Contents/Helpers/zondik_host/zondik_host -> .../Contents/MacOS/SEO_ZOND
            return [os.path.join(os.path.dirname(os.path.dirname(here)), "MacOS", "SEO_ZOND")]
        return [os.path.join(here, "SEO_ZOND")]
    return [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")]


def ui_is_open():
    if IS_WIN:
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenMutexW(0x00100000, False, UI_MUTEX)   # SYNCHRONIZE
            if h:
                ctypes.windll.kernel32.CloseHandle(h)
                return True
        except Exception:
            pass
        return False
    return platform_utils.ui_lock_taken()


def _spawn(args):
    cmd = app_command() + args
    if not os.path.exists(cmd[0]):
        raise FileNotFoundError(cmd[0])
    if IS_WIN:
        flags = 0x00000008 | 0x00000200 | 0x08000000            # DETACHED | NEW_GROUP | NO_WINDOW
        try:
            # Chrome keeps the host in a job object: break away so SEO ZOND survives the host exiting
            subprocess.Popen(cmd, creationflags=flags | 0x01000000, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            subprocess.Popen(cmd, creationflags=flags, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen(cmd, start_new_session=True, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def write_open_request(url):
    path = os.path.join(platform_utils.data_dir(), "open_request.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"url": url, "ts": time.time()}, f)
    os.replace(tmp, path)


def launcher(kind, url, extra=None):
    if kind == "open":
        if ui_is_open():
            write_open_request(url)          # the open window picks it up within a second
        else:
            _spawn(["--open-url", url])
    elif kind == "recrawl":
        _spawn(["--recrawl", url])
    elif kind == "crawl_start":
        _spawn(["--crawl-start", url, extra])
    else:
        raise ValueError(kind)


# ------------------------------------------------------------------ native messaging

def read_message(stream):
    raw = stream.read(4)
    if len(raw) < 4:
        return None
    n = struct.unpack("<I", raw)[0]
    if n > MAX_IN:
        stream.read(n)
        return {"__error": "too_large"}
    data = stream.read(n)
    try:
        return json.loads(data.decode("utf-8"))
    except Exception:
        return {"__error": "bad_json"}


def write_message(stream, obj):
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_OUT:
        data = json.dumps({"id": obj.get("id"), "ok": False, "error": "too_large"}).encode("utf-8")
    stream.write(struct.pack("<I", len(data)))
    stream.write(data)
    stream.flush()


def serve(stdin, stdout):
    lib = zondik_core.Library()
    while True:
        req = read_message(stdin)
        if req is None:
            return
        rid = req.get("id") if isinstance(req, dict) else None
        if not isinstance(req, dict) or "__error" in req:
            write_message(stdout, {"id": rid, "ok": False, "error": (req or {}).get("__error", "bad_request")})
            continue
        try:
            resp = zondik_core.handle(lib, req, VERSION, launcher)
        except Exception as e:
            _log(f"{req.get('type')}: {e!r}")
            resp = {"ok": False, "error": "internal", "message": str(e)[:200]}
        out = {"id": rid}
        out.update(resp)
        write_message(stdout, out)


def main():
    if IS_WIN:
        import msvcrt
        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    try:
        serve(sys.stdin.buffer, sys.stdout.buffer)
    except Exception as e:
        _log(f"fatal: {e!r}")


if __name__ == "__main__":
    main()
