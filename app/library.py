"""Поиск и сведения о моделях из официальной библиотеки Ollama."""
import html
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://ollama.com"
UA = {"User-Agent": "LocalAI/1.0 (Ollama library browser)", "Accept": "text/html,application/xhtml+xml"}
MODEL_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?(?::[A-Za-z0-9][A-Za-z0-9._-]*)?$"
)
# Ollama changes CSS classes and x-test attributes periodically. The only stable
# identifiers we rely on are the official /library/<model> and /library/<model:tag> links.
SEARCH_CARD_RE = re.compile(r"(?is)<li\b[^>]*>.*?</li>")
LIBRARY_LINK_RE = re.compile(
    r"""(?is)<a\b(?=[^>]*\bhref\s*=\s*["'](?:https?://ollama\.com)?/library/([^"'?#]+)[^"']*["'])[^>]*>(.*?)</a>"""
)
NEXT_PAGE_RE = re.compile(r'(?is)hx-get\s*=\s*["\']/search\?[^"\']*\bpage=(\d+)[^"\']*["\']')
SIZE_IN_TEXT_RE = re.compile(r"([\d.,]+\s*(?:MB|GB|TB))", re.I)
CONTEXT_IN_TEXT_RE = re.compile(r"(\d+(?:\.\d+)?K)\s+context(?:\s+window)?", re.I)
INPUT_IN_TEXT_RE = re.compile(r"((?:Text|Image|Audio|Video)(?:\s*,\s*(?:Text|Image|Audio|Video))*\s+input)", re.I)
SIZE_RE = re.compile(r"^\s*([\d.,]+)\s*(MB|GB|TB)\s*$", re.I)

_cache = {}
_cache_lock = threading.Lock()
CACHE_TTL = 900


def valid_model_reference(value):
    value = str(value or "").strip()
    return len(value) <= 200 and bool(MODEL_RE.fullmatch(value))


def _clean(value):
    value = re.sub(r"<[^>]*>", " ", value or "")
    value = html.unescape(value).replace("\u00a0", " ")
    return " ".join(value.split())


def _fetch(path):
    req = urllib.request.Request(BASE + path, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            if response.status != 200:
                raise RuntimeError(f"ollama_http_{response.status}")
            return response.read(8 << 20).decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"ollama_http_{error.code}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise RuntimeError("ollama_library_unavailable:" + str(error)) from error


def _cached(key, loader):
    now = time.monotonic()
    with _cache_lock:
        item = _cache.get(key)
        if item and now - item[0] < CACHE_TTL:
            return item[1]
    result = loader()
    with _cache_lock:
        _cache[key] = (time.monotonic(), result)
    return result


def search(query="", page=1, refresh=False):
    query = str(query or "").strip()
    if len(query) > 120 or any(ord(char) < 32 for char in query):
        raise ValueError("bad_search_query")
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    page = max(1, min(page, 100))
    key = ("search", query.lower(), page)

    def load():
        params = urllib.parse.urlencode({"q": query})
        path = "/search?" + params if page == 1 else "/search?" + urllib.parse.urlencode({"page": page, "q": query})
        body = _fetch(path)
        results = []
        seen = set()
        # Prefer result cards so each model keeps its own description. Do not
        # depend on x-test-* attributes or a specific CSS class/attribute order.
        cards = SEARCH_CARD_RE.findall(body)
        for card in cards:
            links = LIBRARY_LINK_RE.findall(card)
            if not links:
                continue
            href, anchor = links[0]
            model = urllib.parse.unquote(href).strip("/")
            if ":" in model or not valid_model_reference(model) or model in seen:
                continue
            seen.add(model)
            card_text = _clean(card)
            anchor_text = _clean(anchor)
            summary = card_text.replace(anchor_text, "", 1).strip(" ·|—-")
            results.append({
                "model": model,
                "summary": summary[:500],
                "downloads": "",
                "tag_count": "",
                "updated": "",
                "cloud": "cloud" in card_text.lower(),
            })
        # Fallback for a future page layout without list-item cards.
        if not results:
            for href, anchor in LIBRARY_LINK_RE.findall(body):
                model = urllib.parse.unquote(href).strip("/")
                if ":" in model or not valid_model_reference(model) or model in seen:
                    continue
                seen.add(model)
                anchor_text = _clean(anchor)
                results.append({
                    "model": model, "summary": anchor_text, "downloads": "",
                    "tag_count": "", "updated": "", "cloud": "cloud" in anchor_text.lower(),
                })
        next_page = 0
        for match in NEXT_PAGE_RE.findall(body):
            try:
                candidate = int(match)
            except ValueError:
                continue
            if candidate > page and (not next_page or candidate < next_page):
                next_page = candidate
        return {"results": results, "page": page, "next_page": next_page}

    return _cached(key, load) if not refresh else load()


def _first(pattern, text):
    match = pattern.search(text or "")
    return match.group(1) if match and len(match.groups()) else ""


def _tag_reference(part):
    value = html.unescape(_first(TAG_COMMAND_RE, part)).strip()
    if value:
        return value.lstrip("/")
    value = html.unescape(_first(TAG_HREF_RE, part)).strip().lstrip("/")
    return value.removeprefix("library/")


def _size_gb(value):
    match = SIZE_RE.match(value or "")
    if not match:
        return None
    amount = float(match.group(1).replace(",", "."))
    unit = match.group(2).upper()
    return round(amount / 1024 if unit == "MB" else amount * 1024 if unit == "TB" else amount, 4)


def tags(model, refresh=False):
    model = str(model or "").strip().split(":", 1)[0]
    if not valid_model_reference(model):
        raise ValueError("bad_model_name")
    key = ("tags", model.lower())

    def load():
        path = "/library/" + urllib.parse.quote(model, safe="/") + "/tags"
        body = _fetch(path)
        prefix = model + ":"
        result, seen = [], set()
        # Each downloadable variant is linked as /library/model:tag. Its
        # visible link text contains the size, context window and input type.
        for href, anchor in LIBRARY_LINK_RE.findall(body):
            full = urllib.parse.unquote(href).strip("/")
            if not full.startswith(prefix):
                continue
            name = full[len(prefix):]
            if not name or name in seen:
                continue
            seen.add(name)
            text = _clean(anchor)
            size_match = SIZE_IN_TEXT_RE.search(text)
            size = size_match.group(1).replace(" ", "") if size_match else ""
            context_match = CONTEXT_IN_TEXT_RE.search(text)
            context = context_match.group(1) if context_match else ""
            input_match = INPUT_IN_TEXT_RE.search(text)
            input_type = input_match.group(1) if input_match else ""
            cloud = name.lower().endswith("cloud") or " cloud " in (" " + text.lower() + " ")
            result.append({
                "id": full,
                "tag": name,
                "latest": name == "latest",
                "size": size,
                "size_gb": _size_gb(size),
                "context": context,
                "input": input_type,
                "cloud": cloud,
            })
        return result

    return _cached(key, load) if not refresh else load()
