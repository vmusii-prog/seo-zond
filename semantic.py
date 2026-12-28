"""
Semantic similarity for SEO ZOND (like Screaming Frog 22 "Semantically Similar" / "Low Relevance Content").

  1. page text (or titles) collected during the crawl  ->  vector embeddings (OpenAI / Gemini / Ollama)
  2. embeddings are cached in the crawl file, so a second run costs nothing
  3. cosine similarity:
       * closest semantically similar URL + score (0..1) + number of URLs above the threshold (default 0.95)
       * relevance to the site "centroid" (average embedding) -> low relevance / off-topic outliers
  4. semantic search (query -> most relevant pages) and a 2D content cluster map (PCA + k-means)

Only numpy + requests are needed.
"""
import time

import numpy as np
import requests

EMBED_PROVIDERS = {
    "openai": {"label": "OpenAI", "default_model": "text-embedding-3-small", "key_field": "openaiApiKey"},
    "gemini": {"label": "Gemini", "default_model": "gemini-embedding-001", "key_field": "geminiApiKey"},
    "ollama": {"label": "Ollama (локально)", "default_model": "nomic-embed-text", "key_field": None},
}
MAX_CHARS = 6000


class SemanticError(Exception):
    pass


import re as _re


def embed_config(settings):
    provider = settings.get("embedProvider") or "gemini"
    if provider not in EMBED_PROVIDERS:
        provider = "gemini"
    meta = EMBED_PROVIDERS[provider]
    model = (settings.get("embedModel") or "").strip() or meta["default_model"]
    key = (settings.get(meta["key_field"]) or "").strip() if meta["key_field"] else ""
    url = (settings.get("ollamaUrl") or "http://localhost:11434").rstrip("/")
    return provider, model, key, url


# ------------------------------------------------------------------ embeddings API

def _post(url, json_body, headers=None, label=""):
    for attempt in range(6):
        try:
            r = requests.post(url, json=json_body, headers=headers or {}, timeout=120)
        except requests.exceptions.ConnectionError as e:
            if "11434" in url:
                raise SemanticError("Ollama не запущена на цьому комп'ютері (http://localhost:11434). Встановіть Ollama і виконайте: ollama pull nomic-embed-text")
            if attempt == 5:
                raise SemanticError(f"{label}: немає з'єднання ({e})")
            time.sleep(2 ** attempt)
            continue
        if r.status_code in (429, 500, 502, 503, 504) and attempt < 5:
            time.sleep(min(60, 2 ** (attempt + 1)))
            continue
        if r.status_code >= 400:
            msg = r.text[:300]
            try:
                err = r.json().get("error")
                msg = err.get("message", msg) if isinstance(err, dict) else (err or msg)
            except Exception:
                pass
            if r.status_code in (401, 403):
                msg = f"невірний або неактивний API ключ ({msg})"
            raise SemanticError(f"{label}: HTTP {r.status_code} - {msg}")
        return r.json()
    raise SemanticError(f"{label}: перевищено ліміт запитів, спробуйте пізніше")


def embed_texts(texts, provider, model, key, ollama_url, task="SEMANTIC_SIMILARITY"):
    """-> list of float lists"""
    texts = [(t or " ")[:MAX_CHARS] for t in texts]
    if provider == "openai":
        if not key:
            raise SemanticError("Немає API ключа OpenAI (Інтеграції → ШІ-асистент → ChatGPT).")
        data = _post("https://api.openai.com/v1/embeddings", {"model": model, "input": texts},
                     {"Authorization": f"Bearer {key}"}, "OpenAI")
        return [d["embedding"] for d in sorted(data["data"], key=lambda d: d["index"])]
    if provider == "gemini":
        if not key:
            raise SemanticError("Немає API ключа Gemini (Інтеграції → ШІ-асистент → Gemini).")
        body = {"requests": [{"model": f"models/{model}", "content": {"parts": [{"text": t}]},
                              "taskType": task, "outputDimensionality": 768} for t in texts]}
        data = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents?key={key}",
                     body, None, "Gemini")
        return [e["values"] for e in data["embeddings"]]
    if provider == "ollama":
        data = _post(f"{ollama_url}/api/embed", {"model": model, "input": texts}, None, "Ollama")
        return data["embeddings"]
    raise SemanticError(f"Невідомий провайдер {provider}")


def _batch_size(provider):
    return {"openai": 128, "gemini": 100, "ollama": 32}.get(provider, 32)


def _normalize(m):
    n = np.linalg.norm(m, axis=1, keepdims=True)
    n[n == 0] = 1
    return (m / n).astype(np.float32)


# ------------------------------------------------------------------ analysis

def section_of(url):
    """Site section from the URL folder (the parent path) - generic analogue of Dzvin's category prefix."""
    path = url.split("://", 1)[-1].split("/", 1)[-1].split("?", 1)[0].strip("/")
    parts = [p for p in path.split("/") if p and not p.endswith((".html", ".htm", ".xhtml", ".php"))]
    words = " ".join(parts[:-1] if len(parts) > 1 else parts)
    return _re.sub(r"[-_]+", " ", words) or "/"


# ------------------------------------------------------------------ which pages take part

def _norm_url(u):
    """For comparing a page URL with its canonical: no fragment, no trailing slash, case-insensitive host."""
    from urllib.parse import urlsplit
    try:
        sp = urlsplit(str(u).strip())
    except Exception:
        return str(u)
    path = sp.path.rstrip("/") or ""
    return f"{sp.scheme.lower()}://{sp.netloc.lower()}{path}" + (f"?{sp.query}" if sp.query else "")


def skip_reason(r, indexable_only=True):
    """Why a page must not take part in the similarity analysis (None = it takes part).
    A redirected URL has no content of its own: the crawler got the target page's title and text,
    so comparing it would always produce a fake duplicate of the target."""
    from urllib.parse import urljoin
    red = str(r.get("redirect") or "").strip()
    if red and red != "-":
        return "redirect", f"редирект → {red}"
    st = str(r.get("status", "")).strip()
    if st != "200":
        if st in ("", "-"):
            return "status", "сторінку не завантажено"
        return "status", f"статус {st}"
    if indexable_only:
        if str(r.get("noindex", "")).strip() == "Так":
            return "noindex", "noindex"
        can = str(r.get("canonical") or "").strip()
        if can and can != "-":
            full = urljoin(str(r.get("url", "")), can)
            if _norm_url(full) != _norm_url(r.get("url", "")):
                return "canonical", f"canonical → {full}"
    return None


SKIP_LABELS = {"redirect": "редиректи", "status": "не 200", "noindex": "noindex", "canonical": "canonical на іншу сторінку"}


def split_rows(rows, settings):
    """-> (rows_by_url of pages that take part, {url: (kind, reason)} of skipped pages)"""
    indexable_only = settings.get("semIndexableOnly", True) is not False
    ok, skipped = {}, {}
    for r in rows:
        u = r.get("url")
        if not u:
            continue
        why = skip_reason(r, indexable_only)
        if why:
            skipped[u] = why
        else:
            ok[u] = r
    return ok, skipped


def load_vectors(store, settings, rows_by_url, progress=None, stop=None):
    """Embeds all pages that have text (using the cache). -> (urls, matrix[N,D] normalized)"""
    provider, model, key, ollama_url = embed_config(settings)
    source = settings.get("embedSource", "text")  # 'text' | 'title'
    ctx = settings.get("semContext", "none")      # 'none' | 'section' (Dzvin: "category | text")
    cache_model = f"{provider}:{model}"
    cache_source = f"{source}:n1:{ctx}"
    cached = store.get_embeddings(cache_model, cache_source)

    from semdiff import normalize
    items = []
    for url, title, text in store.iter_content():
        if url not in rows_by_url:
            continue
        name = title if title and title != "-" else (rows_by_url.get(url, {}).get("h1") or "")
        value = normalize(name) if source == "title" else (f"{name}. {text}" if name and name != "-" else text)
        if value and value.strip() and value.strip() != "-":
            if ctx == "section":
                value = f"{section_of(url)} | {value}"
            items.append((url, value))
    if not items and rows_by_url and store.content_count():
        raise SemanticError("Немає сторінок для аналізу: у всіх сторінок з текстом є редирект, помилка, noindex "
                            "або canonical на іншу сторінку. Можна вимкнути «Лише індексовані сторінки» (Інтеграції → Семантика).")
    if not items:
        raise SemanticError("У цьому скануванні немає збереженого тексту сторінок. Увімкніть «Збирати текст сторінок» "
                            "(Інтеграції → Семантика) і проскануйте сайт ще раз.")

    todo = [(u, t) for u, t in items if u not in cached]
    bs = _batch_size(provider)
    done = len(items) - len(todo)
    for i in range(0, len(todo), bs):
        if stop and stop():
            raise SemanticError("Зупинено")
        chunk = todo[i:i + bs]
        vecs = embed_texts([t for _, t in chunk], provider, model, key, ollama_url)
        blobs = [(u, np.asarray(v, dtype=np.float32).tobytes()) for (u, _), v in zip(chunk, vecs)]
        store.put_embeddings(cache_model, cache_source, blobs)
        cached.update(dict(blobs))
        done += len(chunk)
        if progress:
            progress(f"Отримую ембединги ({EMBED_PROVIDERS[provider]['label']}): {done} з {len(items)}", done, len(items))

    urls = [u for u, _ in items]
    mat = np.vstack([np.frombuffer(cached[u], dtype=np.float32) for u in urls])
    return urls, _normalize(mat)


def _name(r):
    t = str(r.get("title") or "")
    return t if t and t != "-" else str(r.get("h1") or "")


def analyze(store, settings, rows, progress=None, stop=None):
    """Two stages: embeddings find candidates, difference analysis (+ optional AI intent judge) decides.
    -> {url: {...columns}}, summary"""
    import semdiff
    rows_by_url, skipped = split_rows(rows, settings)
    urls, X = load_vectors(store, settings, rows_by_url, progress, stop)
    n = len(urls)
    thr = float(settings.get("semThreshold", 0.95))
    same_lang = bool(settings.get("semSameLanguage", True))
    langs = np.array([str(rows_by_url.get(u, {}).get("lang", "")) for u in urls])
    names = [_name(rows_by_url.get(u, {})) for u in urls]
    attrs = semdiff.SiteAttributes([_name(r) for r in rows_by_url.values()])
    K = 20          # nearest neighbours kept per page: every one above the threshold goes to semSimilar

    if progress:
        progress(f"Рахую схожість {n} сторінок...", 0, n)

    nb_idx = np.full((n, K), -1, dtype=np.int64)
    nb_sim = np.full((n, K), -1.0, dtype=np.float32)
    chunk = max(64, min(1024, int(2e8 // max(1, n * 4))))
    for s0 in range(0, n, chunk):
        e = min(n, s0 + chunk)
        S = X[s0:e] @ X.T                                     # cosine (vectors are normalized)
        S[np.arange(e - s0), np.arange(s0, e)] = -1.0         # not itself
        if same_lang:
            S[langs[s0:e, None] != langs[None, :]] = -1.0     # uk vs ru versions of the same page are not duplicates
        k = min(K, n - 1) if n > 1 else 0
        if k:
            part = np.argpartition(-S, k - 1, axis=1)[:, :k]
            ps = np.take_along_axis(S, part, 1)
            order = np.argsort(-ps, axis=1)
            nb_idx[s0:e, :k] = np.take_along_axis(part, order, 1)
            nb_sim[s0:e, :k] = np.take_along_axis(ps, order, 1)
        if progress:
            progress(f"Рахую схожість: {e} з {n}", e, n)

    # stage 2: difference analysis of every candidate pair above the threshold
    verdicts = {}
    for i in range(n):
        for j, sim in zip(nb_idx[i], nb_sim[i]):
            if j < 0 or sim < thr:
                continue
            key = (min(i, j), max(i, j))
            if key not in verdicts:
                a, b = key
                lex = semdiff.verdict(names[a], names[b], attrs)
                verdicts[key] = semdiff.combined_verdict(lex, float(X[a] @ X[b]), thr, names[a], names[b],
                                                         urls[a], urls[b], settings)

    # stage 3 (optional): AI judge on the uncertain pairs - search intent
    judged = 0
    if settings.get("semJudge") and verdicts:
        unsure = [k for k, v in verdicts.items() if v["grade"] in (2.5, 1.5, None)]
        unsure.sort(key=lambda k: -float(X[k[0]] @ X[k[1]]))
        unsure = unsure[: int(settings.get("semJudgeMax", 200) or 200)]
        if unsure:
            texts = {}
            need = {urls[a] for a, b in unsure} | {urls[b] for a, b in unsure}
            for u, _t, txt in store.iter_content():
                if u in need:
                    texts[u] = txt
            cache = store.get_judge() if hasattr(store, "get_judge") else {}
            res = semdiff.judge_pairs([(urls[a], urls[b]) for a, b in unsure], rows_by_url, texts, settings,
                                      progress, cache, stop)
            if hasattr(store, "put_judge"):
                store.put_judge({semdiff._pair_key(a, b): v for (a, b), v in res.items()})
            for a, b in unsure:
                v = res.get((urls[a], urls[b]))
                if v:
                    judged += 1
                    g = v["score"]
                    verdicts[(a, b)] = dict(verdicts[(a, b)], grade=g, label=semdiff.LABELS.get(g, ""),
                                            reason=f"ШІ: {v['why']} ({verdicts[(a, b)].get('score', 0)}%)", ai=True)

    # relevance to the site centroid (per language when same_lang)
    relevance = np.zeros(n, dtype=np.float32)
    groups = np.unique(langs) if same_lang else [None]
    for g in groups:
        mask = (langs == g) if g is not None else np.ones(n, bool)
        c = X[mask].mean(0)
        c /= (np.linalg.norm(c) or 1)
        relevance[mask] = X[mask] @ c
    low_thr = settings.get("semLowThreshold")
    try:
        low_thr = float(low_thr)
    except (TypeError, ValueError):
        low_thr = float(relevance.mean() - 2 * relevance.std())

    out = {}
    counts = {"dup": 0, "narrow": 0, "variants": 0, "topic": 0, "low": 0}
    for i, u in enumerate(urls):
        cands = []
        for j, sim in zip(nb_idx[i], nb_sim[i]):
            if j < 0 or sim < thr:
                continue
            v = verdicts[(min(i, j), max(i, j))]
            g = v["grade"] if v["grade"] is not None else 2.5
            cands.append((g, float(sim), int(j), v))
        real = [c for c in cands if c[0] >= 2]
        if real:
            g, sim, j, v = max(real, key=lambda c: (c[0], c[3].get("score") or 0, c[1]))
        elif cands:
            g, sim, j, v = max(cands, key=lambda c: c[1])
        else:
            j = int(nb_idx[i][0]) if n > 1 else -1
            sim, g, v = (float(nb_sim[i][0]) if j >= 0 else 0.0), None, None
        low = bool(relevance[i] < low_thr)
        label = v["label"] if v else ""
        if label in ("Дубль", "Ймовірний дубль"):
            counts["dup"] += 1
        elif label == "Уточнення":
            counts["narrow"] += 1
        elif label == "Різні варіанти":
            counts["variants"] += 1
        elif label == "Схожа тема":
            counts["topic"] += 1
        counts["low"] += low
        flag = [label] if label else []
        if low:
            flag.append("Низька релевантність")
        out[u] = {
            "semSimilarUrl": urls[j] if j >= 0 and sim > 0 else "-",
            "semSimilarTitle": names[j] if j >= 0 and sim > 0 else "",
            "semSimilarity": round(max(sim, 0.0), 4),
            "semScore": (v.get("score") if v else "") if (j >= 0 and sim > 0) else "",
            "semVerdict": label,
            "semReason": v["reason"] if v else "",
            "semSimilarCount": sum(1 for c in cands if c[0] >= 2),
            "semRelevance": round(float(relevance[i]), 4),
            "semFlag": " · ".join(flag),
            # all similar pages above the threshold, most similar first (ZONDik shows the whole list)
            "semSimilar": [{"url": urls[cj], "verdict": cv["label"] or "", "similarity": round(csim, 4),
                            "score": cv.get("score")}
                           for _cg, csim, cj, cv in sorted(cands, key=lambda c: (-(c[3].get("score") or 0), -c[1]))],
        }
    # pages left out (redirects, errors, noindex, canonicalised): clear any result of an earlier run and say why
    skip_counts = {}
    for u, (kind, why) in skipped.items():
        skip_counts[kind] = skip_counts.get(kind, 0) + 1
        out[u] = {"semSimilarUrl": "-", "semSimilarTitle": "", "semSimilarity": "", "semVerdict": "",
                  "semReason": f"Не аналізувалась: {why}", "semSimilarCount": "", "semRelevance": "", "semFlag": "", "semScore": "",
                  "semSimilar": []}
    summary = {"pages": n, "skipped": len(skipped),
               "skippedBy": {SKIP_LABELS[k]: v for k, v in skip_counts.items()}, "similar": counts["dup"], "narrow": counts["narrow"], "variants": counts["variants"], "topic": counts["topic"],
               "low": counts["low"], "judged": judged, "threshold": thr, "lowThreshold": round(low_thr, 4),
               "model": embed_config(settings)[1]}
    return out, summary


def similar_to(store, settings, rows, url, limit=50):
    import semdiff
    rows_by_url, _skipped = split_rows(rows, settings)
    urls, X = load_vectors(store, settings, rows_by_url)
    if url not in urls:
        return []
    attrs = semdiff.SiteAttributes([_name(r) for r in rows_by_url.values()])
    judge = store.get_judge() if hasattr(store, "get_judge") else {}
    i = urls.index(url)
    sims = X @ X[i]
    sims[i] = -1
    lang = str(rows_by_url.get(url, {}).get("lang", ""))
    me = _name(rows_by_url.get(url, {}))
    out = []
    for j in np.argsort(-sims)[: limit * 3]:
        if j == i or sims[j] <= 0:
            continue
        u = urls[j]
        r = rows_by_url.get(u, {})
        if settings.get("semSameLanguage", True) and str(r.get("lang", "")) != lang:
            continue
        v = semdiff.verdict(me, _name(r), attrs)
        jv = judge.get(semdiff._pair_key(url, u))
        if jv:
            v = dict(v, grade=jv["score"], label=semdiff.LABELS.get(jv["score"], ""), reason=f"ШІ: {jv['why']}")
        out.append({"url": u, "title": _name(r), "score": round(float(sims[j]), 4),
                    "verdict": v["label"], "grade": v["grade"], "reason": v["reason"]})
        if len(out) >= limit:
            break
    return out


def compare(store, settings, rows, url_a, url_b):
    """Side-by-side: exactly what was compared, the score and the difference analysis."""
    import semdiff
    rows_by_url = {r.get("url"): r for r in rows if r.get("url")}
    source = settings.get("embedSource", "text")
    texts = {}
    for u, title, text in store.iter_content():
        if u in (url_a, url_b):
            texts[u] = (title, text)
    score = None
    try:
        urls, X = load_vectors(store, settings, split_rows(rows, settings)[0])
        ia, ib = urls.index(url_a), urls.index(url_b)
        score = round(float(X[ia] @ X[ib]), 4)
    except Exception:
        pass

    def side(u):
        r = rows_by_url.get(u, {})
        title, text = texts.get(u, (r.get("title", ""), ""))
        name = _name(r) or title
        compared = semdiff.normalize(name) if source == "title" else (f"{name}. {text}" if name else text)
        if settings.get("semContext") == "section":
            compared = f"{section_of(u)} | {compared}"
        return {"url": u, "title": r.get("title", title), "h1": r.get("h1", ""), "lang": r.get("lang", ""),
                "compared": (compared or "")[:MAX_CHARS]}

    a, b = side(url_a), side(url_b)
    attrs = semdiff.SiteAttributes([_name(r) for r in rows_by_url.values()])
    v = semdiff.verdict(_name(rows_by_url.get(url_a, {})), _name(rows_by_url.get(url_b, {})), attrs)
    jv = (store.get_judge() if hasattr(store, "get_judge") else {}).get(semdiff._pair_key(url_a, url_b))
    return {"a": a, "b": b, "score": score, "source": source,
            "grade": v["grade"], "verdict": v["label"], "reason": v["reason"],
            "matched": v["matched"], "only_a": v["only_a"], "only_b": v["only_b"],
            "ai": ({"score": jv["score"], "label": semdiff.LABELS.get(jv["score"], ""), "why": jv["why"]} if jv else None)}


def search(store, settings, rows, query, limit=50):
    provider, model, key, ollama_url = embed_config(settings)
    rows_by_url, _skipped = split_rows(rows, settings)
    urls, X = load_vectors(store, settings, rows_by_url)
    q = np.asarray(embed_texts([query], provider, model, key, ollama_url)[0], dtype=np.float32)
    q /= (np.linalg.norm(q) or 1)
    sims = X @ q
    order = np.argsort(-sims)[:limit]
    return [{"url": urls[j], "score": round(float(sims[j]), 4), "title": rows_by_url.get(urls[j], {}).get("title", "")} for j in order]


def cluster_map(store, settings, rows, max_points=4000, k=None):
    """2D map: PCA projection + k-means clusters (computed in the full embedding space)."""
    rows_by_url, _skipped = split_rows(rows, settings)
    urls, X = load_vectors(store, settings, rows_by_url)
    n = len(urls)
    rng = np.random.default_rng(42)
    idx = np.arange(n) if n <= max_points else np.sort(rng.choice(n, max_points, replace=False))
    Xs = X[idx]
    m = len(idx)
    k = int(k or max(2, min(12, round((m / 2) ** 0.5))))
    k = min(k, m)
    # k-means (cosine) with k-means++ init
    centers = [Xs[rng.integers(m)]]
    for _ in range(1, k):
        d = 1 - np.max(np.stack([Xs @ c for c in centers]), axis=0)
        d = np.clip(d, 0, None) ** 2
        p = d / d.sum() if d.sum() > 0 else None
        centers.append(Xs[rng.choice(m, p=p)])
    C = np.stack(centers)
    labels = np.zeros(m, dtype=np.int64)
    for _ in range(25):
        labels = (Xs @ C.T).argmax(1)
        newC = np.stack([Xs[labels == j].mean(0) if (labels == j).any() else C[j] for j in range(k)])
        newC = _normalize(newC)
        if np.allclose(newC, C, atol=1e-4):
            break
        C = newC
    # PCA to 2D
    Z = Xs - Xs.mean(0)
    _, _, vt = np.linalg.svd(Z, full_matrices=False)
    P = Z @ vt[:2].T
    P = (P - P.min(0)) / ((P.max(0) - P.min(0)) + 1e-9)
    # name clusters by the most frequent words of their page titles (fallback: URL folder)
    import re
    from collections import Counter
    names = []
    for j in range(k):
        words, segs = Counter(), Counter()
        for i in np.where(labels == j)[0]:
            u = urls[idx[i]]
            title = str(rows_by_url.get(u, {}).get("title", "") or "")
            words.update(w for w in set(re.findall(r"[\w'-]{4,}", title.lower())) if not w.isdigit())
            path = u.split("://", 1)[-1].split("/", 1)[-1].strip("/")
            segs["/" + "/".join(path.split("/")[:2])] += 1
        top = [w for w, c in words.most_common(3) if c > 1][:3]
        names.append(", ".join(top) if top else (segs.most_common(1)[0][0] if segs else f"кластер {j + 1}"))
    points = [{"url": urls[idx[i]], "x": round(float(P[i, 0]), 4), "y": round(float(P[i, 1]), 4), "c": int(labels[i])} for i in range(m)]
    sizes = [int((labels == j).sum()) for j in range(k)]
    return {"points": points, "clusters": [{"id": j, "name": names[j], "size": sizes[j]} for j in range(k)],
            "sampled": n > max_points, "total": n}
