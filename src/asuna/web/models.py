"""Bounded public URLs and serializable references; no executable page data."""
from dataclasses import dataclass
import ipaddress
import json
import re
from urllib.parse import urlsplit, urlunsplit, quote


def public_url(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(ord(c) < 33 or ord(c) == 127 for c in value) or "\\" in value:
        return None
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme not in ("https", "http") or not host or
                parts.username is not None or parts.password is not None or
                parts.port not in (None, 80, 443)):
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if ("." not in host or host.endswith((".local", ".localhost", ".internal", ".lan", ".home", ".test", ".invalid"))
                    or re.fullmatch(r"[0-9.]+", host)):
                return None
            host = host.encode("idna").decode("ascii")
            if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) for label in host.split(".")):
                return None
        else:
            if not address.is_global:
                return None
            if address.version == 6:
                host = f"[{host}]"
        netloc = host + (f":{parts.port}" if parts.port else "")
        return urlunsplit((parts.scheme, netloc, quote(parts.path or "/", safe="/%:@!$&'*,;=+-._~"),
                           quote(parts.query, safe="%=&?/:@!$'*,;+-._~"), ""))
    except (ValueError, UnicodeError):
        return None


@dataclass(frozen=True, repr=False)
class WebIntent:
    query: str = ""
    urls: tuple[str, ...] = ()


@dataclass(frozen=True, repr=False)
class Source:
    title: str
    url: str
    content: str
    extracted: bool = False


@dataclass(frozen=True, repr=False)
class WebResult:
    sources: tuple[Source, ...]
    checked_at: str
    unreadable_count: int = 0
    omitted_count: int = 0

    def reference(self) -> str:
        # JSON + escaping delimiters prevents a page from closing the data block.
        return json.dumps({"web_checked_at_utc": self.checked_at,
            "unreadable_requested_pages": self.unreadable_count,
            "sources_omitted_for_context_budget": self.omitted_count,
            "sources": [{"id": i, "title": s.title, "url": s.url,
                         "kind": "page_excerpt" if s.extracted else "search_snippet_only",
                         "content": s.content} for i, s in enumerate(self.sources, 1)]},
            ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")

    def fit(self, limit: int) -> "WebResult | None":
        # Bound the SERIALIZED size, including escaped content and URL metadata.
        accepted: list[Source] = []
        for source in self.sources:
            candidate = Source(source.title, source.url, source.content[:1800], source.extracted)
            while candidate.content:
                result = WebResult(tuple(accepted + [candidate]), self.checked_at, self.unreadable_count,
                    self.omitted_count + len(self.sources) - len(accepted) - 1)
                if len(result.reference()) <= limit:
                    accepted.append(candidate)
                    break
                if len(candidate.content) <= 160:
                    break
                candidate = Source(candidate.title, candidate.url, candidate.content[:-160], candidate.extracted)
        return WebResult(tuple(accepted), self.checked_at, self.unreadable_count,
            self.omitted_count + len(self.sources) - len(accepted)) if accepted else None


FOOTER = "\n\n### Fuentes web consultadas\n"
_SOURCE_LINE = re.compile(r"^- \[([^\]\n]{1,400})\]\((https?://[^\s)]+)\)$")


def with_sources(text: str, result: WebResult) -> str:
    # The model never supplies the clickable destinations. Remove its own URLs
    # and numeric citations; the app attaches the exact sources used as context.
    body = text.split(FOOTER, 1)[0]
    body = re.sub(r"\[([^\]\n]*)\]\(https?://[^\s)]+\)", r"\1", body)
    body = re.sub(r"https?://[^\s<>]+", "", body)
    body = re.sub(r"\[\d+\]", "", body).strip()
    if result.unreadable_count:
        body += f"\n\nNo pude leer {result.unreadable_count} de los enlaces solicitados."
    if result.omitted_count:
        body += f"\n\nUsé {len(result.sources)} fuentes para mantener esta consulta breve."
    lines = []
    for source in result.sources:
        title = re.sub(r"[\[\]<>*`_\\]", "", " ".join(source.title.split()))[:100]
        domain = urlsplit(source.url).hostname
        detail = " · extracto" if source.extracted else " · solo búsqueda"
        lines.append(f"- [{title or domain} · {domain}{detail}]({source.url})")
    return body + FOOTER + "\n".join(lines)


def split_sources(text: str) -> tuple[str, tuple[tuple[str, str], ...]]:
    body, marker, footer = text.rpartition(FOOTER)
    if not marker:
        return text, ()
    rows = footer.splitlines()
    if not 1 <= len(rows) <= 3:
        return text, ()
    sources = []
    for row in rows:
        match = _SOURCE_LINE.fullmatch(row)
        url = public_url(match[2]) if match else None
        if not match or url is None:
            return text, ()
        sources.append((match[1], url))
    return body, tuple(sources)
