"""On-demand Context.dev news lookup for the trading dashboard.

This runs only when requested. It does not run on every trading cycle.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"


def _load_env():
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_env()


def search_news(query, limit=5):
    query = (query or "").strip()
    if len(query) < 2:
        return False, "query must have at least 2 characters"

    api_key = os.getenv("CONTEXT_DEV_API_KEY")
    if not api_key:
        return False, "CONTEXT_DEV_API_KEY is not set"

    try:
        from context.dev import ContextDev
    except Exception as exc:
        return False, "Context.dev SDK is not installed: %s" % str(exc)[:120]

    try:
        client = ContextDev(api_key=api_key)
        response = client.news.search(
            search_by={"type": "natural_language", "query": query},
            limit=max(1, min(int(limit or 5), 10)),
        )
    except Exception as exc:
        return False, "Context.dev request failed: %s" % str(exc)[:160]

    articles = getattr(response, "data", None) or []
    return True, [item.model_dump(mode="json") for item in articles]
