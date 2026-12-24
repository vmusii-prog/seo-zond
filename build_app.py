"""
Builds SEO ZOND from this source folder and installs it.

Windows:  SEO_ZOND.exe -> "SEO Zond" folder on the Desktop (the old version is kept as a backup,
          settings.json is carried over).                 python build_app.py ["C:\\path\\to\\SEO Zond"]
macOS:    SEO Zond.app -> /Applications (or ~/Applications), plus a .dmg in dist_release/ to share.
          Settings live in ~/Library/Application Support/SEO ZOND.   python3 build_app.py [/path/SEO Zond.app]
macOS CI: python build_app.py --ci   -> dist_release/SEO-Zond-<ver>-mac-<arch>.dmg only (no install).
          Signing: env MAC_SIGN_IDENTITY ("Developer ID Application: ...") -> every binary is signed with the
          hardened runtime; plus APPLE_ID / APPLE_TEAM_ID / APPLE_APP_PASSWORD -> notarized and stapled.
          Without them the app is signed ad-hoc (works, but macOS asks to allow it once).
"""
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

VERSION = "1.2.1"
IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
SRC = Path(__file__).resolve().parent
VENV = SRC / ".venv"
VPY = VENV / ("Scripts/python.exe" if IS_WIN else "bin/python")
APP_NAME = "SEO_ZOND"
MAC_APP = "SEO Zond.app"
BUNDLE_ID = "ua.seozond.app"


CI = "--ci" in sys.argv
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]


def _default_target():
    if ARGS:
        return Path(ARGS[0])
    if IS_MAC:
        apps = Path("/Applications")
        if not os.access(apps, os.W_OK):
            apps = Path.home() / "Applications"
        return apps / MAC_APP
    return Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop" / "SEO Zond"


TARGET = _default_target()

COMMON_DEPS = ["pywebview", "requests", "beautifulsoup4", "lxml", "openpyxl", "google-generativeai", "pandas",
               "certifi", "playwright", "pillow", "numpy", "pyinstaller"]
# Windows: Qt window + tray icon. macOS: pywebview uses the system WebKit (pyobjc comes with pywebview).
DEPS = COMMON_DEPS + (["qtpy", "PySide6", "pystray"] if IS_WIN else [])

HIDDEN = ["renderer", "llm_providers", "crawl_store", "worker", "semantic", "semdiff", "platform_utils", "PIL.Image",
          "linkgraph", "zondik_core", "zondik_register", "version"]
if IS_WIN:
    HIDDEN += ["pystray._win32"]


def say(msg):
    print("\n=== " + msg, flush=True)


def run(cmd, **kw):
    print("> " + " ".join(str(c) for c in cmd), flush=True)
    subprocess.check_call([str(c) for c in cmd], cwd=str(SRC), **kw)


def app_is_running():
    try:
        if IS_WIN:
            out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {APP_NAME}.exe"],
                                 capture_output=True, text=True, errors="ignore").stdout
            return f"{APP_NAME}.exe" in out
        out = subprocess.run(["pgrep", "-f", f"{MAC_APP}/Contents/MacOS/{APP_NAME}"],
                             capture_output=True, text=True).stdout
        return bool(out.strip())
    except Exception:
        return False


def host_is_running():
    if not IS_WIN:
        return False
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq zondik_host.exe"],
                             capture_output=True, text=True, errors="ignore").stdout
        return "zondik_host.exe" in out
    except Exception:
        return False


def stop_app():
    """Closes every SEO ZOND process: the window, hidden background crawls and the ZONDik module
    (Chrome restarts the module by itself on the next request)."""
    if IS_WIN:
        for name in (f"{APP_NAME}.exe", "zondik_host.exe"):
            subprocess.run(["taskkill", "/IM", name, "/F", "/T"], capture_output=True)
    else:
        subprocess.run(["pkill", "-f", f"{MAC_APP}/Contents/"], capture_output=True)
    time.sleep(1.5)


def pyinstaller_args():
    args = [VPY, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
            # absolute paths: with --specpath PyInstaller resolves relative ones against the spec folder
            "--add-data", f"{SRC / 'ui'}{os.pathsep}ui", "--collect-data", "certifi",
            "--name", APP_NAME,
            # JS rendering: Playwright + its driver (the browser itself is Edge/Chrome from the computer)
            "--collect-all", "playwright", "--paths", SRC,
            "--distpath", SRC / "dist", "--workpath", SRC / "build", "--specpath", SRC / "build"]
    for h in HIDDEN:
        args += ["--hidden-import", h]
    if IS_WIN:
        args += ["--icon", SRC / "ui" / "icon.ico"]
    elif IS_MAC:
        args += ["--icon", SRC / "ui" / "icon.icns", "--osx-bundle-identifier", BUNDLE_ID]
    return args + [SRC / "main.py"]


def build_zondik_host():
    """ZONDik module: a small separate console program (stdlib only — no Qt, no Playwright),
    started by Chrome through Native Messaging. -> folder with zondik_host(.exe) + _zondik."""
    say("Збираю модуль ZONDik (zondik_host)")
    out = SRC / "build" / "zondik_dist"
    # Mac: one file in SEO Zond.app/Contents/MacOS — a folder with its own Python inside the bundle
    # breaks "codesign --deep" ("bundle format unrecognized")
    layout = ["--onefile"] if IS_MAC else ["--onedir", "--contents-directory", "_zondik"]
    run([VPY, "-m", "PyInstaller", "--noconfirm", "--clean", "--console", *layout,
         "--name", "zondik_host", "--paths", SRC,
         "--exclude-module", "tkinter", "--exclude-module", "PyQt5", "--exclude-module", "PySide6",
         "--exclude-module", "playwright", "--exclude-module", "webview", "--exclude-module", "numpy",
         "--distpath", out, "--workpath", SRC / "build" / "zondik_work", "--specpath", SRC / "build",
         SRC / "zondik_host.py"])
    return out if IS_MAC else out / "zondik_host"


def add_zondik_host(host_dir, target):
    """Windows: zondik_host.exe + _zondik next to SEO_ZOND.exe. Mac: SEO Zond.app/Contents/MacOS/zondik_host."""
    if IS_MAC:
        dst = target / "Contents" / "MacOS" / "zondik_host"
        shutil.copy2(host_dir / "zondik_host", dst)
        os.chmod(dst, 0o755)
    else:
        for item in host_dir.iterdir():
            d = target / item.name
            if item.is_dir():
                if d.exists():
                    shutil.rmtree(d)
                shutil.copytree(item, d)
            else:
                shutil.copy2(item, d)


# ------------------------------------------------------------------ Windows

def install_windows(dist):
    exe = dist / f"{APP_NAME}.exe"
    if not exe.exists():
        raise SystemExit(f"Збірка не створила {APP_NAME}.exe — див. повідомлення вище.")
    if app_is_running() or host_is_running():
        print("\n!!! SEO ZOND ще працює (вікно, фонове сканування або модуль плагіна ZONDik).")
        input("    Натисни Enter — програма закриється сама (фонове сканування збережеться, його можна продовжити з «Історії»)...")
        stop_app()
    while app_is_running():
        input("\n!!! SEO ZOND досі працює. Закрий програму і натисни Enter...")
        stop_app()

    backup = None
    if TARGET.exists():
        backup = TARGET.with_name(TARGET.name + " old " + time.strftime("%Y%m%d-%H%M%S"))
        say(f"Стара версія збережена як: {backup}")
        TARGET.rename(backup)

    say("Копіюю нову версію")
    shutil.copytree(dist, TARGET)
    if backup and (backup / "settings.json").exists():
        shutil.copy2(backup / "settings.json", TARGET / "settings.json")
        print("settings.json перенесено (правила, XPath, ключі API).")

    # Windows caches file icons; ask Explorer to refresh so the new exe icon shows up right away
    try:
        subprocess.run(["ie4uinit.exe", "-show"], timeout=20)
    except Exception:
        pass

    say(f"Готово! Запускаю SEO ZOND {VERSION}")
    subprocess.Popen([str(TARGET / f"{APP_NAME}.exe")], cwd=str(TARGET))
    if backup:
        print(f"\nЯкщо все працює, папку зі старою версією можна видалити: {backup}")


# ------------------------------------------------------------------ macOS

ENTITLEMENTS = {
    # needed by Python / ctypes / bundled libraries under the hardened runtime (notarization)
    "com.apple.security.cs.allow-jit": True,
    "com.apple.security.cs.allow-unsigned-executable-memory": True,
    "com.apple.security.cs.disable-library-validation": True,
}
_MACHO_MAGIC = {b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
                b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"}


def _is_macho(path):
    try:
        with open(path, "rb") as f:
            return f.read(4) in _MACHO_MAGIC
    except OSError:
        return False


def sign_developer_id(app, identity):
    """Inside-out signing: every Mach-O file (Python, .so, .dylib, Playwright's node), then the bundle."""
    ent = SRC / "build" / "entitlements.plist"
    ent.parent.mkdir(parents=True, exist_ok=True)
    with open(ent, "wb") as f:
        plistlib.dump(ENTITLEMENTS, f)
    base = ["codesign", "--force", "--timestamp", "--options", "runtime", "--entitlements", ent, "--sign", identity]
    files = [p for p in app.rglob("*") if p.is_file() and not p.is_symlink() and _is_macho(p)]
    files.sort(key=lambda p: len(p.parts), reverse=True)
    say(f"Підписую {len(files)} файлів сертифікатом Developer ID")
    for p in files:
        subprocess.check_call([str(c) for c in base + [p]], stdout=subprocess.DEVNULL)
    run(base + [app])
    run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", app])


def notarize(dmg):
    apple_id, team, pw = (os.environ.get(k) for k in ("APPLE_ID", "APPLE_TEAM_ID", "APPLE_APP_PASSWORD"))
    if not (apple_id and team and pw):
        print("Нотаризація пропущена (немає APPLE_ID / APPLE_TEAM_ID / APPLE_APP_PASSWORD).")
        return
    say("Нотаризація в Apple (5-15 хвилин)")
    run(["xcrun", "notarytool", "submit", dmg, "--apple-id", apple_id, "--team-id", team,
         "--password", pw, "--wait"])
    run(["xcrun", "stapler", "staple", dmg])


def finish_mac_bundle(app):
    """Version, name and local-network permission in Info.plist, then re-sign."""
    plist_path = app / "Contents" / "Info.plist"
    with open(plist_path, "rb") as f:
        info = plistlib.load(f)
    info.update({
        "CFBundleName": "SEO Zond",
        "CFBundleDisplayName": "SEO Zond",
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "NSHighResolutionCapable": True,
        "LSApplicationCategoryType": "public.app-category.developer-tools",
        # the window loads its interface from a tiny local web server (127.0.0.1)
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
    })
    with open(plist_path, "wb") as f:
        plistlib.dump(info, f)
    identity = os.environ.get("MAC_SIGN_IDENTITY", "").strip()
    if identity:
        sign_developer_id(app, identity)
    else:
        # Apple Silicon refuses to run unsigned code; an ad-hoc signature is enough
        run(["codesign", "--force", "--deep", "--sign", "-", app])


def make_dmg(app):
    out = SRC / "dist_release"
    out.mkdir(exist_ok=True)
    arch = "arm64" if platform.machine() in ("arm64", "aarch64") else "intel"
    dmg = out / f"SEO-Zond-{VERSION}-mac-{arch}.dmg"
    stage = SRC / "build" / "dmg"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    run(["ditto", app, stage / MAC_APP])
    os.symlink("/Applications", stage / "Applications")
    if dmg.exists():
        dmg.unlink()
    run(["hdiutil", "create", "-volname", "SEO Zond", "-srcfolder", stage, "-ov", "-format", "UDZO", dmg])
    shutil.rmtree(stage, ignore_errors=True)
    identity = os.environ.get("MAC_SIGN_IDENTITY", "").strip()
    if identity:
        run(["codesign", "--force", "--timestamp", "--sign", identity, dmg])
        notarize(dmg)
    return dmg


def build_mac_ci(dist):
    app = dist.parent / f"{APP_NAME}.app"
    if not app.exists():
        raise SystemExit(f"Збірка не створила {APP_NAME}.app")
    finish_mac_bundle(app)
    dmg = make_dmg(app)
    say(f"Готово: {dmg}")


def install_mac(dist):
    app = dist.parent / f"{APP_NAME}.app"
    if not app.exists():
        raise SystemExit(f"Збірка не створила {APP_NAME}.app — див. повідомлення вище.")
    say("Налаштовую та підписую програму (ad-hoc)")
    finish_mac_bundle(app)

    while app_is_running():
        input("\n!!! SEO Zond зараз відкритий. Закрий програму (Cmd+Q) і натисни Enter...")

    if TARGET.exists():
        backup = SRC / "build" / f"previous {time.strftime('%Y%m%d-%H%M%S')}.app"
        say(f"Попередня версія перенесена в: {backup}")
        shutil.move(str(TARGET), str(backup))
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    say(f"Встановлюю в {TARGET}")
    run(["ditto", app, TARGET])  # ditto keeps symlinks, permissions and the signature intact

    say("Створюю .dmg, щоб поділитися програмою з колегами")
    try:
        dmg = make_dmg(TARGET)
        print(f"Файл для колег: {dmg}")
    except Exception as e:
        print(f"(не вдалося створити .dmg: {e} — сама програма встановлена)")

    say(f"Готово! Запускаю SEO Zond {VERSION}")
    subprocess.Popen(["open", str(TARGET)])
    print("Налаштування та сканування зберігаються в ~/Library/Application Support/SEO ZOND")


def main():
    say(f"Python {sys.version.split()[0]}  |  {platform.system()} {platform.machine()}  |  код: {SRC}")
    if sys.version_info < (3, 10):
        raise SystemExit("Потрібен Python 3.10 або новіший.")
    say(f"Програма буде встановлена в: {TARGET}")

    # 1. virtual environment (keeps your global Python clean)
    if not VPY.exists():
        say("Створюю віртуальне середовище .venv")
        run([sys.executable, "-m", "venv", VENV])
    say("Встановлюю бібліотеки (перший раз може зайняти кілька хвилин)")
    run([VPY, "-m", "pip", "install", "--upgrade", "pip"])
    run([VPY, "-m", "pip", "install", "--upgrade"] + DEPS)

    # 2. build
    say("Збираю програму")
    run(pyinstaller_args())
    dist = SRC / "dist" / APP_NAME
    host = build_zondik_host()
    if IS_MAC:
        add_zondik_host(host, dist.parent / f"{APP_NAME}.app")     # before signing
    else:
        add_zondik_host(host, dist)

    # 3. install
    if IS_MAC and CI:
        build_mac_ci(dist)
    elif IS_MAC:
        install_mac(dist)
    else:
        install_windows(dist)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        print(f"\nПОМИЛКА: команда завершилась з кодом {e.returncode}. Скопіюй текст вище в чат із Claude.")
        sys.exit(1)
    except SystemExit:
        raise
    except Exception as e:
        print(f"\nПОМИЛКА: {e}\nСкопіюй текст вище в чат із Claude.")
        sys.exit(1)
