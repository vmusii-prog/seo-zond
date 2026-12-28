"""
Read-only lookups in SEO ZOND crawl files for the ZONDik Chrome extension.

Standard library only (sqlite3, json): the native messaging host must start in a fraction of a second,
without Qt, Playwright or requests.

Rules:
  * the newest FINISHED crawl that contains the URL is used (status finished / stopped);
  * URLs are matched after the crawler's normalisation; without an exact hit the variants with / without
    the trailing slash and with / without www. are tried, the variant found is reported back;
  * old crawl files (before 1.2) have no link tables: what exists is returned, everything else is null;
  * settings stored in a crawl file are NEVER returned (cookies and the proxy address live there).
"""
import json
import os
import sqlite3
import time
from urllib.parse import urlparse, urlunparse

PROTOCOL = 1
FINISHED = ("finished", "stopped")
ERROR_UA = {"timeout": "Тайм-аут", "dns": "DNS: домен не знайдено", "ssl": "Помилка SSL",
            "connection": "Розрив з'єднання", "redirect_loop": "Цикл редиректів", "other": "Немає відповіді"}
ZONE_UA = {0: "Текст", 1: "Меню", 2: "Хлібні крихти", 3: "Підвал", 4: "Верх", 5: "Середина", 6: "Низ"}


def crawls_dir():
    import platform_utils
    return os.path.join(platform_utils.data_dir(), "crawls")


def normalize(url):
    try:
        url = str(url).strip().split('#')[0]
        p = urlparse(url)
    except Exception:
        return None
    if p.scheme.lower() not in ("http", "https") or not p.netloc:
        return None
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path or "/", p.params, p.query, ""))


def variants(url):
    """Exact URL first, then / without trailing slash, then www. toggled (and both)."""
    n = normalize(url)
    if not n:
        return []
    p = urlparse(n)
    paths = [p.path]
    if p.path != "/":
        paths.append(p.path[:-1] if p.path.endswith("/") else p.path + "/")
    hosts = [p.netloc, p.netloc[4:] if p.netloc.startswith("www.") else "www." + p.netloc]
    out = []
    for h in hosts:
        for path in paths:
            v = urlunparse((p.scheme, h, path, p.params, p.query, ""))
            if v not in out:
                out.append(v)
    return out


def _rel_text(rel):
    rel = rel or 0
    return " ".join(x for bit, x in ((1, "nofollow"), (2, "sponsored"), (4, "ugc")) if rel & bit)


class Crawl:
    """One crawl file opened read-only."""

    def __init__(self, path):
        self.path = path
        self.id = os.path.splitext(os.path.basename(path))[0]
        self.con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3, check_same_thread=False)
        self.tables = {r[0] for r in self.con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.meta = {}
        for k, v in self.con.execute("SELECT key, value FROM meta"):
            if k == "settings":
                continue                   # never read further: cookies / proxy live there
            try:
                self.meta[k] = json.loads(v)
            except Exception:
                self.meta[k] = v
        self.has_graph = {"link_urls", "url_info", "links"} <= self.tables
        self._mtime = os.path.getmtime(path)

    def close(self):
        try:
            self.con.close()
        except Exception:
            pass

    @property
    def status(self):
        return self.meta.get("status", "running")

    @property
    def date(self):
        ts = self.meta.get("created") or self.meta.get("updated")
        try:
            return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(float(ts)))
        except Exception:
            return None

    # ---- lookups
    def url_id(self, url):
        if not self.has_graph:
            return None
        r = self.con.execute("SELECT id FROM link_urls WHERE url = ?", (url,)).fetchone()
        return r[0] if r else None

    def result_row(self, url):
        r = self.con.execute("SELECT data FROM results WHERE url = ? ORDER BY id DESC LIMIT 1", (url,)).fetchone()
        return json.loads(r[0]) if r else None

    def find_page(self, url):
        """-> (matched_url, url_id or None, result row) for a crawled page of the report, or None"""
        if self.has_graph:
            # indexed path: link_urls(url) is UNIQUE, results(url) is indexed after the crawl
            for v in variants(url):
                r = self.con.execute("SELECT u.id FROM link_urls u JOIN url_info i ON i.id = u.id "
                                     "WHERE u.url = ? AND i.crawled = 1", (v,)).fetchone()
                if r:
                    row = self.result_row(v)
                    if row is not None:
                        return v, r[0], row
            return None
        for v in variants(url):           # old crawl file (no link tables): plain scan
            row = self.result_row(v)
            if row is not None:
                return v, None, row
        return None

    def find_known(self, url):
        """Any URL with a known code (page, transit page or checked link) -> (matched_url, url_id)"""
        if not self.has_graph:
            return None
        for v in variants(url):
            r = self.con.execute("SELECT u.id FROM link_urls u JOIN url_info i ON i.id = u.id WHERE u.url = ?",
                                 (v,)).fetchone()
            if r:
                return v, r[0]
        return None

    def info(self, uid):
        if uid is None or "url_info" not in self.tables:
            return None
        r = self.con.execute("SELECT code, final, final_url, redirects, chain, error, x_robots, meta_noindex, canonical, "
                             "title, crawled, unverified, external FROM url_info WHERE id = ?", (uid,)).fetchone()
        if not r:
            return None
        keys = ("code", "final", "final_url", "redirects", "chain", "error", "x_robots", "meta_noindex", "canonical",
                "title", "crawled", "unverified", "external")
        d = dict(zip(keys, r))
        try:
            d["chain"] = json.loads(d["chain"] or "[]")
        except Exception:
            d["chain"] = []
        return d

    def metrics(self, uid):
        if uid is None or "page_metrics" not in self.tables:
            return {}
        r = self.con.execute("SELECT data FROM page_metrics WHERE id = ?", (uid,)).fetchone()
        return json.loads(r[0]) if r else {}

    def semantic(self, url):
        if "semantic" not in self.tables:
            return None
        r = self.con.execute("SELECT data FROM semantic WHERE url = ?", (url,)).fetchone()
        return json.loads(r[0]) if r else None

    def linking_pages(self, uid):
        if uid is None or "links" not in self.tables:
            return None
        return self.con.execute("SELECT COUNT(DISTINCT src) FROM links WHERE dst = ? AND src <> dst AND kind <> 2",
                                (uid,)).fetchone()[0]

    def title_duplicates(self, uid, group, limit=20):
        if not group:
            return []
        try:
            rows = self.con.execute(
                "SELECT u.url FROM page_metrics m JOIN link_urls u ON u.id = m.id "
                "WHERE json_extract(m.data, '$.title_dup_group') = ? AND m.id <> ? LIMIT ?", (group, uid, limit)).fetchall()
            return [u for (u,) in rows]
        except sqlite3.Error:
            return []

    def inlinks(self, uid, offset=0, limit=200):
        if uid is None or "links" not in self.tables:
            return None, 0
        total = self.con.execute("SELECT COUNT(*) FROM links WHERE dst = ? AND src <> dst AND kind <> 2", (uid,)).fetchone()[0]
        rows = self.con.execute(
            "SELECT s.url, l.anchor, l.kind, l.zone, l.rel, l.count FROM links l JOIN link_urls s ON s.id = l.src "
            "WHERE l.dst = ? AND l.src <> l.dst AND l.kind <> 2 ORDER BY s.url LIMIT ? OFFSET ?",
            (uid, limit, offset)).fetchall()
        return [{"from": u, "anchor": a or "", "image": k == 1, "zone": ZONE_UA.get(z, None),
                 "rel": _rel_text(r), "count": c} for u, a, k, z, r, c in rows], total


class Library:
    """All crawl files, newest first. Connections are cached and reopened when a file changes."""

    def __init__(self, directory=None):
        self.dir = directory or crawls_dir()
        self._cache = {}

    def crawls(self, finished_only=True):
        try:
            names = sorted((f for f in os.listdir(self.dir) if f.endswith(".zond")), reverse=True)
        except FileNotFoundError:
            return
        for f in names:
            path = os.path.join(self.dir, f)
            try:
                mtime = os.path.getmtime(path)
                c = self._cache.get(path)
                if c is None or c._mtime != mtime:
                    if c:
                        c.close()
                    c = Crawl(path)
                    self._cache[path] = c
            except Exception:
                continue
            if not finished_only or c.status in FINISHED:
                yield c

    def crawl_by_id(self, crawl_id):
        for c in self.crawls():
            if c.id == crawl_id:
                return c
        return None

    def find_page(self, url):
        """Newest finished crawl that has this page in its report."""
        for c in self.crawls():
            hit = c.find_page(url)
            if hit:
                return c, hit
        return None, None

    def find_crawl_for_links(self, urls, page=None):
        if page:
            c, _ = self.find_page(page)
            if c:
                return c
        for c in self.crawls():
            for u in urls[:20]:
                if c.find_page(u) or c.find_known(u):
                    return c
        return None


# ------------------------------------------------------------------ crawl progress

ALIVE_SEC = 25


def crawl_state(c):
    m = c.meta
    stats = m.get("stats") or {}
    hb = m.get("heartbeat") or m.get("updated") or 0
    try:
        alive = c.status in ("running", "paused") and (time.time() - float(hb)) < ALIVE_SEC
    except Exception:
        alive = False
    status = c.status
    if status in ("running", "paused") and not alive:
        status = "interrupted"
    return {"crawl": c.id, "status": status, "alive": alive,
            "phase": stats.get("phase"),                     # crawl / sitemap / links / analyze / done
            "processed": stats.get("processed", m.get("processed", 0)) or 0,
            "total": stats.get("total", m.get("total", 0)) or 0,
            "start_url": (m.get("start_urls") or [None])[0], "crawl_date": c.date}


def _running_crawl_for_host(lib, netloc):
    bare = netloc[4:] if netloc.startswith("www.") else netloc
    for c in lib.crawls(finished_only=False):
        st = crawl_state(c)
        if st["alive"] and c.meta.get("label", "") in _labels(netloc):
            return c
    return None


def _san(host):
    return "".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in host)[:60]


def _labels(netloc):
    bare = netloc[4:] if netloc.startswith("www.") else netloc
    return {_san(netloc), _san(bare), _san("www." + bare)}


def new_crawl_id(start_url):
    """Same shape as crawl_store.CrawlStore.create: <time>_<host> (+ a counter if it exists)."""
    host = urlparse(start_url).netloc or "crawl"
    label = _san(host)
    return time.strftime("%Y%m%d-%H%M%S") + "_" + label


# ------------------------------------------------------------------ request handlers

def _page_payload(c, matched, uid, row):
    info = c.info(uid) or {}
    m = c.metrics(uid)
    code = info.get("code") if info else None
    if code is None and not info:
        st = row.get("status")
        code = st if isinstance(st, int) else None
    sem = c.semantic(matched)
    # similar: null — semantics was never run for this crawl; [] — run, nothing similar; else every similar page
    similar = None
    if sem is not None:
        if isinstance(sem.get("semSimilar"), list):
            similar = [{"url": x.get("url"), "verdict": x.get("verdict") or "", "similarity": x.get("similarity"),
                        "score": x.get("score")}
                       for x in sem["semSimilar"] if x.get("url")]
        elif sem.get("semSimilarUrl") not in (None, "", "-") and sem.get("semVerdict"):
            # crawls analysed before 1.2.3 kept only the closest page
            similar = [{"url": sem.get("semSimilarUrl"), "verdict": sem.get("semVerdict") or "",
                        "similarity": sem.get("semSimilarity")}]
        else:
            similar = []
    err = info.get("error") if info else None
    return {
        "url": matched,
        "crawl": c.id,
        "crawl_date": c.date,
        "code": code,
        "final": info.get("final") if info else (row.get("status") if isinstance(row.get("status"), int) else None),
        "final_url": info.get("final_url") if info else (row.get("redirect") if row.get("redirect") not in (None, "-") else None),
        "redirects": info.get("redirects") if info else None,
        "chain": info.get("chain") if info else None,
        "error": ERROR_UA.get(err, err) if err else None,
        "title": row.get("title"),
        "canonical": row.get("canonical"),
        "noindex_meta": row.get("noindex") == "Так",
        "x_robots": info.get("x_robots") if info else None,
        "indexable": m.get("indexable"),
        "index_reason": m.get("index_reason"),
        "click_depth": m.get("click_depth") if isinstance(m.get("click_depth"), int) else None,
        "path": m.get("path"),
        "inlinks": m.get("inlinks"),
        "inlink_pages": m.get("inlink_pages"),
        "in_sitemap": {"Так": True, "Ні": False}.get(m.get("in_sitemap")),
        "title_duplicates": ({"count": m.get("title_dup_count"), "urls": c.title_duplicates(uid, m.get("title_dup_group"))}
                             if m.get("title_dup_group") else ({"count": 0, "urls": []} if m else None)),
        "similar": similar,
        "recrawled_at": m.get("recrawled_at"),
    }


def handle(lib, req, app_version="", launcher=None):
    """One request -> response dict (without id). launcher(kind, url) starts the app for open / recrawl."""
    t = req.get("type")
    if t == "ping":
        return {"ok": True, "app": "SEO ZOND", "version": app_version, "protocol": PROTOCOL}

    if t == "page":
        url = req.get("url")
        if not normalize(url or ""):
            return {"ok": False, "error": "bad_url"}
        c, hit = lib.find_page(url)
        if not c:
            any_crawl = next(iter(lib.crawls()), None)
            return {"ok": False, "error": "no_crawl" if any_crawl is None else "url_not_found"}
        matched, uid, row = hit
        out = _page_payload(c, matched, uid, row)
        out["ok"] = True
        out["requested"] = url
        return out

    if t == "links":
        urls = [u for u in (req.get("urls") or []) if isinstance(u, str)]
        offset = max(0, int(req.get("offset") or 0))
        c = lib.find_crawl_for_links(urls, req.get("page"))
        if not c:
            return {"ok": False, "error": "no_crawl" if next(iter(lib.crawls()), None) is None else "url_not_found"}
        items = []
        size = 200
        nxt = None
        for i in range(offset, len(urls)):
            u = urls[i]
            item = {"url": u}
            hit = c.find_known(u)
            if hit:
                matched, uid = hit
                info = c.info(uid) or {}
                m = c.metrics(uid)
                if matched != normalize(u):
                    item["matched"] = matched
                item.update(code=info.get("code"), final=info.get("final"))
                if info.get("redirects"):
                    item["to"] = info.get("final_url")
                if info.get("error"):
                    item["error"] = ERROR_UA.get(info["error"], info["error"])
                if info.get("unverified"):
                    item["unverified"] = True
                if info.get("external"):
                    item["external"] = True
                if info.get("crawled") == 1:
                    item["noindex"] = bool(info.get("meta_noindex")) or "noindex" in (info.get("x_robots") or "").lower()
                    if m.get("indexable"):
                        item["indexable"] = m.get("indexable") == "Так"
                item["pages"] = c.linking_pages(uid)
            else:
                pg = c.find_page(u)
                if pg:                         # old crawl file: only the report row is known
                    row = pg[2]
                    st = row.get("status")
                    item.update(code=st if isinstance(st, int) else None, final=st if isinstance(st, int) else None,
                                noindex=row.get("noindex") == "Так", pages=None)
                    if row.get("redirect") not in (None, "-"):
                        item["to"] = row.get("redirect")
                else:
                    item["found"] = False
            items.append(item)
            size += len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 1
            if size > 900_000 and i + 1 < len(urls):
                nxt = i + 1
                break
        out = {"ok": True, "crawl": c.id, "crawl_date": c.date, "items": items}
        if nxt is not None:
            out["next"] = nxt
        return out

    if t == "inlinks":
        url = req.get("url")
        offset = max(0, int(req.get("offset") or 0))
        c, hit = lib.find_page(url or "")
        if not c:
            return {"ok": False, "error": "url_not_found" if next(iter(lib.crawls()), None) else "no_crawl"}
        matched, uid, _ = hit
        if uid is None:
            return {"ok": True, "crawl": c.id, "url": matched, "items": None, "total": None}
        items, total = c.inlinks(uid, offset, 200)
        out = {"ok": True, "crawl": c.id, "url": matched, "items": items, "total": total, "offset": offset}
        if offset + 200 < total:
            out["next"] = offset + 200
        return out

    if t == "crawl_start":
        url = normalize(req.get("url") or "")
        if not url:
            return {"ok": False, "error": "bad_url"}
        p = urlparse(url)
        root = f"{p.scheme}://{p.netloc}/"
        running = _running_crawl_for_host(lib, p.netloc)
        if running:
            return {"ok": True, "started": False, "already_running": True, "crawl": running.id}
        if launcher is None:
            return {"ok": False, "error": "app_not_found"}
        crawl_id = new_crawl_id(root)
        try:
            launcher("crawl_start", root, crawl_id)
        except Exception as e:
            return {"ok": False, "error": "launch_failed", "message": str(e)[:200]}
        return {"ok": True, "started": True, "crawl": crawl_id, "url": root}

    if t == "crawl_status":
        c = None
        if req.get("crawl"):
            cid = os.path.basename(str(req["crawl"]))
            c = next((x for x in lib.crawls(finished_only=False) if x.id == cid), None)
            if c is None:
                # just launched: the program has not created the file yet
                return {"ok": True, "crawl": cid, "status": "starting", "processed": 0, "total": 0, "alive": True}
        elif req.get("url"):
            n = normalize(req["url"])
            host = urlparse(n).netloc if n else ""
            bare = host[4:] if host.startswith("www.") else host
            for x in lib.crawls(finished_only=False):
                if x.meta.get("label", "") in _labels(host):
                    c = x
                    break
        if c is None:
            return {"ok": False, "error": "no_crawl"}
        return dict(ok=True, **crawl_state(c))

    if t in ("open", "recrawl"):
        url = req.get("url")
        if not normalize(url or ""):
            return {"ok": False, "error": "bad_url"}
        if t == "recrawl":
            c, hit = lib.find_page(url)
            if not c:
                return {"ok": False, "error": "url_not_found"}
        if launcher is None:
            return {"ok": False, "error": "app_not_found"}
        try:
            launcher(t, normalize(url))
        except Exception as e:
            return {"ok": False, "error": "launch_failed", "message": str(e)[:200]}
        return {"ok": True, "started": True}

    return {"ok": False, "error": "unknown_request"}
