"""执行中自动记录有效 UI 元素：从 playwright 成功交互提取并入会话表。"""
from django.test import SimpleTestCase, TestCase


class ExtractPlaywrightInteractedElementsTests(SimpleTestCase):
    def test_extract_fill_click_locator(self):
        from orchestrator_integration.ui_element_session import (
            extract_playwright_interacted_elements,
        )

        cmd = """
        await page.fill('#username', 'a');
        await page.fill('#password', 'b');
        await page.locator('#loginBtn').click();
        await page.locator('.el-tabs__item:has-text("常规品")').first().click();
        await page.locator('button:has-text("搜索")').click();
        console.log(await page.locator('table').count());
        await page.screenshot({path: 'x.png'});
        """
        rows = extract_playwright_interacted_elements(cmd)
        vals = {r["locator_value"] for r in rows}
        self.assertIn("#username", vals)
        self.assertIn("#password", vals)
        self.assertIn("#loginBtn", vals)
        self.assertTrue(any("常规品" in v for v in vals))
        self.assertTrue(any("搜索" in v for v in vals))
        # 只读 count / screenshot 不入
        self.assertFalse(any(v == "table" for v in vals))

    def test_helper_click_and_role(self):
        from orchestrator_integration.ui_element_session import (
            extract_playwright_interacted_elements,
        )

        cmd = """
        await helpers.clickButton(page, "删除");
        await page.getByRole('button', { name: '确认' }).click();
        """
        rows = extract_playwright_interacted_elements(cmd)
        names = {r["name"] for r in rows}
        self.assertIn("删除", names)
        self.assertIn("确认", names)

    def test_extract_var_locator_and_filter_chain(self):
        from orchestrator_integration.ui_element_session import (
            extract_playwright_interacted_elements,
            guess_page_url_from_command,
        )

        cmd = """
        for (const pg of ctx.pages()) { if (/goods-list/.test(pg.url())) list = pg; }
        await list.bringToFront();
        const dlg = list.locator('.el-overlay .el-dialog:visible').filter({ hasText: '多语言翻译' }).last();
        await dlg.locator('button').filter({ hasText: '搜索' }).first().click({ force: true });
        await list.locator('.el-switch').first().click({ force: true });
        await list.locator('.el-select-dropdown__item:visible').filter({ hasText: /法语/ }).first().click();
        """
        rows = extract_playwright_interacted_elements(cmd)
        names = {r["name"] for r in rows}
        vals = {r["locator_value"] for r in rows}
        self.assertIn("搜索", names)
        self.assertTrue(any("el-switch" in v for v in vals))
        self.assertTrue(
            any("法语" in (r.get("name") or "") or "法语" in (r.get("locator_value") or "") for r in rows)
        )
        url = guess_page_url_from_command(
            cmd,
            "https://ps.example/public/custom/aggre/index.html#/goods-preview?id=264373",
        )
        self.assertIn("goods-list", url)
        self.assertNotIn("goods-preview", url)

    def test_absorb_into_session_facts(self):
        from orchestrator_integration.ui_element_session import (
            EFFECTIVE_KEY,
            absorb_playwright_executed_elements,
            list_effective_elements,
        )

        facts = absorb_playwright_executed_elements(
            {},
            command="await page.locator('#loginBtn').click();",
            page_url="https://example.test/login",
            project_id=1,
            tool_succeeded=True,
            persist_db=False,
        )
        self.assertTrue(facts.get(EFFECTIVE_KEY))
        rows = list_effective_elements(facts, page_url="https://example.test/login")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["locator_value"], "#loginBtn")
        self.assertEqual(rows[0]["source"], "agent")
        self.assertEqual((facts.get("exec_ui_element_absorb") or {}).get("remembered"), 1)

    def test_failed_tool_does_not_absorb(self):
        from orchestrator_integration.ui_element_session import (
            EFFECTIVE_KEY,
            absorb_playwright_executed_elements,
        )

        facts = absorb_playwright_executed_elements(
            {},
            command="await page.locator('button.login-button').click();",
            tool_succeeded=False,
            persist_db=False,
        )
        self.assertFalse(facts.get(EFFECTIVE_KEY))


class AbsorbPersistDbTests(TestCase):
    def test_upsert_when_page_url_matches(self):
        from django.contrib.auth.models import User

        from orchestrator_integration.ui_element_session import (
            absorb_playwright_executed_elements,
            list_effective_elements,
        )
        from projects.models import Project
        from ui_automation.models import UiElement, UiModule, UiPage

        user = User.objects.create_user(username="elrec", password="x")
        project = Project.objects.create(name="elrec-p")
        module = UiModule.objects.create(project=project, name="m", creator=user)
        page = UiPage.objects.create(
            project=project,
            module=module,
            name="goods-list",
            url="https://ps-local.example/admin/index.html#/goods-list",
            creator=user,
        )
        facts = absorb_playwright_executed_elements(
            {"project_id": project.id},
            command='await page.locator(\'button:has-text("搜索")\').click();',
            page_url="https://ps-local.example/admin/index.html#/goods-list",
            project_id=project.id,
            tool_succeeded=True,
            persist_db=True,
        )
        rows = list_effective_elements(facts, page_id=page.id)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].get("element_id"))
        el = UiElement.objects.get(pk=rows[0]["element_id"])
        self.assertEqual(el.page_id, page.id)
        self.assertEqual(el.source, "agent")
        self.assertIn("搜索", el.locator_value)
        self.assertEqual(
            (facts.get("exec_ui_element_absorb") or {}).get("persisted"), 1
        )

    def test_auto_create_page_and_persist_to_ui_automation(self):
        """无匹配页面时自动建「Agent执行沉淀」模块+页面，元素进权威库。"""
        from django.contrib.auth.models import User

        from orchestrator_integration.ui_element_session import (
            _AGENT_EXEC_MODULE_NAME,
            absorb_playwright_executed_elements,
        )
        from projects.models import Project
        from ui_automation.models import UiElement, UiModule, UiPage

        User.objects.create_user(username="elrec2", password="x")
        project = Project.objects.create(name="elrec-p2")
        self.assertFalse(UiPage.objects.filter(project=project).exists())
        facts = absorb_playwright_executed_elements(
            {"project_id": project.id},
            command=(
                "await page.goto('https://ps-local.example/admin/#/goods-list');\n"
                "await page.locator('#loginBtn').click();\n"
                "await page.fill('#username', 'a');\n"
            ),
            page_url="",
            project_id=project.id,
            tool_succeeded=True,
            persist_db=True,
        )
        meta = facts.get("exec_ui_element_absorb") or {}
        self.assertTrue(meta.get("page_created"))
        self.assertGreaterEqual(int(meta.get("persisted") or 0), 2)
        page = UiPage.objects.get(pk=meta["page_id"])
        self.assertEqual(page.project_id, project.id)
        self.assertIn("goods-list", page.url)
        self.assertTrue(
            UiModule.objects.filter(
                project=project, name=_AGENT_EXEC_MODULE_NAME
            ).exists()
        )
        els = list(UiElement.objects.filter(page=page, source="agent"))
        self.assertGreaterEqual(len(els), 2)
        vals = {e.locator_value for e in els}
        self.assertIn("#loginBtn", vals)
        self.assertIn("#username", vals)
