"""相对路径 page.screenshot 须改写到 SCREENSHOT_DIR（日志 exists=False 根因）。"""
from pathlib import Path

from django.test import SimpleTestCase


class ScreenshotRelpathScreenDirTests(SimpleTestCase):
    def test_persistent_server_rewrites_relative_screenshot_path(self):
        src = Path(__file__).resolve().parent / (
            "builtin_tools/playwright_persistent_server.js"
        )
        text = src.read_text(encoding="utf-8")
        self.assertIn("function capScreenshotPath", text)
        self.assertIn("SCREENSHOT_DIR", text)
        self.assertIn("__shotPathCapped", text)
        self.assertIn("rewrote relative", text)
        # 新页与执行前均挂载
        self.assertIn("capScreenshotPath(page)", text)
        self.assertIn("capScreenshotPath(pg)", text)
        # 验证码裁剪走 locator.screenshot，不能只改写 page.screenshot
        self.assertIn("function capPageLocators", text)
        self.assertIn("function capLocatorTree", text)
        self.assertIn("capPageLocators(page)", text)
        self.assertIn("capPageLocators(pg)", text)

    def test_element_absorb_log_skips_stale_meta(self):
        """本轮无交互元素时不得再打「元素入库 remembered=… goods-list」粘滞日志。"""
        src = Path(__file__).resolve().parent / "builtin_tools/skill_tools.py"
        text = src.read_text(encoding="utf-8")
        self.assertIn("勿复读上轮 goods-list 粘滞 meta", text)
        self.assertIn("_before_at", text)
        self.assertIn('_abs_meta.get("at") != _before_at', text)
