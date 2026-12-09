"""Who is calling: the client address, honouring a known number of trusted reverse proxies."""
import os


def trusted_proxies() -> int:
    """How many proxies in front of the API append to X-Forwarded-For (MANAGEMENT_TRUSTED_PROXIES, default 1: Caddy/nginx).
    0 means the API is exposed directly and the header is ignored."""
    try:
        return max(0, int(os.environ.get("MANAGEMENT_TRUSTED_PROXIES", "1")))
    except ValueError:
        return 1


def client_ip(headers, peer: str | None) -> str:
    """`headers` is an iterable of (name, value) with lower-case byte or str names.
    Only the entry added by our own proxy is trusted: a client can put anything at the left of X-Forwarded-For."""
    hops = trusted_proxies()
    if hops:
        for k, v in headers:
            if (k.decode() if isinstance(k, bytes) else k).lower() == "x-forwarded-for":
                parts = [p.strip() for p in (v.decode(errors="ignore") if isinstance(v, bytes) else v).split(",") if p.strip()]
                if parts:
                    return parts[-hops] if len(parts) >= hops else parts[0]
    return peer or "unknown"
