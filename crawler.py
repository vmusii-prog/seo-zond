import requests
from bs4 import BeautifulSoup, SoupStrainer
import threading
import time
import gzip
from urllib.parse import urlparse, urljoin, urlunparse
import re
from collections import deque
import concurrent.futures
import heapq
import itertools

import linkgraph
from crawl_store import INFO_PAGE, INFO_TRANSIT

# Links to files like these are never used as "transit" pages - they can't contain links
ASSET_EXT_RE = re.compile(
    r'\.(jpe?g|png|gif|webp|svg|ico|bmp|avif|tiff?|css|js|mjs|json|xml|gz|zip|rar|7z|tar|pdf|docx?|xlsx?|pptx?|csv|'
    r'mp3|mp4|m4a|avi|mov|webm|wav|ogg|woff2?|ttf|otf|eot|txt|exe|apk|dmg)$', re.I)

# Safety cap for the queue of non-matching ("transit") links waiting to be visited
TRANSIT_QUEUE_LIMIT = 50000


def _local_name(tag):
    if not isinstance(tag, str):
        return ""
    return tag.rsplit('}', 1)[-1].lower()


class Crawler:
    def __init__(self, urls, settings, on_result_cb, on_progress_cb, on_finish_cb):
        self.settings = settings
        self.on_result_cb = on_result_cb
        self.on_progress_cb = on_progress_cb
        self.on_finish_cb = on_finish_cb
        self.is_running = False
        self.pause_event = threading.Event()
        self.pause_event.set()  # Not paused by default
        self.thread = None

        # 'list'    - only the given URLs
        # 'spider'  - follow links from the start URL
        # 'sitemap' - take URLs from sitemap.xml (optionally follow links from them too)
        self.mode = self.settings.get("crawlMode", "list")
        # 'spider' covers the whole site with all its subdomains; 'subdomain' is Spider within the start host only
        self.include_subdomains = self.mode == "spider"
        if self.mode == "subdomain":
            self.mode = "spider"
        self.start_urls = [u.strip() for u in urls if u and u.strip()]

        try:
            self.max_urls = max(1, int(self.settings.get("maxUrls", 10000) or 10000))
        except (TypeError, ValueError):
            self.max_urls = 10000
        try:
            self.transit_budget = max(0, int(self.settings.get("transitBudget", 50)))
        except (TypeError, ValueError):
            self.transit_budget = 50

        self.sitemap_urls_only = bool(self.settings.get("sitemapUrlsOnly", False))
        # JavaScript rendering through a headless browser (Edge/Chrome)
        self.render_js = bool(self.settings.get("renderJs", False))
        self.renderer = None
        self.render_status = ""
        # crash-safe autosave (crawl_store.CrawlStore), set by main.py
        self.store = None
        self.collect_text = bool(self.settings.get("semanticCollect", True))
        self.resume_from_store = False  # True -> continue a saved crawl instead of starting fresh
        self.user_stopped = False
        self._ua = None
        self._cookies = {}
        self._proxy = None
        self.sitemap_follow_links = bool(self.settings.get("sitemapFollowLinks", False))
        # 1.2: link graph, codes of every link target, post-crawl metrics
        self.check_external = bool(self.settings.get("checkExternalLinks", True))
        self.sitemap_found = False
        self.sitemap_set_recorded = False
        self.follow_links = self.mode == "spider" or (self.mode == "sitemap" and self.sitemap_follow_links)

        self.include_rules = self._parse_rules(self.settings.get("includeRules", []))
        self.exclude_rules = self._parse_rules(self.settings.get("excludeRules", []))

        self.lock = threading.Lock()
        # Pages that match the Include rules (or every page when there are no Include rules).
        # These are the pages that end up in the report.
        self.q_match = deque()
        # Pages that do NOT match the Include rules. They are fetched only to find links
        # to matching pages and are never shown in the report.
        # Priority queue: links found on pages with MORE matching links go first
        # (a category page listing 50 products is a better place to look than a /help/ page).
        self.q_transit = []      # heap of (-score, seq, url)
        self._seq = itertools.count()
        self.forced = set()      # start URLs: always fetched even if they don't match the rules
        self.seen = set()        # every URL that was ever put into any queue
        self.matched_count = 0   # matching URLs put into the queue (= "total" in the UI)
        self.transit_spent = 0   # transit pages fetched since the last NEW matching URL was found
        self.lastmod = {}        # url -> lastmod (sitemap mode)
        self.sitemap_summary = ""

        self.base_domains = set()
        if self.mode == "spider":
            for u in self.start_urls:
                self._add_base_domain(u)

        self.stats = {
            "total": len(self.start_urls) if self.mode == "list" else 0,
            "processed": 0,
            "errors": 0,
            "redirects": 0,
            "noindex": 0,
            "without_seo": 0,
            "transit": 0,
            "transit_left": self.transit_budget,
            "phase": "crawl",
            "message": ""
        }
        self.results_batch = []
        self.last_update_time = time.time()

    # ------------------------------------------------------------------ control

    def start(self):
        self.is_running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.user_stopped = True
        self.is_running = False
        self.pause_event.set()  # Unblock if paused to allow exit

    def pause(self):
        self.pause_event.clear()

    def resume(self):
        self.pause_event.set()

    # ------------------------------------------------------------------ rules / urls

    @staticmethod
    def _parse_rules(rules_list):
        parsed = []
        for r in rules_list or []:
            val = (r.get("value", "") if isinstance(r, dict) else str(r)).strip()
            if not val:
                continue
            if "," in val:
                # Treat as comma-separated substrings
                parts = [p.strip() for p in val.split(",") if p.strip()]
                if parts:
                    parsed.append({"type": "substrings", "value": parts})
            else:
                # Treat as Regex
                try:
                    parsed.append({"type": "regex", "value": re.compile(val)})
                except re.error:
                    # Fallback to single substring if regex is invalid
                    parsed.append({"type": "substrings", "value": [val]})
        return parsed

    @staticmethod
    def _matches_rule(url, rule):
        if rule["type"] == "substrings":
            return any(sub in url for sub in rule["value"])
        if rule["type"] == "regex":
            return bool(rule["value"].search(url))
        return False

    def _is_excluded(self, url):
        return any(self._matches_rule(url, r) for r in self.exclude_rules)

    def _is_included(self, url):
        if not self.include_rules:
            return True
        return any(self._matches_rule(url, r) for r in self.include_rules)

    def _is_allowed_by_rules(self, url, include_rules=None, exclude_rules=None):
        # kept for backwards compatibility
        return not self._is_excluded(url) and self._is_included(url)

    @staticmethod
    def _normalize(url):
        """Strip #fragment, lowercase scheme/host, '' path -> '/'. Returns None for non-http links."""
        try:
            url = url.strip().split('#')[0]
            p = urlparse(url)
        except Exception:
            return None
        if p.scheme.lower() not in ("http", "https") or not p.netloc:
            return None
        return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path or "/", p.params, p.query, ""))

    @staticmethod
    def _bare_host(netloc):
        netloc = netloc.lower()
        return netloc[4:] if netloc.startswith("www.") else netloc

    def _add_base_domain(self, url):
        netloc = urlparse(url).netloc
        if netloc:
            host = linkgraph.bare_host(netloc)
            self.base_domains.add(linkgraph.root_domain(host) if self.include_subdomains else host)

    def _domain_ok(self, url):
        return linkgraph.host_in(urlparse(url).netloc, self.base_domains, self.include_subdomains)

    # ------------------------------------------------------------------ queues (call under self.lock)

    def _save_url(self, url, kind, score=0, extra=None):
        if self.store:
            self.store.add_url(url, kind, score, extra)

    def _enqueue_match(self, url, extra=None):
        if url in self.seen or self.matched_count >= self.max_urls:
            return False
        self.seen.add(url)
        self.q_match.append(url)
        self.matched_count += 1
        self._save_url(url, 1, 0, extra)
        # A new matching page was found -> the search budget is refilled
        self.transit_spent = 0
        return True

    def _enqueue_start(self, raw_url):
        url = self._normalize(raw_url) or raw_url.strip()
        if url in self.seen:
            return
        if not self._is_excluded(url) and self._is_included(url):
            self._enqueue_match(url)
        else:
            # Start page does not match the Include rules: crawl it only to find links
            self.seen.add(url)
            self.forced.add(url)
            heapq.heappush(self.q_transit, (-10**9, next(self._seq), url))
            self._save_url(url, 2, 10**9)

    def _enqueue_links(self, raw_links, parent_is_match):
        """Classify links found on a page. Matching ones go to the report queue,
        the rest become transit candidates prioritised by how 'productive' the parent page is."""
        matching, transit = [], []
        uniq = set()
        for raw in raw_links:
            url = self._normalize(raw)
            if not url or url in uniq:
                continue
            uniq.add(url)
            if not self._domain_ok(url) or self._is_excluded(url):
                continue
            if self._is_included(url):
                matching.append(url)
            else:
                transit.append(url)

        for url in matching:
            self._enqueue_match(url)

        if self.transit_budget <= 0:
            return
        # score = number of matching links on the parent page (+ small bonus if parent itself matches)
        score = len(matching) * 2 + (1 if parent_is_match else 0)
        for url in transit:
            if url in self.seen:
                continue
            if ASSET_EXT_RE.search(urlparse(url).path):
                continue
            if len(self.q_transit) >= TRANSIT_QUEUE_LIMIT:
                break
            self.seen.add(url)
            heapq.heappush(self.q_transit, (-score, next(self._seq), url))
            self._save_url(url, 2, score)

    def _next_task(self):
        """Returns (url, is_transit) or None if there is nothing (allowed) left to crawl."""
        if self.q_match:
            return self.q_match.popleft(), False
        if self.q_transit:
            url = self.q_transit[0][2]
            if url in self.forced:
                heapq.heappop(self.q_transit)
                return url, True
            if self.transit_spent >= self.transit_budget:
                return None  # budget for searching is exhausted
            heapq.heappop(self.q_transit)
            self.transit_spent += 1
            return url, True
        return None

    def _transit_pending(self):
        return len(self.q_transit)

    # ------------------------------------------------------------------ session

    def _build_session(self):
        bot_type = self.settings.get("botType", "google_desktop")
        user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

        if bot_type == "google_desktop":
            user_agent = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
        elif bot_type == "google_mobile":
            user_agent = "Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/W.X.Y.Z Mobile Safari/537.36 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
        elif bot_type == "bing":
            user_agent = "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"
        elif bot_type == "custom":
            user_agent = self.settings.get("customUserAgent", user_agent) or user_agent

        cookies = {}
        for cookie in self.settings.get("cookies", []):
            c_name = cookie.get("name", "").strip()
            c_val = cookie.get("value", "").strip()
            if c_name:
                cookies[c_name] = c_val

        proxies = None
        if self.settings.get("proxyType", "none") == "custom":
            custom_proxy = self.settings.get("customProxy", "")
            if custom_proxy:
                proxies = {"http": custom_proxy, "https": custom_proxy}

        self._ua, self._cookies = user_agent, cookies
        self._proxy = proxies["http"] if proxies else None

        session = requests.Session()
        session.headers.update({"User-Agent": user_agent})
        session.max_redirects = 20
        # Cookies only for the crawled site (+ its subdomains): never send them to other hosts
        # (images on a CDN, external links, ...)
        self.cookie_domains = self._cookie_domains()
        if cookies:
            for dom in self.cookie_domains:
                for name, value in cookies.items():
                    session.cookies.set(name, value, domain="." + dom, path="/")
        if proxies:
            session.proxies.update(proxies)

        workers = self._workers()
        adapter = requests.adapters.HTTPAdapter(pool_connections=workers + 5, pool_maxsize=workers + 5)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def _cookie_domains(self):
        doms = set(self.base_domains)
        for u in self.start_urls[:2000]:
            try:
                h = linkgraph.bare_host(urlparse(u if "://" in u else "https://" + u).netloc)
            except Exception:
                h = ""
            if h:
                doms.add(h)
        return doms

    def _workers(self):
        try:
            return max(1, int(self.settings.get("speed", 5)))
        except (TypeError, ValueError):
            return 5

    # ------------------------------------------------------------------ progress

    def _emit_progress(self, force=False):
        now = time.time()
        if not force and now - self.last_update_time < 0.5:
            return
        if self.results_batch:
            batch, self.results_batch = self.results_batch, []
            self.on_result_cb(batch)
        if self.mode != "list":
            self.stats["total"] = self.matched_count
        self.stats["transit_left"] = max(0, self.transit_budget - self.transit_spent)
        self.on_progress_cb({
            "processed": self.stats["processed"],
            "total": self.stats["total"],
            "stats": dict(self.stats)
        })
        self.last_update_time = now

    # ------------------------------------------------------------------ main

    def _run(self):
        try:
            session = self._build_session()
            if self.resume_from_store and self.store:
                meta = self._restore()
                if self.mode == "sitemap" and not meta.get("sitemap_done"):
                    self._load_sitemaps(session)
                    self.store.set_meta(sitemap_done=True)
                if self.mode == "sitemap" and self.sitemap_urls_only:
                    self._report_sitemap_urls()
                    return
            elif self.mode == "sitemap":
                self._load_sitemaps(session)
                if self.store:
                    self.store.set_meta(sitemap_done=True)
                if not self.is_running:
                    return
                if self.sitemap_urls_only:
                    self._report_sitemap_urls()
                    return
                if self.follow_links:
                    with self.lock:
                        for u in list(self.q_match) + [t[2] for t in self.q_transit]:
                            self._add_base_domain(u)
                if not self.q_match and not self.q_transit:
                    return  # keep the sitemap error message
            elif self.mode == "spider":
                with self.lock:
                    for u in self.start_urls:
                        self._enqueue_start(u)
            else:  # list
                for u in self.start_urls:
                    u = u.split('#')[0]
                    if u not in self.seen:
                        self.seen.add(u)
                        self.q_match.append(u)
                        self.matched_count += 1
                        self._save_url(u, 1)
            if self.render_js:
                if not self._start_renderer():
                    return
            self.stats["phase"] = "crawl"
            self.stats["message"] = self.render_status if self.renderer else ""
            self._crawl_loop(session)
            if self.renderer and not self.stats["message"]:
                self.stats["message"] = self.render_status
            if self.mode == "sitemap" and not self.stats["message"]:
                self.stats["message"] = getattr(self, "sitemap_summary", "")
            crawl_message = self.stats["message"]
            if self.renderer:
                try:
                    self.renderer.stop()
                except Exception:
                    pass
                self.renderer = None
            self._post_crawl(session)
            extra = self.stats.pop("post_message", "")
            self.stats["message"] = " · ".join(x for x in (crawl_message, extra) if x)
        except Exception as e:
            self.stats["message"] = f"Помилка: {e}"
            self._crashed = True
        finally:
            self.is_running = False
            if self.store:
                try:
                    status = "error" if getattr(self, "_crashed", False) else ("stopped" if self.user_stopped else "finished")
                    if self.mode != "list":
                        self.stats["total"] = self.matched_count
                    self.store.set_meta(status=status, message=self.stats.get("message", ""), stats=dict(self.stats))
                    self._autosave(force=True)
                    self.store.close()
                except Exception:
                    pass
            if self.renderer:
                try:
                    self.renderer.stop()
                except Exception:
                    pass
            try:
                self._emit_progress(force=True)
            except Exception:
                pass
            self.on_finish_cb(self.stats)

    def _count_result(self, result):
        st = result.get("status", 0)
        self.stats["processed"] += 1
        if st == "Error" or (isinstance(st, str) and st.startswith("Error")) or (isinstance(st, int) and st >= 400):
            self.stats["errors"] += 1
        if result.get("redirect") and result.get("redirect") != "-":
            self.stats["redirects"] += 1
        if result.get("noindex") == "Так":
            self.stats["noindex"] += 1
        if result.get("seoLength", 0) == 0:
            self.stats["without_seo"] += 1

    def _autosave(self, force=False):
        if not self.store:
            return
        try:
            self.store.set_meta(processed=self.stats["processed"], total=self.matched_count,
                                transit=self.stats["transit"])
            if force:
                self.store.flush(force=True)
            else:
                before = self.store._last_flush
                self.store.maybe_flush()
                if self.store._last_flush == before:
                    return
            self.stats["saved_at"] = time.strftime("%H:%M:%S")
        except Exception as e:
            self.stats["saved_at"] = ""
            self.stats["save_error"] = str(e)

    def _restore(self):
        """Continue a saved crawl: rebuild queues from the store and send saved results to the UI."""
        store = self.store
        meta = store.meta()
        seen, q_match, q_transit, extras = store.load_frontier()
        with self.lock:
            self.seen = seen
            self.q_match = deque(q_match)
            self.q_transit = []
            for score, url in q_transit:
                heapq.heappush(self.q_transit, (-score, next(self._seq), url))
            counts = store.counts()
            self.matched_count = counts["matched"]
            self.stats["transit"] = counts["transit_done"]
            self.lastmod = {u: e.get("lastmod") for u, e in extras.items() if isinstance(e, dict) and e.get("lastmod")}
            if self.follow_links:
                for u in self.start_urls:
                    self._add_base_domain(u)
                if self.mode == "sitemap":
                    for u in list(self.seen)[:5000]:
                        self._add_base_domain(u)
        self.stats["phase"] = "restore"
        self.stats["message"] = "Відновлюю збережене сканування..."
        self._emit_progress(force=True)
        for batch in store.iter_results():
            for r in batch:
                self._count_result(r)
            self.on_result_cb(batch)
        self.stats["total"] = self.matched_count
        self._emit_progress(force=True)
        return meta

    def _start_renderer(self):
        from renderer import Renderer, RendererError
        self.stats["phase"] = "browser"
        self.stats["message"] = "Запускаю браузер для рендерингу JavaScript..."
        self._emit_progress(force=True)

        def _int(key, default):
            try:
                return int(self.settings.get(key, default))
            except (TypeError, ValueError):
                return default

        self.renderer = Renderer(
            user_agent=self._ua,
            cookies=self._cookies,
            proxy=self._proxy,
            concurrency=min(self._workers(), max(1, _int("renderConcurrency", 3))),
            wait_ms=_int("renderWaitMs", 1000),
            timeout_ms=_int("renderTimeoutMs", 30000),
            block_resources=bool(self.settings.get("renderBlockResources", True)),
        )
        self.renderer.cookie_domains = set(getattr(self, "cookie_domains", ()) or ())
        try:
            self.renderer.start()
        except Exception as e:
            self.renderer = None
            self.stats["message"] = f"Не вдалося запустити браузер: {e}"
            return False
        self.render_status = f"JS-рендеринг: {self.renderer.browser_name}"
        return True

    _META_CHARSET = re.compile(rb'<meta[^>]+charset=["\']?\s*([A-Za-z0-9_\-]+)', re.I)

    def _fetch(self, session, url):
        """GET with up to 3 retries on 429/503 (Retry-After respected). The response gets .zond_chain:
        [{"url", "code"}] every hop in order (empty when there was no redirect)."""
        for attempt in range(4):
            response = self._fetch_once(session, url)
            if response.status_code in (429, 503) and attempt < 3 and self.is_running:
                time.sleep(linkgraph.retry_after_seconds(response.headers, attempt))
                continue
            break
        if not hasattr(response, "zond_chain"):
            hist = list(response.history or [])
            response.zond_chain = ([{"url": h.url, "code": h.status_code} for h in hist] +
                                   [{"url": response.url, "code": response.status_code}]) if hist else []
        return response

    def _fetch_once(self, session, url):
        if self.renderer:
            return self.renderer.fetch(url)
        response = session.get(url, timeout=10, allow_redirects=True)
        # requests falls back to ISO-8859-1 when the server does not send a charset;
        # many sites declare it only in <meta charset> -> Cyrillic became "Ð§ÐµÑ..."
        ctype = response.headers.get("Content-Type", "").lower()
        if "charset" not in ctype and ("html" in ctype or not ctype):
            m = self._META_CHARSET.search(response.content[:8192])
            if m:
                response.encoding = m.group(1).decode("ascii", "ignore")
            else:
                try:
                    response.content.decode("utf-8")
                    response.encoding = "utf-8"
                except UnicodeDecodeError:
                    response.encoding = response.apparent_encoding or "utf-8"
        return response

    def _crawl_loop(self, session):
        max_workers = self._workers()

        def process_task(url, is_transit):
            try:
                res, links = self._process_url(session, url, light=is_transit)
                return res, links
            except Exception:
                return {"status": "Error", "url": url}, []

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {}
            while self.is_running:
                self.pause_event.wait()
                if not self.is_running:
                    break

                with self.lock:
                    while len(futures) < max_workers:
                        task = self._next_task()
                        if task is None:
                            break
                        url, is_transit = task
                        futures[executor.submit(process_task, url, is_transit)] = (url, is_transit)

                if not futures:
                    break  # nothing in flight and nothing allowed to start -> done

                done, _ = concurrent.futures.wait(list(futures), return_when=concurrent.futures.FIRST_COMPLETED, timeout=0.5)

                for future in done:
                    url, is_transit = futures.pop(future)
                    try:
                        result, new_links = future.result()
                    except Exception:
                        result, new_links = {"status": "Error", "url": url}, []

                    if self.follow_links and new_links:
                        with self.lock:
                            self._enqueue_links(new_links, parent_is_match=not is_transit)

                    if self.store:
                        self.store.mark_done(url)
                    if is_transit:
                        self.stats["transit"] += 1
                        continue

                    if url in self.lastmod:
                        result["lastmod"] = self.lastmod[url]
                    elif self.mode == "sitemap":
                        result["lastmod"] = "-"

                    self._count_result(result)
                    self.results_batch.append(result)
                    if self.store:
                        self.store.add_result(url, result)

                if self.follow_links and self.include_rules:
                    with self.lock:
                        if not self.q_match and self._transit_pending():
                            self.stats["message"] = f"Пошук нових сторінок: залишилось {max(0, self.transit_budget - self.transit_spent)} з {self.transit_budget} транзитних URL"
                        else:
                            self.stats["message"] = self.render_status if self.renderer else ""
                self._emit_progress()
                self._autosave()

                if self.stats["processed"] >= self.max_urls:
                    break

            if not self.is_running:
                for f in futures:
                    f.cancel()

        if self.follow_links and self.include_rules and self.is_running:
            if self.matched_count >= self.max_urls:
                self.stats["message"] = f"Досягнуто ліміт {self.max_urls} URL"
            elif self.transit_budget <= 0:
                self.stats["message"] = "Пошук через транзитні сторінки вимкнено (бюджет = 0)"
            elif self._transit_pending():
                self.stats["message"] = f"Зупинено: за {self.transit_budget} транзитних URL не знайдено нових сторінок за правилами Include"
            else:
                self.stats["message"] = "Усі доступні сторінки знайдено"

    # ------------------------------------------------------------------ 1.2: after the crawl

    def _post_crawl(self, session):
        """Codes of not crawled link targets, sitemap flag, robots.txt, click depth, inlinks, Title duplicates."""
        if not self.store:
            return
        meta = self.store.meta()
        if self.mode == "sitemap":
            self.sitemap_found = self.sitemap_found or bool(meta.get("sitemap_found"))
        stopped = self.user_stopped
        try:
            # 1) sitemap for comparison only (Spider / List): nothing is added to the queue
            if self.mode != "sitemap" and not stopped and not meta.get("sitemap_compared"):
                self._compare_sitemap(session)
                self.store.set_meta(sitemap_compared=True, sitemap_found=self.sitemap_found)
            elif self.mode != "sitemap":
                self.sitemap_found = bool(meta.get("sitemap_found"))
            if self.mode == "sitemap":
                self.store.set_meta(sitemap_found=self.sitemap_found)

            # 2) codes for every link target that was not fetched
            if not stopped and self.is_running_or_post():
                self._check_link_targets(session)

            # 3) robots.txt of the crawled hosts
            robots = self._load_robots(session) if not stopped else None

            # 4) metrics
            self.stats["phase"] = "analyze"
            self.stats["message"] = "Аналізую посилання..."
            self._emit_progress(force=True)

            def prog(msg):
                self.stats["message"] = msg
                self._emit_progress(force=True)

            summary = linkgraph.analyze(self.store, mode=self.mode, start_urls=self.start_urls,
                                        follow_links=self.follow_links, sitemap_found=self.sitemap_found,
                                        robots=robots, progress=prog)
            parts = []
            if summary.get("title_dup_groups"):
                parts.append(f"дублі Title: {summary['title_dup_groups']} груп")
            if summary.get("orphans"):
                parts.append(f"у sitemap без посилань: {summary['orphans']}")
            if stopped:
                parts.append("посилання не перевірялись (сканування зупинено)")
            self.stats["post_message"] = ", ".join(parts)
            self.stats["analysis"] = summary
        except Exception as e:
            self.stats["post_message"] = f"аналіз посилань не завершено: {e}"
        finally:
            self.stats["phase"] = "done"

    def is_running_or_post(self):
        # the crawl loop ends with is_running still True unless the user pressed Stop
        return not self.user_stopped

    def _compare_sitemap(self, session):
        hosts = []
        for u in self.start_urls[:50]:
            p = urlparse(u if "://" in u else "https://" + u)
            root = f"{p.scheme}://{p.netloc}"
            if root not in hosts:
                hosts.append(root)
        if self.mode == "list" and len(hosts) > 3:
            hosts = hosts[:3]
        self.stats["phase"] = "sitemap"
        self.stats["message"] = "Читаю sitemap для порівняння (у чергу не додається)..."
        self._emit_progress(force=True)
        pending, seen_sm = deque(), set()
        for root in hosts:
            for sm in self._discover_sitemaps(session, root, fallback=True):
                if sm not in seen_sm:
                    seen_sm.add(sm)
                    pending.append(sm)
        files = 0
        total = 0
        while pending and files < 500 and total < 1_000_000 and not self.user_stopped:
            sm = pending.popleft()
            files += 1
            children, locs, err = self._fetch_sitemap(session, sm)
            for c in children:
                if c not in seen_sm:
                    seen_sm.add(c)
                    pending.append(c)
            urls = [n for n in (self._normalize(l) for l, _ in locs) if n]
            if urls:
                self.store.add_sitemap_urls(urls)
                self.sitemap_found = True
                total += len(urls)
            self.stats["message"] = f"Sitemap для порівняння: файлів {files}, URL {total}"
            self._emit_progress()
            self.store.maybe_flush()
        self.store.flush(force=True)

    def _check_link_targets(self, session):
        """HEAD (GET without body on 403/405/501) for every link target nobody fetched."""
        store = self.store
        store.flush(force=True)
        with store._db:
            rows = store.conn.execute(
                "SELECT DISTINCT u.url FROM links l JOIN link_urls u ON u.id = l.dst "
                "LEFT JOIN url_info i ON i.id = l.dst WHERE i.id IS NULL AND l.kind <> 2").fetchall()
            rows += store.conn.execute(
                "SELECT i.final_url FROM url_info i LEFT JOIN link_urls u ON u.url = i.final_url "
                "LEFT JOIN url_info f ON f.id = u.id WHERE i.redirects > 0 AND f.id IS NULL").fetchall()
            # sitemap URLs nobody crawled (e.g. orphans): their code too
            rows += store.conn.execute(
                "SELECT u.url FROM sitemap_urls s JOIN link_urls u ON u.id = s.id "
                "LEFT JOIN url_info i ON i.id = s.id WHERE i.id IS NULL LIMIT 20000").fetchall()
        todo = []
        seen = set()
        for (u,) in rows:
            if not u or u in seen:
                continue
            seen.add(u)
            if self._is_excluded(u) and linkgraph.host_in(urlparse(u).netloc, self.base_domains, self.include_subdomains):
                continue          # Exclude rules: the user asked never to touch these
            todo.append(u)
        if not todo:
            return
        self.stats["phase"] = "links"
        self.stats["message"] = f"Перевіряю коди посилань: 0 з {len(todo)}"
        self._emit_progress(force=True)
        base = set(self.base_domains) or set(self.cookie_domains)

        def progress(done, total):
            self.stats["message"] = f"Перевіряю коди посилань: {done} з {total}"
            self._emit_progress()
            store.maybe_flush()

        checker = linkgraph.LinkChecker(session, base, check_external=self.check_external,
                                        subdomains=self.include_subdomains,
                                        workers=min(16, max(4, self._workers() * 2)), proxy=self._proxy,
                                        stop=lambda: self.user_stopped, progress=progress)
        done = checker.run(todo, lambda url, info: store.add_url_info(url, info))
        store.flush(force=True)
        if not self.check_external:
            self.stats["links_note"] = "зовнішні посилання не перевірялись (вимкнено в налаштуваннях)"
        return done

    def _load_robots(self, session):
        token = linkgraph.robots_token(self.settings.get("botType", "google_desktop"))
        rules = {}
        hosts = set()
        with self.store._db:
            for (u,) in self.store.conn.execute(
                    "SELECT u.url FROM url_info i JOIN link_urls u ON u.id = i.id WHERE i.crawled = 1 LIMIT 200000"):
                try:
                    hosts.add((urlparse(u).scheme, urlparse(u).netloc.lower()))
                except Exception:
                    pass
        for scheme, host in list(hosts)[:20]:
            try:
                r = session.get(f"{scheme}://{host}/robots.txt", timeout=15)
                text = r.text if r.status_code < 400 else ""
            except Exception:
                text = ""
            rules[host] = linkgraph.RobotsRules(text, token)
        return rules

    # ------------------------------------------------------------------ sitemap

    @staticmethod
    def _looks_like_sitemap(url):
        path = urlparse(url).path.lower()
        return path.endswith((".xml", ".xml.gz", ".gz", ".txt")) or "sitemap" in path

    def _discover_sitemaps(self, session, url, fallback=True):
        """For a site URL: read Sitemap: lines from robots.txt, fallback to /sitemap.xml"""
        p = urlparse(url)
        root = f"{p.scheme}://{p.netloc}"
        found = []
        try:
            r = session.get(root + "/robots.txt", timeout=15)
            if r.status_code < 400:
                for line in r.text.splitlines():
                    if line.strip().lower().startswith("sitemap:"):
                        sm = line.split(":", 1)[1].strip()
                        if sm:
                            found.append(urljoin(root + "/", sm))
        except Exception:
            pass
        if not found:
            found.append(root + "/sitemap.xml")
        return found

    def _fetch_sitemap(self, session, url):
        """Returns (child_sitemaps, [(loc, lastmod)], error)"""
        try:
            r = session.get(url, timeout=60)
        except Exception as e:
            return [], [], f"{url}: {e}"
        if r.status_code >= 400:
            return [], [], f"{url}: HTTP {r.status_code}"
        content = r.content
        if content[:2] == b'\x1f\x8b':
            try:
                content = gzip.decompress(content)
            except Exception as e:
                return [], [], f"{url}: gzip {e}"

        head = content.lstrip()[:200].lower()
        # Plain-text sitemap: one URL per line
        if not head.startswith(b"<"):
            text = content.decode("utf-8", errors="ignore")
            locs = [(l.strip(), "-") for l in text.splitlines() if l.strip().startswith(("http://", "https://"))]
            return [], locs, None if locs else f"{url}: не схоже на sitemap"

        children, locs = [], []
        root = None
        try:
            from lxml import etree
            parser = etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False, no_network=True)
            root = etree.fromstring(content, parser=parser)
        except Exception:
            root = None

        if root is not None:
            is_index = _local_name(root.tag) == "sitemapindex"
            for el in root:
                name = _local_name(el.tag)
                if name not in ("sitemap", "url"):
                    continue
                loc, lastmod = None, "-"
                for ch in el:
                    cn = _local_name(ch.tag)
                    if cn == "loc" and ch.text:
                        loc = ch.text.strip()
                    elif cn == "lastmod" and ch.text:
                        lastmod = ch.text.strip()
                if not loc:
                    continue
                if is_index or name == "sitemap":
                    children.append(urljoin(url, loc))
                else:
                    locs.append((urljoin(url, loc), lastmod))
        else:
            # Broken XML: regex fallback
            text = content.decode("utf-8", errors="ignore")
            is_index = "<sitemapindex" in text[:2000].lower()
            for m in re.finditer(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", text, re.I | re.S):
                loc = m.group(1).replace("&amp;", "&").strip()
                if is_index:
                    children.append(urljoin(url, loc))
                else:
                    locs.append((urljoin(url, loc), "-"))

        if not children and not locs and b"html" in head:
            return [], [], f"{url}: це HTML-сторінка, а не sitemap"
        return children, locs, None

    def _load_sitemaps(self, session):
        self.stats["phase"] = "sitemap"
        self.stats["message"] = "Читаю sitemap..."
        self._emit_progress(force=True)

        pending = deque()
        seen_sm = set()
        for u in self.start_urls:
            if not u.startswith(("http://", "https://")):
                u = "https://" + u
            sms = [u] if self._looks_like_sitemap(u) else self._discover_sitemaps(session, u)
            for sm in sms:
                if sm not in seen_sm:
                    seen_sm.add(sm)
                    pending.append(sm)

        files_done = 0
        locs_total = 0
        errors = []
        workers = min(self._workers(), 8)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {}
            while self.is_running and (pending or futures):
                self.pause_event.wait()
                while pending and len(futures) < workers:
                    sm = pending.popleft()
                    futures[ex.submit(self._fetch_sitemap, session, sm)] = sm
                done, _ = concurrent.futures.wait(list(futures), return_when=concurrent.futures.FIRST_COMPLETED, timeout=0.5)
                for f in done:
                    futures.pop(f)
                    files_done += 1
                    try:
                        children, locs, err = f.result()
                    except Exception as e:
                        children, locs, err = [], [], str(e)
                    if err:
                        errors.append(err)
                    for c in children:
                        if c not in seen_sm:
                            seen_sm.add(c)
                            pending.append(c)
                    locs_total += len(locs)
                    if self.store and locs:
                        self.store.add_sitemap_urls([n for n in (self._normalize(l) for l, _ in locs) if n])
                        self.sitemap_found = True
                    with self.lock:
                        for loc, lastmod in locs:
                            url = self._normalize(loc)
                            if not url or url in self.seen:
                                continue
                            if self._is_excluded(url):
                                continue
                            if not self._is_included(url):
                                # With "follow links" non-matching sitemap pages are entry points for the search
                                if self.follow_links and self.transit_budget > 0 and len(self.q_transit) < TRANSIT_QUEUE_LIMIT:
                                    self.seen.add(url)
                                    heapq.heappush(self.q_transit, (-1, next(self._seq), url))
                                    self._save_url(url, 2, 1)
                                continue
                            if self._enqueue_match(url, extra={"lastmod": lastmod} if lastmod and lastmod != "-" else None):
                                self.lastmod[url] = lastmod
                self.stats["message"] = (f"Sitemap: оброблено файлів {files_done} (у черзі {len(pending) + len(futures)}), "
                                         f"URL у sitemap {locs_total}, підходять під правила {self.matched_count}")
                if errors:
                    self.stats["message"] += f", помилок {len(errors)}"
                self._emit_progress()
                if self.matched_count >= self.max_urls:
                    self.stats["message"] += f". Досягнуто ліміт {self.max_urls} URL"
                    break

        self.sitemap_errors = errors
        self.sitemap_summary = self.stats["message"]
        if not self.matched_count and not self.q_transit:
            msg = "У sitemap не знайдено URL, що підходять під правила"
            if errors:
                msg += ". Помилки: " + "; ".join(errors[:3])
            self.stats["message"] = msg
        self._emit_progress(force=True)

    def _report_sitemap_urls(self):
        """'URLs only' mode: report the sitemap URLs without fetching the pages."""
        total = len(self.q_match)
        msg = self.stats["message"]
        while self.q_match and self.is_running:
            url = self.q_match.popleft()
            result = self._empty_result(url)
            result["status"] = "-"
            result["lastmod"] = self.lastmod.get(url, "-")
            self._apply_url_rules(result, url)
            self.results_batch.append(result)
            self.stats["processed"] += 1
            if self.store:
                self.store.mark_done(url)
                self.store.add_result(url, result)
                self.store.maybe_flush()
            if len(self.results_batch) >= 2000:
                self._emit_progress(force=True)
        self.stats["message"] = msg.split(". Досягнуто")[0] + (f". Досягнуто ліміт {self.max_urls} URL" if total >= self.max_urls else "")
        self.stats["phase"] = "done"

    # ------------------------------------------------------------------ page processing

    @staticmethod
    def _empty_result(url):
        result = {
            "url": url,
            "status": "Error",
            "redirect": "-",
            "title": "-",
            "description": "-",
            "canonical": "-",
            "h1": "-",
            "depth": 0,
            "type": "Не визначено",
            "noindex": "Ні",
            "lang": "ru",
            "seoText": "Ні",
            "seoLength": 0,
            "productCount": "-"
        }
        try:
            result["depth"] = len([p for p in urlparse(url).path.split('/') if p])
        except Exception:
            pass
        return result

    def _apply_url_rules(self, result, url):
        lang_rules = self.settings.get("languageRules", [])
        for rule in lang_rules:
            val = rule.get("value", "")
            if not val: continue
            contains = rule.get("contains", True)
            if (contains and val in url) or (not contains and val not in url):
                result["lang"] = rule.get("name", "uk")
                break

        type_rules = self.settings.get("typeRules", [])
        for rule in type_rules:
            val = rule.get("value", "")
            if not val: continue
            match_type = rule.get("matchType", "contains")

            matched = False
            try:
                if match_type == "contains" and val in url:
                    matched = True
                elif match_type == "not_contains" and val not in url:
                    matched = True
                elif match_type == "regex" and re.search(val, url):
                    matched = True
            except re.error:
                matched = False

            if matched:
                result["type"] = rule.get("name", "Головна")
                break

    def _process_url(self, session, url, light=False):
        result = {
            "url": url,
            "status": "Error",
            "redirect": "-",
            "title": "-",
            "description": "-",
            "canonical": "-",
            "h1": "-",
            "depth": url.count('/') - 2, 
            "type": "Не визначено",
            "noindex": "Ні",
            "lang": "ru",
            "seoText": "Ні",
            "seoLength": 0,
            "productCount": "-"
        }
        new_links = []
        info = {"crawled": INFO_TRANSIT if light else INFO_PAGE}

        try:
            parsed_url = urlparse(url)
            result["depth"] = len([p for p in parsed_url.path.split('/') if p])
            
            try:
                response = self._fetch(session, url)
            except Exception as e:
                etype = linkgraph.classify_error(e)
                result["status"] = f"Error: {str(e)}"
                result["code"] = "-"
                result["redirects"] = 0
                result["error_type"] = linkgraph.ERROR_UA.get(etype, etype)
                info.update(code=None, final=None, error=etype)
                self._save_info(url, info)
                return result, new_links
            result["status"] = response.status_code
            chain = getattr(response, "zond_chain", [])
            result["code"] = chain[0]["code"] if chain and chain[0].get("code") is not None else response.status_code
            result["redirects"] = max(0, len(chain) - 1)
            if chain:
                result["chain"] = chain
            xr = response.headers.get("X-Robots-Tag")
            if xr:
                result["x_robots"] = xr
            final_norm = self._normalize(response.url) or url
            info.update(code=result["code"], final=response.status_code, final_url=final_norm,
                        redirects=result["redirects"], chain=chain, x_robots=xr)

            if response.history:
                result["redirect"] = response.url
                # the redirect target is a page of its own: crawl it like any found link
                new_links.append(response.url)

            is_html = "html" in response.headers.get("Content-Type", "").lower() or (
                not response.headers.get("Content-Type") and response.text[:1000].lstrip().startswith("<"))

            # Every <a href> with anchor / zone / rel (also on transit pages). Relative links resolve
            # against the final URL after redirects; the links belong to that final page.
            if is_html and (self.store or self.follow_links):
                links, follow = linkgraph.extract_links(response.text, response.url or url)
                if self.follow_links:
                    new_links.extend(follow)
                if self.store and links:
                    self.store.add_links(final_norm, links)

            # Transit pages are only used to discover links: skip all the heavy extraction
            if light:
                self._save_info(url, info)
                return result, new_links

            soup = BeautifulSoup(response.text, 'lxml')

            # Basic tags
            title_tag = soup.find('title')
            result["title"] = title_tag.text.strip() if title_tag else "-"
            
            desc_tag = soup.find('meta', attrs={'name': 'description'})
            result["description"] = desc_tag['content'].strip() if desc_tag and desc_tag.has_attr('content') else "-"
            
            canonical_tag = soup.find('link', attrs={'rel': 'canonical'})
            result["canonical"] = canonical_tag['href'].strip() if canonical_tag and canonical_tag.has_attr('href') else "-"
            
            h1_tag = soup.find('h1')
            result["h1"] = h1_tag.text.strip() if h1_tag else "-"
            h1_all = soup.find_all('h1')
            if len(h1_all) > 1:
                result["h1_count"] = len(h1_all)

            # hreflang: "uk: https://site.ua/x | en: https://site.ua/en/x" (absolute URLs)
            hl = []
            for ln in soup.find_all('link', hreflang=True):
                rels = ln.get('rel') or []
                rels = rels if isinstance(rels, list) else str(rels).split()
                if 'alternate' not in [r.lower() for r in rels] or not ln.get('href'):
                    continue
                try:
                    href = urljoin(response.url, ln['href'].strip())
                except ValueError:
                    continue
                hl.append(f"{ln['hreflang'].strip()}: {href}")
            result["hreflang"] = " | ".join(hl) if hl else "-"
            if len(soup.find_all('title')) > 1:
                result["title_count"] = len(soup.find_all('title'))
            
            robots_tag = soup.find('meta', attrs={'name': 'robots'})
            if robots_tag and robots_tag.has_attr('content') and 'noindex' in robots_tag['content'].lower():
                result["noindex"] = "Так"
                info["meta_noindex"] = True
            info["canonical"] = result["canonical"]
            info["title"] = result["title"]
                
            self._apply_url_rules(result, url)

            xpaths = self.settings.get("xpaths", [])
            if xpaths:
                import lxml.html
                import lxml.html.soupparser
                try:
                    tree = lxml.html.soupparser.fromstring(response.content)
                except Exception:
                    tree = lxml.html.fromstring(response.content)
                for i, xp in enumerate(xpaths):
                    if not xp.get("value"): continue
                    col_name = xp.get("name", f"XPath {i+1}")
                    try:
                        elements = tree.xpath(xp["value"])
                        if isinstance(elements, (float, int, str)):
                            # Handle xpath functions like count(), string-length()
                            result[col_name] = str(elements)
                        elif elements:
                            vals = []
                            for el in elements:
                                if hasattr(el, 'tag') and el.tag == 'link':
                                    val = el.get('hreflang') or el.get('href')
                                    if val: vals.append(str(val).strip())
                                elif hasattr(el, 'text_content'):
                                    vals.append(el.text_content().strip())
                                else:
                                    vals.append(str(el).strip())
                            # Remove empty strings and join with newline
                            result[col_name] = "\n".join(v for v in vals if v)
                        else:
                            result[col_name] = "-"
                    except Exception as e:
                        result[col_name] = "Error"
                        
            # Image parsing
            if self.settings.get("parseImages"):
                exclude_formats_str = self.settings.get("excludeImageFormats", "")
                exclude_formats = [ext.strip().lower() for ext in exclude_formats_str.split(',') if ext.strip()]
                
                img_tags = soup.find_all('img')
                
                img_total = 0
                img_no_alt = 0
                external_urls = []
                broken_urls = []
                no_alt_urls = []
                
                urls_to_check = []
                
                page_domain = urlparse(url).netloc
                image_hosts = [h.get("value", "").strip().lower() for h in self.settings.get("imageHosts", []) if h.get("value", "").strip()]
                
                for img in img_tags:
                    src = img.get('src') or img.get('data-src')
                    if not src: continue
                    
                    # Filter by extension
                    is_excluded = False
                    src_lower = src.lower()
                    for ext in exclude_formats:
                        if src_lower.endswith(ext) or ext in src_lower:
                            is_excluded = True
                            break
                    if is_excluded: continue
                    
                    absolute_url = urljoin(url, src)
                    img_total += 1
                    
                    if not img.get('alt'):
                        img_no_alt += 1
                        no_alt_urls.append(absolute_url)
                        
                    img_domain = urlparse(absolute_url).netloc
                    if img_domain and img_domain != page_domain and img_domain not in image_hosts:
                        external_urls.append(absolute_url)
                        
                    urls_to_check.append(absolute_url)
                
                # Check broken images asynchronously
                if urls_to_check:
                    def check_broken(img_url):
                        try:
                            resp = session.head(img_url, timeout=3, allow_redirects=True)
                            if resp.status_code >= 400:
                                return img_url
                        except Exception:
                            return img_url
                        return None

                    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                        res = executor.map(check_broken, urls_to_check)
                        for broken_url in res:
                            if broken_url:
                                broken_urls.append(broken_url)
                
                result["img_total"] = img_total
                result["img_no_alt"] = img_no_alt
                result["img_broken"] = len(broken_urls)
                result["img_external"] = len(external_urls)
                result["no_alt_urls"] = no_alt_urls
                result["broken_urls"] = broken_urls
                result["external_urls"] = external_urls
                        
            # Page text for semantic similarity (embeddings), stored compressed in the crawl file
            # (not for redirects / errors: that text belongs to another URL and would show up as a fake duplicate)
            if self.store and self.collect_text and response.status_code == 200 and not response.history:
                try:
                    text = self._main_text(soup)
                    if text:
                        self.store.add_content(url, result.get("title", ""), text)
                except Exception:
                    pass

        except Exception as e:
            result["status"] = f"Error: {str(e)}"
            
        self._save_info(url, info)
        return result, new_links

    def _save_info(self, url, info):
        if self.store:
            try:
                self.store.add_url_info(url, info)
            except Exception:
                pass

    @staticmethod
    def _main_text(soup, limit=6000):
        """Main content text: without scripts, menus, header, footer and forms."""
        for t in soup(['script', 'style', 'noscript', 'svg', 'template', 'iframe']):
            t.decompose()
        root = soup.find('main') or soup.find('article') or soup.find(attrs={'role': 'main'}) or soup.body or soup
        for t in root(['nav', 'header', 'footer', 'aside', 'form']):
            t.decompose()
        return " ".join(root.get_text(" ", strip=True).split())[:limit]
