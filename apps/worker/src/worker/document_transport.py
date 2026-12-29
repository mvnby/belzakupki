"""Shared bounded HTTP transport for the integration API and background recovery."""
from time import monotonic
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from worker.source_guard import guard_for, invalid_document_prefix
from worker.sources.proxy import source_client_options

DOCUMENT_DOWNLOAD_MAX_BYTES = 25 * 1024 * 1024
DOCUMENT_DOWNLOAD_MAX_REDIRECTS = 3


class DocumentError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _safe_source_url(value: Any, base_url: str) -> str | None:
    candidate = value.strip() if isinstance(value, str) else None
    if not candidate or "\\" in candidate or any(ord(ch) < 32 for ch in candidate):
        return None
    try:
        parsed = urlparse(candidate)
        base = urlparse(base_url)
        candidate_port = parsed.port or 443
        base_port = base.port or 443
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or base.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or base.username is not None
        or base.password is not None
        or not parsed.hostname
        or not base.hostname
        or candidate_port != base_port
    ):
        return None
    candidate_host = parsed.hostname.casefold()
    base_host = base.hostname.casefold()
    if candidate_host != base_host and not candidate_host.endswith(f".{base_host}"):
        return None
    return candidate


def _provider_download_settings(source_code: str) -> tuple[dict[str, str], bool, str | None]:
    if source_code == "goszakupki_by":
        from worker.sources.goszakupki_by import BASE_URL, build_headers, should_verify_ssl
        return build_headers(), should_verify_ssl(), BASE_URL
    if source_code == "icetrade_by":
        from worker.sources.icetrade_by import BASE_URL, build_headers, should_verify_ssl
        return build_headers(), should_verify_ssl(), BASE_URL
    if source_code == "butb_by":
        from worker.sources.butb_by import BASE_URL, USER_AGENT, should_verify_ssl
        return {"User-Agent": USER_AGENT}, should_verify_ssl(), BASE_URL
    if source_code == "gias_by":
        from worker.sources.gias_by import USER_AGENT, should_verify_ssl
        return {"User-Agent": USER_AGENT}, should_verify_ssl(), None
    return {"User-Agent": "BelZakupki document proxy"}, True, None


def download_document(source_code: str, source_url: str, source_base_url: str, *, settings=None, timeout=30):
    if not _safe_source_url(source_url, source_base_url):
        raise DocumentError(502, "Invalid document host")
    deadline = monotonic() + 2 * timeout
    guard = guard_for(source_code)
    if guard:
        guard.ensure_available()
    headers, verify_ssl, warmup_url = settings or _provider_download_settings(source_code)
    with httpx.Client(
        follow_redirects=False, headers=headers, timeout=timeout, verify=verify_ssl,
        **source_client_options(source_code, "document"),
    ) as client:
        if warmup_url:
            warmup = client.get(warmup_url)
            if guard:
                guard.check_response(warmup)
            if warmup.status_code >= 400:
                warmup.raise_for_status()
        current_url = source_url
        for _ in range(DOCUMENT_DOWNLOAD_MAX_REDIRECTS + 1):
            if guard:
                guard.ensure_available()
            with client.stream("GET", current_url) as upstream:
                if guard:
                    guard.check_response(upstream)
                if upstream.is_redirect:
                    # A different path on the same host can be another procedure.
                    # Keep verified per-procedure originals bound to their exact URL.
                    if source_code == "gias_by" or (source_code == "goszakupki_by" and "/get-file/" in urlparse(source_url).path):
                        raise DocumentError(502, "Publication document redirect is unavailable")
                    location = upstream.headers.get("location")
                    next_url = _safe_source_url(urljoin(current_url, location or ""), source_base_url)
                    if not next_url:
                        raise DocumentError(502, "Source document redirect is unavailable")
                    current_url = next_url
                    continue
                upstream.raise_for_status()
                if upstream.status_code != 200 or "content-range" in upstream.headers:
                    raise DocumentError(502, "Partial document response")
                content_length = upstream.headers.get("content-length")
                if content_length and int(content_length) > DOCUMENT_DOWNLOAD_MAX_BYTES:
                    raise DocumentError(413, "Source document exceeds the download limit")
                total = 0
                for chunk in upstream.iter_bytes(chunk_size=64 * 1024):
                    if not total:
                        if guard:
                            guard.check_response(upstream, prefix=chunk)
                        kind = upstream.headers.get("content-type", "").partition(";")[0].strip().lower()
                        if source_code == "gias_by" and (
                            kind.startswith("text/") or "json" in kind or kind.endswith(("/xml", "+xml"))
                        ):
                            raise DocumentError(502, "Unexpected GIAS content type")
                        if source_code in ("goszakupki_by", "gias_by") and (
                            kind in {"text/html", "application/xhtml+xml"} or invalid_document_prefix(chunk)
                        ):
                            raise DocumentError(502, "Source returned a page instead of a document")
                    if monotonic() > deadline:
                        raise httpx.TimeoutException("Document read timed out")
                    total += len(chunk)
                    if total > DOCUMENT_DOWNLOAD_MAX_BYTES:
                        raise DocumentError(413, "Source document exceeds the download limit")
                    yield chunk
                if not total:
                    raise DocumentError(502, "Empty document response")
                if content_length and not upstream.headers.get("content-encoding") and total != int(content_length):
                    raise DocumentError(502, "Truncated document response")
                return
        raise DocumentError(502, "Source document redirected too many times")
