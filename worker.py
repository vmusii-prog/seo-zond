"""
Background crawl worker for SEO ZOND.

    SEO_ZOND.exe --worker <crawl_id> [--resume]   run one crawl without a window
    SEO_ZOND.exe --resume-pending                 (at logon) continue a crawl interrupted by a power cut

macOS: no tray icon (a background process cannot own a menu-bar item safely); the finish is announced
with a system notification, sleep is blocked with `caffeinate`, the logon entry is a LaunchAgent.

The worker:
  * runs with LOW process priority (your apps always win), optional "efficiency mode" in quiet mode;
  * keeps Windows from going to sleep while it works;
  * shows a tray icon (progress, pause / continue / stop, open window);
  * writes everything to the crawl store (crawl_store.py); the window only reads it,
    so the window can be closed and opened again at any time;
  * listens to commands from the window through a tiny control file (<id>.ctl).
"""
import os
import subprocess
import sys
import threading
import time

from crawl_store import CrawlStore, list_crawls, read_control, control_path

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
LAUNCH_AGENT_ID = "ua.seozond.resume"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "SEOZondResume"
UI_MUTEX = "SEOZond.UI.Instance"


# ------------------------------------------------------------------ OS helpers

def app_command(*args):
    """Command line that starts this program (exe when frozen, python main.py from source)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py"), *args]


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def set_priority(level):
    """level: 'normal' | 'below_normal' | 'idle'"""
    try:
        if IS_WIN:
            import ctypes
            k32 = ctypes.windll.kernel32
            cls = {"normal": 0x20, "below_normal": 0x4000, "idle": 0x40}.get(level, 0x4000)
            k32.SetPriorityClass(k32.GetCurrentProcess(), cls)
            if level == "idle":
                # Windows 11 "Efficiency mode" (EcoQoS): run on efficient cores at low clocks
                class PPTS(ctypes.Structure):
                    _fields_ = [("Version", ctypes.c_ulong), ("ControlMask", ctypes.c_ulong), ("StateMask", ctypes.c_ulong)]
                st = PPTS(1, 0x1, 0x1)
                k32.SetProcessInformation(k32.GetCurrentProcess(), 4, ctypes.byref(st), ctypes.sizeof(st))
        else:
            os.nice({"normal": 0, "below_normal": 10, "idle": 19}.get(level, 10))
            if IS_MAC and level == "idle":
                # background QoS: efficiency cores, throttled disk/network I/O
                subprocess.run(["taskpolicy", "-b", "-p", str(os.getpid())],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        pass


_CAFFEINATE = None


def keep_awake(on):
    global _CAFFEINATE
    if IS_MAC:
        try:
            if on and _CAFFEINATE is None:
                # -i: no idle sleep while this process lives (-w ends caffeinate with us even after a crash)
                _CAFFEINATE = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif not on and _CAFFEINATE is not None:
                _CAFFEINATE.terminate()
                _CAFFEINATE = None
        except Exception:
            pass
        return
    if not IS_WIN:
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except Exception:
        pass


def set_autostart(on):
    """While a crawl runs, register '--resume-pending' at logon so a power cut does not lose the crawl."""
    if IS_MAC:
        _mac_launch_agent(on)
        return
    if not IS_WIN:
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                cmd = " ".join(f'"{a}"' for a in app_command("--resume-pending"))
                winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, RUN_VALUE)
                except FileNotFoundError:
                    pass
    except Exception:
        pass


def _mac_launch_agent(on):
    path = os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents", LAUNCH_AGENT_ID + ".plist")
    try:
        if not on:
            if os.path.exists(path):
                os.remove(path)
            return
        import plistlib
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = {"Label": LAUNCH_AGENT_ID, "ProgramArguments": app_command("--resume-pending"),
                "RunAtLoad": True, "ProcessType": "Background",
                "AbandonProcessGroup": True}  # the worker it starts must outlive this short job
        with open(path, "wb") as f:
            plistlib.dump(data, f)
    except Exception:
        pass


def ui_is_open():
    if not IS_WIN:
        from platform_utils import ui_lock_taken
        return ui_lock_taken()
    try:
        import ctypes
        h = ctypes.windll.kernel32.OpenMutexW(0x00100000, False, UI_MUTEX)  # SYNCHRONIZE
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
            return True
    except Exception:
        pass
    return False


def spawn_worker(crawl_id, resume=False):
    """Start a detached background worker. Returns the Popen object."""
    args = app_command("--worker", crawl_id, *(["--resume"] if resume else []))
    kw = {"cwd": app_dir(), "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if IS_WIN:
        DETACHED_PROCESS, CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW = 0x8, 0x200, 0x08000000
        kw["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        kw["close_fds"] = True
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(args, **kw)


# ------------------------------------------------------------------ tray icon

class Tray:
    def __init__(self, title, on_pause, on_resume, on_stop):
        self.icon = None
        self.paused = False
        self.on_pause, self.on_resume, self.on_stop = on_pause, on_resume, on_stop
        self.title = title
        if IS_MAC:
            return
        try:
            import pystray
            from PIL import Image
            img_path = None
            for base in (getattr(sys, "_MEIPASS", ""), app_dir()):
                p = os.path.join(base, "ui", "icon.png")
                if base and os.path.exists(p):
                    img_path = p
                    break
            image = Image.open(img_path) if img_path else Image.new("RGBA", (64, 64), (91, 108, 255, 255))
            M = pystray.MenuItem
            menu = pystray.Menu(
                M(lambda item: self.title, None, enabled=False),
                pystray.Menu.SEPARATOR,
                M("Відкрити SEO ZOND", self._open, default=True),
                M(lambda item: "Продовжити" if self.paused else "Пауза", self._toggle),
                M("Зупинити сканування", self._stop),
            )
            self.icon = pystray.Icon("seo_zond_worker", image, title[:120], menu)
            self.icon.run_detached()
        except Exception:
            self.icon = None

    def _open(self, *a):
        if ui_is_open():
            self.notify("Вікно SEO ZOND уже відкрите")
            return
        subprocess.Popen(app_command(), cwd=app_dir())

    def _toggle(self, *a):
        (self.on_resume if self.paused else self.on_pause)()

    def _stop(self, *a):
        self.on_stop()

    def update(self, title, paused):
        self.title, self.paused = title, paused
        if self.icon:
            try:
                self.icon.title = title[:120]
                self.icon.update_menu()
            except Exception:
                pass

    def notify(self, text):
        if IS_MAC:
            from platform_utils import notify
            notify(text)
            return
        if self.icon:
            try:
                self.icon.notify(text, "SEO ZOND")
            except Exception:
                pass

    def stop(self):
        if self.icon:
            try:
                self.icon.stop()
            except Exception:
                pass


# ------------------------------------------------------------------ worker

def run_worker(crawl_id, resume=False):
    from crawler import Crawler

    store = CrawlStore.open(crawl_id)
    meta = store.meta()
    settings = meta.get("settings") or {}
    set_priority(settings.get("backgroundPriority", "below_normal"))
    keep_awake(True)
    if meta.get("auto_resume", True):
        set_autostart(True)

    store.set_meta(status="running", worker_pid=os.getpid(), heartbeat=time.time(), paused=False)
    store.flush(force=True)

    state = {"stats": {}, "paused": False}

    def on_progress(p):
        state["stats"] = p.get("stats", {})
        store.set_meta(stats=state["stats"])

    def on_finish(stats):
        state["stats"] = stats
        store.set_meta(stats=stats)

    crawler = Crawler(meta.get("start_urls") or [], settings, lambda batch: None, on_progress, on_finish)
    crawler.store = store
    crawler.resume_from_store = resume

    label = meta.get("label") or crawl_id

    def do_pause():
        crawler.pause(); state["paused"] = True; store.set_meta(paused=True, status="paused")

    def do_resume():
        crawler.resume(); state["paused"] = False; store.set_meta(paused=False, status="running")

    tray = Tray(f"SEO ZOND: {label}", do_pause, do_resume, crawler.stop)
    crawler.start()

    last_cmd_ts = None
    while crawler.thread.is_alive():
        # commands from the window
        try:
            import json
            with open(control_path(crawl_id), encoding="utf-8") as f:
                ctl = json.load(f)
        except Exception:
            ctl = None
        if ctl and ctl.get("ts") != last_cmd_ts:
            last_cmd_ts = ctl.get("ts")
            cmd = ctl.get("cmd")
            if cmd == "stop":
                crawler.stop()
            elif cmd == "pause" and not state["paused"]:
                do_pause()
            elif cmd == "resume" and state["paused"]:
                do_resume()
        # heartbeat (also while paused, so the window knows we are alive)
        try:
            store.set_meta(heartbeat=time.time())
            store.flush()
        except Exception:
            pass
        st = state["stats"]
        tray.update(f"SEO ZOND: {label} - {st.get('processed', 0):,} стор.".replace(",", " ")
                    + (" (пауза)" if state["paused"] else ""), state["paused"])
        time.sleep(1.0)

    crawler.thread.join()
    keep_awake(False)
    try:
        os.remove(control_path(crawl_id))
    except Exception:
        pass
    # remove the logon entry when nothing else is running / interrupted
    if not any(c["alive"] or (c["interrupted"] and c["resumable"]) for c in list_crawls() if c["id"] != crawl_id):
        set_autostart(False)
    st = state["stats"]
    if not ui_is_open():
        tray.notify(f"Сканування {label} завершено: {st.get('processed', 0)} сторінок")
        time.sleep(4)
    tray.stop()
    return 0


def resume_pending():
    """Called at logon: continue the latest crawl that was cut off (e.g. power failure)."""
    time.sleep(20)  # let Windows finish starting / network come up
    for c in list_crawls():
        if c["alive"]:
            return 0  # something already runs
    for c in list_crawls():
        if c["interrupted"] and c["resumable"] and c.get("auto_resume", True):
            spawn_worker(c["id"], resume=True)
            return 0
    set_autostart(False)
    return 0


# ------------------------------------------------------------------ requests from ZONDik

def _user_settings():
    import json
    from platform_utils import settings_path
    try:
        with open(settings_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def crawl_start_cli(url, crawl_id=None):
    """ZONDik "Парсити в SEO Zond" / "Сканувати знову": the whole site in Spider mode, in the background,
    with the user's own settings (speed, bot, cookies, JS ...) but without Include rules."""
    from urllib.parse import urlparse
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        return 2
    root = f"{p.scheme}://{p.netloc}/"
    settings = dict(_user_settings())
    settings.update(crawlMode="spider", includeRules=[], backgroundMode=True)
    for c in list_crawls():
        if c["alive"] and urlparse((c.get("start_urls") or [""])[0]).netloc == p.netloc:
            return 0                       # this site is already being crawled
    store = CrawlStore.create([root], "spider", settings, crawl_id=crawl_id)
    store.set_meta(auto_resume=bool(settings.get("autoResume", True)), source="zondik")
    cid = store.crawl_id
    store.close()
    return run_worker(cid)


def recrawl_cli(url):
    """ZONDik "recrawl": fetch ONE page again and update it in the newest crawl that has it
    (code, chain, links, metrics). The crawl file stays otherwise as it was."""
    import json
    import zondik_core
    import linkgraph
    from crawler import Crawler

    lib = zondik_core.Library()
    c, hit = lib.find_page(url)
    if not c:
        return 2
    matched = hit[0]
    crawl_id = c.id
    c.close()
    store = CrawlStore.open(crawl_id)
    meta = store.meta()
    settings = dict(meta.get("settings") or {})
    settings["crawlMode"] = "subdomain" if meta.get("mode") == "subdomain" else "list"
    crawler = Crawler([matched], settings, lambda b: None, lambda p: None, lambda s: None)
    crawler.store = store
    crawler.is_running = True
    if meta.get("mode") in ("spider", "subdomain"):
        crawler._add_base_domain(matched)
    session = crawler._build_session()

    # the old links of this page are replaced, not added to
    store.flush(force=True)
    uid = store.url_id(matched)
    with store._db:
        store.conn.execute("DELETE FROM links WHERE src = ?", (uid,))
    store._links_src.discard(uid)

    result, _ = crawler._process_url(session, matched)
    store.flush(force=True)
    with store._db:
        row = store.conn.execute("SELECT id, data FROM results WHERE url = ? ORDER BY id DESC LIMIT 1", (matched,)).fetchone()
        if row:
            old = json.loads(row[1])
            for k in ("lastmod",):
                if k in old:
                    result[k] = old[k]
            store.conn.execute("UPDATE results SET data = ? WHERE id = ?",
                               (json.dumps(result, ensure_ascii=False, default=str), row[0]))

    # codes of new link targets of this page
    with store._db:
        todo = [u for (u,) in store.conn.execute(
            "SELECT DISTINCT u.url FROM links l JOIN link_urls u ON u.id = l.dst LEFT JOIN url_info i ON i.id = l.dst "
            "WHERE l.src = ? AND i.id IS NULL", (uid,))]
    if todo:
        checker = linkgraph.LinkChecker(session, crawler._cookie_domains() | crawler.base_domains,
                                        check_external=bool(settings.get("checkExternalLinks", True)),
                                        proxy=crawler._proxy)
        checker.run(todo, lambda u, info: store.add_url_info(u, info))
        store.flush(force=True)

    robots = crawler._load_robots(session)
    linkgraph.analyze(store, mode=meta.get("mode", "list"), start_urls=meta.get("start_urls") or [],
                      follow_links=meta.get("mode") in ("spider", "subdomain") or bool(settings.get("sitemapFollowLinks")),
                      sitemap_found=bool(meta.get("sitemap_found")), robots=robots)
    with store._db:
        r = store.conn.execute("SELECT data FROM page_metrics WHERE id = ?", (uid,)).fetchone()
        if r:
            d = json.loads(r[0])
            d["recrawled_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            store.conn.execute("UPDATE page_metrics SET data = ? WHERE id = ?", (json.dumps(d, ensure_ascii=False), uid))
    store.close()
    return 0


def cli_main(argv):
    if argv and argv[0] == "--worker" and len(argv) > 1:
        return run_worker(argv[1], resume="--resume" in argv[2:])
    if argv and argv[0] == "--crawl-start" and len(argv) > 1:
        return crawl_start_cli(argv[1], argv[2] if len(argv) > 2 else None)
    if argv and argv[0] == "--recrawl" and len(argv) > 1:
        return recrawl_cli(argv[1])
    if argv and argv[0] == "--resume-pending":
        return resume_pending()
    return 1
