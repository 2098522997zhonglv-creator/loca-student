"""预检路径不得引用未定义 ctx（否则整段 preflight 被 except 跳过）。"""

from __future__ import annotations

import ast
from pathlib import Path

from django.test import SimpleTestCase


class PreflightCtxFixTests(SimpleTestCase):
    def test_execute_skill_preflight_uses_underscore_ctx(self):
        path = (
            Path(__file__).resolve().parent
            / "builtin_tools"
            / "skill_tools.py"
        )
        src = path.read_text(encoding="utf-8")
        # 定位预检调用段：preflight_stage_capabilities 附近不得出现裸名 ctx
        marker = "preflight_stage_capabilities("
        idx = src.find(marker)
        self.assertGreater(idx, 0)
        window = src[idx : idx + 1800]
        # 允许 _ctx；禁止 getattr(ctx, ...) / ctx.current_stage
        self.assertNotIn("getattr(ctx,", window)
        self.assertIn("getattr(_ctx,", window)
        self.assertIn("preflight_stage_capabilities", window)

    def test_closed_database_treated_as_retryable_marker(self):
        path = Path(__file__).resolve().parent / "agent_runtime.py"
        src = path.read_text(encoding="utf-8")
        self.assertIn("closed database", src)
        self.assertIn("ensure_connection", src)
