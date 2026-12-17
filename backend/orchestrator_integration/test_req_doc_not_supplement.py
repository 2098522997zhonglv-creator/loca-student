"""粘贴整份需求不得因文中「站点/环境」被当成补参强绑执行。"""
from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.turn_context import (
    TURN_NEW,
    TURN_SUPPLEMENT,
    PriorTaskContext,
    classify_turn_relation,
    is_requirement_paste,
    should_preserve_execution,
)


_REQ_PASTE = """dev/preview_langs_0713
test/preview_langs_0713
【需求背景】
商品中心的预览现在无论切换成哪个语言，都显示的是美式英语的属性名称，现在需要修改为按语言展示对应的翻译
【需求描述】
以下预览和导入导出功能所见即所得和常规品都要加
1、商品预览时切换语言后支持展示当前语言的翻译内容
2、在非主语言定制图中，所有的属性组名称、属性项名称、是否翻译、翻译标识都不能编辑
3、导入导出表格中需要新增字段：是否翻译、翻译标识
字段导入逻辑如下所示
1）是否翻译：值必须为是或否，必填
2）翻译标识：非必填
当同步语言站点的时候，属性组名称要和主语言一致
【目标用户】
【使用场景】
【设计目的】
"""


class RequirementPasteRoutingTests(SimpleTestCase):
    def _prior(self):
        return PriorTaskContext(
            task_pk=1,
            public_task_id="e4a9ad46ae33",
            goal="验证商品预览多语言",
            current_stage="run_or_browser",
            status="running",
            stage_plan=[{"stage_id": "run_or_browser"}],
            has_incomplete_execute_ledger=True,
        )

    def test_requirement_paste_detected(self):
        self.assertTrue(is_requirement_paste(_REQ_PASTE))
        self.assertFalse(is_requirement_paste("站点选美站"))
        self.assertFalse(is_requirement_paste("后台用测试环境"))

    def test_requirement_paste_is_new_not_supplement(self):
        prior = self._prior()
        rel = classify_turn_relation(_REQ_PASTE, prior, open_count=1)
        self.assertEqual(rel, TURN_NEW)
        self.assertFalse(should_preserve_execution(prior, rel))

    def test_short_site_supplement_still_works(self):
        prior = self._prior()
        rel = classify_turn_relation("后台用测试环境，站点选美站。", prior, open_count=1)
        self.assertEqual(rel, TURN_SUPPLEMENT)
        self.assertTrue(should_preserve_execution(prior, rel))

    def test_is_not_必填_qa_is_new(self):
        prior = self._prior()
        msg = "商品中心定制编辑中 是否翻译填写为是，翻译标识是不是就变为必填了"
        rel = classify_turn_relation(msg, prior, open_count=1)
        self.assertEqual(rel, TURN_NEW)
        self.assertFalse(should_preserve_execution(prior, rel))
