"""
Crash-safe autosave of a crawl.

One SQLite file per crawl in  %LOCALAPPDATA%\\SEO ZOND\\crawls\\  (macOS: ~/Library/Application Support/SEO ZOND/crawls; outside the program folder,
so rebuilding / updating the app never touches it).

SSD-friendly by design:
  * nothing is ever rewritten - new URLs / results are APPENDED, a finished URL gets a 1-byte status update;
  * writes are buffered in memory and flushed in ONE transaction every few seconds;
  * WAL journal + synchronous=NORMAL: sequential writes, no fsync per row.
If the PC loses power, at most the last few seconds of work are lost; on restart the crawl continues
from where it stopped (URLs that were in progress are simply fetched again).
"""
import json
import os
import sqlite3
import threading
import time
import zlib
from urllib.parse import urlparse

FLUSH_EVERY_SEC = 2.0
ALIVE_SEC = 25  # a worker that wrote a heartbeat less than this ago is considered alive
KEEP_CRAWLS = 15  # older finished crawls are deleted automatically

KIND_MATCH, KIND_TRANSIT = 1, 2

# ---- 1.2 link graph ------------------------------------------------------------
# link kinds / zones / rel flags (stored as small ints, decoded by LINK_* tables)
LINK_KIND = {0: "text", 1: "image", 2: "redirect"}
# 4-6 (since 1.2.1): which third of the page the link is in, by its place among all links of the page.
# 0-3: guesses of 1.2.0 by class names (menu / footer ...), kept only so that its files still read.
LINK_ZONE = {0: "text", 1: "menu", 2: "breadcrumbs", 3: "footer", 4: "top", 5: "middle", 6: "bottom"}
LINK_ZONE_UA = {0: "Текст", 1: "Меню", 2: "Хлібні крихти", 3: "Підвал", 4: "Верх", 5: "Середина", 6: "Низ"}
REL_NOFOLLOW, REL_SPONSORED, REL_UGC = 1, 2, 4
# url_info.crawled: how we know the code of this URL
INFO_PAGE, INFO_TRANSIT, INFO_CHECKED = 1, 2, 3

LINK_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS link_urls (id INTEGER PRIMARY KEY, url TEXT UNIQUE)",
    # one row per distinct link on a page; count = how many identical links that page has
    "CREATE TABLE IF NOT EXISTS links (src INTEGER, dst INTEGER, kind INTEGER, zone INTEGER, rel INTEGER, count INTEGER, anchor TEXT)",
    # response of every URL we know a code for (crawled page, transit page or checked link)
    "CREATE TABLE IF NOT EXISTS url_info (id INTEGER PRIMARY KEY, code INTEGER, final INTEGER, final_url TEXT, "
    "redirects INTEGER, chain TEXT, error TEXT, x_robots TEXT, meta_noindex INTEGER, canonical TEXT, title TEXT, "
    "crawled INTEGER, unverified INTEGER DEFAULT 0, external INTEGER DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS sitemap_urls (id INTEGER PRIMARY KEY)",
    # post-crawl metrics per page (click depth, inlinks, sitemap, indexability, Title duplicates)
    "CREATE TABLE IF NOT EXISTS page_metrics (id INTEGER PRIMARY KEY, data TEXT)",
)
ST_QUEUED, ST_DONE = 0, 1


def crawls_dir():
    from platform_utils import data_dir
    d = os.path.join(data_dir(), "crawls")
    os.makedirs(d, exist_ok=True)
    return d


def _label(start_urls):
    try:
        host = urlparse(start_urls[0] if start_urls else "").netloc or "crawl"
    except Exception:
        host = "crawl"
    return "".join(c if c.isalnum() or c in ".-" else "_" for c in host)[:60] or "crawl"


class CrawlStore:
    def __init__(self, path):
        self.path = path
        self.crawl_id = os.path.splitext(os.path.basename(path))[0]
        self._lock = threading.Lock()
        self._db = threading.RLock()   # one sqlite connection shared by crawler + control threads
        self._new_urls = []      # (url, kind, score, extra)
        self._done = []          # (url,)
        self._results = []       # (url, json)
        self._content = []       # (url, title, zlib text)
        self._meta = {}
        self._last_flush = time.time()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        c = self.conn
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA temp_store=MEMORY")
        c.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS urls (url TEXT PRIMARY KEY, kind INTEGER, status INTEGER DEFAULT 0, score INTEGER DEFAULT 0, extra TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS results (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT, data TEXT)")
        # semantic similarity: page text, cached embeddings, computed metrics
        c.execute("CREATE TABLE IF NOT EXISTS content (url TEXT PRIMARY KEY, title TEXT, text BLOB)")
        c.execute("CREATE TABLE IF NOT EXISTS embeddings (url TEXT, model TEXT, source TEXT, vec BLOB, PRIMARY KEY (url, model, source))")
        c.execute("CREATE TABLE IF NOT EXISTS semantic (url TEXT PRIMARY KEY, data TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS judge (pair TEXT PRIMARY KEY, data TEXT)")
        # 1.2: link graph and response codes (see LINK_SCHEMA)
        for stmt in LINK_SCHEMA:
            c.execute(stmt)
        self._url_ids = {}       # url -> id in link_urls (kept in memory while crawling)
        self._next_url_id = 1
        self._new_link_urls = [] # (id, url)
        self._links = []         # (src, dst, kind, zone, rel, count, anchor)
        self._url_info = []      # rows for url_info
        self._sitemap = []       # (id,)
        self._links_src = set()  # pages whose links are already stored (a redirect and its target give the same page)
        try:
            for (sid,) in c.execute("SELECT DISTINCT src FROM links"):
                self._links_src.add(sid)
        except Exception:
            pass
        try:
            for uid, url in c.execute("SELECT id, url FROM link_urls"):
                self._url_ids[url] = uid
                if uid >= self._next_url_id:
                    self._next_url_id = uid + 1
        except Exception:
            pass

    # ------------------------------------------------------------ create / open

    @classmethod
    def create(cls, start_urls, mode, settings, crawl_id=None):
        name = os.path.basename(crawl_id) if crawl_id else time.strftime("%Y%m%d-%H%M%S") + "_" + _label(start_urls)
        store = cls(os.path.join(crawls_dir(), name + ".zond"))
        clean = {k: v for k, v in (settings or {}).items() if not k.lower().endswith("apikey")}  # never store API keys
        now = time.time()
        store.set_meta(start_urls=start_urls, mode=mode, settings=clean, status="running",
                       created=now, updated=now, label=_label(start_urls), processed=0, total=0)
        store.flush(force=True)
        cleanup_old()
        return store

    @classmethod
    def open(cls, crawl_id):
        path = os.path.join(crawls_dir(), os.path.basename(crawl_id) + ".zond")
        if not os.path.exists(path):
            raise FileNotFoundError(crawl_id)
        return cls(path)

    def close(self):
        try:
            self.flush(force=True)
            with self._db:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.conn.close()
                self.closed = True
        except Exception:
            pass

    # ------------------------------------------------------------ buffered writes

    def add_url(self, url, kind, score=0, extra=None):
        with self._lock:
            self._new_urls.append((url, kind, int(score), json.dumps(extra) if extra is not None else None))

    def mark_done(self, url):
        with self._lock:
            self._done.append((url,))

    def add_result(self, url, row):
        with self._lock:
            self._results.append((url, json.dumps(row, ensure_ascii=False, default=str)))

    def add_content(self, url, title, text):
        with self._lock:
            self._content.append((url, title or "", zlib.compress(text.encode("utf-8"), 6)))

    # ---- 1.2 link graph (buffered like everything else) ----

    def url_id(self, url):
        """id of an URL in link_urls (assigned in memory, written with the next flush)."""
        uid = self._url_ids.get(url)
        if uid is None:
            with self._lock:
                uid = self._url_ids.get(url)
                if uid is None:
                    uid = self._next_url_id
                    self._next_url_id += 1
                    self._url_ids[url] = uid
                    self._new_link_urls.append((uid, url))
        return uid

    def add_links(self, src_url, links):
        """links: iterable of (dst_url, kind, zone, rel, count, anchor)"""
        src = self.url_id(src_url)
        with self._lock:
            if src in self._links_src:
                return False
            self._links_src.add(src)
        rows = [(src, self.url_id(d), k, z, r, c, a) for d, k, z, r, c, a in links]
        with self._lock:
            self._links.extend(rows)
        return True

    def add_url_info(self, url, info):
        """info: dict with code, final, final_url, redirects, chain(list), error, x_robots, meta_noindex,
        canonical, title, crawled, unverified, external"""
        uid = self.url_id(url)
        row = (uid, info.get("code"), info.get("final"), info.get("final_url"), info.get("redirects", 0),
               json.dumps(info.get("chain") or [], ensure_ascii=False), info.get("error"), info.get("x_robots"),
               1 if info.get("meta_noindex") else 0, info.get("canonical"), info.get("title"),
               info.get("crawled", INFO_PAGE), 1 if info.get("unverified") else 0, 1 if info.get("external") else 0)
        with self._lock:
            self._url_info.append(row)

    def add_sitemap_urls(self, urls):
        ids = [(self.url_id(u),) for u in urls]
        with self._lock:
            self._sitemap.extend(ids)

    def set_meta(self, **kw):
        with self._lock:
            for k, v in kw.items():
                self._meta[k] = json.dumps(v, ensure_ascii=False, default=str)

    def maybe_flush(self):
        if time.time() - self._last_flush >= FLUSH_EVERY_SEC:
            self.flush()

    def flush(self, force=False):
        with self._lock:
            new_urls, done, results, meta = self._new_urls, self._done, self._results, self._meta
            content = self._content
            graph = (self._new_link_urls, self._links, self._url_info, self._sitemap)
            self._new_urls, self._done, self._results, self._meta, self._content = [], [], [], {}, []
            self._new_link_urls, self._links, self._url_info, self._sitemap = [], [], [], []
            self._last_flush = time.time()
        if not (new_urls or done or results or meta or content or any(graph) or force):
            return
        with self._db:
            if getattr(self, "closed", False):
                return
            self._flush_db(new_urls, done, results, meta, content, graph)

    def _flush_db(self, new_urls, done, results, meta, content=(), graph=((), (), (), ())):
        c = self.conn
        link_urls, links, url_info, sitemap = graph
        try:
            c.execute("BEGIN")
            if link_urls:
                c.executemany("INSERT OR IGNORE INTO link_urls(id, url) VALUES (?, ?)", link_urls)
            if links:
                c.executemany("INSERT INTO links(src, dst, kind, zone, rel, count, anchor) VALUES (?, ?, ?, ?, ?, ?, ?)", links)
            if url_info:
                c.executemany("INSERT OR REPLACE INTO url_info(id, code, final, final_url, redirects, chain, error, x_robots, "
                              "meta_noindex, canonical, title, crawled, unverified, external) "
                              "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", url_info)
            if sitemap:
                c.executemany("INSERT OR IGNORE INTO sitemap_urls(id) VALUES (?)", sitemap)
            if new_urls:
                c.executemany("INSERT OR IGNORE INTO urls(url, kind, status, score, extra) VALUES (?, ?, 0, ?, ?)", new_urls)
            if done:
                c.executemany("UPDATE urls SET status=1 WHERE url=?", done)
            if results:
                c.executemany("INSERT INTO results(url, data) VALUES (?, ?)", results)
            if content:
                c.executemany("INSERT OR REPLACE INTO content(url, title, text) VALUES (?, ?, ?)", content)
            meta["updated"] = json.dumps(time.time())
            c.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", list(meta.items()))
            c.execute("COMMIT")
        except Exception:
            try:
                c.execute("ROLLBACK")
            except Exception:
                pass
            raise

    # ------------------------------------------------------------ reading

    def meta(self):
        out = {}
        with self._db:
            rows = self.conn.execute("SELECT key, value FROM meta").fetchall()
        for k, v in rows:
            try:
                out[k] = json.loads(v)
            except Exception:
                out[k] = v
        return out

    def iter_results(self, batch=2000, merge_metrics=True):
        """Result rows; with merge_metrics the post-crawl metrics (click depth, inlinks, ...) are merged in."""
        metrics = self.page_metrics_by_url() if merge_metrics else {}
        last = 0
        while True:
            with self._db:
                rows = self.conn.execute("SELECT id, data FROM results WHERE id > ? ORDER BY id LIMIT ?", (last, batch)).fetchall()
            if not rows:
                return
            last = rows[-1][0]
            out = [json.loads(d) for _, d in rows]
            if metrics:
                for r in out:
                    m = metrics.get(r.get("url"))
                    if m:
                        r.update(m)
            yield out

    # ------------------------------------------------------------ 1.2 metrics / link graph reading

    def put_page_metrics(self, rows):
        """rows: {url_id: {field: value}} - replaces the previous analysis"""
        with self._db:
            self.conn.execute("BEGIN")
            self.conn.execute("DELETE FROM page_metrics")
            self.conn.executemany("INSERT INTO page_metrics(id, data) VALUES (?, ?)",
                                  [(i, json.dumps(d, ensure_ascii=False)) for i, d in rows.items()])
            self.conn.execute("COMMIT")

    def page_metrics_by_url(self):
        try:
            with self._db:
                rows = self.conn.execute("SELECT u.url, m.data FROM page_metrics m JOIN link_urls u ON u.id = m.id").fetchall()
        except sqlite3.Error:
            return {}
        return {u: json.loads(d) for u, d in rows}

    def build_link_indexes(self):
        """Indexes are created only after the crawl: no index maintenance while writing millions of links."""
        with self._db:
            self.conn.execute("CREATE INDEX IF NOT EXISTS links_src ON links(src)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS links_dst ON links(dst)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS results_url ON results(url)")

    # ------------------------------------------------------------ semantic data

    def iter_content(self):
        with self._db:
            rows = self.conn.execute("SELECT url, title, text FROM content").fetchall()
        for url, title, blob in rows:
            try:
                text = zlib.decompress(blob).decode("utf-8")
            except Exception:
                text = ""
            yield url, title or "", text

    def content_count(self):
        with self._db:
            return self.conn.execute("SELECT COUNT(*) FROM content").fetchone()[0]

    def get_embeddings(self, model, source):
        with self._db:
            rows = self.conn.execute("SELECT url, vec FROM embeddings WHERE model=? AND source=?", (model, source)).fetchall()
        return {u: v for u, v in rows}

    def put_embeddings(self, model, source, items):
        with self._db:
            self.conn.execute("BEGIN")
            self.conn.executemany("INSERT OR REPLACE INTO embeddings(url, model, source, vec) VALUES (?, ?, ?, ?)",
                                  [(u, model, source, v) for u, v in items])
            self.conn.execute("COMMIT")

    def put_semantic(self, rows):
        """rows: {url: {column: value}} - replaces the previous analysis"""
        with self._db:
            self.conn.execute("BEGIN")
            self.conn.execute("DELETE FROM semantic")
            self.conn.executemany("INSERT INTO semantic(url, data) VALUES (?, ?)",
                                  [(u, json.dumps(d, ensure_ascii=False)) for u, d in rows.items()])
            self.conn.execute("COMMIT")

    def get_judge(self):
        with self._db:
            rows = self.conn.execute("SELECT pair, data FROM judge").fetchall()
        return {k: json.loads(d) for k, d in rows}

    def put_judge(self, items):
        if not items:
            return
        with self._db:
            self.conn.execute("BEGIN")
            self.conn.executemany("INSERT OR REPLACE INTO judge(pair, data) VALUES (?, ?)",
                                  [(k, json.dumps(v, ensure_ascii=False)) for k, v in items.items()])
            self.conn.execute("COMMIT")

    def semantic_map(self):
        with self._db:
            rows = self.conn.execute("SELECT url, data FROM semantic").fetchall()
        return {u: json.loads(d) for u, d in rows}

    def load_frontier(self):
        """-> (seen set, queued matching urls, queued transit [(score, url)], extras {url: extra})"""
        seen, q_match, q_transit, extras = set(), [], [], {}
        for url, kind, status, score, extra in self.conn.execute("SELECT url, kind, status, score, extra FROM urls"):
            seen.add(url)
            if extra:
                try:
                    extras[url] = json.loads(extra)
                except Exception:
                    pass
            if status == ST_QUEUED:
                if kind == KIND_MATCH:
                    q_match.append(url)
                else:
                    q_transit.append((score, url))
        return seen, q_match, q_transit, extras

    def counts(self):
        r = self.conn.execute("SELECT "
                              "SUM(kind=1), SUM(kind=1 AND status=1), SUM(kind=2 AND status=1), SUM(status=0) FROM urls").fetchone()
        return {"matched": r[0] or 0, "matched_done": r[1] or 0, "transit_done": r[2] or 0, "queued": r[3] or 0}


# ------------------------------------------------------------ listing / housekeeping

def list_crawls():
    items = []
    for f in sorted(os.listdir(crawls_dir()), reverse=True):
        if not f.endswith(".zond"):
            continue
        path = os.path.join(crawls_dir(), f)
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            meta = {}
            for k, v in con.execute("SELECT key, value FROM meta"):
                try:
                    meta[k] = json.loads(v)
                except Exception:
                    meta[k] = v
            queued = con.execute("SELECT COUNT(*) FROM urls WHERE status=0").fetchone()[0]
            done = con.execute("SELECT COUNT(*) FROM results").fetchone()[0]
            con.close()
        except Exception:
            continue
        status = meta.get("status", "running")
        hb = meta.get("heartbeat") or meta.get("updated") or 0
        alive = status in ("running", "paused") and (time.time() - float(hb or 0)) < ALIVE_SEC
        items.append({
            "id": f[:-5],
            "label": meta.get("label", ""),
            "start_urls": meta.get("start_urls", []),
            "mode": meta.get("mode", ""),
            "status": status,
            # 'running' in a file that nobody holds open == the app was closed or the PC went off
            "interrupted": status in ("running", "paused") and not alive,
            "alive": alive,
            "background": bool(meta.get("worker_pid")),
            "auto_resume": bool(meta.get("auto_resume", True)),
            "processed": (meta.get("stats") or {}).get("processed", done),
            "resumable": queued > 0 and status != "finished",
            "results": done,
            "queued": queued,
            "created": meta.get("created"),
            "updated": meta.get("updated"),
            "size_mb": round(os.path.getsize(path) / 1048576, 1),
        })
    return items


def control_path(crawl_id):
    return os.path.join(crawls_dir(), os.path.basename(crawl_id) + ".ctl")


def write_control(crawl_id, cmd):
    """UI -> background worker: 'pause' | 'resume' | 'stop'"""
    p = control_path(crawl_id)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"cmd": cmd, "ts": time.time()}, f)
    os.replace(tmp, p)


def read_control(crawl_id):
    try:
        with open(control_path(crawl_id), encoding="utf-8") as f:
            return json.load(f).get("cmd")
    except Exception:
        return None


def delete_crawl(crawl_id):
    base = os.path.join(crawls_dir(), os.path.basename(crawl_id) + ".zond")
    for p in (base, base + "-wal", base + "-shm", control_path(crawl_id)):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def cleanup_old(keep=KEEP_CRAWLS):
    items = list_crawls()
    finished = [i for i in items if not i["resumable"]]
    for item in finished[keep:]:
        delete_crawl(item["id"])
