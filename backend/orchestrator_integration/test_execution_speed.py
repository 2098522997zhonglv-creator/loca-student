"""Failure semantics and plan reuse for continuous browser execution."""
import json
from django.test import SimpleTestCase
from .browser_test_runtime import contract_for_goal, form_execution_hint, observe
from .tool_result import classify_skill_output
from .test_platform_progress import GOAL

class ExecutionSpeedTests(SimpleTestCase):
    def test_runtime_failure_after_large_dom_is_not_reported_as_success(self):
        raw = '\n'.join(json.dumps({'dom':i}) for i in range(120))
        raw += '\n' + json.dumps({'runtime_execution':{'status':'failed','error':'Identifier state'}})
        result = classify_skill_output(text=raw,skill_name='playwright-skill',exit_code=0)
        self.assertEqual(result.status,'failed')
        self.assertEqual(result.error_code,'browser_script_error')
        self.assertEqual(result.data['execution_status'],'failed')

    def test_form_plan_preserves_native_empty_assertion_even_without_click_in_wrapper(self):
        state = observe(contract_for_goal(GOAL),tool_name='execute_skill_script',result={'operation_id':'actual-op','data':{
            'browser_plan':{'action':'run_form_test','status':'completed','empty_check':{'passed':False,'errors':['POST 400']}}}})
        self.assertFalse(state['empty_check']['passed'])
        self.assertEqual(state['empty_check']['operation_id'],'actual-op')

    def test_current_dom_binding_drives_remaining_rows_only(self):
        state = contract_for_goal(GOAL)
        state['form_plan']={'status':'ready','bindings':{'text':'#current-dom'}}
        state['rows']['row-1']={'result':'failed','retryable':False}
        hint = form_execution_hint(state)
        self.assertIn('run_form_test',hint)
        self.assertIn('current_dom',hint)
        self.assertNotIn('#current-dom',hint)
        self.assertIn('E2E_BETA',hint)
        self.assertNotIn('E2E_ALPHA',hint)

    def test_unknown_widget_returns_to_model_without_restarting_inspection(self):
        state = contract_for_goal(GOAL)
        state['form_plan']={'status':'needs_binding','message':'unknown widget'}
        hint = form_execution_hint(state)
        self.assertIn('修复当前节点',hint)
        self.assertNotIn('inspect_form',hint)

    def test_login_page_inspect_does_not_crash_or_overwrite_form_state(self):
        from .browser_test_runtime import directive
        from .execution_loop_control import remember_inspect_form_result

        partial = {"form_plan": {"status": "needs_binding", "page_kind": "login"}}
        self.assertEqual(form_execution_hint(partial), "")
        self.assertEqual(directive(partial), "")
        state = contract_for_goal(GOAL)
        seen = observe(
            state,
            tool_name="execute_skill_script",
            result={
                "operation_id": "op",
                "data": {
                    "browser_plan": {
                        "action": "inspect_form",
                        "status": "needs_binding",
                        "page_kind": "login",
                        "message": "当前为登录页/列表页，请先完成登录",
                    }
                },
            },
        )
        self.assertNotIn("form_plan", seen)
        self.assertEqual(seen["expected_rows"], state["expected_rows"])

        class _Task:
            pk = None
            facts = {"browser_test": {"target_url": "https://shop.example/item"}}

            def save(self, update_fields=None):
                return None

        task = _Task()
        remember_inspect_form_result(
            task,
            {"action": "inspect_form", "url": "http://admin.example/#/login"},
            {
                "browser_plan": {
                    "page_kind": "login",
                    "status": "needs_binding",
                    "message": "当前为登录页/列表页",
                }
            },
        )
        self.assertEqual(
            task.facts["browser_test"],
            {"target_url": "https://shop.example/item"},
        )

    def test_unbound_values_keep_existing_execution_path(self):
        self.assertEqual(form_execution_hint(contract_for_goal(GOAL.replace('数量各1',''))),'')

    def test_positive_report_keeps_each_row_identifier_without_merchant_failure_label(self):
        from .browser_test_runtime import report
        state=contract_for_goal(GOAL)
        state.update(empty_check={"passed":True},cart_readback={"http_status":200,"cart_count":2})
        state["rows"]={r["key"]:{"result":"passed","operation_id":"batch-op","identifiers":{"cart_item_id":"item-"+r["key"]}} for r in state["expected_rows"]}
        text=report(state)
        self.assertIn("item-row-1",text)
        self.assertIn("item-row-2",text)
        self.assertNotIn("商城错误",text)
