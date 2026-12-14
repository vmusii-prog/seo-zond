import time
t0 = time.time()
def log_startup(msg):
    try:
        with open("startup.log", "a", encoding="utf-8") as f:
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

# Explicit imports for PyInstaller to bundle Qt GUI backend
import PySide6.QtCore
import PySide6.QtGui
import PySide6.QtWebEngineCore
import PySide6.QtWebEngineWidgets
import PySide6.QtWidgets

# Force unique cache directory to prevent WebView2 lockups on subsequent launches
os.environ["WEBVIEW2_USER_DATA_FOLDER"] = os.path.join(tempfile.gettempdir(), f"seo_zond_{uuid.uuid4().hex}")

from crawler import Crawler
log_startup("Imports finished")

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

    def open_help(self):
        log_startup("open_help called")
        html_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ui', 'help.html')
        import webbrowser
        webbrowser.open(f'file:///{html_file}'.replace('\\', '/'))

    def set_window(self, window):
        self.window = window

    def start_scan(self, urls, settings):
        if self.crawler and self.crawler.is_running:
            return {"status": "already_running"}
        
        self.crawler = Crawler(urls, settings, self._on_result, self._on_progress, self._on_finish)
        self.crawler.start()
        return {"status": "started"}

    def stop_scan(self):
        if self.crawler:
            self.crawler.stop()
            return {"status": "stopped"}
        return {"status": "not_running"}
        
    def pause_scan(self):
        if self.crawler:
            self.crawler.pause()
            return {"status": "paused"}
        return {"status": "not_running"}
        
    def resume_scan(self):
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
        if settings is None:
            settings = {}
            
        api_key = settings.get("geminiApiKey", "")
        serpstat_key = settings.get("serpstatApiKey", "")
        serpstat_region = settings.get("serpstatRegion", "g_ua")

        # Run in a separate thread so it doesn't block UI
        def run_analysis():
            def on_chunk(chunk):
                if self.window:
                    self.window.evaluate_js(f"window.onGeminiChunk({json.dumps(chunk)})")
            
            try:
                on_chunk({"type": "status", "message": "Аналіз даних ШІ..."})

                # 2. Run Gemini analysis
                if self.analyzer is None:
                    from gemini_api import GeminiAnalyzer
                    self.analyzer = GeminiAnalyzer()
                    
                # Update api key if provided
                if api_key:
                    self.analyzer.set_api_key(api_key)
                
                # Update Serpstat keys for tools if enabled
                if settings.get("serpstatEnabled", True):
                    self.analyzer.set_serpstat_config(serpstat_key, serpstat_region)
                else:
                    self.analyzer.set_serpstat_config("", serpstat_region)
                    
                response = self.analyzer.analyze(data, custom_prompt, on_chunk)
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
                if os.path.exists("settings.json"):
                    try:
                        with open("settings.json", "r", encoding="utf-8") as f:
                            settings = json.load(f)
                    except Exception:
                        pass
                        
                from gemini_api import auto_detect_xpaths
                res = auto_detect_xpaths(url, api_key, settings)
                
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
                import subprocess
                subprocess.run(['clip.exe'], input=text.encode('utf-16le'), check=True)
                return {"status": "success"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

    def save_settings(self, settings):
        try:
            with open("settings.json", "w", encoding="utf-8") as f:
                json.dump(settings, f, ensure_ascii=False, indent=2)
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def load_settings(self):
        try:
            if os.path.exists("settings.json"):
                with open("settings.json", "r", encoding="utf-8") as f:
                    settings = json.load(f)
                return {"status": "success", "settings": settings}
            return {"status": "not_found"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def export_csv(self, data, path=None):
        if not path:
            path = self.window.create_file_dialog(webview.SAVE_DIALOG, directory='', save_filename='export.csv')
            if not path:
                return {"status": "cancelled"}
            path = path[0]
            
        if not path.lower().endswith('.csv'):
            path += '.csv'
            
        def run_export():
            try:
                if not data:
                    if self.window: self.window.evaluate_js(f"window.onExportError('No data to export')")
                    return
                
                keys = _all_keys(data)
                total = len(data)
                with open(path, 'w', newline='', encoding='utf-8') as output_file:
                    dict_writer = csv.DictWriter(output_file, fieldnames=keys, restval='', extrasaction='ignore')
                    dict_writer.writeheader()
                    for i, row in enumerate(data):
                        dict_writer.writerow(row)
                        if i % 500 == 0 and self.window:
                            self.window.evaluate_js(f"window.onExportProgress({i}, {total})")
                            
                if self.window: self.window.evaluate_js(f"window.onExportSuccess('{path.replace(chr(92), '/')}')")
            except Exception as e:
                if self.window: self.window.evaluate_js(f"window.onExportError({json.dumps(str(e))})")
                
        threading.Thread(target=run_export, daemon=True).start()
        return {"status": "started"}

    def export_excel(self, data, path=None):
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
                ws = wb.create_sheet()
                if not data:
                    wb.save(path)
                    if self.window: self.window.evaluate_js(f"window.onExportSuccess('{path.replace(chr(92), '/')}')")
                    return
                    
                keys = _all_keys(data)
                ws.append(keys)
                total = len(data)
                for i, row in enumerate(data):
                    ws.append([str(row.get(k, '')) for k in keys])
                    if i % 500 == 0 and self.window:
                        self.window.evaluate_js(f"window.onExportProgress({i}, {total})")
                        
                wb.save(path)
                if self.window: self.window.evaluate_js(f"window.onExportSuccess('{path.replace(chr(92), '/')}')")
            except Exception as e:
                if self.window: self.window.evaluate_js(f"window.onExportError({json.dumps(str(e))})")
                
        threading.Thread(target=run_export, daemon=True).start()
        return {"status": "started"}
        
    def copy_to_clipboard(self, text):
        import subprocess
        try:
            subprocess.run(['clip.exe'], input=text.encode('utf-16le'), check=True)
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
    for name in ("icon.ico", "icon.png"):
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


def start_app():
    log_startup("start_app called")
    _set_windows_app_id()
    icon_path = _app_icon_path()
    log_startup(f"Icon path: {icon_path}")
    api = Api()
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
    try:
        webview.start(gui='qt', private_mode=False, icon=icon_path)
    except TypeError:
        # very old pywebview without the icon argument
        webview.start(gui='qt', private_mode=False)
    log_startup("Webview stopped")

if __name__ == '__main__':
    log_startup("Script execution started")
    start_app()
