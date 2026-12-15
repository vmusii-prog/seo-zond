"""
AI providers for SEO ZOND besides Gemini: Claude (Anthropic), OpenAI (ChatGPT) and DeepSeek.

Only plain HTTPS calls through `requests` - no extra SDKs to install or bundle.
Supports:
  * one-shot completion (used by XPath auto-detection)
  * a chat with history + Serpstat tools (used by "AI analytics")
"""
import json
import requests

PROVIDERS = {
    "claude":   {"label": "Claude (Anthropic)", "default_model": "claude-sonnet-5-5", "key_field": "claudeApiKey",   "model_field": "claudeModel"},
    "openai":   {"label": "ChatGPT (OpenAI)",   "default_model": "gpt-5-mini",        "key_field": "openaiApiKey",   "model_field": "openaiModel"},
    "deepseek": {"label": "DeepSeek",           "default_model": "deepseek-chat",     "key_field": "deepseekApiKey", "model_field": "deepseekModel"},
    "gemini":   {"label": "Gemini (Google)",    "default_model": "",                  "key_field": "geminiApiKey",   "model_field": "geminiModel"},
}

OPENAI_URL = "https://api.openai.com/v1/chat/completions"
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

TIMEOUT = 180
MAX_TOOL_ROUNDS = 3

# Serpstat tools in a provider-neutral form
SERPSTAT_TOOLS = [
    {"name": "get_url_keywords",
     "description": "Отримує топові ключові слова, їх позиції та пошуковий об'єм для вказаного URL з бази Serpstat. Використовуй, щоб дізнатись, чи має сторінка трафік.",
     "params": {"url": "URL сторінки"}},
    {"name": "get_url_competitors",
     "description": "Отримує конкурентів для вказаного URL - хто ще ранжується за схожими запитами.",
     "params": {"url": "URL сторінки"}},
    {"name": "get_domain_info",
     "description": "Загальна видимість і трафік домену в Serpstat.",
     "params": {"domain": "Домен, наприклад shafa.ua"}},
    {"name": "get_keyword_info",
     "description": "Частотність і конкуренція ключового слова.",
     "params": {"keyword": "Ключове слово"}},
    {"name": "get_domain_missing_keywords",
     "description": "Ключові слова, за якими ранжується domain2, але не ранжується domain1 (прогалини в семантиці).",
     "params": {"domain1": "Наш домен", "domain2": "Домен конкурента"}},
    {"name": "get_backlinks_summary",
     "description": "Зведення по беклінках домену.",
     "params": {"domain": "Домен"}},
]


def provider_settings(settings):
    """-> (provider, api_key, model) for the provider chosen in settings."""
    provider = settings.get("aiProvider") or "gemini"
    if provider not in PROVIDERS:
        provider = "gemini"
    meta = PROVIDERS[provider]
    key = (settings.get(meta["key_field"]) or "").strip()
    model = (settings.get(meta["model_field"]) or "").strip() or meta["default_model"]
    return provider, key, model


def run_serpstat_tool(name, args, serpstat_key, region):
    if not serpstat_key:
        return {"error": "API ключ Serpstat не налаштовано."}
    try:
        from serpstat_api import SerpstatClient
        client = SerpstatClient(serpstat_key, region)
        fn = getattr(client, name, None)
        if fn is None or name not in {t["name"] for t in SERPSTAT_TOOLS}:
            return {"error": f"Unknown function {name}"}
        return fn(**(args or {}))
    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------- low level

class ProviderError(Exception):
    pass


def _raise_for(resp, label):
    if resp.status_code < 400:
        return
    msg = resp.text[:500]
    try:
        j = resp.json()
        err = j.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or msg
        elif isinstance(err, str):
            msg = err
    except Exception:
        pass
    if resp.status_code in (401, 403):
        msg = f"невірний або неактивний API ключ ({msg})"
    raise ProviderError(f"{label}: HTTP {resp.status_code} - {msg}")


def _openai_like(provider, api_key, model, messages, tools=None, max_tokens=8000, json_mode=False):
    url = OPENAI_URL if provider == "openai" else DEEPSEEK_URL
    body = {"model": model, "messages": messages}
    if provider == "openai":
        body["max_completion_tokens"] = max_tokens
    else:
        body["max_tokens"] = min(max_tokens, 8000)
    if tools:
        body["tools"] = [{"type": "function", "function": {
            "name": t["name"], "description": t["description"],
            "parameters": {"type": "object",
                           "properties": {k: {"type": "string", "description": v} for k, v in t["params"].items()},
                           "required": list(t["params"].keys())}}} for t in tools]
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    resp = requests.post(url, json=body, timeout=TIMEOUT,
                         headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
    _raise_for(resp, PROVIDERS[provider]["label"])
    return resp.json()["choices"][0]["message"]


def _anthropic(api_key, model, messages, system=None, tools=None, max_tokens=8000):
    body = {"model": model, "max_tokens": max_tokens, "messages": messages}
    if system:
        body["system"] = system
    if tools:
        body["tools"] = [{"name": t["name"], "description": t["description"],
                          "input_schema": {"type": "object",
                                           "properties": {k: {"type": "string", "description": v} for k, v in t["params"].items()},
                                           "required": list(t["params"].keys())}} for t in tools]
    resp = requests.post(ANTHROPIC_URL, json=body, timeout=TIMEOUT, headers={
        "x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    _raise_for(resp, PROVIDERS["claude"]["label"])
    return resp.json()


def _anthropic_text(data):
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


# ---------------------------------------------------------------- one-shot

def complete(provider, api_key, model, prompt, max_tokens=4096, json_mode=False):
    if not api_key:
        raise ProviderError(f"Не вказано API ключ для {PROVIDERS[provider]['label']} (Інтеграції).")
    if provider == "claude":
        return _anthropic_text(_anthropic(api_key, model, [{"role": "user", "content": prompt}], max_tokens=max_tokens))
    msg = _openai_like(provider, api_key, model, [{"role": "user", "content": prompt}],
                       max_tokens=max_tokens, json_mode=False)
    return msg.get("content") or ""


# ---------------------------------------------------------------- chat with tools

class ChatAnalyzer:
    """Conversation with history and optional Serpstat tools for Claude / OpenAI / DeepSeek."""

    def __init__(self, provider, api_key, model):
        self.provider, self.api_key, self.model = provider, api_key, model
        self.messages = []
        self.serpstat_key = ""
        self.serpstat_region = "g_ua"

    def reset(self):
        self.messages = []

    def set_serpstat_config(self, key, region):
        self.serpstat_key, self.serpstat_region = key or "", region or "g_ua"

    def send(self, text, on_status=None):
        if not self.api_key:
            raise ProviderError(f"Не вказано API ключ для {PROVIDERS[self.provider]['label']}. Додайте його в «Інтеграції».")
        tools = SERPSTAT_TOOLS if self.serpstat_key else None
        if self.provider == "claude":
            return self._send_claude(text, tools, on_status)
        return self._send_openai(text, tools, on_status)

    def _tool(self, name, args, on_status):
        if on_status:
            on_status(f"Отримую дані з Serpstat ({name})...")
        return json.dumps(run_serpstat_tool(name, args, self.serpstat_key, self.serpstat_region), ensure_ascii=False, default=str)[:20000]

    def _send_openai(self, text, tools, on_status):
        self.messages.append({"role": "user", "content": text})
        for round_no in range(MAX_TOOL_ROUNDS + 1):
            msg = _openai_like(self.provider, self.api_key, self.model, self.messages,
                               tools=tools if round_no < MAX_TOOL_ROUNDS else None)
            calls = msg.get("tool_calls") or []
            entry = {"role": "assistant", "content": msg.get("content") or ""}
            if calls:
                entry["tool_calls"] = calls
            self.messages.append(entry)
            if not calls:
                return msg.get("content") or "Немає текстової відповіді від ШІ."
            for c in calls:
                fn = c.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                self.messages.append({"role": "tool", "tool_call_id": c.get("id"),
                                      "content": self._tool(fn.get("name"), args, on_status)})
        return "ШІ зробив забагато запитів до Serpstat. Спробуйте змінити запит."

    def _send_claude(self, text, tools, on_status):
        self.messages.append({"role": "user", "content": text})
        for round_no in range(MAX_TOOL_ROUNDS + 1):
            data = _anthropic(self.api_key, self.model, self.messages,
                              tools=tools if round_no < MAX_TOOL_ROUNDS else None)
            content = data.get("content", [])
            self.messages.append({"role": "assistant", "content": content})
            uses = [b for b in content if b.get("type") == "tool_use"]
            if not uses:
                return _anthropic_text(data) or "Немає текстової відповіді від ШІ."
            results = [{"type": "tool_result", "tool_use_id": b.get("id"),
                        "content": self._tool(b.get("name"), b.get("input") or {}, on_status)} for b in uses]
            self.messages.append({"role": "user", "content": results})
        return "ШІ зробив забагато запитів до Serpstat. Спробуйте змінити запит."
