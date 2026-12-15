"""Small OS layer so SEO ZOND runs on Windows and macOS.

Where things live
  Windows: settings.json next to SEO_ZOND.exe (as before), crawls in %LOCALAPPDATA%\\SEO ZOND\\crawls
  macOS:   ~/Library/Application Support/SEO ZOND/  (settings.json, crawls/, startup.log)
           - an .app bundle must not be written to, and Finder starts apps with the working folder "/"
  Linux:   ~/.local/share/SEO ZOND/  (dev only)
"""
import os
import subprocess
import sys

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
APP_NAME = "SEO ZOND"


def data_dir():
    if IS_WIN:
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    elif IS_MAC:
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    d = os.path.join(base, APP_NAME)
    os.makedirs(d, exist_ok=True)
    return d


def _settings_dir():
    if IS_WIN:
        # unchanged behaviour on Windows: next to the exe (portable folder) / the working folder from source
        if getattr(sys, "frozen", False):
            return os.path.dirname(sys.executable)
        return os.getcwd()
    return data_dir()


def settings_path():
    return os.path.join(_settings_dir(), "settings.json")


def log_path():
    return os.path.join(_settings_dir(), "startup.log")


def open_folder(path):
    if IS_WIN:
        os.startfile(path)
    elif IS_MAC:
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def copy_text(text):
    if IS_WIN:
        subprocess.run(["clip.exe"], input=text.encode("utf-16le"), check=True)
    elif IS_MAC:
        env = dict(os.environ, LANG="en_US.UTF-8", LC_CTYPE="UTF-8")
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, env=env)
    else:
        subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode("utf-8"), check=True)


def notify(text, title=APP_NAME):
    """System notification (macOS; on Windows the tray icon shows notifications)."""
    if IS_MAC:
        def q(s):
            return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'
        try:
            subprocess.Popen(["osascript", "-e", f"display notification {q(text)} with title {q(title)}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass


# ------------------------------------------------------------------ "is the window open?" (macOS / Linux)
# Windows uses a named mutex (main.py / worker.py). Elsewhere the window holds an exclusive lock on a file.

_UI_LOCK_FD = None


def _ui_lock_file():
    return os.path.join(data_dir(), "ui.lock")


def hold_ui_lock():
    global _UI_LOCK_FD
    if IS_WIN:
        return None
    try:
        import fcntl
        fd = os.open(_ui_lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _UI_LOCK_FD = fd
        return fd
    except Exception:
        return None


def ui_lock_taken():
    if IS_WIN:
        return False
    try:
        import fcntl
        fd = os.open(_ui_lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except Exception:
        return False
    finally:
        try:
            os.close(fd)
        except Exception:
            pass
