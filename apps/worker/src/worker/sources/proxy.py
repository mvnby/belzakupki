"""Opt-in proxy routing for a single procurement origin per HTTPX client."""

import os

import httpx


_ROUTES = {
    "goszakupki_by": ("GOSZAKUPKI_PROXY", "goszakupki.by"),
    "icetrade_by": ("ICETRADE_PROXY", "icetrade.by"),
}


def source_proxy_options(source_code: str) -> dict:
    route = _ROUTES.get(source_code)
    if not route:
        return {}
    variable, host = route
    value = os.getenv(variable, "").strip()
    if not value:
        return {}

    try:
        url = httpx.URL(value)
        if (
            url.scheme not in {"http", "https"} or not url.host
            or (url.port is not None and not 1 <= url.port <= 65535)
            or url.path != "/" or url.query or url.fragment
            # Only the existing IceTrade setting supports authenticated proxies.
            or (url.userinfo and source_code != "icetrade_by")
        ):
            raise ValueError
        proxy = httpx.Proxy(url)
    except (ValueError, httpx.InvalidURL):
        # HTTPX parse errors can include the original URL and its credentials.
        raise ValueError(f"Invalid {variable} configuration") from None

    def check_origin(request: httpx.Request) -> None:
        # HTTPX runs request hooks again before following each redirect.
        url = request.url
        if url.scheme != "https" or url.host != host or url.port not in (None, 443) or url.userinfo:
            raise httpx.RequestError("Unexpected procurement proxy destination", request=request)

    return {"proxy": proxy, "event_hooks": {"request": [check_origin]}}
