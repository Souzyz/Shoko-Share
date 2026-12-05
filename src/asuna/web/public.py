"""No-key search and bounded public-page excerpts, with no browser/account state."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from html.parser import HTMLParser
import re
import time
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx

from asuna.web.models import Source, WebResult, public_url
from asuna.web.service import WebError, progress
from asuna.web.public_http import PublicTransport

SEARCH_URL = "https://html.duckduckgo.com/html/"
MAX_BYTES = 1_500_000
_CHALLENGE = re.compile(r'anomaly-modal|id=[\"\x27]challenge-form|cf-chl-|<title>\s*just a moment', re.I)


def normalized(text):
    return " ".join(text.split())


def result_url(href):
    value = urljoin(SEARCH_URL, href)
    parsed = urlsplit(value)
    if parsed.hostname in ("duckduckgo.com", "www.duckduckgo.com", "html.duckduckgo.com"):
        value = parse_qs(parsed.query).get("uddg", [""])[0]
    return public_url(value)


class SearchParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.current, self.kind, self.parts = [], None, None, []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            classes = attrs.get("class", "").split()
            if "result__a" in classes:
                self.current = {"url": result_url(attrs.get("href", "")), "title": "", "content": ""}
                self.rows.append(self.current)
                self.kind, self.parts = "title", []
            elif "result__snippet" in classes and self.current is not None:
                self.kind, self.parts = "content", []

    def handle_data(self, data):
        if self.kind:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.kind:
            self.current[self.kind] = normalized("".join(self.parts))
            self.kind, self.parts = None, []


class PageParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "header", "footer", "form", "aside", "template"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    BREAK = {"p", "div", "section", "article", "main", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "br",
             "table", "caption", "dt", "dd", "pre", "blockquote"}
    LIMIT, INTRO = 1800, 600

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.text, self.main, self.title = [], [], [], []
        self.cells = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        skip = tag in self.SKIP or "hidden" in attrs or attrs.get("aria-hidden") == "true"
        main = tag in {"main", "article"} or attrs.get("role") == "main" or "mw-parser-output" in attrs.get("class", "").split()
        if tag not in self.VOID:
            if len(self.stack) >= 256:
                raise WebError("invalid_response")
            self.stack.append((tag, skip, main))
        if tag in self.BREAK:
            self._append("\n")
        if tag == "tr":
            self.cells = 0
        elif tag in ("td", "th"):
            # Keep a table row on one line with explicit cell boundaries.
            if self.cells:
                self._append(" | ")
            self.cells += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in self.BREAK:
            self._append("\n")
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def _append(self, text):
        if any(skip for _, skip, _ in self.stack):
            return
        self.text.append(text)
        if any(main for _, _, main in self.stack):
            self.main.append(text)

    def handle_data(self, data):
        if any(tag == "title" for tag, _, _ in self.stack):
            self.title.append(data)
        elif not any(tag == "head" for tag, _, _ in self.stack):
            # Source-formatting newlines are not paragraph boundaries; only block tags are.
            self._append(re.sub(r"\s+", " ", data))

    def excerpt(self, query):
        """Bounded intro (headings/version/date facts) plus the most query-relevant later block."""
        content = self.main if len(normalized("".join(self.main))) >= 120 else self.text
        paragraphs = [normalized(p) for p in "".join(content).splitlines() if normalized(p)]
        if not paragraphs:
            return ""
        lines, used = [], 0
        for p in paragraphs:
            if used + len(p) + 1 > self.INTRO:
                break
            lines.append(p)
            used += len(p) + 1
        if not lines:
            lines, used = [paragraphs[0][:self.INTRO]], self.INTRO + 1
        start = len(lines) if lines[0] == paragraphs[0] else 1
        words = {w for w in re.findall(r"\w{4,}", query.casefold())}
        if words:
            scores = [len(words & set(re.findall(r"\w{4,}", p.casefold()))) for p in paragraphs]
            if max(scores) and scores.index(max(scores)) - 1 > start:
                start = scores.index(max(scores)) - 1
                lines.append("[…]")
                used += 4
        added = False
        for p in paragraphs[start:]:
            if used + len(p) + 1 > self.LIMIT:
                if not added:
                    lines.append(p[:self.LIMIT - used - 1])
                break
            lines.append(p)
            used += len(p) + 1
            added = True
        return "\n".join(lines).strip()[:self.LIMIT]


async def fetch(client, url, allowance, *, timeout):
    """Validate every redirect before issuing it. Never forward credentials/cookies."""
    async with asyncio.timeout(timeout):
        for _ in range(4):
            url = public_url(url)
            if url is None:
                raise WebError("invalid")
            allowance.reserve()
            client.cookies.clear()
            async with client.stream("GET", url) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    destination = response.headers.get("location")
                    if not destination:
                        raise WebError("unreadable")
                    url = urljoin(url, destination)
                    continue
                if response.status_code in (403, 429):
                    raise WebError("rate_limit")
                if response.status_code != 200:
                    raise WebError("unreadable")
                kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if kind not in {"text/html", "text/plain", "application/xhtml+xml"}:
                    raise WebError("unreadable")
                raw = bytearray()
                async for chunk in response.aiter_bytes(16384):
                    if len(raw) + len(chunk) > MAX_BYTES:
                        raise WebError("invalid_response")
                    raw.extend(chunk)
                try:
                    text = bytes(raw).decode(response.encoding or "utf-8", errors="replace")
                except LookupError:
                    text = bytes(raw).decode("utf-8", errors="replace")
                if _CHALLENGE.search(text):
                    raise WebError("rate_limit")
                return text, kind, url
        raise WebError("unreadable")


async def public_lookup(settings, allowance, query, urls, callback, *, transport=None):
    start = time.monotonic()
    deadline = start + settings.timeout_s
    sources = []
    async with httpx.AsyncClient(transport=transport or PublicTransport(), trust_env=False,
            follow_redirects=False, timeout=httpx.Timeout(min(settings.timeout_s, 8), connect=5),
            headers={"User-Agent": "Shoko/0.1 (personal public-web research)",
                     "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8"}) as client:
        if query:
            progress(callback, "searching")
            text, _, _ = await fetch(client, SEARCH_URL + "?" + urlencode({"q": query}), allowance,
                                    timeout=min(8, settings.timeout_s))
            parser = SearchParser()
            parser.feed(text)
            for row in parser.rows:
                if row["url"] and not any(s.url == row["url"] for s in sources):
                    sources.append(Source(row["title"][:100] or row["url"], row["url"], row["content"][:1800]))
                if len(sources) >= settings.max_sources:
                    break
            if not sources:
                raise WebError("empty")
        else:
            sources = [Source(url, url, "") for url in dict.fromkeys(urls)]
        progress(callback, "reading")
        read = []
        for i, source in enumerate(sources):
            remaining = deadline - time.monotonic() - .1
            if remaining > .1:
                try:
                    text, kind, final_url = await fetch(client, source.url, allowance,
                        timeout=max(.1, min(6, remaining / (len(sources) - i))))
                    if kind == "text/plain":
                        title, content = source.title, text.strip()[:1800]
                    else:
                        page = PageParser()
                        page.feed(text)
                        title, content = normalized("".join(page.title))[:100] or source.title, page.excerpt(query)
                    if content.strip():
                        source = Source(title, final_url, content, True)
                except WebError as error:
                    if error.code == "budget_unavailable" or (error.code == "budget" and not query):
                        raise
                    # Snippets are still labeled as snippets; unreadable direct URLs are counted.
                except (TimeoutError, httpx.HTTPError):
                    pass
            if source.content.strip() and not any(s.url == source.url for s in read):
                read.append(source)
        if not read:
            raise WebError("empty" if query else "unreadable")
        progress(callback, "answering")
        return WebResult(tuple(read), datetime.now(timezone.utc).isoformat(),
            unreadable_count=len(sources) - len(read) if not query else 0)
