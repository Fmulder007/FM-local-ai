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
SEARCH_CARD_RE = re.compile(r"(?s)<li x-test-model\b.*?</li>")
SEARCH_TITLE_RE = re.compile(r"(?s)<span x-test-search-response-title>(.*?)</span>")
SEARCH_DESC_RE = re.compile(r'(?s)<p class="max-w-lg[^"]*">(.*?)</p>')
SEARCH_HREF_RE = re.compile(r'(?s)<a href="([^"]+)" class="group w-full">')
PULL_COUNT_RE = re.compile(r"(?s)<span x-test-pull-count>(.*?)</span>")
TAG_COUNT_RE = re.compile(r"(?s)<span x-test-tag-count>(.*?)</span>")
UPDATED_RE = re.compile(r"(?s)<span x-test-updated>(.*?)</span>")
NEXT_PAGE_RE = re.compile(r'hx-get="/search\?page=(\d+)[^"]*"')
TAG_ROW_RE = re.compile(r'<div class="group px-4 py-3">')
TAG_MODEL_ROW_RE = re.compile(r'(?s)<div class="hidden group px-4 py-3[^"]*">')
TAG_COMMAND_RE = re.compile(r'(?s)<input class="command hidden" value="([^"]+:[^"]+)"')
TAG_HREF_RE = re.compile(r'href="/([^"?#]+:[^"?#]+)"')
TAG_SIZE_CONTEXT_RE = re.compile(
    r'(?s)<p class="col-span-2 text-neutral-500 text-\[13px\]">([^<]+)</p>'
)
TAG_INPUT_RE = re.compile(r'(?s)<div class="col-span-2 text-neutral-500 text-\[13px\]\s*">\s*(.*?)\s*</div>')
TAG_LATEST_RE = re.compile(r'(?s)rounded-full[^>]*>\s*latest\s*</span>')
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
        for card in SEARCH_CARD_RE.findall(body):
            model = _clean(_first(SEARCH_TITLE_RE, card))
            href = _first(SEARCH_HREF_RE, card)
            summary = _clean(_first(SEARCH_DESC_RE, card))
            card_text = _clean(card)
            if not model or not href:
                continue
            if not valid_model_reference(model):
                continue
            results.append({
                "model": model,
                "summary": summary,
                "downloads": _clean(_first(PULL_COUNT_RE, card)),
                "tag_count": _clean(_first(TAG_COUNT_RE, card)),
                "updated": _clean(_first(UPDATED_RE, card)),
                "cloud": "cloud" in card_text.lower(),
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
        rows = TAG_ROW_RE.split(body)
        if len(rows) <= 1:
            rows = TAG_MODEL_ROW_RE.split(body)
        result, seen = [], set()
        for part in rows[1:]:
            full = _tag_reference(part)
            if not full.startswith(prefix):
                continue
            name = full[len(prefix):]
            if not name or name in seen:
                continue
            seen.add(name)
            sizes = TAG_SIZE_CONTEXT_RE.findall(part)
            size = _clean(sizes[0]) if sizes else ""
            context = _clean(sizes[1]) if len(sizes) > 1 else ""
            input_type = _clean(_first(TAG_INPUT_RE, part))
            cloud = name.lower().endswith("cloud") or "$$$" in size
            result.append({
                "id": full,
                "tag": name,
                "latest": name == "latest" or bool(TAG_LATEST_RE.search(part)),
                "size": size,
                "size_gb": _size_gb(size),
                "context": context,
                "input": input_type,
                "cloud": cloud,
            })
        return result

    return _cached(key, load) if not refresh else load()
