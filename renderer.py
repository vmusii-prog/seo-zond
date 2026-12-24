"""
JavaScript rendering for SEO ZOND.

Pages are opened in a real headless browser (Playwright). By default it uses the
Microsoft Edge / Google Chrome already installed on the computer, so nothing big
has to be downloaded. Falls back to Playwright's own Chromium if it is installed.

All browser work happens on ONE background thread with its own asyncio loop;
crawler worker threads call Renderer.fetch(url) which blocks until the page is ready.
"""
import asyncio
import os
import sys
import threading
from urllib.parse import urlparse


class RenderedResponse:
    """Minimal requests.Response look-alike so the crawler code can stay the same."""

    def __init__(self, url, final_url, status_code, headers, text, redirected, chain=None):
        self.url = final_url or url
        self.status_code = status_code
        self.headers = _CaseInsensitive(headers or {})
        self.text = text or ""
        self.content = self.text.encode("utf-8")
        # non-empty history == there was a redirect (same as in requests)
        self.history = [url] if redirected else []
        # every hop with its code: [{"url", "code"}] (empty without redirects), like crawler._fetch
        self.zond_chain = chain or []


class _CaseInsensitive(dict):
    def __init__(self, d):
        super().__init__({k.lower(): v for k, v in d.items()})

    def get(self, key, default=None):
        return super().get(key.lower(), default)

    def __getitem__(self, key):
        return super().__getitem__(key.lower())


class RendererError(Exception):
    pass


# Resource types that are never needed to build the DOM -> blocked to save time
_BLOCK_TYPES = {"image", "media", "font"}


class Renderer:
    def __init__(self, user_agent=None, cookies=None, proxy=None, concurrency=3,
                 wait_ms=1000, timeout_ms=30000, block_resources=True):
        self.user_agent = user_agent
        self.cookies = cookies or {}
        self.proxy = proxy
        self.concurrency = max(1, int(concurrency))
        self.wait_ms = max(0, int(wait_ms))
        self.timeout_ms = max(5000, int(timeout_ms))
        self.block_resources = block_resources

        self.browser_name = None
        self._loop = None
        self._thread = None
        self._ready = threading.Event()
        self._start_error = None
        self._pw = None
        self._browser = None
        self._context = None
        self._sem = None
        self._cookie_origins = set()

    # ------------------------------------------------------------ lifecycle

    def start(self):
        # In a --windowed (no console) exe sys.stderr is None, Playwright needs a real file
        for name in ("stdout", "stderr"):
            if getattr(sys, name) is None:
                setattr(sys, name, open(os.devnull, "w"))
        self._thread = threading.Thread(target=self._thread_main, daemon=True)
        self._thread.start()
        self._ready.wait(120)
        if self._start_error:
            raise RendererError(self._start_error)
        if not self._ready.is_set():
            raise RendererError("Браузер не запустився за 120 с")

    def _thread_main(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._astart())
        except Exception as e:
            self._start_error = str(e)
            self._ready.set()
            return
        self._ready.set()
        self._loop.run_forever()
        # cleanup after stop()
        try:
            self._loop.run_until_complete(self._aclose())
        except Exception:
            pass
        self._loop.close()

    async def _astart(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            raise RendererError("Не встановлено бібліотеку playwright (pip install playwright)")

        self._pw = await async_playwright().start()
        launch_kwargs = {"headless": True}
        if self.proxy:
            launch_kwargs["proxy"] = {"server": self.proxy}

        errors = []
        # Windows: 1) Edge (always present), 2) Chrome; macOS: Chrome first; last: Playwright's own Chromium
        order = [("msedge", "Microsoft Edge"), ("chrome", "Google Chrome")]
        if sys.platform == "darwin":
            order.reverse()
        for channel, name in order + [(None, "Chromium")]:
            try:
                kw = dict(launch_kwargs)
                if channel:
                    kw["channel"] = channel
                self._browser = await self._pw.chromium.launch(**kw)
                self.browser_name = name
                break
            except Exception as e:
                errors.append(f"{name}: {str(e).splitlines()[0][:150]}")
        if not self._browser:
            await self._pw.stop()
            raise RendererError("Не знайдено браузер для рендерингу JS: встановіть Google Chrome або Microsoft Edge. " + " | ".join(errors))

        ctx_kwargs = {"ignore_https_errors": True, "java_script_enabled": True}
        if self.user_agent:
            ctx_kwargs["user_agent"] = self.user_agent
        self._context = await self._browser.new_context(**ctx_kwargs)
        if self.block_resources:
            await self._context.route("**/*", self._route)
        self._sem = asyncio.Semaphore(self.concurrency)

    async def _route(self, route):
        try:
            if route.request.resource_type in _BLOCK_TYPES:
                await route.abort()
            else:
                await route.continue_()
        except Exception:
            pass

    async def _aclose(self):
        for obj in (self._context, self._browser):
            try:
                if obj:
                    await obj.close()
            except Exception:
                pass
        try:
            if self._pw:
                await self._pw.stop()
        except Exception:
            pass

    def stop(self):
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(timeout=15)

    # ------------------------------------------------------------ rendering

    def fetch(self, url):
        """Blocking call from any thread. Returns RenderedResponse or raises."""
        if not self._loop or not self._loop.is_running():
            raise RendererError("Браузер не запущено")
        fut = asyncio.run_coroutine_threadsafe(self._afetch(url), self._loop)
        return fut.result(timeout=self.timeout_ms / 1000 + self.wait_ms / 1000 + 30)

    async def _ensure_cookies(self, url):
        if not self.cookies:
            return
        p = urlparse(url)
        host = p.netloc.lower().split(":")[0]
        host = host[4:] if host.startswith("www.") else host
        doms = getattr(self, "cookie_domains", None)
        if doms is not None and not any(host == d or host.endswith("." + d) for d in doms):
            return          # cookies only for the crawled site
        origin = f"{p.scheme}://{p.netloc}"
        if origin in self._cookie_origins:
            return
        self._cookie_origins.add(origin)
        await self._context.add_cookies([{"name": k, "value": v, "url": origin} for k, v in self.cookies.items()])

    async def _afetch(self, url):
        async with self._sem:
            await self._ensure_cookies(url)
            page = await self._context.new_page()
            try:
                response = await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                # let the JS framework render: wait for the network to calm down (bounded)
                try:
                    await page.wait_for_load_state("networkidle", timeout=min(5000, self.timeout_ms))
                except Exception:
                    pass
                if self.wait_ms:
                    await page.wait_for_timeout(self.wait_ms)
                html = await page.content()
                final_url = page.url
                status, headers, redirected = 200, {"content-type": "text/html"}, False
                chain = []
                if response is not None:
                    status = response.status
                    try:
                        headers = await response.all_headers()
                    except Exception:
                        headers = response.headers
                    redirected = response.request.redirected_from is not None
                    # walk back through the redirect requests: every hop with its own code
                    hops = []
                    req = response.request.redirected_from
                    while req is not None and len(hops) < 30:
                        code = None
                        try:
                            r = await req.response()
                            code = r.status if r is not None else None
                        except Exception:
                            pass
                        hops.append({"url": req.url, "code": code})
                        req = req.redirected_from
                    if hops:
                        chain = list(reversed(hops)) + [{"url": response.url, "code": status}]
                if not redirected and final_url.rstrip("/") != url.rstrip("/"):
                    redirected = True  # JS / meta-refresh redirect
                    if not chain:
                        chain = [{"url": url, "code": status}]
                    chain.append({"url": final_url, "code": None, "via": "js"})
                return RenderedResponse(url, final_url, status, headers, html, redirected, chain)
            finally:
                try:
                    await page.close()
                except Exception:
                    pass
