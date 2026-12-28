import sys as _sys
if __name__ == "__main__" and len(_sys.argv) > 1 and _sys.argv[1] in ("--worker", "--resume-pending", "--crawl-start", "--recrawl"):
    # Background crawl worker: no window, no Qt - see worker.py
    import os as _os
    _base = getattr(_sys, "_MEIPASS", None) or _os.path.dirname(_os.path.abspath(__file__))
    if _base not in _sys.path:
        _sys.path.insert(0, _base)
    from worker import cli_main
    _sys.exit(cli_main(_sys.argv[1:]))

import time
t0 = time.time()
import platform_utils
SETTINGS_FILE = platform_utils.settings_path()
def log_startup(msg):
    try:
        with open(platform_utils.log_path(), "a", encoding="utf-8") as f:
            f.write(f"[{time.time()-t0:.3f}s] {msg}\n")
    except:
        pass

import traceback

log_startup("Imports starting")
import webview
import json
import os
import sys
import threading
import logging
import time
import csv
import tempfile
import uuid

# Windows: Qt GUI backend (explicit imports so PyInstaller bundles it).
# macOS: the system WebKit (Cocoa) backend of pywebview - no Qt needed.
if sys.platform == "win32":
    import PySide6.QtCore
    import PySide6.QtGui
    import PySide6.QtWebEngineCore
    import PySide6.QtWebEngineWidgets
    import PySide6.QtWidgets

# Force unique cache directory to prevent WebView2 lockups on subsequent launches
os.environ["WEBVIEW2_USER_DATA_FOLDER"] = os.path.join(tempfile.gettempdir(), f"seo_zond_{uuid.uuid4().hex}")

from crawler import Crawler
log_startup("Imports finished")

def _flatten_row(r):
    """Lists in a row (redirect chain, click path) -> readable text for CSV / Excel."""
    ch = r.get("chain")
    if isinstance(ch, list):
        r["chain"] = " → ".join(f"{s.get('code') if s.get('code') is not None else 'JS'} {s.get('url')}" for s in ch)
    p = r.get("path")
    if isinstance(p, list):
        r["path"] = " → ".join(p)
    sim = r.get("semSimilar")
    if isinstance(sim, list):
        r["semSimilar"] = " | ".join(f"{x.get('url')} ({x.get('verdict') or '—'}, {x.get('similarity')})" for x in sim)
    return r


def _saved_extension_ids():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            raw = json.load(f).get("zondikExtensionIds", "")
    except Exception:
        raw = ""
    if isinstance(raw, list):
        return raw
    return [x for x in str(raw).replace(",", " ").split() if x]


def _all_keys(rows):
    """Union of keys of all rows (in first-seen order) - rows may have different columns."""
    keys = {}
    for row in rows:
        for k in row.keys():
            keys.setdefault(k, None)
    return list(keys)


class Api:
    def __init__(self):
        self.window = None
        self.init_progress = 5
        self.init_module = "Очікування..."
        self.init_done = False
        self.init_started = False
        self.crawler = None
        self.analyzer = None
        self.active_crawl_id = None
        self.worker_crawl_id = None

    def open_help(self):
        log_startup("open_help called")
        html_file = _resource_path('ui', 'help.html')
        import webbrowser
        from pathlib import Path
        webbrowser.open(Path(html_file).resolve().as_uri())

    def set_window(self, window):
        self.window = window

    def start_scan(self, urls, settings):
        if self.crawler and self.crawler.is_running:
            return {"status": "already_running"}
        
        if self._worker_alive():
            return {"status": "already_running"}
        self._stop_polling()

        # Background mode (default): the crawl runs in a separate low-priority process,
        # the window only shows its progress and can be closed at any time.
        if settings.get("backgroundMode", True):
            try:
                from crawl_store import CrawlStore
                from worker import spawn_worker
                store = CrawlStore.create(urls, settings.get("crawlMode", "list"), settings)
                store.set_meta(auto_resume=bool(settings.get("autoResume", True)))
                crawl_id = store.crawl_id
                store.close()
                spawn_worker(crawl_id)
                self.active_crawl_id = crawl_id
                self.worker_crawl_id = crawl_id
                self._start_polling(crawl_id)
                return {"status": "started", "crawl_id": crawl_id, "background": True}
            except Exception as e:
                log_startup(f"Background worker failed, running in-process: {e}")

        self.worker_crawl_id = None
        self.crawler = Crawler(urls, settings, self._on_result, self._on_progress, self._on_finish)
        # crash-safe autosave: every crawl is written to the crawls folder (crawl_store.crawls_dir)
        try:
            from crawl_store import CrawlStore
            self.crawler.store = CrawlStore.create(urls, settings.get("crawlMode", "list"), settings)
            self.active_crawl_id = self.crawler.store.crawl_id
        except Exception as e:
            log_startup(f"Autosave disabled: {e}")
            self.active_crawl_id = None
        self.crawler.start()
        return {"status": "started", "crawl_id": self.active_crawl_id}

    # ---------------------------------------------------------- background worker: window side

    UI_ROW_CAP = 50000  # rows kept in the window; the full list is always in the crawl file / export

    def _worker_alive(self):
        if not self.worker_crawl_id:
            return False
        try:
            from crawl_store import list_crawls
            return any(c["id"] == self.worker_crawl_id and c["alive"] for c in list_crawls())
        except Exception:
            return False

    def _stop_polling(self):
        ev = getattr(self, "_poll_stop", None)
        if ev:
            ev.set()

    def _start_polling(self, crawl_id):
        """Read progress and new rows written by the background worker and show them in the window."""
        import sqlite3
        from crawl_store import crawls_dir, ALIVE_SEC
        self._stop_polling()
        stop_ev = threading.Event()
        self._poll_stop = stop_ev
        path = os.path.join(crawls_dir(), crawl_id + ".zond")

        def poll():
            last_id, sent = 0, 0
            started = time.time()
            con = None
            rows = []
            while not stop_ev.is_set():
                try:
                    if con is None:
                        con = sqlite3.connect(path, timeout=5)
                    rows = con.execute("SELECT id, data FROM results WHERE id > ? ORDER BY id LIMIT 5000", (last_id,)).fetchall()
                    if rows:
                        last_id = rows[-1][0]
                        if sent < self.UI_ROW_CAP:
                            batch = [json.loads(d) for _, d in rows[: self.UI_ROW_CAP - sent]]
                            sent += len(batch)
                            self._on_result(batch)
                    meta = {k: json.loads(v) for k, v in con.execute("SELECT key, value FROM meta").fetchall()}
                    stats = dict(meta.get("stats") or {})
                    stats.setdefault("processed", 0)
                    stats["ui_rows"] = sent
                    stats["background"] = True
                    stats["paused"] = bool(meta.get("paused"))
                    status = meta.get("status", "running")
                    hb = float(meta.get("heartbeat") or 0)
                    if stop_ev.is_set():
                        break
                    self._on_progress({"processed": stats.get("processed", 0), "total": stats.get("total", 0), "stats": stats})
                    finished = status in ("finished", "stopped", "error")
                    dead = (time.time() - hb) > ALIVE_SEC and (time.time() - started) > ALIVE_SEC
                    if (finished or dead) and not rows:
                        if dead and not finished:
                            stats["message"] = "Фоновий процес не відповідає. Сканування збережене - його можна продовжити з «Історії»."
                        self._on_finish(stats)
                        if self.worker_crawl_id == crawl_id:
                            self.worker_crawl_id = None
                        break
                except Exception as e:
                    log_startup(f"poll error: {e}")
                    con = None
                    rows = []
                stop_ev.wait(0.3 if rows else 1.0)
            try:
                if con:
                    con.close()
            except Exception:
                pass

        threading.Thread(target=poll, daemon=True).start()

    def attach_crawl(self, crawl_id):
        """Window opened while a background crawl is running: show it."""
        self.active_crawl_id = crawl_id
        self.worker_crawl_id = crawl_id
        self._start_polling(crawl_id)
        return {"status": "attached"}

    def open_crawls_folder(self):
        try:
            from crawl_store import crawls_dir
            platform_utils.open_folder(crawls_dir())
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # ---------------------------------------------------------- semantic similarity (embeddings)

    @staticmethod
    def _semantic_rows(store):
        rows = []
        for batch in store.iter_results():
            for r in batch:
                rows.append({"url": r.get("url"), "lang": r.get("lang", ""), "title": r.get("title", ""), "h1": r.get("h1", ""),
                             "status": r.get("status", ""), "redirect": r.get("redirect", "-"),
                             "noindex": r.get("noindex", ""), "canonical": r.get("canonical", "-")})
        return rows

    def semantic_analyze(self, crawl_id, settings):
        def js(fn, *args):
            if self.window:
                self.window.evaluate_js(f"window.{fn}({', '.join(json.dumps(a) for a in args)})")

        def run():
            try:
                from crawl_store import CrawlStore
                import semantic
                store = CrawlStore.open(crawl_id)
                rows = self._semantic_rows(store)
                last = [0.0]

                def progress(msg, done, total):
                    if time.time() - last[0] > 0.4 or done == total:
                        last[0] = time.time()
                        js("onSemanticProgress", msg, done, total)

                out, summary = semantic.analyze(store, settings, rows, progress, lambda: getattr(self, "_sem_stop", False))
                store.put_semantic(out)
                js("onSemanticDone", out, summary)
            except Exception as e:
                js("onSemanticError", str(e))

        self._sem_stop = False
        threading.Thread(target=run, daemon=True).start()
        return {"status": "started"}

    def semantic_cancel(self):
        self._sem_stop = True
        return {"status": "ok"}

    def _semantic_call(self, crawl_id, fn, *args):
        try:
            from crawl_store import CrawlStore
            import semantic
            store = CrawlStore.open(crawl_id)
            rows = self._semantic_rows(store)
            return {"status": "success", "data": getattr(semantic, fn)(store, *args[:1], rows, *args[1:])}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def semantic_similar(self, crawl_id, url, settings):
        return self._semantic_call(crawl_id, "similar_to", settings, url)

    def semantic_compare(self, crawl_id, url_a, url_b, settings):
        return self._semantic_call(crawl_id, "compare", settings, url_a, url_b)

    def semantic_search(self, crawl_id, query, settings):
        return self._semantic_call(crawl_id, "search", settings, query)

    def semantic_clusters(self, crawl_id, settings):
        return self._semantic_call(crawl_id, "cluster_map", settings)

    # ---------------------------------------------------------- saved crawls (autosave)

    def list_saved_crawls(self):
        try:
            from crawl_store import list_crawls, crawls_dir
            running = self.active_crawl_id if (self.crawler and self.crawler.is_running) else None
            items = [c for c in list_crawls() if c["id"] != running]
            return {"status": "success", "crawls": items, "dir": crawls_dir()}
        except Exception as e:
            return {"status": "error", "message": str(e), "crawls": []}

    def resume_saved_crawl(self, crawl_id, current_settings=None):
        """Continue an interrupted crawl from where it stopped."""
        if (self.crawler and self.crawler.is_running) or self._worker_alive():
            return {"status": "already_running"}
        self._stop_polling()
        try:
            from crawl_store import CrawlStore
            store = CrawlStore.open(crawl_id)
            meta = store.meta()
            settings = dict(meta.get("settings") or {})
            if current_settings and current_settings.get("backgroundMode", True):
                for k in ("speed", "proxyType", "customProxy", "renderConcurrency", "renderWaitMs", "renderTimeoutMs", "backgroundPriority"):
                    if k in current_settings:
                        settings[k] = current_settings[k]
                store.set_meta(settings=settings, status="running", heartbeat=time.time(),
                               auto_resume=bool(current_settings.get("autoResume", True)))
                store.close()
                from worker import spawn_worker
                spawn_worker(crawl_id, resume=True)
                self.active_crawl_id = crawl_id
                self.worker_crawl_id = crawl_id
                self._start_polling(crawl_id)
                return {"status": "started", "background": True,
                        "meta": {k: meta.get(k) for k in ("start_urls", "mode", "label")}}
            # take resource settings (speed, proxy, cookies...) from the current app settings
            for k in ("speed", "proxyType", "customProxy", "renderConcurrency", "renderWaitMs", "renderTimeoutMs"):
                if current_settings and k in current_settings:
                    settings[k] = current_settings[k]
            self.crawler = Crawler(meta.get("start_urls") or [], settings, self._on_result, self._on_progress, self._on_finish)
            self.crawler.store = store
            self.crawler.resume_from_store = True
            self.worker_crawl_id = None
            store.set_meta(status="running")
            self.active_crawl_id = crawl_id
            self.crawler.start()
            return {"status": "started", "meta": {k: meta.get(k) for k in ("start_urls", "mode", "label")},
                    "settings": settings}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def open_saved_crawl(self, crawl_id):
        """Only show the saved results (no crawling)."""
        if self.crawler and self.crawler.is_running:
            return {"status": "already_running"}

        self._stop_polling()
        self.active_crawl_id = crawl_id
        self.worker_crawl_id = None

        def run():
            try:
                from crawl_store import CrawlStore
                store = CrawlStore.open(crawl_id)
                sem = store.semantic_map()
                sent = 0
                stats = {"total": 0, "processed": 0, "errors": 0, "redirects": 0, "noindex": 0,
                         "without_seo": 0, "transit": 0, "phase": "done", "message": "Відкрито збережене сканування"}
                for batch in store.iter_results():
                    for r in batch:
                        st = r.get("status", 0)
                        stats["processed"] += 1
                        if (isinstance(st, str) and st.startswith("Error")) or (isinstance(st, int) and st >= 400):
                            stats["errors"] += 1
                        if r.get("redirect") and r.get("redirect") != "-":
                            stats["redirects"] += 1
                        if r.get("noindex") == "Так":
                            stats["noindex"] += 1
                    if sem:
                        for r in batch:
                            if r.get("url") in sem:
                                r.update(sem[r["url"]])
                    if sent < self.UI_ROW_CAP:
                        part = batch[: self.UI_ROW_CAP - sent]
                        sent += len(part)
                        self._on_result(part)
                stats["ui_rows"] = sent
                stats["total"] = stats["processed"]
                store.conn.close()
                self._on_finish(stats)
            except Exception as e:
                self._on_finish({"processed": 0, "total": 0, "errors": 0, "redirects": 0, "noindex": 0,
                                 "without_seo": 0, "transit": 0, "message": f"Не вдалося відкрити: {e}"})

        threading.Thread(target=run, daemon=True).start()
        return {"status": "started"}

    def delete_saved_crawl(self, crawl_id):
        if ((self.crawler and self.crawler.is_running) or self._worker_alive()) and crawl_id == getattr(self, "active_crawl_id", None):
            return {"status": "error", "message": "Це сканування зараз працює"}
        try:
            from crawl_store import delete_crawl
            delete_crawl(crawl_id)
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # ---------------------------------------------------------- 1.2: link graph (page panel, export, ZONDik)

    def get_page_metrics(self, crawl_id):
        """Post-crawl metrics {url: {...}} to merge into the rows already shown in the window."""
        try:
            from crawl_store import CrawlStore
            store = CrawlStore.open(crawl_id)
            data = store.page_metrics_by_url()
            meta = store.meta()
            store.conn.close()
            return {"status": "success", "metrics": data, "analysis": meta.get("analysis"),
                    "sitemap_found": bool(meta.get("sitemap_found"))}
        except Exception as e:
            return {"status": "error", "message": str(e), "metrics": {}}

    def _graph(self, crawl_id):
        import sqlite3
        from crawl_store import crawls_dir
        path = os.path.join(crawls_dir(), os.path.basename(crawl_id) + ".zond")
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return con, {"link_urls", "links", "url_info"} <= tables

    def get_page_panel(self, crawl_id, url):
        """Page panel: inlinks (first 200), outlinks with codes, redirect chain."""
        import linkgraph
        try:
            con, ok = self._graph(crawl_id)
            if not ok:
                con.close()
                return {"status": "old", "message": "Це сканування зроблене до версії 1.2: посилань у ньому немає. Проскануйте сайт ще раз."}
            r = con.execute("SELECT id FROM link_urls WHERE url = ?", (url,)).fetchone()
            if not r:
                con.close()
                return {"status": "success", "inlinks": [], "inlinks_total": 0, "outlinks": [], "chain": []}
            uid = r[0]
            ins, total = linkgraph.inlinks(con, uid, 0, 200)
            outs = linkgraph.outlinks(con, uid)
            info = con.execute("SELECT chain, final_url FROM url_info WHERE id = ?", (uid,)).fetchone()
            chain = json.loads(info[0] or "[]") if info else []
            con.close()
            return {"status": "success", "inlinks": ins, "inlinks_total": total, "outlinks": outs, "chain": chain}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def get_inlinks(self, crawl_id, url, offset=0):
        import linkgraph
        try:
            con, ok = self._graph(crawl_id)
            r = con.execute("SELECT id FROM link_urls WHERE url = ?", (url,)).fetchone() if ok else None
            items, total = linkgraph.inlinks(con, r[0], int(offset), 200) if r else ([], 0)
            con.close()
            return {"status": "success", "inlinks": items, "inlinks_total": total}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def get_orphans(self, crawl_id):
        import linkgraph
        try:
            con, ok = self._graph(crawl_id)
            items = linkgraph.orphans(con, 20000) if ok and linkgraph.has_table(con, "sitemap_urls") else []
            con.close()
            return {"status": "success", "items": items}
        except Exception as e:
            return {"status": "error", "message": str(e), "items": []}

    def export_links(self, crawl_id, path=None):
        """Every link of the crawl: from, to, anchor, zone, rel, type, count, code (CSV, opens in Excel)."""
        if not crawl_id:
            return {"status": "error", "message": "Немає збереженого сканування"}
        if not path:
            path = self.window.create_file_dialog(webview.SAVE_DIALOG, directory='', save_filename='links.csv')
            if not path:
                return {"status": "cancelled"}
            path = path[0]
        if not path.lower().endswith('.csv'):
            path += '.csv'

        def run():
            import linkgraph
            try:
                con, ok = self._graph(crawl_id)
                if not ok:
                    raise RuntimeError("У цьому скануванні немає посилань (зроблене до версії 1.2)")
                total = con.execute("SELECT COUNT(*) FROM links WHERE kind <> 2").fetchone()[0]
                keys = ["Звідки", "Куди", "Анкор", "Зона", "rel", "Тип", "Кількість", "Код", "Кінцевий код", "Статус перевірки"]
                with open(path, 'w', newline='', encoding='utf-8-sig') as f:
                    w = csv.DictWriter(f, fieldnames=keys)
                    w.writeheader()
                    for i, row in enumerate(linkgraph.iter_all_links(con)):
                        w.writerow(row)
                        if i % 5000 == 0 and self.window:
                            self.window.evaluate_js(f"window.onExportProgress({i}, {total})")
                con.close()
                if self.window:
                    self.window.evaluate_js(f"window.onExportSuccess({json.dumps(path.replace(chr(92), '/'))})")
            except Exception as e:
                if self.window:
                    self.window.evaluate_js(f"window.onExportError({json.dumps(str(e))})")

        threading.Thread(target=run, daemon=True).start()
        return {"status": "started"}

    def locate_url(self, url):
        """--open-url / ZONDik "open": the newest finished crawl that has this page."""
        try:
            import zondik_core
            c, hit = zondik_core.Library().find_page(url)
            if not c:
                return {"status": "not_found", "url": zondik_core.normalize(url) or url}
            return {"status": "success", "crawl_id": c.id, "url": hit[0]}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def get_pending_open(self):
        u, self.pending_open_url = getattr(self, "pending_open_url", None), None
        return {"url": u}

    def zondik_status(self, extension_ids=None):
        """Registers the ZONDik module with the given extension IDs and reports the result."""
        try:
            import zondik_register
            ids = extension_ids if extension_ids is not None else _saved_extension_ids()
            res = zondik_register.register(ids)
            self.zondik_registration = res
            return res
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def _watch_open_requests(self):
        """ZONDik "open" while the window is already open: a small request file, picked up here."""
        path = os.path.join(platform_utils.data_dir(), "open_request.json")

        def loop():
            while True:
                try:
                    if os.path.exists(path):
                        with open(path, encoding="utf-8") as f:
                            req = json.load(f)
                        os.remove(path)
                        url = req.get("url")
                        if url and time.time() - float(req.get("ts", 0)) < 120 and self.window:
                            try:
                                self.window.restore()
                                self.window.show()
                            except Exception:
                                pass
                            self.window.evaluate_js(f"window.onOpenUrl && window.onOpenUrl({json.dumps(url)})")
                except Exception as e:
                    log_startup(f"open request: {e}")
                time.sleep(1.0)

        threading.Thread(target=loop, daemon=True).start()

    def _control(self, cmd):
        if self.worker_crawl_id:
            from crawl_store import write_control
            write_control(self.worker_crawl_id, cmd)
            return True
        return False

    def stop_scan(self):
        if self._control("stop"):
            return {"status": "stopped"}
        if self.crawler:
            self.crawler.stop()
            return {"status": "stopped"}
        return {"status": "not_running"}
        
    def pause_scan(self):
        if self._control("pause"):
            return {"status": "paused"}
        if self.crawler:
            self.crawler.pause()
            return {"status": "paused"}
        return {"status": "not_running"}
        
    def resume_scan(self):
        if self._control("resume"):
            return {"status": "resumed"}
        if self.crawler:
            self.crawler.resume()
            return {"status": "resumed"}
        return {"status": "not_running"}

    def _on_result(self, result):
        if self.window:
            self.window.evaluate_js(f"window.onScanResult({json.dumps(result)})")

    def _on_progress(self, progress):
        if self.window:
            self.window.evaluate_js(f"window.onScanProgress({json.dumps(progress)})")

    def _on_finish(self, stats):
        if self.window:
            self.window.evaluate_js(f"window.onScanFinish({json.dumps(stats)})")

    def analyze_with_gemini(self, data, custom_prompt="", settings=None):
        """AI analytics with the provider chosen in Integrations (Gemini / Claude / OpenAI / DeepSeek)."""
        if settings is None:
            settings = {}

        from llm_providers import provider_settings, PROVIDERS
        provider, api_key, model = provider_settings(settings)
        serpstat_key = settings.get("serpstatApiKey", "") if settings.get("serpstatEnabled", True) else ""
        serpstat_region = settings.get("serpstatRegion", "g_ua")

        # Run in a separate thread so it doesn't block UI
        def run_analysis():
            def on_chunk(chunk):
                if self.window:
                    self.window.evaluate_js(f"window.onGeminiChunk({json.dumps(chunk)})")

            try:
                label = PROVIDERS[provider]["label"]
                on_chunk({"type": "status", "message": f"Аналіз даних ШІ ({label})..."})

                if provider == "gemini":
                    if self.analyzer is None:
                        from gemini_api import GeminiAnalyzer
                        self.analyzer = GeminiAnalyzer()
                    self.analyzer.set_model(model)
                    if api_key:
                        self.analyzer.set_api_key(api_key)
                    self.analyzer.set_serpstat_config(serpstat_key, serpstat_region)
                    response = self.analyzer.analyze(data, custom_prompt, on_chunk)
                else:
                    from llm_providers import ChatAnalyzer
                    from gemini_api import build_analysis_prompt, prepare_data_summary
                    sig = (provider, api_key, model)
                    if getattr(self, "_chat_sig", None) != sig or getattr(self, "chat_analyzer", None) is None:
                        self.chat_analyzer = ChatAnalyzer(provider, api_key, model)
                        self._chat_sig = sig
                    ca = self.chat_analyzer
                    ca.set_serpstat_config(serpstat_key, serpstat_region)
                    status = lambda m: on_chunk({"type": "status", "message": m})
                    try:
                        if custom_prompt and getattr(ca, "analysis_done", False):
                            status("Відправляю запит до ШІ...")
                            text = ca.send(custom_prompt, status)
                        else:
                            ca.reset()
                            status("Генерую звіт...")
                            prompt = build_analysis_prompt(data, prepare_data_summary(data))
                            if not serpstat_key:
                                prompt += "\n(Інструменти Serpstat зараз недоступні - аналізуй лише дані таблиці.)"
                            if custom_prompt:
                                prompt += "\n\nДодаткове запитання користувача: " + custom_prompt
                            text = ca.send(prompt, status)
                            ca.analysis_done = True
                    except Exception:
                        # a failed first analysis must not leave a half-started chat behind
                        if not getattr(ca, "analysis_done", False):
                            ca.reset()
                        raise
                    response = {"type": "complete", "content": text}

                if self.window:
                    self.window.evaluate_js(f"window.onGeminiComplete({json.dumps(response)})")
            except Exception as e:
                if self.window:
                    self.window.evaluate_js(f"window.onGeminiError({json.dumps(str(e))})")

        threading.Thread(target=run_analysis, daemon=True).start()
        return {"status": "started"}

    def auto_detect_seo_rules(self, url, api_key):
        def run_detect():
            try:
                settings = {}
                if os.path.exists(SETTINGS_FILE):
                    try:
                        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                            settings = json.load(f)
                    except Exception:
                        pass
                        
                from gemini_api import auto_detect_xpaths
                from llm_providers import provider_settings
                provider, p_key, p_model = provider_settings(settings)
                res = auto_detect_xpaths(url, p_key or (api_key if provider == "gemini" else ""), settings,
                                         provider=provider, model=p_model)
                
                # Robust extraction of the list
                suggestions = []
                if isinstance(res, list):
                    suggestions = res
                elif isinstance(res, dict):
                    for k, v in res.items():
                        if isinstance(v, list):
                            suggestions = v
                            break
                
                response_data = {"status": "success", "suggestions": suggestions, "raw_res": res}
            except Exception as e:
                response_data = {"status": "error", "message": str(e)}
                
            if self.window:
                self.window.evaluate_js(f"window.onAutoDetectComplete({json.dumps(response_data)})")
                
        threading.Thread(target=run_detect, daemon=True).start()
        return {"status": "started"}
    def start_initialization(self):
        log_startup("start_initialization called")
        if self.init_started:
            log_startup("init already started")
            return {"status": "started"}
        self.init_started = True
        
        def run_init():
            log_startup("run_init thread started")
            libs = [
                ("requests", lambda: __import__("requests")),
                ("bs4", lambda: __import__("bs4")),
                ("lxml.html", lambda: __import__("lxml.html")),
                ("lxml.html.soupparser", lambda: __import__("lxml.html.soupparser")),
                ("openpyxl", lambda: __import__("openpyxl")),
                ("google.generativeai", lambda: __import__("google.generativeai")),
                ("pandas", lambda: __import__("pandas")),
                ("gemini_api", lambda: __import__("gemini_api"))
            ]
            total = len(libs)
            for idx, (name, imp_fn) in enumerate(libs, 1):
                try:
                    self.init_module = name
                    t_start = time.time()
                    log_startup(f"Starting import: {name}")
                    imp_fn()
                    log_startup(f"Pre-imported {name} in {time.time() - t_start:.3f}s")
                except Exception as e:
                    log_startup(f"Failed to pre-import {name}: {e}")
                    log_startup(traceback.format_exc())
                
                self.init_progress = int((idx / total) * 100)
                log_startup(f"Progress updated to {self.init_progress}%")
            self.init_done = True
            log_startup("run_init thread finished")
                    
        threading.Thread(target=run_init, daemon=True).start()
        return {"status": "started"}

    def get_init_progress(self):
        return {
            "progress": self.init_progress,
            "module": self.init_module,
            "done": self.init_done
        }
    def copy_to_clipboard(self, text):
        try:
            import pandas as pd
            pd.io.clipboard.copy(text)
            return {"status": "success"}
        except Exception:
            try:
                platform_utils.copy_text(text)
                return {"status": "success"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

    def save_settings(self, settings):
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(settings, f, ensure_ascii=False, indent=2)
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def load_settings(self):
        try:
            if os.path.exists(SETTINGS_FILE):
                with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                    settings = json.load(f)
                return {"status": "success", "settings": settings}
            return {"status": "not_found"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def _export_source(self, data, crawl_id=None):
        """-> (keys, rows iterable, total). With crawl_id the rows come from the crawl file (all of them),
        not from the window (which keeps at most UI_ROW_CAP rows)."""
        if crawl_id:
            try:
                from crawl_store import CrawlStore
                store = CrawlStore.open(crawl_id)
                sem = store.semantic_map() if hasattr(store, "semantic_map") else {}
                keys, total = {}, 0
                for batch in store.iter_results():
                    for r in batch:
                        total += 1
                        for k in r.keys():
                            keys.setdefault(k, None)
                if sem:
                    for k in next(iter(sem.values())).keys():
                        keys.setdefault(k, None)

                def gen():
                    for batch in store.iter_results():
                        for r in batch:
                            if sem and r.get("url") in sem:
                                r.update(sem[r["url"]])
                            _flatten_row(r)
                            yield r
                if total:
                    return list(keys), gen(), total
            except Exception as e:
                log_startup(f"export from crawl file failed, using window data: {e}")
        return _all_keys(data or []), data or [], len(data or [])

    def _links_source(self, crawl_id):
        """-> (keys, rows, total) of all links of the crawl, or None (no crawl / made before 1.2)."""
        if not crawl_id:
            return None
        try:
            import linkgraph
            con, ok = self._graph(crawl_id)
            if not ok:
                con.close()
                return None
            total = con.execute("SELECT COUNT(*) FROM links WHERE kind <> 2").fetchone()[0]
            if not total:
                con.close()
                return None
            keys = ["Звідки", "Куди", "Анкор", "Зона", "rel", "Тип", "Кількість", "Код", "Кінцевий код", "Статус перевірки"]

            def gen():
                try:
                    for row in linkgraph.iter_all_links(con):
                        yield row
                finally:
                    con.close()
            return keys, gen(), total
        except Exception as e:
            log_startup(f"links export failed: {e}")
            return None

    def export_csv(self, data, path=None, crawl_id=None):
        if not path:
            path = self.window.create_file_dialog(webview.SAVE_DIALOG, directory='', save_filename='export.csv')
            if not path:
                return {"status": "cancelled"}
            path = path[0]
            
        if not path.lower().endswith('.csv'):
            path += '.csv'
            
        def run_export():
            try:
                keys, rows, total = self._export_source(data, crawl_id)
                if not total:
                    if self.window: self.window.evaluate_js(f"window.onExportError('No data to export')")
                    return
                with open(path, 'w', newline='', encoding='utf-8-sig') as output_file:
                    dict_writer = csv.DictWriter(output_file, fieldnames=keys, restval='', extrasaction='ignore')
                    dict_writer.writeheader()
                    for i, row in enumerate(rows):
                        dict_writer.writerow(row)
                        if i % 500 == 0 and self.window:
                            self.window.evaluate_js(f"window.onExportProgress({i}, {total})")

                # all links between pages: one row per link, so it goes to a second file next to the first
                links = self._links_source(crawl_id)
                if links:
                    lkeys, lrows, ltotal = links
                    lpath = path[:-4] + " - посилання.csv"
                    with open(lpath, 'w', newline='', encoding='utf-8-sig') as f:
                        w = csv.DictWriter(f, fieldnames=lkeys, restval='', extrasaction='ignore')
                        w.writeheader()
                        for i, row in enumerate(lrows):
                            w.writerow(row)
                            if i % 5000 == 0 and self.window:
                                self.window.evaluate_js(f"window.onExportProgress({i}, {ltotal})")

                if self.window: self.window.evaluate_js(f"window.onExportSuccess('{path.replace(chr(92), '/')}')")
            except Exception as e:
                if self.window: self.window.evaluate_js(f"window.onExportError({json.dumps(str(e))})")
                
        threading.Thread(target=run_export, daemon=True).start()
        return {"status": "started"}

    def export_excel(self, data, path=None, crawl_id=None):
        if not path:
            path = self.window.create_file_dialog(webview.SAVE_DIALOG, directory='', save_filename='export.xlsx')
            if not path:
                return {"status": "cancelled"}
            path = path[0]
            
        if not path.lower().endswith('.xlsx'):
            path += '.xlsx'
            
        def run_export():
            try:
                import openpyxl
                wb = openpyxl.Workbook(write_only=True)
                ws = wb.create_sheet("Сторінки")
                keys, rows, total = self._export_source(data, crawl_id)
                if not total:
                    wb.save(path)
                    if self.window: self.window.evaluate_js(f"window.onExportSuccess('{path.replace(chr(92), '/')}')")
                    return
                ws.append(keys)
                for i, row in enumerate(rows):
                    if i >= 1048575:
                        break  # Excel sheet row limit
                    ws.append([str(row.get(k, '')) for k in keys])
                    if i % 500 == 0 and self.window:
                        self.window.evaluate_js(f"window.onExportProgress({i}, {total})")

                # second sheet: all links between pages (from, to, anchor, zone, rel, code)
                links = self._links_source(crawl_id)
                if links:
                    lkeys, lrows, ltotal = links
                    ls = wb.create_sheet("Посилання")
                    ls.append(lkeys)
                    for i, row in enumerate(lrows):
                        if i >= 1048574:
                            ls.append([f"… ще {ltotal - i} посилань не вмістилось у лист Excel — збережіть у CSV"])
                            break
                        ls.append(["" if row.get(k) is None else row.get(k) for k in lkeys])
                        if i % 5000 == 0 and self.window:
                            self.window.evaluate_js(f"window.onExportProgress({i}, {ltotal})")

                wb.save(path)
                if self.window: self.window.evaluate_js(f"window.onExportSuccess('{path.replace(chr(92), '/')}')")
            except Exception as e:
                if self.window: self.window.evaluate_js(f"window.onExportError({json.dumps(str(e))})")
                
        threading.Thread(target=run_export, daemon=True).start()
        return {"status": "started"}
        
    def copy_to_clipboard(self, text):
        try:
            platform_utils.copy_text(text)
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def save_project(self, data, queue, stats, settings=None):
        path = self.window.create_file_dialog(webview.SAVE_DIALOG, directory='', save_filename='project.shafa')
        if not path:
            return {"status": "cancelled"}
        path = path[0]
        if not path.lower().endswith('.shafa'):
            path += '.shafa'
            
        try:
            project_data = {
                "results": data,
                "queue": queue,
                "stats": stats,
                "settings": settings
            }
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(project_data, f, ensure_ascii=False)
            return {"status": "success", "path": path}
        except Exception as e:
            return {"status": "error", "message": str(e)}
            
    def load_project(self):
        file_types = ('Shafa Project (*.shafa)', 'All files (*.*)')
        paths = self.window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False, file_types=file_types)
        if not paths:
            return {"status": "cancelled"}
        try:
            with open(paths[0], 'r', encoding='utf-8') as f:
                project_data = json.load(f)
            return {"status": "success", "data": project_data}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def import_urls(self):
        file_types = ('Text Files (*.txt)', 'All files (*.*)')
        paths = self.window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False, file_types=file_types)
        if paths and len(paths) > 0:
            try:
                with open(paths[0], 'r', encoding='utf-8') as f:
                    content = f.read()
                return {"status": "success", "content": content}
            except Exception as e:
                return {"status": "error", "message": str(e)}
        return {"status": "cancelled"}

if __name__ == '__main__':
    log_startup("Main block started")
def _resource_path(*parts):
    """Path to a bundled resource both when run from source and from a PyInstaller build."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


def _app_icon_path():
    for name in (("icon.ico", "icon.png") if sys.platform == "win32" else ("icon.png",)):
        p = _resource_path("ui", name)
        if os.path.exists(p):
            return p
    return None


def _set_windows_app_id():
    """Without an explicit AppUserModelID Windows groups the window under python/Qt
    and shows a blank (or Python) icon in the taskbar."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Shafa.SEOZond.App")
    except Exception as e:
        log_startup(f"AppUserModelID failed: {e}")


def _hold_ui_mutex():
    """Lets the background worker / ZONDik know that the window is already open.
    -> (handle, already_open)"""
    if sys.platform != "win32":
        h = platform_utils.hold_ui_lock()
        return h, h is None and platform_utils.ui_lock_taken()
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.CreateMutexW(None, False, "SEOZond.UI.Instance")
        return h, k32.GetLastError() == 183          # ERROR_ALREADY_EXISTS
    except Exception:
        return None, False


def _arg_value(flag):
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return None


def start_app():
    log_startup("start_app called")
    global _UI_MUTEX
    open_url = _arg_value("--open-url")
    _UI_MUTEX, already_open = _hold_ui_mutex()
    if open_url and already_open:
        # the window is already open: hand the page over to it instead of starting a second copy
        try:
            path = os.path.join(platform_utils.data_dir(), "open_request.json")
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump({"url": open_url, "ts": time.time()}, f)
            os.replace(path + ".tmp", path)
        except Exception as e:
            log_startup(f"open-url handover failed: {e}")
        return
    _set_windows_app_id()
    icon_path = _app_icon_path()
    log_startup(f"Icon path: {icon_path}")
    api = Api()
    api.pending_open_url = open_url
    # ZONDik: (re)register the Chrome module on every start, so a moved program folder keeps working
    try:
        reg = api.zondik_status()
        log_startup(f"ZONDik registration: {reg.get('status')} {reg.get('message', '')}")
    except Exception as e:
        log_startup(f"ZONDik registration failed: {e}")
    api._watch_open_requests()
    log_startup("Creating webview window")
    # The UI is served from a fixed local address, so the embedded browser caches it.
    # Adding the file's modification time to the URL forces a fresh copy after every update.
    try:
        ui_version = int(os.path.getmtime(_resource_path("ui", "index.html")))
    except OSError:
        ui_version = int(time.time())
    ui_url = f'ui/index.html?v={ui_version}'
    log_startup(f"UI url: {ui_url}")
    window = webview.create_window('SEO ZOND', ui_url, width=1300, height=800, min_size=(1000, 600), js_api=api)
    api.set_window(window)
    
    def on_loaded():
        log_startup("webview on_loaded fired")
        
    def on_closed():
        log_startup("webview on_closed fired")
        
    window.events.loaded += on_loaded
    window.events.closed += on_closed
    
    log_startup("Starting webview")
    # macOS: native WebKit window (Dock icon comes from the .app bundle); elsewhere: Qt
    gui = None if sys.platform == "darwin" else 'qt'
    try:
        webview.start(gui=gui, private_mode=False, icon=icon_path)
    except TypeError:
        # very old pywebview without the icon argument
        webview.start(gui=gui, private_mode=False)
    log_startup("Webview stopped")

if __name__ == '__main__':
    log_startup("Script execution started")
    start_app()
