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
