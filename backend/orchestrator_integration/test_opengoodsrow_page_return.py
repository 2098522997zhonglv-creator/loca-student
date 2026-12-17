"""openGoodsRow 须返回 Playwright Page，避免 waitForLoadState TypeError。"""
from __future__ import annotations

from pathlib import Path

from django.test import SimpleTestCase

_SERVER_JS = (
    Path(__file__).resolve().parent
    / "builtin_tools"
    / "playwright_persistent_server.js"
)


class OpenGoodsRowPageReturnTests(SimpleTestCase):
    def test_open_goods_row_returns_page_not_plain_meta(self):
        src = _SERVER_JS.read_text(encoding="utf-8")
        start = src.index("helpers.openGoodsRow = async")
        end = src.index("\n    };", start)
        body = src[start:end]
        self.assertIn("return active;", body)
        self.assertIn("openGoodsRowMeta", body)
        self.assertNotIn("return {\n        url:", body)
        self.assertIn("waitForLoadState", body)
