"""Publish SEO ZOND builds as downloadable files of a GitLab Release.

Windows (after Build SEO Zond X.bat):
    python release_gitlab.py <version> ["C:\\...\\Desktop\\SEO Zond"]
        packs the app folder into SEO-Zond-<version>-windows.zip (settings.json with API keys and logs stay out)
Any ready file (macOS .dmg from GitHub Actions or a local Mac build):
    python release_gitlab.py <version> --asset <file> --platform mac-arm64|windows

Each file goes to the project's Package Registry (generic package "seo-zond") and gets a link in the
Release v<version> (created if missing). Every platform also has a permanent "latest" link:
    https://gitlab.com/<project>/-/releases/permalink/latest/downloads/SEO-Zond-windows.zip
    .../SEO-Zond-mac-arm64.dmg

Needs a GitLab personal access token with the "api" scope: env GITLAB_TOKEN (CI), otherwise asked once and
kept for the current user (Windows: encrypted with DPAPI; macOS: a file only you can read).
"""
import base64
import getpass
import os
import re
import sys
import time
import zipfile
import webbrowser
from pathlib import Path
from urllib.parse import quote

import requests

PROJECT = os.environ.get("GITLAB_PROJECT", "vladmusii24/seo-zond")
GITLAB = "https://gitlab.com"
API = f"{GITLAB}/api/v4/projects/{quote(PROJECT, safe='')}"
PACKAGE = "seo-zond"
TOKEN_PAGE = f"{GITLAB}/-/user_settings/personal_access_tokens?name=SEO+Zond+release&scopes=api"

# platform -> (stable file name for the permanent "latest" link, link title)
PLATFORMS = {
    "windows": ("SEO-Zond-windows.zip", "для Windows (zip)"),
    "mac-arm64": ("SEO-Zond-mac-arm64.dmg", "для Mac M1–M4 (dmg)"),
}


def latest_url(platform):
    return f"{GITLAB}/{PROJECT}/-/releases/permalink/latest/downloads/{PLATFORMS[platform][0]}"


LATEST_URL = latest_url("windows")

SRC = Path(__file__).resolve().parent
EXCLUDE_NAMES = {"settings.json", "startup.log", "desktop.ini", "Thumbs.db"}
EXCLUDE_DIRS = {"__pycache__"}

README_TXT = """SEO ZOND {version}

Як запустити
1. Розпакуйте архів у будь-яку папку (наприклад, на робочий стіл). Не запускайте програму прямо з архіву.
   Порада: щоб Windows не попереджав, перед розпакуванням клацніть по zip правою кнопкою -> Властивості ->
   поставте галочку "Розблокувати" -> OK.
2. Відкрийте папку "SEO Zond" і запустіть SEO_ZOND.exe.
3. Якщо Windows покаже "Windows захистив ваш комп'ютер" - натисніть "Докладніше" -> "Усе одно запустити".
   Програма не має платного цифрового підпису, тому Windows попереджає про неї.

Встановлювати Python чи щось інше не потрібно.
Для сторінок, що працюють на JavaScript, програма використовує Microsoft Edge або Google Chrome, які вже є на комп'ютері.
Ключі ШІ, Serpstat тощо кожен вводить свої: Інтеграції.
Як користуватись - кнопка "Довідка" у програмі.

Нові версії: {latest}
"""


def say(msg=""):
    print(msg, flush=True)


# ----------------------------------------------------------------------------- token (DPAPI)

def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = BLOB()
    crypt32 = ctypes.windll.crypt32
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out))  # 0x1 = UI_FORBIDDEN
    if not ok:
        raise OSError("DPAPI failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _token_file() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home()))) / "SEO ZOND"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "SEO ZOND"
    else:
        base = Path.home() / ".local" / "share" / "SEO ZOND"
    base.mkdir(parents=True, exist_ok=True)
    return base / "gitlab-token.bin"


def load_token():
    if os.environ.get("GITLAB_TOKEN"):
        return os.environ["GITLAB_TOKEN"].strip()
    f = _token_file()
    if f.exists():
        try:
            raw = base64.b64decode(f.read_bytes())
            return (_dpapi(raw, False) if sys.platform == "win32" else raw).decode("utf-8").strip()
        except Exception:
            f.unlink(missing_ok=True)
    return None


def save_token(token):
    f = _token_file()
    data = token.encode("utf-8")
    if sys.platform == "win32":
        data = _dpapi(data, True)
    f.write_bytes(base64.b64encode(data))
    if sys.platform != "win32":
        os.chmod(f, 0o600)


def forget_token():
    _token_file().unlink(missing_ok=True)


def ask_token():
    say("")
    say("Потрібен ключ доступу GitLab (Personal Access Token). Це робиться один раз.")
    say("Зараз відкриється сторінка GitLab:")
    say(f"  {TOKEN_PAGE}")
    say('  1) Натисніть "Add new token" / "Створити токен" (назва і право "api" вже підставлені).')
    say('  2) Термін дії - до року. Натисніть "Create token".')
    say("  3) Скопіюйте токен (glpat-...) і вставте сюди. Під час вставки символи не показуються - це нормально.")
    try:
        webbrowser.open(TOKEN_PAGE)
    except Exception:
        pass
    while True:
        t = getpass.getpass("Токен: ").strip()
        if t:
            return t


# ----------------------------------------------------------------------------- GitLab API

class GL:
    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers["PRIVATE-TOKEN"] = token

    def req(self, method, path, **kw):
        url = path if path.startswith("http") else API + path
        r = self.s.request(method, url, timeout=kw.pop("timeout", 60), **kw)
        return r

    def check(self):
        r = self.req("GET", "")
        if r.status_code in (401, 403):
            return None
        if r.status_code == 404:
            raise SystemExit(f"Проект {PROJECT} не знайдено, або токен не має до нього доступу.")
        r.raise_for_status()
        return r.json()


def _fail(r, what):
    try:
        detail = r.json()
    except Exception:
        detail = r.text[:500]
    raise SystemExit(f"{what}: HTTP {r.status_code} {detail}")


# ----------------------------------------------------------------------------- build check + zip

def app_version(app: Path):
    idx = app / "_internal" / "ui" / "index.html"
    if not idx.exists():
        return None
    m = re.search(r"appVersion:\s*'([^']+)'", idx.read_text(encoding="utf-8", errors="ignore"))
    return m.group(1) if m else None


def make_zip(app: Path, version: str) -> Path:
    out = SRC / "dist_release"
    out.mkdir(exist_ok=True)
    zpath = out / f"SEO-Zond-{version}-windows.zip"
    if zpath.exists():
        zpath.unlink()
    files = []
    for root, dirs, names in os.walk(app):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        for n in names:
            if n in EXCLUDE_NAMES or n.lower().endswith(".log"):
                continue
            files.append(Path(root) / n)
    total = sum(f.stat().st_size for f in files)
    say(f"Пакую {len(files)} файлів ({total / 1048576:.0f} МБ)... settings.json з вашими ключами НЕ потрапляє в архів.")
    done = 0
    last = time.time()
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        z.writestr("SEO Zond/ЯК ЗАПУСТИТИ.txt",
                   README_TXT.format(version=version, latest=LATEST_URL).replace("\n", "\r\n").encode("utf-8-sig"))
        for f in files:
            z.write(f, "SEO Zond/" + f.relative_to(app).as_posix())
            done += f.stat().st_size
            if time.time() - last > 2:
                say(f"  {done * 100 // max(total, 1)}%")
                last = time.time()
    say(f"Архів: {zpath} ({zpath.stat().st_size / 1048576:.0f} МБ)")
    return zpath


class _Progress:
    """File wrapper that prints upload progress."""

    def __init__(self, path):
        self.f = open(path, "rb")
        self.total = os.path.getsize(path)
        self.sent = 0
        self.last = 0

    def __len__(self):
        return self.total

    def read(self, n=-1):
        chunk = self.f.read(1024 * 1024 if n is None or n < 0 else n)
        if not chunk:
            return chunk
        self.sent += len(chunk)
        if time.time() - self.last > 2 or self.sent == self.total:
            say(f"  завантажено {self.sent * 100 // max(self.total, 1)}% ({self.sent / 1048576:.0f} МБ)")
            self.last = time.time()
        return chunk

    def close(self):
        self.f.close()


# ----------------------------------------------------------------------------- release

def release_notes(version):
    readme = SRC / "README.md"
    if readme.exists():
        m = re.search(rf"## Що нового у {re.escape(version)}\n(.*?)(?:\n## |\Z)", readme.read_text(encoding="utf-8"), re.S)
        if m:
            return m.group(1).strip()
    return ""


def release_description(version):
    notes = release_notes(version)
    return (
        "**Завантажити** — файли у блоці **Assets** нижче: Windows — zip, Mac — dmg "
        "(Mac з чипом M1–M4; Mac з процесором Intel не підтримуються).\n\n"
        "**Windows:** розпакуйте zip і запустіть `SEO Zond\\SEO_ZOND.exe`. Якщо Windows попередить "
        "(«Windows захистив ваш комп'ютер») — «Докладніше» → «Усе одно запустити». Щоб попередження не було взагалі: "
        "перед розпакуванням zip → правою кнопкою → Властивості → «Розблокувати».\n\n"
        "**Mac:** відкрийте dmg і перетягніть SEO Zond у «Програми». Якщо при першому запуску macOS не дає відкрити "
        "програму: Системні параметри → Конфіденційність і безпека → внизу «Все одно відкрити» (лише перший раз).\n\n"
        "Завжди остання версія: "
        + " · ".join(f"[{PLATFORMS[p][1]}]({latest_url(p)})" for p in PLATFORMS) + "\n\n"
        + (f"### Що нового\n{notes}\n" if notes else "")
    )


def connect():
    token = load_token()
    asked = False
    while True:
        if not token:
            if os.environ.get("GITLAB_TOKEN"):
                raise SystemExit("GITLAB_TOKEN не підходить (неправильний, прострочений або без права \"api\").")
            token = ask_token()
            asked = True
        gl = GL(token)
        project = gl.check()
        if project:
            break
        say("GitLab не прийняв токен (неправильний, прострочений або без права \"api\").")
        forget_token()
        token = None
    if asked:
        save_token(token)
        say("Токен збережено для вашого користувача.")
    return gl, project


def publish_file(gl, version, path: Path, platform):
    """Upload one file and attach it to the release (creating the release if needed). -> download url"""
    tag = f"v{version}"
    stable, title = PLATFORMS[platform]
    fname = path.name
    say(f"=== Завантажую {fname} у GitLab (Package Registry)...")
    up = _Progress(path)
    try:
        r = gl.req("PUT", f"/packages/generic/{PACKAGE}/{version}/{quote(fname)}?select=package_file",
                   data=up, headers={"Content-Type": "application/octet-stream"}, timeout=3600)
    finally:
        up.close()
    if r.status_code not in (200, 201):
        _fail(r, "Не вдалося завантажити файл")
    pf = r.json()
    file_id = pf.get("id")
    if not file_id:
        pk = gl.req("GET", "/packages", params={"package_type": "generic", "package_name": PACKAGE,
                                                "package_version": version}).json()
        files = gl.req("GET", f"/packages/{pk[0]['id']}/package_files", params={"per_page": 100}).json()
        file_id = [f for f in files if f["file_name"] == fname][-1]["id"]
    # web URL: works in a browser for public projects and for signed-in members of a private one
    download_url = f"{GITLAB}/{PROJECT}/-/package_files/{file_id}/download"
    link = {"name": f"SEO Zond {version} {title}", "url": download_url,
            "direct_asset_path": "/" + stable, "link_type": "package"}

    description = release_description(version)
    r = gl.req("GET", f"/releases/{tag}")
    if r.status_code == 200:
        say(f"Реліз {tag} уже існує — оновлюю посилання ({platform}).")
        r = gl.req("PUT", f"/releases/{tag}", json={"name": f"SEO ZOND {version}", "description": description})
        if r.status_code != 200:
            _fail(r, "Не вдалося оновити реліз")
        for l in gl.req("GET", f"/releases/{tag}/assets/links").json():
            if l.get("name") == link["name"] or (l.get("direct_asset_url") or "").endswith("/" + stable):
                gl.req("DELETE", f"/releases/{tag}/assets/links/{l['id']}")
        r = gl.req("POST", f"/releases/{tag}/assets/links", json=link)
        if r.status_code not in (200, 201):
            _fail(r, "Не вдалося додати посилання")
    else:
        say(f"=== Створюю реліз {tag}")
        r = gl.req("POST", "/releases", json={"tag_name": tag, "name": f"SEO ZOND {version}",
                                              "description": description, "assets": {"links": [link]}})
        if r.status_code not in (200, 201):
            _fail(r, "Не вдалося створити реліз")
    return download_url


# ----------------------------------------------------------------------------- main

def main():
    argv = sys.argv[1:]
    opts = {}
    pos = []
    i = 0
    while i < len(argv):
        if argv[i] in ("--asset", "--platform") and i + 1 < len(argv):
            opts[argv[i][2:]] = argv[i + 1]
            i += 2
        else:
            pos.append(argv[i])
            i += 1
    version = pos[0] if pos else None
    if not version:
        m = re.search(r'VERSION\s*=\s*"([^"]+)"', (SRC / "build_app.py").read_text(encoding="utf-8"))
        version = m.group(1)
    tag = f"v{version}"
    platform = opts.get("platform", "windows")
    if platform not in PLATFORMS:
        raise SystemExit(f"Невідома платформа {platform}. Можна: {', '.join(PLATFORMS)}")

    say(f"=== Публікація SEO ZOND {version} ({platform}) на GitLab ({PROJECT})")
    if "asset" in opts:
        path = Path(opts["asset"])
        if not path.is_file():
            raise SystemExit(f"Файл не знайдено: {path}")
        app = None
    else:
        app = Path(pos[1]) if len(pos) > 1 else \
            Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop" / "SEO Zond"
        if not (app / "SEO_ZOND.exe").exists():
            raise SystemExit(f"Не знайдено {app / 'SEO_ZOND.exe'}. Спочатку зберіть програму (Build SEO Zond {version}.bat).")
        built = app_version(app)
        if built and built != version:
            raise SystemExit(f"У папці {app} зібрана версія {built}, а публікується {version}. "
                             f"Спочатку запустіть Build SEO Zond {version}.bat.")

    gl, project = connect()
    visibility = project.get("visibility", "private")
    tr = gl.req("GET", f"/repository/tags/{quote(tag, safe='')}")
    if tr.status_code != 200:
        raise SystemExit(f"На GitLab ще немає коду версії {version} (тегу {tag}). Спочатку запустіть "
                         f"\"Push SEO Zond {version} to GitLab.bat\" - він заливає код і ставить тег, - а потім цей файл.")

    if app is not None:
        path = make_zip(app, version)
    download_url = publish_file(gl, version, path, platform)

    release_page = f"{GITLAB}/{PROJECT}/-/releases/{tag}"
    say("")
    say("Готово!")
    say(f"  Сторінка релізу:              {release_page}")
    say(f"  Завжди остання версія:        {latest_url(platform)}")
    say(f"  Цей файл напряму:             {download_url}")
    if visibility != "public":
        say("")
        say(f"Увага: проект {visibility} (не публічний). Завантажити зможуть лише ті, кого додано до проекту")
        say("(Manage -> Members -> Invite members, роль Reporter). Або зробіть проект публічним:")
        say("Settings -> General -> Visibility -> Public.")
    if not os.environ.get("CI"):
        try:
            webbrowser.open(release_page)
        except Exception:
            pass


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0):
            say("")
            say(f"ПОМИЛКА: {e.code}")
            sys.exit(1)
    except requests.RequestException as e:
        say(f"\nПОМИЛКА мережі: {e}")
        sys.exit(1)
