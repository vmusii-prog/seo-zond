import google.generativeai as genai
import time

def build_analysis_prompt(data, summary):
    return f"""
    Ти виступаєш у ролі досвідченого SEO-спеціаліста. Твоє завдання проаналізувати результати парсингу веб-сайту.
    
    Ось зведені дані про проскановані сторінки:
    Всього адрес: {data.get("total", len(data.get("rows", []))) if isinstance(data, dict) else len(data)}
    
    Важливий контекст щодо структури даних:
    - Дані отримані з кастомного парсера, а не зі стандартних HTML-тегів.
    - Колонка 'Мова' (language) — це наша внутрішня класифікація по наявності мовного префіксу в URL (наприклад, /uk/), це НЕ тег hreflang. Справжні теги hreflang — у полі hreflang і в перевірках «Hreflang».
    - Колонка 'Тип' (type) — це розпізнаний тип сторінки за її URL (категорія, товар, бренд, тег), це не HTML-мікророзмітка чи OpenGraph.
    - Колонка 'NoIndex' (noindex) — чи присутній мета тег robots noindex на сторінці (1 - так, 0 - ні).
    - 'Редирект' (redirect) — фінальний URL після перенаправлення, якщо статус-код був 3xx.
    - Розділ «Перевірки» — готові підсумки програми по ВСІХ сторінках сканування (кількість, відсоток, важливість і приклади адрес): коди відповіді, ланцюжки редиректів, індексація з причинами, Title / Description / H1 (відсутні, дублі, довжина), canonical, hreflang, клікова глибина, вхідні посилання, sitemap, сироти. Спирайся насамперед на них — вони точніші за вибірку рядків.
    - Вибірка рядків — лише частина сторінок для прикладів, не роби з неї висновків про кількість.
    
    Дані таблиці:
    {summary}
    
    ТВОЯ СУПЕРСИЛА (SERPSTAT TOOLS):
    У тебе є набір інструментів Serpstat, які ти можеш використовувати для детальнішого аналізу:
    - get_url_keywords: ключові слова конкретного URL
    - get_url_competitors: знайти конкурентів для сторінки
    - get_domain_info: загальна видимість і трафік сайту
    - get_keyword_info: перевірити частотність і конкуренцію слова
    - get_domain_missing_keywords: знайти прогалини в семантиці (що є у конкурента, але немає у нас)
    - get_backlinks_summary: аудит беклінків домену
    
    Викликай ці функції ТІЛЬКИ коли тобі справді потрібна додаткова інформація для вирішення якоїсь конкретної проблеми (наприклад, щоб перевірити втрату трафіку або конкурентів). Не викликай їх просто так для кожної сторінки!
    
    Проаналізуй дані з таблиці (і дані Serpstat, якщо ти їх отримаєш через функції), знайди критичні помилки (наприклад, масові 403, 404 помилки, редиректи, відсутність H1 або Title) та дай конкретні рекомендації. 
    Якщо ти використовував дані Serpstat, зроби окремий розділ у звіті і розкажи про них.
    Не вигадуй проблем, яких немає в даних; спирайся лише на наявні дані.
    ОБОВ'ЯЗКОВО використовуй красиве Markdown форматування (заголовки, списки).
    Відповідай українською мовою.
    """



_GEMINI_SKIP = ("tts", "audio", "image", "live", "embedding", "aqa", "vision", "robotics", "computer-use",
                "learnlm", "gemma", "thinking", "nano", "veo", "imagen")
_GEMINI_PREFER = ("gemini-2.5-flash", "gemini-flash-latest", "gemini-2.5-pro", "gemini-pro-latest",
                  "gemini-2.0-flash", "gemini-2.5-flash-lite", "gemini-1.5-flash", "gemini-1.5-pro")


def pick_gemini_model(user_model=None):
    """Text model for analysis. The user's choice wins; otherwise a plain text model from the account's list
    (never a TTS / image / audio / live variant - those reject text output, e.g. gemini-2.5-flash-preview-tts)."""
    if user_model and str(user_model).strip():
        return str(user_model).strip()
    try:
        names = [m.name.split("/", 1)[-1] for m in genai.list_models()
                 if "generateContent" in getattr(m, "supported_generation_methods", [])]
    except Exception:
        return "gemini-2.5-flash"
    usable = [n for n in names if n.startswith("gemini") and not any(k in n.lower() for k in _GEMINI_SKIP)]
    for want in _GEMINI_PREFER:
        if want in usable:
            return want
    for want in _GEMINI_PREFER:            # e.g. gemini-2.5-flash-001 / -preview-09-2025
        for n in usable:
            if n.startswith(want):
                return n
    return usable[0] if usable else "gemini-2.5-flash"


class GeminiAnalyzer:
    def __init__(self):
        # User provided key
        self.api_key = ""
        self.serpstat_key = ""
        self.serpstat_region = "g_ua"
        self.model = None
        self.user_model = ""

    def _init_model(self):
        try:
            genai.configure(api_key=self.api_key)
            best_model_name = pick_gemini_model(self.user_model)
            
            # Include tools if serpstat key is available
            # Include tools if serpstat key is available
            tools = [
                self.get_url_keywords, 
                self.get_url_competitors, 
                self.get_domain_info,
                self.get_keyword_info,
                self.get_domain_missing_keywords,
                self.get_backlinks_summary
            ] if self.serpstat_key else None
            
            self.model = genai.GenerativeModel(best_model_name, tools=tools)
            self.model_name = best_model_name
            self.chat = None            # new key / model -> next request starts a fresh analysis
            self.analysis_done = False
        except Exception as e:
            print(f"Gemini init error: {e}")

    def set_api_key(self, api_key):
        if api_key and api_key != self.api_key:
            self.api_key = api_key
            self._init_model()

    def set_model(self, model):
        model = (model or "").strip()
        if model != self.user_model:
            self.user_model = model
            if self.api_key:
                self._init_model()

    def set_serpstat_config(self, serpstat_key, serpstat_region):
        if serpstat_key != self.serpstat_key or serpstat_region != self.serpstat_region:
            self.serpstat_key = serpstat_key
            self.serpstat_region = serpstat_region
            self._init_model() # Reinitialize model to add tools if key changed

    def get_url_keywords(self, url: str) -> dict:
        """Отримує топові ключові слова, їх позиції та пошуковий об'єм для вказаного URL з бази Serpstat. Використовуй цю функцію щоб дізнатись чи має сторінка трафік."""
        if not self.serpstat_key:
            return {"error": "API ключ Serpstat не налаштовано."}
        try:
            from serpstat_api import SerpstatClient
            client = SerpstatClient(self.serpstat_key, self.serpstat_region)
            return client.get_url_keywords(url)
        except Exception as e:
            return {"error": str(e)}

    def get_url_competitors(self, url: str) -> dict:
        """Отримує конкурентів для вказаного URL. Допомагає зрозуміти, хто ще ранжується за схожими запитами."""
        if not self.serpstat_key:
            return {"error": "API ключ Serpstat не налаштовано."}
        try:
            from serpstat_api import SerpstatClient
            client = SerpstatClient(self.serpstat_key, self.serpstat_region)
            return client.get_url_competitors(url)
        except Exception as e:
            return {"error": str(e)}

    def get_domain_info(self, domain: str) -> dict:
        """Отримує загальну інформацію про домен (трафік, видимість, кількість ключів). Використовуй для оцінки авторитетності сайту загалом."""
        if not self.serpstat_key:
            return {"error": "API ключ Serpstat не налаштовано."}
        try:
            from serpstat_api import SerpstatClient
            client = SerpstatClient(self.serpstat_key, self.serpstat_region)
            return client.get_domain_info(domain)
        except Exception as e:
            return {"error": str(e)}

    def get_keyword_info(self, keyword: str) -> dict:
        """Отримує детальну інформацію про конкретне ключове слово (обсяг пошуку, конкуренцію)."""
        if not self.serpstat_key:
            return {"error": "API ключ Serpstat не налаштовано."}
        try:
            from serpstat_api import SerpstatClient
            client = SerpstatClient(self.serpstat_key, self.serpstat_region)
            return client.get_keyword_info(keyword)
        except Exception as e:
            return {"error": str(e)}

    def get_domain_missing_keywords(self, domain1: str, domain2: str) -> dict:
        """Знаходить ключові слова, за якими ранжується domain2, але не ранжується domain1 (пошук прогалин)."""
        if not self.serpstat_key:
            return {"error": "API ключ Serpstat не налаштовано."}
        try:
            from serpstat_api import SerpstatClient
            client = SerpstatClient(self.serpstat_key, self.serpstat_region)
            return client.get_domain_missing_keywords(domain1, domain2)
        except Exception as e:
            return {"error": str(e)}

    def get_backlinks_summary(self, domain: str) -> dict:
        """Отримує загальну інформацію про беклінки домену (Trust Rank, кількість донорів)."""
        if not self.serpstat_key:
            return {"error": "API ключ Serpstat не налаштовано."}
        try:
            from serpstat_api import SerpstatClient
            client = SerpstatClient(self.serpstat_key, self.serpstat_region)
            return client.get_backlinks_summary(domain)
        except Exception as e:
            return {"error": str(e)}

    def analyze(self, data, custom_prompt, on_chunk_cb):
        if not self.model:
            raise Exception("API ключ Gemini не налаштовано. Будь ласка, вставте API ключ Gemini у розділі «Інтеграції» для створення аналізу після парсингу.")

        # A follow-up question only continues a chat whose first analysis succeeded;
        # otherwise (no analysis yet / it failed) the question is added to a fresh full analysis.
        if custom_prompt and getattr(self, 'chat', None) is not None and getattr(self, 'analysis_done', False):
            on_chunk_cb({"type": "status", "message": "Відправляю запит до ШІ..."})
            try:
                response = self.chat.send_message(custom_prompt)
                return {"type": "complete", "content": response.text}
            except Exception as e:
                raise Exception(f"Помилка Gemini API: {str(e)}")

        # Otherwise, start a new analysis
        self.analysis_done = False
        self.chat = self.model.start_chat(history=[])

        # The fake progressive steps requested by user
        steps = [
            "Analyzing Data for Insights: I'm currently focused on dissecting the information from the provided data sheets. I've begun to process the datasets, identifying key areas for deeper analysis.",
            "Verifying Accuracy: I'm currently double-checking the fields to ensure there are no omissions. I am carefully reviewing the provided list to resolve this potential issue before proceeding.",
            "Examining Key Metrics: I'm now carefully examining the columns within this data file. I'm taking a close look at the different metrics provided for each web page, including status codes, redirects, and meta tags.",
            "Analyzing Data Progress: Now that the data is cleaned, I'm calculating the overall key metrics and identifying critical SEO issues.",
            "Formulating Insights: I've just finished analyzing the data, revealing actionable insights."
        ]
        
        for step in steps:
            on_chunk_cb({"type": "status", "message": step})
            time.sleep(1.5) # Fake delay for effect
            
        on_chunk_cb({"type": "status", "message": "Генерую фінальний звіт..."})
        
        # Prepare data summary to avoid huge tokens if too many URLs
        summary = self._prepare_data_summary(data)
        
        base_prompt = build_analysis_prompt(data, summary)
        if custom_prompt:
            base_prompt += "\n\nДодаткове запитання користувача: " + custom_prompt
        
        try:
            response = self.chat.send_message(base_prompt)
            
            # Handle function calls
            MAX_CALLS = 3
            calls = 0
            while getattr(response, 'parts', None) and getattr(response.parts[0], 'function_call', None) and calls < MAX_CALLS:
                calls += 1
                fc = response.parts[0].function_call
                func_name = fc.name
                
                args = {k: v for k, v in fc.args.items()}
                
                on_chunk_cb({"type": "status", "message": f"Отримую дані з Serpstat ({func_name})..."})
                
                if func_name == "get_url_keywords":
                    result = self.get_url_keywords(**args)
                elif func_name == "get_url_competitors":
                    result = self.get_url_competitors(**args)
                elif func_name == "get_domain_info":
                    result = self.get_domain_info(**args)
                elif func_name == "get_keyword_info":
                    result = self.get_keyword_info(**args)
                elif func_name == "get_domain_missing_keywords":
                    result = self.get_domain_missing_keywords(**args)
                elif func_name == "get_backlinks_summary":
                    result = self.get_backlinks_summary(**args)
                else:
                    result = {"error": "Unknown function"}
                    
                response = self.chat.send_message(
                    {"function_response": {"name": func_name, "response": {"result": result}}}
                )

            # If it's still a function call, something went wrong, just return what we have or error
            is_function_call = False
            if getattr(response, 'parts', None):
                for part in response.parts:
                    if getattr(part, 'function_call', None):
                        is_function_call = True
                        break
            
            if is_function_call:
                return {"type": "complete", "content": "Здається, аналіз зайшов у безкінечний цикл запитів до Serpstat або повернув функцію без тексту. Спробуйте змінити запит."}

            # Safe text extraction to avoid "Could not convert part.function_call to text"
            final_text = ""
            if getattr(response, 'parts', None):
                texts = []
                for part in response.parts:
                    if hasattr(part, 'text') and part.text:
                        texts.append(part.text)
                final_text = "".join(texts)
            else:
                try:
                    final_text = response.text
                except Exception:
                    final_text = ""
                    
            if not final_text:
                final_text = "Немає текстової відповіді від ШІ."

            self.analysis_done = True
            return {"type": "complete", "content": final_text}
        except Exception as e:
            self.chat = None
            self.analysis_done = False
            raise Exception(f"Помилка Gemini API: {str(e)}")

    def _prepare_data_summary(self, data):
        return prepare_data_summary(data)

    def _old_prepare_data_summary(self, data):
        # If too many rows, just sample and provide aggregates
        if len(data) > 50:
            status_codes = {}
            for row in data:
                status = row.get("status", "Unknown")
                status_codes[status] = status_codes.get(status, 0) + 1
            
            return f"Великий об'єм даних. Зведено коди відповідей: {status_codes}. Зразки перших 10 сторінок: {str(data[:10])}"
        else:
            return str(data)

AI_SAMPLE_ROWS = 120


def _cut(v, n=110):
    v = "" if v is None else str(v)
    v = " ".join(v.split())
    return v if len(v) <= n else v[:n] + "…"


def prepare_data_summary(data):
    """data: rows (old way) or {"overview": ..., "rows": [...], "total": N} from the window (1.2.1+)."""
    if isinstance(data, dict):
        out = []
        ov = data.get("overview") or {}
        if ov:
            out.append(f"Сканування: {ov.get('total', 0)} адрес, {ov.get('pages', 0)} відповідають 2xx, "
                       f"індексується {ov.get('indexable', 0)}. Режим: {data.get('mode', '')}. Старт: {data.get('start', '')}.")
            out.append("\nПеревірки (по всіх сторінках):")
            for c in ov.get("checks", []):
                ex = "; ".join(_cut(e, 160) for e in c.get("examples", []))
                out.append(f"- [{c.get('sev')}] {c.get('group')} / {c.get('label')}: {c.get('count')} ({c.get('pct')}%)"
                           + (f" — приклади: {ex}" if ex else ""))
        rows = data.get("rows") or []
        if rows:
            cols = data.get("columns") or list(rows[0].keys())
            out.append(f"\nВибірка рядків ({len(rows)} з {data.get('total', len(rows))}), TSV:")
            out.append("\t".join(cols))
            for r in rows[:AI_SAMPLE_ROWS]:
                out.append("\t".join(_cut(r.get(c)) for c in cols))
        return "\n".join(out)
    if len(data) > 50:
        status_codes = {}
        for row in data:
            status = row.get("status", "Unknown")
            status_codes[status] = status_codes.get(status, 0) + 1
        return f"Великий об'єм даних. Зведено коди відповідей: {status_codes}. Зразки перших 10 сторінок: {str(data[:10])}"
    return str(data)


def auto_detect_xpaths(url, api_key, settings=None, provider="gemini", model=None):
    import requests
    from bs4 import BeautifulSoup
    import json
    
    if not api_key:
        from llm_providers import PROVIDERS
        raise Exception(f"Не вказано API ключ {PROVIDERS.get(provider, {}).get('label', provider)} у «Інтеграціях».")
        
    if settings is None:
        settings = {}
        
    try:
        # Build headers and cookies based on crawler settings
        bot_type = settings.get("botType", "google_desktop")
        user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        
        if bot_type == "google_desktop":
            user_agent = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
        elif bot_type == "google_mobile":
            user_agent = "Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/W.X.Y.Z Mobile Safari/537.36 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
        elif bot_type == "bing":
            user_agent = "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"
        elif bot_type == "custom":
            user_agent = settings.get("customUserAgent", user_agent)
            
        headers = {
            "User-Agent": user_agent
        }
        
        cookies = {}
        for cookie in settings.get("cookies", []):
            c_name = cookie.get("name", "").strip()
            c_val = cookie.get("value", "").strip()
            if c_name:
                cookies[c_name] = c_val
            
        proxies = None
        proxy_type = settings.get("proxyType", "none")
        if proxy_type == "custom":
            custom_proxy = settings.get("customProxy", "")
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
            
        resp = session.get(url, timeout=15, verify=False, allow_redirects=True)
        if resp.status_code >= 400:
            raise Exception(f"Запит відхилено сервером: HTTP {resp.status_code}. Сайт заблокував запит або сторінку не знайдено. Перевірте User-Agent (наприклад, змініть на Googlebot) або налаштуйте проксі.")
            
        soup = BeautifulSoup(resp.content, 'html.parser')
        
        # Remove scripts, styles, svg to reduce HTML size
        for tag in soup(['script', 'style', 'svg', 'path', 'noscript', 'iframe']):
            tag.decompose()
            
        body = soup.find('body')
        html_str = str(body) if body else str(soup)
        
        # Limit to ~150k chars to keep API request fast (under 10 seconds).
        # We take the first 100k (headers/filters/products) and last 50k (footer SEO text).
        if len(html_str) > 150000:
            html_str = html_str[:100000] + "\n...[CONTENT TRUNCATED]...\n" + html_str[-50000:]
            
        prompt = f"""
        Ти експерт з парсингу веб-сторінок. Ось HTML код сторінки категорії інтернет-магазину:
        
        {html_str}
        
        Твоє завдання - знайти якомога більше корисних елементів на цій сторінці для парсингу, і створити для них надійні XPath селектори.
        
        Що ШУКАТИ (якщо вони є):
        - SEO-текст (опис категорії)
        - Довжина SEO-тексту (використовуй функцію `string-length(...)`, наприклад: `string-length(//div[@class='seo-desc'])`)
        - Кількість товарів 
        - Хлібні крихти (Breadcrumbs). Щоб отримати ВСІ хлібні крихти, використовуй XPath, що вказує на всі елементи (без індексів), наприклад: `//nav[@class='breadcrumbs']//a/text()` або `//nav[@class='breadcrumbs']//a/@href`. Наша програма автоматично об'єднає всі знайдені результати.
        - Пагінація. Щоб зібрати всі доступні сторінки з пагінації, теж використовуй загальний селектор: `//ul[@class='pagination']//a/@href`.
        - Блоки перелінковки (схожі категорії, теги, тощо). Щоб захопити всі лінки з цих блоків, використовуй XPath до атрибуту href: `//div[contains(@class, 'interlinking')]//a/@href`.
        - Назва бренду або фільтри. Якщо є фільтри або опції, обов'язково намагайся захопити не лише їх назву, але і їх посилання, використовуючи загальний селектор (наприклад: `//div[@class='filter']//a`).
        - Hreflang (атрибут hreflang з тегу link, наприклад: `//link[@hreflang]/@hreflang`)
        
        ОБОВ'ЯЗКОВО не додавай в список селекторів H1 або інші базові заголовки, програма і так збирає їх за замовчуванням.
        ОБОВ'ЯЗКОВО поверни ЛИШЕ валідний JSON-МАСИВ об'єктів у такому форматі (без markdown блоків ```json):
        [
            {{
                "name": "Назва поля (наприклад, SEO-текст)",
                "value": "//div[@class='example-seo']",
                "description": "Короткий опис, що саме витягне цей селектор"
            }},
            {{
                "name": "К-ть товарів",
                "value": "//span[@class='example-count']",
                "description": "Загальна кількість товарів у категорії"
            }}
        ]
        Поверни МАКСИМУМ 15 найважливіших селекторів (щоб відповідь не була завеликою).
        """

        if provider and provider != "gemini":
            from llm_providers import complete
            text = complete(provider, api_key, model, prompt, max_tokens=4096).strip()
        else:
            genai.configure(api_key=api_key)
        
            best_model_name = pick_gemini_model(model)
            
            model = genai.GenerativeModel(best_model_name)
        
        
            response = model.generate_content(
                prompt, 
                generation_config=genai.types.GenerationConfig(
                    max_output_tokens=4096,
                    temperature=0.2,
                    response_mime_type="application/json"
                )
            )
            text = response.text.strip()

        # some models wrap the JSON array in prose - keep only the array
        if not text.lstrip().startswith(("[", "{", "```")) and "[" in text and "]" in text:
            text = text[text.index("["):text.rindex("]") + 1]
        if text.startswith("```json"):
            text = text[7:]
        if text.startswith("```"):
            text = text[3:]
        if text.endswith("```"):
            text = text[:-3]
            
        text = text.strip()
        try:
            data = json.loads(text)
        except Exception:
            # If JSON is truncated, try to close it
            if not text.endswith("]"):
                if not text.endswith("}"):
                    text += '"}'
                text += "]"
            try:
                data = json.loads(text)
            except:
                # If it still fails, just find all valid JSON objects using regex
                import re
                data = []
                for match in re.finditer(r'\{\s*"name"\s*:.*?"description"\s*:.*?\}', text, re.DOTALL):
                    try:
                        obj = json.loads(match.group(0))
                        data.append(obj)
                    except:
                        pass
                        
        if not isinstance(data, list):
            data = []
            
        # Post-process to generate absolute XPaths for elements
        if isinstance(data, list):
            import lxml.html
            import lxml.html.soupparser
            try:
                tree = lxml.html.soupparser.fromstring(resp.content)
            except Exception:
                tree = lxml.html.fromstring(resp.content)
            element_tree = tree.getroottree()
            filtered_data = []
            
            original_length = len(data)
            
            for item in data:
                # Filter out standard fields
                n = item.get("name", "").lower()
                
                # Exclude description, title, h1, etc if they are too generic
                if "title" in n and len(n) < 10:
                    continue
                if "h1" in n or "заголовок" in n:
                    continue
                
                val = item.get("value", "")
                if val and not val.startswith("string-length") and not val.startswith("count"):
                    try:
                        elements = tree.xpath(val)
                        if not elements and not isinstance(elements, (float, int, str)):
                            # The xpath is invalid or returns nothing on this page. Skip it.
                            continue
                    except Exception as e:
                        # XPath syntax error. Skip it.
                        continue
                
                filtered_data.append(item)
                
            data = filtered_data
            
            if not data:
                data.append({
                    "name": "Debug Info",
                    "value": f"AI found nothing or everything was filtered. Original AI items: {original_length}. HTML length: {len(html_str)}",
                    "description": "Технічна інформація"
                })
            
        elif not data:
            data = [{
                "name": "Debug Info",
                "value": f"AI returned empty array. HTML length: {len(html_str)}",
                "description": "Технічна інформація"
            }]
            
        return data
        
    except Exception as e:
        raise Exception(f"Помилка автовизначення: {str(e)}")
