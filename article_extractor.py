#!/usr/bin/env python3
"""Extract article title/body from web pages and prepare URL batches for TTS.

The module is independent from Telegram and from script.py, so both the CLI
and the bot can share exactly the same extraction and batch behavior.
"""

import html as html_lib
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import unquote, urlparse

try:
    import requests
except ImportError:  # pragma: no cover - requests is required by script.py
    requests = None

try:
    import trafilatura
except ImportError:  # pragma: no cover - fallback extractor still works
    trafilatura = None

try:
    from lxml import etree, html as lxml_html
except ImportError:  # pragma: no cover - fallback extractor still works
    etree = None
    lxml_html = None


URL_RE = re.compile(r"https?://[^\s,،]+", re.IGNORECASE)
PRIORITY_RE = re.compile(r"(?<![\w])(now|1)(?![\w])", re.IGNORECASE)
TRANSLATE_RE = re.compile(r"(?<![\w.])(ترجم|tr|t)(?![\w.])", re.IGNORECASE)
MIN_ARTICLE_CHARS = 120
MAX_HTML_BYTES = 5 * 1024 * 1024
FETCH_TIMEOUT = 20
MAX_SLUG_CHARS = 80
MANIFEST_EXTENSION = ".voxybatch"
BATCH_MARKER_KEY = "voxy_url_batch"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
    "Accept-Language": "ar,en;q=0.8",
}


class ArticleExtractionError(Exception):
    """Raised when a URL cannot be fetched or no clear article is found."""


def parse_article_request(text):
    """Return {'urls': [...], 'priority': bool} when text contains URLs.

    Supports comma, Arabic comma, or whitespace-separated URLs and an optional
    standalone priority flag (``now`` or ``1``). Returns None for normal text.
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    urls = []
    seen = set()
    for match in URL_RE.finditer(stripped):
        url = match.group(0).strip().rstrip(".,;!?،؛")
        if not url:
            continue
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            continue
        if url not in seen:
            seen.add(url)
            urls.append(url)
    if not urls:
        return None
    without_urls = URL_RE.sub(" ", stripped)
    priority = bool(PRIORITY_RE.search(without_urls))
    translate = bool(TRANSLATE_RE.search(without_urls))
    return {"urls": urls, "priority": priority, "translate": translate}


def is_batch_manifest_name(name):
    return str(name or "").lower().endswith(MANIFEST_EXTENSION)


def _decode_bytes(raw, content_type="", apparent_encoding=None):
    """Decode downloaded HTML, preferring UTF-8 and honoring charset headers."""
    charset = ""
    match = re.search(r"charset=([^\s;]+)", content_type or "", re.IGNORECASE)
    if match:
        charset = match.group(1).strip("\"'").lower()
    candidates = []
    if charset and charset not in ("iso-8859-1", "latin-1"):
        candidates.append(charset)
    candidates.extend(["utf-8", "windows-1256"])
    if apparent_encoding:
        candidates.append(str(apparent_encoding))
    for encoding in candidates:
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def fetch_html(url, timeout=FETCH_TIMEOUT, max_bytes=MAX_HTML_BYTES):
    """Download an HTML page with a size limit and a clear error on failure."""
    if requests is None:
        raise ArticleExtractionError("requests is not installed")
    try:
        response = requests.get(
            url,
            headers=DEFAULT_HEADERS,
            timeout=timeout,
            allow_redirects=True,
            stream=True,
        )
    except Exception as exc:
        raise ArticleExtractionError(f"fetch failed: {type(exc).__name__}") from exc
    try:
        status = int(getattr(response, "status_code", 0) or 0)
        if status and (status < 200 or status >= 300):
            raise ArticleExtractionError(f"HTTP {status}")
        headers = getattr(response, "headers", {}) or {}
        content_type = ""
        try:
            content_type = headers.get("Content-Type", "") or headers.get("content-type", "")
        except Exception:
            content_type = ""
        lower_type = content_type.lower()
        if lower_type and "html" not in lower_type and "text" not in lower_type:
            raise ArticleExtractionError(f"unsupported content type: {content_type[:80]}")
        chunks = []
        total = 0
        iterator = getattr(response, "iter_content", None)
        if callable(iterator):
            for chunk in iterator(65536):
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                total += len(chunk)
                if total > max_bytes:
                    raise ArticleExtractionError("page is too large")
                chunks.append(chunk)
            raw = b"".join(chunks)
        elif hasattr(response, "content"):
            raw = response.content or b""
            if len(raw) > max_bytes:
                raise ArticleExtractionError("page is too large")
        else:
            raise ArticleExtractionError("empty response")
        apparent = ""
        try:
            apparent = response.apparent_encoding
        except Exception:
            apparent = ""
        return _decode_bytes(raw, content_type, apparent)
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


class _FallbackHTMLParser(HTMLParser):
    """Small stdlib parser used only when trafilatura/lxml are unavailable."""

    SKIP_TAGS = {"script", "style", "noscript", "nav", "header", "footer", "aside", "form"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.first_h1 = ""
        self._in_title = False
        self._title_parts = []
        self._in_h1 = False
        self._h1_parts = []
        self._article_depth = 0
        self._main_depth = 0
        self._skip_depth = 0
        self._article_parts = []
        self._anything_parts = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "h1":
            self._in_h1 = True
            self._h1_parts = []
        elif tag == "article":
            self._article_depth += 1
        elif tag == "main":
            self._main_depth += 1
        elif tag in ("p", "br", "div", "li", "h1", "h2", "h3", "section"):
            self._append_text("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag == "title" and self._in_title:
            self._in_title = False
            self.title = " ".join("".join(self._title_parts).split())
        elif tag == "h1" and self._in_h1:
            self._in_h1 = False
            text = " ".join("".join(self._h1_parts).split())
            if text and not self.first_h1:
                self.first_h1 = text
        elif tag == "article" and self._article_depth > 0:
            self._article_depth -= 1
        elif tag == "main" and self._main_depth > 0:
            self._main_depth -= 1

    def handle_data(self, data):
        if self._in_title and len("".join(self._title_parts)) < 1000:
            self._title_parts.append(data)
        if self._in_h1 and len("".join(self._h1_parts)) < 1000:
            self._h1_parts.append(data)
        if self._skip_depth:
            return
        self._anything_parts.append(data)
        if self._article_depth > 0 or self._main_depth > 0:
            self._article_parts.append(data)

    def _append_text(self, text):
        if self._skip_depth:
            return
        self._anything_parts.append(text)
        if self._article_depth > 0 or self._main_depth > 0:
            self._article_parts.append(text)

    @property
    def article_text(self):
        return "".join(self._article_parts)


def _clean_text(text):
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw_line in text.split("\n"):
        line = re.sub(r"[ \t\u00a0]+", " ", raw_line).strip()
        if line:
            lines.append(line)
    # Collapse repeated blank lines while preserving paragraph breaks.
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


TITLE_SEPARATOR_RE = re.compile(
    r"\s*(?:\||｜|•|·|»|::|//)\s*|\s+[-–—]\s+"
)


def _clean_title_surface(title):
    """Normalize a title for reading and filenames without harming Arabic."""
    text = html_lib.unescape(str(title or ""))
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"<[^>]+>", " ", text)
    kept = []
    for ch in text:
        if ch in "\ufe0e\ufe0f":
            continue
        if unicodedata.category(ch) in ("Cf", "Cs", "Co", "Cn", "So", "Sk"):
            continue
        kept.append(ch)
    text = "".join(kept)
    text = re.sub(r"\s+", " ", text).strip()
    edge = " \t\"'«»“”‘’[](){}<>|/-–—•·#*_,:;،؛"
    text = text.strip(edge)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _normalize_title(title):
    return _clean_title_surface(title)


def _title_key(title):
    value = _clean_title_surface(title).casefold()
    value = re.sub(r"[^\w\u0600-\u06FF]+", " ", value)
    return " ".join(value.split())


def _extract_site_names(html_text, url=""):
    """Collect names of the hosting site to remove from page titles."""
    values = []
    if lxml_html is not None:
        try:
            tree = lxml_html.fromstring(html_text)
            for meta in tree.xpath("//meta"):
                key = (
                    meta.get("property")
                    or meta.get("name")
                    or meta.get("itemprop")
                    or ""
                ).strip().lower()
                if key in (
                    "og:site_name",
                    "application-name",
                    "twitter:site",
                    "apple-mobile-web-app-title",
                    "publisher",
                ):
                    values.append(meta.get("content") or "")
        except Exception:
            pass
    if not values:
        for tag in re.findall(r"<meta\b[^>]*>", html_text or "", re.IGNORECASE):
            if not re.search(
                r"(?:og:site_name|application-name|twitter:site|"
                r"apple-mobile-web-app-title|publisher)",
                tag,
                re.IGNORECASE,
            ):
                continue
            match = re.search(
                r"content\s*=\s*([\"'])(.*?)\1", tag, re.IGNORECASE | re.DOTALL
            )
            if match:
                values.append(match.group(2))
    parsed = urlparse(url or "")
    host = (parsed.netloc or "").split(":")[0].lower()
    if host.startswith("www."):
        host = host[4:]
    if host:
        values.append(host)
        first = host.split(".")[0]
        if first and first not in ("www", "m", "mobile"):
            values.append(first)
    names = []
    for value in values:
        cleaned = _clean_title_surface(value).lstrip("@").strip()
        if cleaned and cleaned not in names:
            names.append(cleaned)
    return names


def _is_site_segment(segment, site_names):
    key = _title_key(segment)
    if not key:
        return True
    compact = key.replace(" ", "")
    for site in site_names or []:
        site_key = _title_key(site)
        if not site_key:
            continue
        site_compact = site_key.replace(" ", "")
        if compact == site_compact:
            return True
        if len(compact) <= len(site_compact) + 18 and site_compact in compact:
            return True
    return False


def clean_article_title(title, html_text="", url="", site_names=None):
    """Return a clean article title without site names or decorative noise."""
    surface = _clean_title_surface(title)
    if not surface:
        return ""
    if site_names is None:
        site_names = _extract_site_names(html_text, url)
    else:
        site_names = [
            _clean_title_surface(name).lstrip("@").strip()
            for name in site_names
            if _clean_title_surface(name)
        ]
    parts = [
        _clean_title_surface(part)
        for part in TITLE_SEPARATOR_RE.split(surface)
    ]
    parts = [part for part in parts if part]
    parts = [part for part in parts if not _is_site_segment(part, site_names)]
    if not parts:
        parts = [surface]
    if len(parts) > 1:
        longest = max(parts, key=len)
        others = [part for part in parts if part is not longest]
        if len(longest) >= 12 and all(
            len(part) <= 30 and len(part) * 2 <= len(longest) + 8
            for part in others
        ):
            parts = [longest]
    result = " - ".join(parts) if len(parts) > 1 else parts[0]
    result = _clean_title_surface(result)
    if len(result) > 180:
        result = result[:180].rsplit(" ", 1)[0].strip() or result[:180]
    return result or surface


def _dom_title_info(html_text):
    h1s = []
    title_tag = ""
    if lxml_html is not None:
        try:
            tree = lxml_html.fromstring(html_text)
            for node in tree.xpath("//article//h1 | //main//h1 | //h1"):
                text = " ".join((node.text_content() or "").split())
                if text and text not in h1s:
                    h1s.append(text)
            title_nodes = tree.xpath("//title")
            if title_nodes:
                title_tag = " ".join((title_nodes[0].text_content() or "").split())
        except Exception:
            pass
    if not h1s and not title_tag:
        parser = _FallbackHTMLParser()
        try:
            parser.feed(html_text)
            parser.close()
        except Exception:
            pass
        h1s = [parser.first_h1] if parser.first_h1 else []
        title_tag = parser.title
    return h1s, title_tag


def _title_from_dom(html_text, url="", site_names=None):
    """Extract the most article-like cleaned title from <h1>/<title>."""
    h1s, title_tag = _dom_title_info(html_text)
    if site_names is None:
        site_names = _extract_site_names(html_text, url)
    for raw in h1s:
        cleaned = clean_article_title(
            raw, html_text=html_text, url=url, site_names=site_names
        )
        if cleaned:
            return cleaned
    if title_tag:
        return clean_article_title(
            title_tag, html_text=html_text, url=url, site_names=site_names
        )
    return ""


def _extract_main_container_text(html_text):
    """Fallback: extract text only from <article>/<main>/articleBody elements."""
    if lxml_html is not None:
        try:
            tree = lxml_html.fromstring(html_text)
            for bad in tree.xpath(
                "//script | //style | //noscript | //nav | //header | //footer | "
                "//aside | //form | //figure | //figcaption"
            ):
                parent = bad.getparent()
                if parent is not None:
                    parent.remove(bad)
            candidates = tree.xpath(
                "//article | //main | //*[@itemprop='articleBody']"
            )
            best = ""
            for node in candidates:
                try:
                    text = etree.tostring(node, method="text", encoding="unicode")
                except Exception:
                    text = node.text_content()
                cleaned = _clean_text(text)
                if len(cleaned) > len(best):
                    best = cleaned
            if best:
                return best
        except Exception:
            pass
    parser = _FallbackHTMLParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass
    return _clean_text(parser.article_text)


def extract_article_from_html(html_text, url=""):
    """Return {'title', 'text'} extracted from the article, not site chrome."""
    if not isinstance(html_text, str) or not html_text.strip():
        raise ArticleExtractionError("empty page")
    meta_title = ""
    body = ""
    if trafilatura is not None:
        try:
            metadata = trafilatura.extract_metadata(html_text, default_url=url or None)
            if metadata is not None:
                meta_title = str(getattr(metadata, "title", "") or "")
        except Exception:
            meta_title = ""
        try:
            extracted = trafilatura.extract(
                html_text,
                url=url or None,
                output_format="txt",
                include_comments=False,
                include_tables=False,
                include_images=False,
                include_links=False,
                include_formatting=False,
                deduplicate=False,
            )
            body = _clean_text(extracted or "")
        except Exception:
            body = ""
    if len(body) < MIN_ARTICLE_CHARS:
        fallback = _extract_main_container_text(html_text)
        if len(fallback) > len(body):
            body = fallback
    site_names = _extract_site_names(html_text, url)
    h1s, title_tag = _dom_title_info(html_text)
    title = ""
    for candidate in [*h1s, meta_title, title_tag]:
        cleaned = clean_article_title(
            candidate, html_text=html_text, url=url, site_names=site_names
        )
        if cleaned:
            title = cleaned
            break
    if not title:
        parsed = urlparse(url or "")
        title = clean_article_title(
            unquote(os.path.splitext(os.path.basename(parsed.path))[0])
            .replace("_", " ")
            .replace("-", " "),
            html_text=html_text,
            url=url,
            site_names=site_names,
        )
    if not title:
        title = "Article"
    if body:
        lines = body.split("\n")
        title_key = _title_key(title)
        while lines and title_key and _title_key(lines[0]) == title_key:
            lines.pop(0)
        body = "\n".join(lines).strip()
    if len(body) < MIN_ARTICLE_CHARS:
        raise ArticleExtractionError("no clear article content found")
    return {"title": title, "text": body}


def extract_article_from_url(url):
    html_text = fetch_html(url)
    article = extract_article_from_html(html_text, url=url)
    article["url"] = url
    return article


def slugify_title(title, fallback="article"):
    """Create a Unicode-safe filename stem (Arabic letters are preserved)."""
    normalized = unicodedata.normalize("NFKC", str(title or "")).strip()
    chars = []
    last_dash = False
    for ch in normalized.casefold():
        if ch.isalnum():
            chars.append(ch)
            last_dash = False
        elif not last_dash:
            chars.append("-")
            last_dash = True
    slug = "".join(chars).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if len(slug) > MAX_SLUG_CHARS:
        slug = slug[:MAX_SLUG_CHARS].rstrip("-")
    return slug or fallback


def _unique_txt_name(base_dir, slug):
    candidate = f"{slug}.txt"
    counter = 2
    while os.path.exists(os.path.join(base_dir, candidate)):
        candidate = f"{slug}-{counter}.txt"
        counter += 1
    return candidate


def _unique_manifest_stem(base_dir, first_title, timestamp):
    base = slugify_title(first_title + " collection", fallback=f"articles-{timestamp}")
    base = base[:60].rstrip("-") or f"articles-{timestamp}"
    stem = f"{base}-{timestamp}"
    candidate = stem
    counter = 2
    while os.path.exists(os.path.join(base_dir, candidate + MANIFEST_EXTENSION)) or os.path.exists(
        os.path.join(base_dir, "voxy_output", candidate + ".zip")
    ):
        candidate = f"{stem}-{counter}"
        counter += 1
    return candidate


def save_article_text(article, base_dir):
    """Atomically save title + body as UTF-8 text and return the filename."""
    slug = slugify_title(article.get("title"), fallback="article")
    filename = _unique_txt_name(base_dir, slug)
    path = os.path.join(base_dir, filename)
    content = f"{article['title']}\n\n{article['text'].strip()}\n"
    tmp_path = path + ".tmp"
    os.makedirs(base_dir, exist_ok=True)
    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(content)
    os.replace(tmp_path, path)
    return filename


def save_batch_manifest(base_dir, output_stem, files, urls=None, translate=False):
    """Write a .voxybatch JSON manifest atomically and return its filename."""
    filename = output_stem + MANIFEST_EXTENSION
    path = os.path.join(base_dir, filename)
    payload = {
        BATCH_MARKER_KEY: 1,
        "output_name": output_stem,
        "files": list(files),
        "urls": list(urls or []),
        "translate": bool(translate),
        "created_at": int(time.time()),
    }
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp_path, path)
    return filename


def prepare_articles(request_text, base_dir, timestamp=None):
    """Fetch/extract all URLs in a request and prepare one TTS input job.

    Returns a dict with ``priority``, ``urls``, ``files``, ``errors`` and
    ``job_file`` (a .txt for one article, a .voxybatch manifest for multiple).
    """
    parsed = parse_article_request(request_text)
    if parsed is None:
        raise ValueError("no valid http(s) URL found")
    base_dir = os.path.abspath(base_dir)
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    files = []
    errors = []
    titles = []
    for url in parsed["urls"]:
        try:
            article = extract_article_from_url(url)
            filename = save_article_text(article, base_dir)
            files.append(filename)
            titles.append(article.get("title") or filename)
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            errors.append({"url": url, "error": message[:240]})
    result = {
        "urls": parsed["urls"],
        "priority": parsed["priority"],
        "translate": parsed.get("translate", False),
        "direct_mp3": len(files) == 1,
        "files": files,
        "errors": errors,
        "job_file": None,
        "manifest_file": None,
    }
    if not files:
        return result
    if len(files) == 1:
        result["job_file"] = files[0]
        return result
    output_stem = _unique_manifest_stem(base_dir, titles[0] if titles else "articles", timestamp)
    manifest_file = save_batch_manifest(
        base_dir, output_stem, files, parsed["urls"], translate=parsed.get("translate", False)
    )
    result["manifest_file"] = manifest_file
    result["job_file"] = manifest_file
    return result
