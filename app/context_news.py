"""On-demand Context.dev news lookup for the trading dashboard.

This module is called only when the user or UI asks for news. It does not
run on every trading cycle and it does not make bulk requests.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"


def _load_env():
    """Read simple KEY=value lines from app/.env without adding a dependency."""
    if not ENV_PATH.exists():
        return
    try:
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


_load_env()


def context_dev_available():
    return bool(os.getenv("CONTEXT_DEV_API_KEY"))


def search_news(query, limit=5):
    """Search news with Context.dev. Returns (ok, data_or_error)."""
    query = (query or "").strip()
    if not query:
        return False, "query is required"
    if len(query) < 2:
        return False, "query is too short"
    api_key = os.getenv("CONTEXT_DEV_API_KEY")
    if not api_key:
        return False, "CONTEXT_DEV_API_KEY is not set"

    try:
        from context.dev import ContextDev
    except Exception as exc:
        return False, "Context.dev SDK is not installed: %s" % str(exc)[:160]

    limit = max(1, min(int(limit or 5), 10))
    try:
        client = ContextDev(api_key=api_key)
        response = client.news.search(
            search_by={"type": "natural_language", "query": query},
            limit=limit,
        )
    except Exception as exc:
        return False, "Context.dev request failed: %s" % str(exc)[:200]

    data = getattr(response, "data", None)
    if data is None:
        # The SDK may return a dict-like object.
        try:
            data = response.get("data") if hasattr(response, "get") else None
        except Exception:
            data = None
    articles = data if isinstance(data, list) else []
    if not articles:
        return True, []
    cleaned = []
    for item in articles:
        def get(name):
            if isinstance(item, dict):
                return item.get(name)
            return getattr(item, name, None)
        source = get("source")
        source_name = None
        if isinstance(source, dict):
            source_name = source.get("name")
        elif source is not None:
            source_name = getattr(source, "name", None)
        published = get("published_at")
        if published is not None and not isinstance(published, str):
            published = str(published)
        cleaned.append({
            "title": get("title"),
            "url": get("url"),
            "description": get("description"),
            "published_at": published,
            "source": source_name,
        })
    return True, cleaned
