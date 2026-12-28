"""
Difference analysis for semantically similar pages (stage 2 after embeddings).

Embeddings find candidates (high recall), but they are blind to ONE word that changes the meaning:
"Жіночі кеди жовті" ~ "Чоловічі кеди жовті", "Діабет 1 типу" ~ "Діабет 2 типу", "iPhone 14" ~ "iPhone 15".
Ideas taken from Dzvin (graded 0-3 scale, the assessor rules, attr_swap / containment / morphology sources),
made domain-agnostic - no dictionaries:

  3  "Дубль"          - the same words up to word order, word forms, typos, transliteration
  2.5 "Ймовірний дубль" - different wording that is NOT a known attribute of the site (paraphrase?) -> review
  2  "Уточнення"       - one page = the other + extra words (broader vs narrower page: cannibalisation risk)
  1  "Різні варіанти"  - the pages differ in an ATTRIBUTE VALUE: a number, or words that the site itself uses
                         as interchangeable values in the same slot ("жіночі/чоловічі кеди", "жіночі/чоловічі сумки" ...)
  0  "Не пов'язані"

Rule from Dzvin's assessor: "attribute named in both with different values -> never above 1;
attribute only in one -> can be 2".
Which words are attribute values is learned from the crawl itself (slot alternatives), so it works for
e-commerce, blogs, medicine, local business etc.
"""
import json
import os
import re
import unicodedata
from collections import defaultdict
from itertools import combinations

_PUNCT = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACES = re.compile(r"\s+")

# function words only (language level, not domain level)
STOP = set("""
і й та та й а але або чи що як для до від з із зі за на над під по при про у в во без через між це цей ця ці
и или но что как для до от из с со за на над под по при про у в во без через между это этот эта эти
a an the and or but of for to from in on at by with without as is are be how what
""".split())

_TR = dict(zip("абвгґдеєжзиіїйклмнопрстуфхцчшщьюяыэё",
               ["a", "b", "v", "h", "g", "d", "e", "ie", "zh", "z", "y", "i", "i", "i", "k", "l", "m", "n", "o", "p",
                "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "", "iu", "ia", "y", "e", "e"]))

LABELS = {3: "Дубль", 2.5: "Ймовірний дубль", 2: "Уточнення", 1.5: "Схожа тема", 1: "Різні варіанти", 0: "Не пов'язані"}


def normalize(text):
    """NFKC -> lower -> punctuation to spaces -> collapse spaces (exactly like dzvin.text.normalize)."""
    t = unicodedata.normalize("NFKC", str(text or "")).lower()
    return _SPACES.sub(" ", _PUNCT.sub(" ", t)).strip()


def tokens(text, keep_stop=False):
    return [w for w in normalize(text).split() if keep_stop or w not in STOP]


def has_digit(w):
    return any(c.isdigit() for c in w)


def translit(w):
    return "".join(_TR.get(c, c) for c in w)


def canon(w):
    """Canonical form for grouping: numbers as is, words cut to a stem, cyrillic transliterated."""
    if has_digit(w):
        return w
    w = translit(w)
    return w[:5] if len(w) > 5 else w


def _lev1(a, b):
    """edit distance <= 1"""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = j = diff = 0
    while i < len(a) and j < len(b):
        if a[i] != b[j]:
            diff += 1
            if diff > 1:
                return False
            if len(a) == len(b):
                i += 1
            j += 1
        else:
            i += 1
            j += 1
    return diff + (len(b) - j) <= 1


def same_word(x, y):
    """Same word up to form (ending), typo or transliteration."""
    if x == y:
        return True
    if has_digit(x) or has_digit(y):
        return False  # "shina 16" vs "shina 13" - a different thing (Dzvin: morphology rule)
    a, b = translit(x), translit(y)
    if a == b:
        return True
    p = len(os.path.commonprefix([a, b]))
    if min(len(a), len(b)) >= 4 and p >= 4 and len(a) - p <= 3 and len(b) - p <= 3:
        return True  # word forms: жіночі / жіноча / жіночих
    if len(a) >= 5 and len(b) >= 5 and _lev1(a, b):
        return True  # typo
    if min(len(x), len(y)) >= 4 and x[:2] == y[:2] and _skeleton(x) == _skeleton(y) and len(_skeleton(x)) >= 2:
        return True  # vowel alternation in short word forms: київ / києві, львів / львові
    return False


_VOWELS = set("аеєиіїоуюяыэёaeiouy")


def _skeleton(w):
    return "".join(c for c in w if c not in _VOWELS and c not in "ьъй'")


def diff(ta, tb):
    """-> (matched pairs, only in a, only in b)"""
    used = [False] * len(tb)
    matched, only_a = [], []
    for x in ta:
        for j, y in enumerate(tb):
            if not used[j] and same_word(x, y):
                used[j] = True
                matched.append((x, y))
                break
        else:
            only_a.append(x)
    only_b = [y for j, y in enumerate(tb) if not used[j]]
    return matched, only_a, only_b


# ------------------------------------------------------------------ site attributes (slot alternatives)

class SiteAttributes:
    """Words that the site uses as interchangeable values in the SAME context are attribute values.

    "жіночі кеди", "чоловічі кеди", "жіночі сумки", "чоловічі сумки" -> (жіночі, чоловічі) alternate in 2 contexts.
    A synonym pair ("рецепт" / "приготувати") practically never alternates systematically across a site.
    """

    def __init__(self, names, min_contexts=2):
        slots = defaultdict(set)
        for name in names:
            t = [canon(w) for w in tokens(name, keep_stop=True)]
            if not 2 <= len(t) <= 14:
                continue
            for k in range(len(t)):
                slots[tuple(t[:k]) + ("_",) + tuple(t[k + 1:])].add(t[k])
        alt = defaultdict(int)
        wide = defaultdict(int)   # largest slot where both words appear (a list of cities, brands, sizes...)
        for fillers in slots.values():
            if 2 <= len(fillers) <= 60:
                for x, y in combinations(sorted(fillers), 2):
                    alt[(x, y)] += 1
                    wide[(x, y)] = max(wide[(x, y)], len(fillers))
        self.alt, self.wide = alt, wide
        self.min_contexts = min_contexts

    def contexts(self, x, y):
        """How strongly the site treats x / y as values of the same attribute (0 = never seen alternating)."""
        a, b = sorted((canon(x), canon(y)))
        c = self.alt.get((a, b), 0)
        # one slot with 4+ different values is a value list by itself
        return max(c, self.min_contexts) if self.wide.get((a, b), 0) >= 4 else c

    def attribute_conflict(self, xs, ys):
        """A word on one side and a word on the other side are two values of the same site attribute
        (Dzvin rule 1: attribute named in both with different values -> not the same thing).
        -> (x, y, contexts) or None"""
        best = None
        for x in xs:
            for y in ys:
                c = self.contexts(x, y)
                if c >= self.min_contexts and (best is None or c > best[2]):
                    best = (x, y, c)
        return best


# ------------------------------------------------------------------ combined duplicate score

DEFAULT_WEIGHTS = {"text": 40, "title": 20, "words": 20, "url": 20}
_LANG_SEG = re.compile(r"^[a-z]{2}(-[a-z]{2})?$", re.I)


def _trigrams(text):
    t = " " + normalize(text) + " "
    return {t[i:i + 3] for i in range(len(t) - 2)} if len(t) > 3 else set()


def title_whole_sim(a, b):
    """The whole title as one string: Dice over letter trigrams (catches merged / split words, abbreviations)."""
    ga, gb = _trigrams(a), _trigrams(b)
    if not ga or not gb:
        return None
    return 2 * len(ga & gb) / (len(ga) + len(gb))


def title_words_sim(a, b):
    """Share of words that match (word forms, typos, transliteration count as the same word)."""
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return None
    matched, _oa, _ob = diff(ta, tb)
    return len(matched) / max(len(ta), len(tb))


def url_parents(url):
    """Folders that hold the page: /women/dress/red -> [women, dress]; /women/dress/ -> [women]
    (a category URL with a trailing slash is the page itself). Language prefixes (/uk/, /en-gb/) are skipped."""
    path = str(url).split("://", 1)[-1]
    path = path.split("/", 1)[1] if "/" in path else ""
    path = path.split("?", 1)[0].split("#", 1)[0]
    segs = [x for x in path.strip("/").split("/") if x]
    if segs and _LANG_SEG.match(segs[0]):
        segs = segs[1:]
    return [x.lower() for x in segs[:-1]]


def url_sim(url_a, url_b):
    """-> (share of common parent folders or None when both pages lie in the site root, different top sections?)"""
    pa, pb = url_parents(url_a), url_parents(url_b)
    if not pa and not pb:
        return None, False
    common = 0
    for x, y in zip(pa, pb):
        if x != y:
            break
        common += 1
    other_section = bool(pa and pb and pa[0] != pb[0])
    return common / max(len(pa), len(pb)), other_section


def text_part(cos, threshold):
    """Cosine of embeddings -> 0..1 starting a little below the threshold (0.9 -> 0, 1.0 -> 1 for threshold 0.95)."""
    base = max(0.0, min(threshold, 0.99) - 0.05)
    return max(0.0, min(1.0, (cos - base) / (1 - base)))


def dup_score(cos, threshold, name_a, name_b, url_a, url_b, weights=None):
    """Combined probability of a duplicate, 0..100, and its parts.
    Parts that cannot be measured (no title, both pages in the site root) are left out and the weights re-shared."""
    w = dict(DEFAULT_WEIGHTS, **{k: v for k, v in (weights or {}).items() if v is not None})
    us, other_section = url_sim(url_a, url_b)
    parts = {"text": text_part(cos, threshold), "title": title_whole_sim(name_a, name_b),
             "words": title_words_sim(name_a, name_b), "url": us}
    num = den = 0.0
    for k, v in parts.items():
        if v is None or float(w.get(k, 0) or 0) <= 0:
            continue
        num += float(w[k]) * v
        den += float(w[k])
    score = round(100 * num / den) if den else 0
    return score, parts, other_section


def score_text(parts, url_a, url_b):
    pct = lambda v: f"{round(v * 100)}%"
    out = [f"текст {pct(parts['text'])}"]
    if parts.get("title") is not None:
        out.append(f"Title {pct(parts['title'])}")
    if parts.get("words") is not None:
        out.append(f"слова {pct(parts['words'])}")
    if parts.get("url") is None:
        out.append("URL: обидві в корені")
    elif parts["url"] >= 1:
        out.append("URL: та сама папка")
    else:
        out.append(f"URL: спільних папок {pct(parts['url'])}")
    return " · ".join(out)


def combined_verdict(lex, cos, threshold, name_a, name_b, url_a, url_b, settings=None):
    """Lexical verdict + combined score -> final verdict.
    Hard rules first: different numbers / attribute values -> 'Різні варіанти'; different top sections
    (/women/… vs /child/…) -> never above 'Схожа тема'. Then the score decides."""
    settings = settings or {}
    weights = {k: settings.get(f"semWeight{k.capitalize()}") for k in DEFAULT_WEIGHTS}
    dup_at = float(settings.get("semDupScore", 85) or 85)
    prob_at = float(settings.get("semProbScore", 70) or 70)
    score, parts, other_section = dup_score(cos, threshold, name_a, name_b, url_a, url_b, weights)
    lex = lex or {"grade": None, "label": "", "reason": ""}
    g, why = lex.get("grade"), lex.get("reason") or ""
    if g == 1:
        pass                                                    # numbers / attribute values differ
    elif other_section:
        pa, pb = url_parents(url_a), url_parents(url_b)
        g = min(g if g is not None else 1.5, 1.5)
        why = f"різні розділи: /{pa[0]}/ ≠ /{pb[0]}/" + (f"; {why}" if why else "")
    elif g == 2:
        if score >= dup_at and (parts.get("title") or 0) >= 0.9:
            g, why = 2.5, f"майже та сама назва, {why}"
    elif score >= dup_at:
        g = 3 if g in (3, 2.5) else 2.5
    elif score >= prob_at:
        g = 2.5
    else:
        g = 1.5
    detail = score_text(parts, url_a, url_b)
    return dict(lex, grade=g, label=LABELS.get(g, ""), score=score, parts=parts,
                reason=(f"{why} — " if why else "") + f"{score}%: {detail}")


# ------------------------------------------------------------------ verdict

def verdict(name_a, name_b, attrs):
    """Lexical verdict for two page names (title / H1). -> dict(grade, label, reason, ...)"""
    ta, tb = tokens(name_a), tokens(name_b)
    if not ta or not tb:
        return {"grade": None, "label": "", "reason": "", "only_a": [], "only_b": [], "matched": []}
    matched, oa, ob = diff(ta, tb)
    res = {"matched": [f"{x}≈{y}" if x != y else x for x, y in matched], "only_a": oa, "only_b": ob}

    if not oa and not ob:
        how = "інший порядок слів / форма / опечатка" if any(x != y for x, y in matched) or ta != tb else "однакові назви"
        return dict(res, grade=3, label=LABELS[3], reason=how)

    da, db = [w for w in oa if has_digit(w)], [w for w in ob if has_digit(w)]
    if da and db:
        return dict(res, grade=1, label=LABELS[1], reason=f"різні значення: {' '.join(da)} ≠ {' '.join(db)}")

    if not oa or not ob:
        extra = oa or ob
        return dict(res, grade=2, label=LABELS[2], reason=f"лише в одній: «{' '.join(extra)}»")

    conflict = attrs.attribute_conflict(oa, ob) if attrs else None
    if conflict:
        x, y, ctx = conflict
        return dict(res, grade=1, label=LABELS[1],
                    reason=f"{x} ≠ {y} (на сайті це значення одного атрибута: {ctx} контексти)")
    if len(matched) / max(len(ta), len(tb)) < 0.5:
        return dict(res, grade=1.5, label=LABELS[1.5],
                    reason=("спільних слів немає" if not matched else "збігається менше половини слів") + " — лише тематична схожість")
    return dict(res, grade=2.5, label=LABELS[2.5], reason=f"різні слова: «{' '.join(oa)}» / «{' '.join(ob)}» — перевірте")


# ------------------------------------------------------------------ AI judge (search intent)

JUDGE_PROMPT = """Ти — SEO-асесор. Для кожної пари сторінок ОДНОГО сайту визнач, чи відповідають вони на той самий \
пошуковий намір, тобто чи конкуруватимуть за ті самі запити в пошуку. Сайт може бути будь-якої тематики \
(магазин, блог, медицина, послуги, новини).

ШКАЛА:
3 — той самий намір і той самий предмет, лише інші слова (синоніми, порядок слів, словоформи, мова, скорочення). Дубль.
2 — той самий предмет, але одна сторінка ширша, а інша вужча (уточнення). Ризик канібалізації.
1 — споріднені, але різний предмет або варіант: атрибут названо в ОБОХ і значення різні (тип, модель, стать, вік, \
колір, розмір, рік, місто, стадія, вид, мова інтерфейсу), або різний тип наміру (інформаційний / комерційний / \
транзакційний / навігаційний).
0 — не пов'язані.

ПРАВИЛА:
1. Атрибут названо в обох сторінках і значення різні — ніколи не вище 1.
2. Атрибут є лише в одній — це уточнення, може бути 2.
3. Різний тип наміру (напр. «купити X» і «як вибрати X») — не вище 1.
4. Синоніми, перефразування, інший порядок слів, опечатки, переклад — оцінку не знижують.

ПРИКЛАДИ:
- «Жіночі кеди жовті» / «Чоловічі кеди жовті» -> 1 [стать різна в обох]
- «Як приготувати борщ» / «Рецепт борщу» -> 3 [той самий намір іншими словами]
- «Симптоми діабету 1 типу» / «Симптоми діабету 2 типу» -> 1 [тип різний в обох]
- «Ремонт iPhone» / «Ремонт iPhone 14» -> 2 [друга уточнює першу]
- «Купити ноутбук» / «Як вибрати ноутбук» -> 1 [різний намір]
- «Стоматологія Київ» / «Стоматологія у Києві» -> 3 [словоформа]

ПАРИ:
{items}

Відповідай ЛИШЕ JSON-масивом, по одному об'єкту на кожну пару:
[{{"id": <номер пари>, "score": <0-3>, "why": "<до 10 слів>"}}]"""


def _page_brief(r, text):
    url = r.get("url", "")
    path = "/" + url.split("://", 1)[-1].split("/", 1)[-1] if "://" in url else url
    parts = [f"title: {r.get('title') or '-'}"]
    if r.get("h1") and r.get("h1") != "-":
        parts.append(f"H1: {r.get('h1')}")
    parts.append(f"URL: {path[:120]}")
    if text:
        parts.append(f"текст: {text[:220]}")
    return "; ".join(parts)


def judge_pairs(pairs, rows_by_url, texts, settings, progress=None, cache=None, stop=None):
    """pairs: [(url_a, url_b)] -> {(url_a, url_b): {"score": int, "why": str}}"""
    from llm_providers import provider_settings, PROVIDERS
    provider, key, model = provider_settings(settings)
    out = {}
    cache = cache or {}
    todo = []
    for a, b in pairs:
        k = _pair_key(a, b)
        if k in cache:
            out[(a, b)] = cache[k]
        else:
            todo.append((a, b))
    batch = 15
    for i in range(0, len(todo), batch):
        if stop and stop():
            break
        chunk = todo[i:i + batch]
        items = "\n".join(
            f"Пара {n + 1}:\n  A) {_page_brief(rows_by_url.get(a, {'url': a}), texts.get(a, ''))}\n"
            f"  B) {_page_brief(rows_by_url.get(b, {'url': b}), texts.get(b, ''))}"
            for n, (a, b) in enumerate(chunk))
        text = _complete(provider, key, model, JUDGE_PROMPT.format(items=items))
        for item in _parse_json_list(text):
            try:
                n = int(item.get("id")) - 1
                a, b = chunk[n]
                score = max(0, min(3, int(item.get("score"))))
            except Exception:
                continue
            out[(a, b)] = {"score": score, "why": str(item.get("why", ""))[:120]}
        if progress:
            progress(f"ШІ перевіряє намір ({PROVIDERS[provider]['label']}): {min(i + batch, len(todo))} з {len(todo)} пар",
                     min(i + batch, len(todo)), len(todo))
    return out


def _pair_key(a, b):
    return "\t".join(sorted((a, b)))


def _complete(provider, key, model, prompt):
    from llm_providers import complete, ProviderError
    if provider == "gemini":
        import requests
        if not key:
            raise ProviderError("Не вказано API ключ Gemini (Інтеграції → ШІ-асистент).")
        m = model or "gemini-2.5-flash"
        r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={key}",
                          json={"contents": [{"parts": [{"text": prompt}]}],
                                "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}},
                          timeout=180)
        if r.status_code >= 400:
            raise ProviderError(f"Gemini: HTTP {r.status_code} - {r.text[:200]}")
        data = r.json()
        return "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
    return complete(provider, key, model, prompt, max_tokens=4000)


def _parse_json_list(text):
    text = (text or "").strip()
    if "[" in text and "]" in text:
        text = text[text.index("["):text.rindex("]") + 1]
    try:
        v = json.loads(text)
        return v if isinstance(v, list) else []
    except Exception:
        return []
