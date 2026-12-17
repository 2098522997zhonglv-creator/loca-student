"""finalize 入账：CDN 图 URL 不得当本地截图 stat；facts 持久化应可观测。"""
from __future__ import annotations

from django.test import SimpleTestCase


class LedgerFactsSaveStallTests(SimpleTestCase):
    def test_cdn_image_url_not_absorbed_as_local_screenshot(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        blob = (
            "[SCREENSHOT_DIR] E:\\loca_student\\data\\media\\skill_runtime\\"
            "screenshots\\1\\callie-i18n_x\n"
            "INSPECT={\n"
            ' "imgs": [\n'
            '  "https://d3ouql8tmwncoe.cloudfront.net/uploads/20261126/'
            '58795a51bd3dfeb54f9c4646c0bba70e.png"\n'
            " ]\n"
            "}\n"
        )
        out = absorb_discovery_into_facts(
            {"goal": "i18n preview"},
            blob,
            skill_name="playwright-skill",
            command="const info = await pv.evaluate(() => ({ imgs: [] }));",
            stage_id="run_or_browser",
            tool_succeeded=True,
        )
        shots = list(
            (out.get("discovery_evidence") or {}).get("screenshot_paths") or []
        )
        paths = [
            str(s.get("path") or "")
            for s in shots
            if isinstance(s, dict)
        ]
        self.assertTrue(
            any("SCREENSHOT_DIR" in blob and "callie-i18n" in p for p in paths)
            or any("skill_runtime" in p.replace("/", "\\") for p in paths)
            or any(p.endswith("callie-i18n_x") or "screenshots" in p for p in paths),
            msg=f"expected SCREENSHOT_DIR absorbed, got {paths}",
        )
        self.assertFalse(
            any("cloudfront.net" in p or p.startswith("uploads/") for p in paths),
            msg=f"CDN/url fragment must not be screenshot path: {paths}",
        )

    def test_relative_png_still_absorbed(self):
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        out = absorb_discovery_into_facts(
            {},
            "saved fe_home3.png ok\n",
            skill_name="playwright-skill",
            command="await page.screenshot({ path: 'fe_home3.png' })",
            tool_succeeded=True,
        )
        shots = list(
            (out.get("discovery_evidence") or {}).get("screenshot_paths") or []
        )
        paths = [str(s.get("path") or "") for s in shots if isinstance(s, dict)]
        self.assertTrue(any("fe_home3.png" in p for p in paths), msg=paths)
