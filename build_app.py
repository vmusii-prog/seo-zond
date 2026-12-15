"""
Builds SEO_ZOND.exe from this source folder and installs it into the
"SEO Zond" folder on the Desktop (the old version is kept as a backup,
settings.json is carried over).

Usage:  python build_app.py ["C:\\path\\to\\SEO Zond"]
"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

VERSION = "1.0.10"
SRC = Path(__file__).resolve().parent
TARGET = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop" / "SEO Zond"
VENV = SRC / ".venv"
VPY = VENV / "Scripts" / "python.exe"
DIST = SRC / "dist" / "SEO_ZOND"

DEPS = [
    "pywebview", "qtpy", "PySide6", "requests", "beautifulsoup4", "lxml",
    "openpyxl", "google-generativeai", "pandas", "certifi", "playwright", "pystray", "pillow", "numpy", "pyinstaller",
]


def say(msg):
    print("\n=== " + msg, flush=True)


def run(cmd):
    print("> " + " ".join(str(c) for c in cmd), flush=True)
    subprocess.check_call([str(c) for c in cmd], cwd=str(SRC))


def app_is_running():
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq SEO_ZOND.exe"],
                             capture_output=True, text=True, errors="ignore").stdout
        return "SEO_ZOND.exe" in out
    except Exception:
        return False


def main():
    say(f"Python {sys.version.split()[0]}  |  код: {SRC}")
    say(f"Програма буде встановлена в: {TARGET}")

    # 1. virtual environment (keeps your global Python clean)
    if not VPY.exists():
        say("Створюю віртуальне середовище .venv")
        run([sys.executable, "-m", "venv", VENV])
    say("Встановлюю бібліотеки (перший раз може зайняти кілька хвилин)")
    run([VPY, "-m", "pip", "install", "--upgrade", "pip"])
    run([VPY, "-m", "pip", "install", "--upgrade"] + DEPS)

    # 2. build
    say("Збираю SEO_ZOND.exe")
    run([VPY, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
         # absolute paths: with --specpath PyInstaller resolves relative ones against the spec folder
         "--add-data", f"{SRC / 'ui'};ui", "--collect-data", "certifi",
         "--icon", SRC / "ui" / "icon.ico", "--name", "SEO_ZOND",
         # JS rendering: Playwright + its driver (the browser itself is Edge/Chrome from the PC)
         "--collect-all", "playwright", "--hidden-import", "renderer", "--hidden-import", "llm_providers", "--hidden-import", "crawl_store", "--hidden-import", "worker", "--hidden-import", "semantic", "--hidden-import", "semdiff", "--hidden-import", "pystray._win32", "--hidden-import", "PIL.Image", "--paths", SRC,
         "--distpath", SRC / "dist", "--workpath", SRC / "build", "--specpath", SRC / "build",
         SRC / "main.py"])
    exe = DIST / "SEO_ZOND.exe"
    if not exe.exists():
        raise SystemExit("Збірка не створила SEO_ZOND.exe — див. повідомлення вище.")

    # 3. install: old folder -> backup, new build -> SEO Zond, settings.json copied over
    while app_is_running():
        input("\n!!! SEO ZOND зараз відкритий. Закрий програму і натисни Enter...")

    backup = None
    if TARGET.exists():
        backup = TARGET.with_name(TARGET.name + " old " + time.strftime("%Y%m%d-%H%M%S"))
        say(f"Стара версія збережена як: {backup}")
        TARGET.rename(backup)

    say("Копіюю нову версію")
    shutil.copytree(DIST, TARGET)
    if backup and (backup / "settings.json").exists():
        shutil.copy2(backup / "settings.json", TARGET / "settings.json")
        print("settings.json перенесено (правила, XPath, ключі API).")

    # Windows caches file icons; ask Explorer to refresh so the new exe icon shows up right away
    try:
        subprocess.run(["ie4uinit.exe", "-show"], timeout=20)
    except Exception:
        pass

    say(f"Готово! Запускаю SEO ZOND {VERSION}")
    subprocess.Popen([str(TARGET / "SEO_ZOND.exe")], cwd=str(TARGET))
    if backup:
        print(f"\nЯкщо все працює, папку зі старою версією можна видалити: {backup}")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        print(f"\nПОМИЛКА: команда завершилась з кодом {e.returncode}. Скопіюй текст вище в чат із Claude.")
        sys.exit(1)
    except Exception as e:
        print(f"\nПОМИЛКА: {e}\nСкопіюй текст вище в чат із Claude.")
        sys.exit(1)
