import requests
from bs4 import BeautifulSoup
import threading
import time
from urllib.parse import urlparse, urljoin
import re
from collections import deque
import concurrent.futures

class Crawler:
    def __init__(self, urls, settings, on_result_cb, on_progress_cb, on_finish_cb):
        self.settings = settings
        self.on_result_cb = on_result_cb
        self.on_progress_cb = on_progress_cb
        self.on_finish_cb = on_finish_cb
        self.on_finish_cb = on_finish_cb
        self.is_running = False
        self.pause_event = threading.Event()
        self.pause_event.set() # Not paused by default
        self.thread = None
        
        self.mode = self.settings.get("crawlMode", "list") # 'list' or 'spider'
        
        self.queue = deque()
        self.visited = set()
        
        # In spider mode, usually we start with 1 URL, but we'll accept all just in case
        for u in urls:
            u_clean = u.strip()
            if u_clean:
                self.queue.append(u_clean)
                
        # To enforce domain boundaries in spider mode
        self.base_domains = set()
        if self.mode == "spider":
            for u in self.queue:
                domain = urlparse(u).netloc
                if domain:
                    self.base_domains.add(domain)

        self.stats = {
            "total": len(self.queue) if self.mode == "list" else 0, # In spider mode, total is dynamic
            "processed": 0,
            "errors": 0,
            "redirects": 0,
            "noindex": 0,
            "without_seo": 0
        }
        self.results_batch = []
        self.last_update_time = time.time()

    def start(self):
        self.is_running = True
        self.thread = threading.Thread(target=self._crawl_loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.is_running = False
        self.pause_event.set() # Unblock if paused to allow exit

    def pause(self):
        self.pause_event.clear()

    def resume(self):
        self.pause_event.set()

    def _crawl_loop(self):
        speed = int(self.settings.get("speed", 5))
        delay = 1.0 / speed if speed > 0 else 0
        
        bot_type = self.settings.get("botType", "google_desktop")
        user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        
        if bot_type == "google_desktop":
            user_agent = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
        elif bot_type == "google_mobile":
            user_agent = "Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/W.X.Y.Z Mobile Safari/537.36 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
        elif bot_type == "bing":
            user_agent = "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"
        elif bot_type == "custom":
            user_agent = self.settings.get("customUserAgent", user_agent)
            
        headers = {
            "User-Agent": user_agent
        }
        
        cookies = {}
        for cookie in self.settings.get("cookies", []):
            c_name = cookie.get("name", "").strip()
            c_val = cookie.get("value", "").strip()
            if c_name:
                cookies[c_name] = c_val
            
        proxies = None
        proxy_type = self.settings.get("proxyType", "none")
        if proxy_type == "custom":
            custom_proxy = self.settings.get("customProxy", "")
            if custom_proxy:
                proxies = {
                    "http": custom_proxy,
                    "https": custom_proxy
                }

        session = requests.Session()
        session.headers.update(headers)
        if cookies:
            session.cookies.update(cookies)
        if proxies:
            session.proxies.update(proxies)

        max_urls = int(self.settings.get("maxUrls", 10000))

        def parse_rules(rules_list):
            parsed = []
            for r in rules_list:
                val = r.get("value", "").strip()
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

        include_rules = parse_rules(self.settings.get("includeRules", []))
        exclude_rules = parse_rules(self.settings.get("excludeRules", []))

        import concurrent.futures

        queue_lock = threading.Lock()
        stats_lock = threading.Lock()
        max_workers = max(1, speed)

        def process_task(url):
            try:
                res, links = self._process_url(session, url)
                return url, res, links
            except Exception as e:
                return url, {"status": "Error", "url": url}, []

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = set()
            while self.is_running and (self.queue or futures):
                self.pause_event.wait()
                if not self.is_running:
                    break
                    
                with queue_lock:
                    while len(futures) < max_workers and self.queue and self.is_running:
                        url = self.queue.popleft()
                        url = url.split('#')[0]
                        if url in self.visited:
                            continue
                        self.visited.add(url)
                        futures.add(executor.submit(process_task, url))
                
                if not futures:
                    time.sleep(0.1)
                    continue
                    
                done, futures = concurrent.futures.wait(futures, return_when=concurrent.futures.FIRST_COMPLETED, timeout=0.5)
                
                for future in done:
                    if not self.is_running:
                        break
                    try:
                        url, result, new_links = future.result()
                        
                        with queue_lock:
                            if self.mode == "spider" and new_links:
                                for link in new_links:
                                    link = link.split('#')[0]
                                    if link not in self.visited and len(self.visited) + len(self.queue) < max_urls:
                                        link_domain = urlparse(link).netloc
                                        if link_domain in self.base_domains:
                                            if self._is_allowed_by_rules(link, include_rules, exclude_rules):
                                                self.queue.append(link)
                                                
                        with stats_lock:
                            self.stats["processed"] += 1
                            if self.mode == "spider":
                                self.stats["total"] = len(self.visited) + len(self.queue)
                                
                            if result.get("status", 0) == "Error" or (isinstance(result.get("status", 0), int) and result.get("status", 0) >= 400):
                                self.stats["errors"] += 1
                            if result.get("redirect") and result.get("redirect") != "-":
                                self.stats["redirects"] += 1
                            if result.get("noindex") == "Так":
                                self.stats["noindex"] += 1
                            if result.get("seoLength", 0) == 0:
                                self.stats["without_seo"] += 1
                                
                            self.results_batch.append(result)
                            
                    except Exception as e:
                        pass
                        
                with stats_lock:
                    current_time = time.time()
                    if current_time - self.last_update_time >= 0.5 or self.stats["processed"] >= max_urls or (not self.queue and not futures):
                        if self.results_batch:
                            self.on_result_cb(self.results_batch)
                            self.results_batch = []
                        self.on_progress_cb({
                            "processed": self.stats["processed"],
                            "total": self.stats["total"],
                            "stats": self.stats
                        })
                        self.last_update_time = current_time

                    if self.stats["processed"] >= max_urls:
                        self.is_running = False
                        break

        self.is_running = False
        self.on_finish_cb(self.stats)

    def _is_allowed_by_rules(self, url, include_rules, exclude_rules):
        def matches_rule(url, rule):
            if rule["type"] == "substrings":
                for sub in rule["value"]:
                    if sub in url:
                        return True
                return False
            elif rule["type"] == "regex":
                return bool(rule["value"].search(url))
            return False

        # Exclude takes precedence
        for ex_rule in exclude_rules:
            if matches_rule(url, ex_rule):
                return False
                
        # If include rules exist, must match at least one
        if include_rules:
            for inc_rule in include_rules:
                if matches_rule(url, inc_rule):
                    return True
            return False
            
        return True

    def _process_url(self, session, url):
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
        
        try:
            parsed_url = urlparse(url)
            result["depth"] = len([p for p in parsed_url.path.split('/') if p])
            
            response = session.get(url, timeout=10, allow_redirects=True)
            result["status"] = response.status_code
            
            if response.history:
                result["redirect"] = response.url
                
            soup = BeautifulSoup(response.text, 'lxml')
            
            # Spider link extraction
            if self.mode == "spider" and "text/html" in response.headers.get("Content-Type", ""):
                for a_tag in soup.find_all('a', href=True):
                    href = a_tag['href'].strip()
                    if href and not href.startswith('javascript:') and not href.startswith('mailto:') and not href.startswith('tel:'):
                        absolute_url = urljoin(url, href)
                        new_links.append(absolute_url)

            # Basic tags
            title_tag = soup.find('title')
            result["title"] = title_tag.text.strip() if title_tag else "-"
            
            desc_tag = soup.find('meta', attrs={'name': 'description'})
            result["description"] = desc_tag['content'].strip() if desc_tag and desc_tag.has_attr('content') else "-"
            
            canonical_tag = soup.find('link', attrs={'rel': 'canonical'})
            result["canonical"] = canonical_tag['href'].strip() if canonical_tag and canonical_tag.has_attr('href') else "-"
            
            h1_tag = soup.find('h1')
            result["h1"] = h1_tag.text.strip() if h1_tag else "-"
            
            robots_tag = soup.find('meta', attrs={'name': 'robots'})
            if robots_tag and robots_tag.has_attr('content') and 'noindex' in robots_tag['content'].lower():
                result["noindex"] = "Так"
                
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
                if match_type == "contains" and val in url:
                    matched = True
                elif match_type == "not_contains" and val not in url:
                    matched = True
                elif match_type == "regex" and re.search(val, url):
                    matched = True
                    
                if matched:
                    result["type"] = rule.get("name", "Головна")
                    break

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
                        
        except Exception as e:
            result["status"] = f"Error: {str(e)}"
            
        return result, new_links
