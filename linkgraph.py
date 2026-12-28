"""
Link graph for SEO ZOND (1.2).

  * extract_links()   every <a href> of a page with anchor, kind (text / image), zone (top / middle / bottom
                      third of the page), rel flags and how many identical links the page has;
  * classify_error()  timeout / dns / ssl / connection / redirect_loop for requests that got no answer;
  * RobotsRules       Google-style robots.txt matching (* and $ wildcards, longest rule wins, Allow on a tie);
  * LinkChecker       response codes of link targets the crawler did not fetch (external, outside Include,
                      over the limit): HEAD, GET without the body on 403/405/501, every URL once,
                      max 2 requests at a time per external host, a normal browser User-Agent outside the site;
  * analyze()         after the crawl: click depth + path, inlinks, sitemap flag + orphans, indexability,
                      Title duplicate groups. Writes page_metrics.

Everything works on the crawl file (crawl_store.CrawlStore), so ZONDik and the window read the same data.
"""
import json
import re
import threading
import time
import concurrent.futures
from collections import defaultdict, deque
from urllib.parse import urljoin, urlparse, urlunparse, unquote

import requests

from crawl_store import (INFO_PAGE, INFO_TRANSIT, INFO_CHECKED, REL_NOFOLLOW, REL_SPONSORED, REL_UGC,
                         LINK_ZONE_UA)

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
UNVERIFIABLE = {401, 403, 429, 999}     # external sites that refuse robots: "could not check", not an error
ANCHOR_MAX = 200
SKIP_SCHEMES = ("javascript:", "mailto:", "tel:", "data:", "#", "sms:", "skype:", "viber:", "tg:", "whatsapp:")

ZONE_TOP, ZONE_MIDDLE, ZONE_BOTTOM = 4, 5, 6
KIND_TEXT, KIND_IMAGE, KIND_REDIRECT = 0, 1, 2



def normalize(url):
    """Same rule as Crawler._normalize: no #fragment, lower-case scheme/host, '' path -> '/'."""
    try:
        url = url.strip().split('#')[0]
        p = urlparse(url)
    except Exception:
        return None
    if p.scheme.lower() not in ("http", "https") or not p.netloc:
        return None
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path or "/", p.params, p.query, ""))


# second-level names under which sites are registered (site.com.ua, site.co.uk ...)
_SLD = {"com", "net", "org", "gov", "edu", "co", "in", "biz", "info", "ltd", "kiev", "kyiv", "lviv", "od",
        "dp", "kh", "zp", "dn", "lg", "cn", "ck", "zt", "te", "if", "lt", "pl", "ac", "me", "nom", "mil"}


def root_domain(host):
    """shop.site.com.ua -> site.com.ua; www.site.ua -> site.ua. IPs and one-label hosts stay as they are."""
    host = bare_host(host)
    parts = host.split(".")
    if len(parts) <= 2 or host.replace(".", "").isdigit():
        return host
    if len(parts[-1]) == 2 and parts[-2] in _SLD:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def host_in(host, domains, subdomains=False):
    """Is host one of domains (www ignored); with subdomains=True also any subdomain of them."""
    h = bare_host(host)
    if h in domains:
        return True
    return subdomains and any(h.endswith("." + d) for d in domains)


def bare_host(netloc):
    netloc = (netloc or "").lower().split(":")[0]
    return netloc[4:] if netloc.startswith("www.") else netloc


# ------------------------------------------------------------------ link extraction

def _third(i, n):
    """Zone = which third of the page the link is in, by its place among all links of the page.
    Class names (menu, footer ...) are not used: on real sites they mislead (a "footer" class on a wrapper)."""
    if n <= 0:
        return ZONE_MIDDLE
    p = i / n
    return ZONE_TOP if p < 1 / 3 else (ZONE_MIDDLE if p < 2 / 3 else ZONE_BOTTOM)


def extract_links(html, base_url):
    """-> (links, follow) where
         links  = [(dst, kind, zone, rel, count, anchor)]  (identical links merged, count = how many)
         follow = absolute URLs in page order (for the crawl queue)"""
    import lxml.html
    if not html:
        return [], []
    try:
        if isinstance(html, bytes):
            html = html.decode("utf-8", "replace")
        # lxml refuses str input with an XML encoding declaration
        if html.lstrip()[:5].lower() == "<?xml":
            html = html.split("?>", 1)[-1]
        doc = lxml.html.document_fromstring(html)
    except Exception:
        return [], []
    base = base_url
    b = doc.find(".//base[@href]")
    if b is not None:
        base = urljoin(base_url, (b.get("href") or "").strip())

    found = []
    follow = []
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.lower().startswith(SKIP_SCHEMES):
            continue
        try:
            absolute = urljoin(base, href)
        except ValueError:
            continue
        dst = normalize(absolute)
        if not dst:
            continue
        follow.append(absolute)
        text = " ".join((a.text_content() or "").split())
        kind = KIND_TEXT
        if not text:
            img = a.find(".//img")
            if img is not None:
                kind = KIND_IMAGE
                text = " ".join((img.get("alt") or "").split())
            else:
                text = " ".join((a.get("title") or a.get("aria-label") or "").split())
        rel = 0
        for tok in (a.get("rel") or "").lower().split():
            rel |= {"nofollow": REL_NOFOLLOW, "sponsored": REL_SPONSORED, "ugc": REL_UGC}.get(tok, 0)
        found.append((dst, kind, rel, text[:ANCHOR_MAX]))

    merged = {}
    order = []
    n = len(found)
    for i, (dst, kind, rel, text) in enumerate(found):
        key = (dst, kind, _third(i, n), rel, text)
        if key in merged:
            merged[key] += 1
        else:
            merged[key] = 1
            order.append(key)
    links = [(k[0], k[1], k[2], k[3], merged[k], k[4]) for k in order]
    return links, follow


def rel_text(rel):
    out = []
    if rel & REL_NOFOLLOW:
        out.append("nofollow")
    if rel & REL_SPONSORED:
        out.append("sponsored")
    if rel & REL_UGC:
        out.append("ugc")
    return " ".join(out)


# ------------------------------------------------------------------ responses

def classify_error(exc):
    """No HTTP answer -> short machine code for error_type."""
    name = type(exc).__name__
    text = str(exc).lower()
    if isinstance(exc, requests.exceptions.TooManyRedirects) or "redirect" in name.lower() and "many" in text:
        return "redirect_loop"
    if isinstance(exc, requests.exceptions.SSLError) or "ssl" in text or "certificate" in text:
        return "ssl"
    if isinstance(exc, requests.exceptions.Timeout) or "timed out" in text or "timeout" in text:
        return "timeout"
    if ("name resolution" in text or "getaddrinfo" in text or "nodename nor servname" in text
            or "name or service not known" in text or "no address associated" in text or "err_name_not_resolved" in text):
        return "dns"
    if isinstance(exc, (requests.exceptions.ConnectionError, ConnectionError)) or "connection" in text or "reset" in text:
        return "connection"
    return "other"


ERROR_UA = {"timeout": "Тайм-аут", "dns": "DNS: домен не знайдено", "ssl": "Помилка SSL",
            "connection": "Розрив з'єднання", "redirect_loop": "Цикл редиректів", "other": "Немає відповіді"}


def x_robots_noindex(value):
    """X-Robots-Tag: 'noindex', 'none', 'googlebot: noindex, nofollow' ..."""
    v = (value or "").lower()
    return "noindex" in v or re.search(r"(^|[\s,:])none($|[\s,])", v) is not None


def retry_after_seconds(headers, attempt):
    ra = (headers or {}).get("Retry-After") if headers else None
    if ra:
        ra = ra.strip()
        if ra.isdigit():
            return min(30, int(ra))
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(ra)
            return max(1, min(30, int(dt.timestamp() - time.time())))
        except Exception:
            pass
    return min(30, 2 * (2 ** attempt))      # 2, 4, 8 s


# ------------------------------------------------------------------ robots.txt (Google rules)

class RobotsRules:
    def __init__(self, text, agent_token="*"):
        self.rules = []                      # [(allow: bool, regex, length)]
        groups = []                          # [(agents set, [(allow, path)])]
        cur_agents, cur_rules, last_was_rule = set(), [], False
        for raw in (text or "").splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, val = line.split(":", 1)
            key, val = key.strip().lower(), val.strip()
            if key == "user-agent":
                if last_was_rule:
                    groups.append((cur_agents, cur_rules))
                    cur_agents, cur_rules = set(), []
                cur_agents.add(val.lower())
                last_was_rule = False
            elif key in ("allow", "disallow"):
                last_was_rule = True
                if cur_agents:
                    cur_rules.append((key == "allow", val))
        if cur_agents:
            groups.append((cur_agents, cur_rules))
        token = (agent_token or "*").lower()
        chosen = [r for a, r in groups if any(x != "*" and x in token for x in a)]
        if not chosen:
            chosen = [r for a, r in groups if "*" in a]
        for rules in chosen:
            for allow, path in rules:
                if not path:
                    continue          # empty Disallow = allow everything
                self.rules.append((allow, self._compile(path), len(path)))

    @staticmethod
    def _compile(path):
        anchored = path.endswith("$")
        if anchored:
            path = path[:-1]
        rx = "".join(".*" if ch == "*" else re.escape(ch) for ch in path)
        return re.compile("^" + rx + ("$" if anchored else ""))

    def allowed(self, url):
        p = urlparse(url)
        target = (p.path or "/") + (("?" + p.query) if p.query else "")
        try:
            target_dec = unquote(target)
        except Exception:
            target_dec = target
        best = None
        for allow, rx, ln in self.rules:
            if rx.match(target) or rx.match(target_dec):
                if best is None or ln > best[1] or (ln == best[1] and allow and not best[0]):
                    best = (allow, ln)
        return True if best is None else best[0]


def robots_token(bot_type):
    """robots.txt group used for the 'closed in robots.txt' check: always Googlebot's — the audit is about Google."""
    return "googlebot"


# ------------------------------------------------------------------ User-Agent

BOT_HOME = "https://gitlab.com/vladmusii24/seo-zond"
_CHROME = "Chrome/131.0.0.0"


def user_agent_for(settings):
    """The crawl's User-Agent. Search engine bots are NOT imitated: Cloudflare and other firewalls compare
    "Googlebot" / "bingbot" with the engines' official IP ranges and block the fake ones
    ("Anomaly:Header:User-Agent - Fake Google Bot")."""
    try:
        from version import VERSION
    except Exception:
        VERSION = "1"
    bot = f"SEOZondBot/{VERSION}; +{BOT_HOME}"
    kind = (settings or {}).get("botType") or "seozond"
    desktop = f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) {_CHROME} Safari/537.36"
    mobile = f"Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) {_CHROME} Mobile Safari/537.36"
    if kind == "custom":
        custom = str((settings or {}).get("customUserAgent") or "").strip()
        return custom or f"Mozilla/5.0 (compatible; {bot})"
    return {
        "seozond": f"Mozilla/5.0 (compatible; {bot})",
        "seozond_mobile": f"{mobile} (compatible; {bot})",
        "chrome": desktop,
        "chrome_mobile": mobile,
    }.get(BOT_MIGRATE.get(kind, kind), f"Mozilla/5.0 (compatible; {bot})")


# settings of 1.2.3 and older: Google / Bing imitation -> our own bot (desktop / mobile)
BOT_MIGRATE = {"google_desktop": "seozond", "google_mobile": "seozond_mobile", "bing": "seozond"}


# ------------------------------------------------------------------ link checker

class LinkChecker:
    """Codes of URLs nobody fetched. internal_session: the crawl session (its UA + domain-bound cookies)."""

    def __init__(self, internal_session, base_domains, check_external=True, workers=8, per_host=2, subdomains=False,
                 proxy=None, stop=lambda: False, progress=None, limit=50000):
        self.internal = internal_session
        self.base_domains = set(base_domains)
        self.subdomains = subdomains
        self.check_external = check_external
        self.workers = max(1, workers)
        self.per_host = per_host
        self.stop = stop
        self.progress = progress or (lambda done, total: None)
        self.limit = limit
        self.external = requests.Session()
        self.external.headers.update({"User-Agent": BROWSER_UA, "Accept": "text/html,*/*;q=0.8",
                                      "Accept-Language": "uk,en;q=0.8"})
        if proxy:
            self.external.proxies.update({"http": proxy, "https": proxy})
        ad = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
        self.external.mount("http://", ad)
        self.external.mount("https://", ad)
        self._host_sem = defaultdict(lambda: threading.Semaphore(self.per_host))
        self._host_lock = threading.Lock()

    def is_internal(self, url):
        return host_in(urlparse(url).netloc, self.base_domains, self.subdomains)

    def _sem(self, host):
        with self._host_lock:
            return self._host_sem[host]

    def check_one(self, url):
        internal = self.is_internal(url)
        session = self.internal if internal else self.external
        host = urlparse(url).netloc.lower()
        sem = None if internal else self._sem(host)
        if sem:
            sem.acquire()
        try:
            info = {"crawled": INFO_CHECKED, "external": 0 if internal else 1}
            for attempt in range(4):
                try:
                    r = session.head(url, timeout=10, allow_redirects=True)
                    if r.status_code in (403, 405, 501):
                        r = session.get(url, timeout=12, allow_redirects=True, stream=True)
                        r.close()
                    if r.status_code in (429, 503) and attempt < 3:
                        time.sleep(retry_after_seconds(r.headers, attempt))
                        continue
                    chain = [{"url": h.url, "code": h.status_code} for h in r.history] + [{"url": r.url, "code": r.status_code}]
                    info.update(code=chain[0]["code"], final=r.status_code, final_url=normalize(r.url) or r.url,
                                redirects=len(r.history), chain=chain if r.history else [],
                                x_robots=r.headers.get("X-Robots-Tag"))
                    if not internal and r.status_code in UNVERIFIABLE:
                        info["unverified"] = 1
                    return info
                except Exception as e:
                    info.update(code=None, final=None, error=classify_error(e))
                    return info
            return info
        finally:
            if sem:
                sem.release()

    def run(self, urls, on_result):
        urls = list(urls)[: self.limit]
        if not self.check_external:
            urls = [u for u in urls if self.is_internal(u)]
        total = len(urls)
        done = 0
        if not total:
            return 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as ex:
            it = iter(urls)
            futures = {}
            while True:
                while len(futures) < self.workers * 2 and not self.stop():
                    try:
                        u = next(it)
                    except StopIteration:
                        break
                    futures[ex.submit(self.check_one, u)] = u
                if not futures:
                    break
                ready, _ = concurrent.futures.wait(list(futures), timeout=0.5,
                                                    return_when=concurrent.futures.FIRST_COMPLETED)
                for f in ready:
                    u = futures.pop(f)
                    try:
                        on_result(u, f.result())
                    except Exception:
                        pass
                    done += 1
                    if done % 25 == 0 or done == total:
                        self.progress(done, total)
                if self.stop():
                    for f in futures:
                        f.cancel()
                    break
        return done


# ------------------------------------------------------------------ post-crawl analysis

def _norm_title(t):
    t = " ".join(str(t or "").split()).lower()
    return "" if t in ("", "-") else t


def _same_url(a, b):
    def k(u):
        p = urlparse(u)
        return (p.scheme, bare_host(p.netloc), (p.path or "/").rstrip("/") or "/", p.query)
    try:
        return k(a) == k(b)
    except Exception:
        return a == b


def analyze(store, *, mode, start_urls, follow_links, sitemap_found, robots=None, progress=None):
    """Compute and store page_metrics. robots: {host: RobotsRules}. Returns summary dict."""
    progress = progress or (lambda msg: None)
    con = store.conn
    store.flush(force=True)
    progress("Будую індекси посилань...")
    store.build_link_indexes()

    with store._db:
        url_of = dict(con.execute("SELECT id, url FROM link_urls").fetchall())
        id_of = {u: i for i, u in url_of.items()}
        info = {}
        for row in con.execute("SELECT id, code, final, final_url, redirects, error, x_robots, meta_noindex, canonical, "
                               "title, crawled, unverified FROM url_info"):
            info[row[0]] = row
        report_ids = []
        for (d,) in con.execute("SELECT data FROM results"):
            try:
                u = json.loads(d).get("url")
            except Exception:
                continue
            if u in id_of:
                report_ids.append(id_of[u])
        in_sitemap_ids = {i for (i,) in con.execute("SELECT id FROM sitemap_urls")}

    # ---- graph: src -> {dst} (redirect hops are free: dst -> final)
    progress("Рахую глибину в кліках...")
    adj = defaultdict(set)
    with store._db:
        for src, dst in con.execute("SELECT DISTINCT src, dst FROM links WHERE src <> dst"):
            adj[src].add(dst)
    redirect_to = {}
    for i, r in info.items():
        if r[4] and r[3]:                       # redirects > 0 and final_url
            fid = id_of.get(r[3])
            if fid and fid != i:
                redirect_to[i] = fid

    depth, parent = {}, {}
    starts = []
    if mode == "spider" or follow_links:
        for u in start_urls or []:
            n = normalize(u if "://" in u else "https://" + u)
            if n and n in id_of:
                starts.append(id_of[n])
        if mode != "spider":
            # sitemap + follow links: depth from the home page, if it was crawled
            for u in list(start_urls or [])[:1]:
                p = urlparse(u if "://" in u else "https://" + u)
                home = f"{p.scheme}://{p.netloc.lower()}/"
                starts = [id_of[home]] if home in id_of else []
    dq = deque()
    for s in starts:
        if s not in depth:
            depth[s] = 0
            parent[s] = None
            dq.appendleft(s)
    while dq:
        cur = dq.popleft()
        d = depth[cur]
        nxt = redirect_to.get(cur)
        if nxt is not None and (nxt not in depth or depth[nxt] > d):
            depth[nxt] = d
            parent[nxt] = parent.get(cur, cur)
            dq.appendleft(nxt)                  # 0-cost edge: redirect is not a click
        if nxt is not None:
            continue                            # a redirecting URL has no links of its own
        for dst in adj.get(cur, ()):
            if dst not in depth:
                depth[dst] = d + 1
                parent[dst] = cur
                dq.append(dst)

    # ---- inlinks
    progress("Рахую вхідні посилання...")
    inl = {}
    with store._db:
        for dst, total, pages in con.execute("SELECT dst, SUM(count), COUNT(DISTINCT src) FROM links "
                                             "WHERE src <> dst AND kind <> 2 GROUP BY dst"):
            inl[dst] = (total, pages)

    # ---- indexability + Title groups
    progress("Перевіряю індексованість і дублі Title...")
    metrics = {}
    title_groups = defaultdict(list)
    for pid in report_ids:
        r = info.get(pid)
        m = {}
        reason = ""
        url = url_of.get(pid, "")
        if r is None:
            m["indexable"] = None
        else:
            code, final, final_url, redirects, err, xr, meta_ni, canon = r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8]
            if code != 200:
                reason = "немає відповіді" if code is None else f"не 200 ({code})"
            elif meta_ni:
                reason = "noindex у meta"
            elif x_robots_noindex(xr):
                reason = "noindex у заголовку X-Robots-Tag"
            elif robots is not None and not _robots_ok(robots, url):
                reason = "закрито в robots.txt"
            elif canon and canon != "-" and not _same_url(urljoin(url, canon), url):
                reason = "canonical на іншу адресу"
            m["indexable"] = "Ні" if reason else "Так"
            m["index_reason"] = reason
            if not reason:
                t = _norm_title(r[9])
                if t:
                    title_groups[t].append(pid)
        if depth.get(pid) is not None:
            m["click_depth"] = depth[pid]
            par = parent.get(pid)
            m["parent"] = url_of.get(par, "") if par else ""
            # the whole shortest path from the start page (for the page panel and ZONDik)
            path, cur, guard = [], par, 0
            while cur is not None and guard < 50:
                path.append(url_of.get(cur, ""))
                cur = parent.get(cur)
                guard += 1
            m["path"] = list(reversed(path))
        else:
            m["click_depth"] = "—" if not starts else "не знайдено"
        tot, pages = inl.get(pid, (0, 0))
        m["inlinks"] = tot
        m["inlink_pages"] = pages
        m["in_sitemap"] = ("Так" if pid in in_sitemap_ids else "Ні") if sitemap_found else "—"
        metrics[pid] = m

    gid = 0
    dup_pages = 0
    for t, ids in sorted(title_groups.items(), key=lambda kv: -len(kv[1])):
        if len(ids) < 2:
            continue
        gid += 1
        dup_pages += len(ids)
        for pid in ids:
            metrics[pid]["title_dup_group"] = gid
            metrics[pid]["title_dup_count"] = len(ids)
    for m in metrics.values():
        m.setdefault("title_dup_count", 0)

    store.put_page_metrics(metrics)

    # ---- sitemap URLs nobody links to
    orphans = 0
    if sitemap_found:
        linked = set(inl) | {f for i, f in redirect_to.items() if i in inl}   # reached through a linked redirect
        orphans = sum(1 for i in in_sitemap_ids if i not in linked and i not in set(starts))

    summary = {"pages": len(report_ids), "title_dup_groups": gid, "title_dup_pages": dup_pages,
               "orphans": orphans, "click_depth": bool(starts),
               "not_indexable": sum(1 for m in metrics.values() if m.get("indexable") == "Ні")}
    store.set_meta(analysis=summary, analysis_at=time.time())
    store.flush(force=True)
    return summary


def _robots_ok(robots, url):
    rules = robots.get(urlparse(url).netloc.lower())
    return True if rules is None else rules.allowed(url)


# ------------------------------------------------------------------ queries (window panel, export, ZONDik)

def _ro(path):
    import sqlite3
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    return con


def has_table(con, name):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def code_label(code, final, unverified, error):
    if error:
        return ERROR_UA.get(error, "Немає відповіді")
    if unverified:
        return f"{code} · не вдалося перевірити"
    if code is None:
        return "—"
    return str(code) if final in (None, code) else f"{code} → {final}"


def inlinks(con, url_id, offset=0, limit=200):
    rows = con.execute(
        "SELECT s.url, l.anchor, l.kind, l.zone, l.rel, l.count FROM links l JOIN link_urls s ON s.id = l.src "
        "WHERE l.dst = ? AND l.src <> l.dst AND l.kind <> 2 ORDER BY s.url LIMIT ? OFFSET ?", (url_id, limit, offset)).fetchall()
    total = con.execute("SELECT COUNT(*) FROM links WHERE dst = ? AND src <> dst AND kind <> 2", (url_id,)).fetchone()[0]
    items = [{"from": u, "anchor": a or "", "kind": "image" if k == 1 else "text", "zone": LINK_ZONE_UA.get(z, "—"),
              "rel": rel_text(r or 0), "count": c} for u, a, k, z, r, c in rows]
    return items, total


def outlinks(con, url_id, limit=5000):
    rows = con.execute(
        "SELECT d.url, l.anchor, l.kind, l.zone, l.rel, l.count, i.code, i.final, i.final_url, i.unverified, i.error, i.external "
        "FROM links l JOIN link_urls d ON d.id = l.dst LEFT JOIN url_info i ON i.id = l.dst "
        "WHERE l.src = ? AND l.kind <> 2 LIMIT ?", (url_id, limit)).fetchall()
    return [{"to": u, "anchor": a or "", "kind": "image" if k == 1 else "text", "zone": LINK_ZONE_UA.get(z, "—"),
             "rel": rel_text(r or 0), "count": c, "code": code, "final": final, "final_url": fu,
             "unverified": bool(unv), "error": err, "external": bool(ext),
             "label": code_label(code, final, unv, err) if (code is not None or err) else "не перевірено"}
            for u, a, k, z, r, c, code, final, fu, unv, err, ext in rows]


def iter_all_links(con):
    """Every link of the crawl for the export: from, to, anchor, zone, rel, kind, count, code."""
    cur = con.execute(
        "SELECT s.url, d.url, l.anchor, l.zone, l.rel, l.kind, l.count, i.code, i.final, i.unverified, i.error "
        "FROM links l JOIN link_urls s ON s.id = l.src JOIN link_urls d ON d.id = l.dst "
        "LEFT JOIN url_info i ON i.id = l.dst WHERE l.kind <> 2")
    for src, dst, anchor, zone, rel, kind, count, code, final, unv, err in cur:
        yield {"Звідки": src, "Куди": dst, "Анкор": anchor or "", "Зона": LINK_ZONE_UA.get(zone, "—"),
               "rel": rel_text(rel or 0), "Тип": "Картинка" if kind == 1 else "Текст", "Кількість": count,
               "Код": code if code is not None else "", "Кінцевий код": final if final is not None else "",
               "Статус перевірки": ("Не вдалося перевірити" if unv else (ERROR_UA.get(err, err) if err else ""))}


def orphans(con, limit=100000):
    """Sitemap URLs that no crawled page links to."""
    rows = con.execute(
        "SELECT u.url, i.code FROM sitemap_urls s JOIN link_urls u ON u.id = s.id LEFT JOIN url_info i ON i.id = s.id "
        "WHERE NOT EXISTS (SELECT 1 FROM links l WHERE l.dst = s.id AND l.src <> l.dst AND l.kind <> 2) "
        "AND NOT EXISTS (SELECT 1 FROM url_info r JOIN links l2 ON l2.dst = r.id "
        "                WHERE r.final_url = u.url AND r.redirects > 0 AND l2.src <> l2.dst) LIMIT ?",
        (limit,)).fetchall()
    return [{"url": u, "code": c} for u, c in rows]
