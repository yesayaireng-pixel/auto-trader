"""Focused tests for Context.dev news handling.

Run:  python app/test_context_news.py
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

tmp = Path(tempfile.mkdtemp(prefix="context_news_test_"))

# Keep the real .env from being loaded during this test.
import context_news  # noqa: E402
context_news.ENV_PATH = tmp / "missing.env"
os.environ.pop("CONTEXT_DEV_API_KEY", None)

# Re-run the module-level env load with the missing path.
context_news._load_env()


class FakeNews:
    def search(self, **kwargs):
        return type("Response", (), {"data": []})()


class FakeContextDev:
    def __init__(self, api_key=None):
        self.news = FakeNews()


def test_missing_key():
    os.environ.pop("CONTEXT_DEV_API_KEY", None)
    ok, result = context_news.search_news("bitcoin")
    assert ok is False
    assert "not set" in result


def test_empty_result():
    os.environ["CONTEXT_DEV_API_KEY"] = "test-key"
    fake_module = type("FakeModule", (), {"ContextDev": FakeContextDev})()
    sys.modules["context"] = type("FakeContext", (), {"dev": fake_module})()
    sys.modules["context.dev"] = fake_module
    try:
        ok, result = context_news.search_news("bitcoin")
    finally:
        sys.modules.pop("context", None)
        sys.modules.pop("context.dev", None)
        os.environ.pop("CONTEXT_DEV_API_KEY", None)
    assert ok is True
    assert result == []


def main():
    test_missing_key()
    test_empty_result()
    print("CONTEXT NEWS TESTS PASSED")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
