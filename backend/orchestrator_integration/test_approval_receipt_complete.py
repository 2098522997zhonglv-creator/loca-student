"""第 1 项：审批通过后按实际回执决定是否完成。"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase

from langgraph_integration.models import ChatSession
from orchestrator_integration.action_receipt import (
    apply_action_receipts,
    classify_item_receipt,
    clear_remote_hooks,
    set_remote_hooks,
)
from orchestrator_integration.agent_runtime import task_snapshot
from orchestrator_integration.models import AgentStep, AgentTask, TaskEvent
from orchestrator_integration.write_confirmation import (
    consume_approval,
    execute_approved_pending,
    run_approval_write_flow,
)
from orchestrator_integration.write_confirmation import build_write_confirm_interrupt


class FakeRemote:
    def __init__(self):
        self.records = {}
        self.writes = 0
        self.lookups = 0
        self.calls = {}
        self.script = {}

    def execute(self, cmd, **_kwargs):
        command = str((cmd or {}).get("command") or "")
        self.calls[command] = int(self.calls.get(command) or 0) + 1
        planned = self.script.get(command) or self.script.get("*") or {
            "status": "succeeded",
            "testcase": {"id": 101},
            "message": "保存成功",
        }
        status = ""
        if isinstance(planned, dict):
            status = str(planned.get("status") or "")
        should_write = (
            isinstance(planned, dict)
            and planned.get("write", status in {"succeeded", "success", "unknown", ""})
            and status not in {"skipped", "blocked"}
        )
        if should_write:
            key = command
            if key not in self.records:
                self.writes += 1
                self.records[key] = {
                    "id": f"remote-{self.writes}",
                    "status": "success",
                    "command": command,
                }
        return planned if isinstance(planned, str) else __import__("json").dumps(
            planned, ensure_ascii=False
        )

    def lookup(self, **kwargs):
        self.lookups += 1
        command = str(kwargs.get("command") or "")
        rec = self.records.get(command)
        if not rec:
            return None
        return {
            "status": rec.get("status") or "success",
            "remote_object_id": rec.get("id"),
            "operation_id": rec.get("id"),
            "receipt": rec,
        }


class ApprovalReceiptCompleteTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="ar1", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-ar1", title="ar"
        )
        self.task = AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id="ar10000001",
            goal="写入用例",
            status="running",
            facts={},
        )
        self.remote = FakeRemote()
        set_remote_hooks(lookup=self.remote.lookup, execute=self.remote.execute)

    def tearDown(self):
        clear_remote_hooks()

    def _pending(self, command: str, extra=None):
        body = {"skill_name": "loca-stude", "command": command}
        if extra:
            body.update(extra)
        return body

    def _run(self, pending, source="approval_resume"):
        return run_approval_write_flow(
            pending,
            task=self.task,
            user_id=self.user.id,
            interrupt_id="write_confirm_test",
            source=source,
            executor=lambda cmd: self.remote.execute(cmd),
        )

    def test_classify_does_not_default_failed_receipt_to_success(self):
        item = classify_item_receipt(
            '{"status":"failed","message":"write rejected"}',
            skill_name="loca-stude",
            command="python x.py --action add_testcase --title demo",
        )
        self.assertEqual(item["status"], "failed")

    def test_five_single_item_outcomes(self):
        cases = [
            (
                "success",
                {
                    "status": "succeeded",
                    "message": "保存成功",
                    "testcase": {"id": 11},
                },
                True,
                "completed",
            ),
            (
                "failed",
                {"status": "failed", "message": "write rejected"},
                False,
                "failed",
            ),
            (
                "unknown",
                {"status": "unknown", "message": "timeout"},
                False,
                "blocked",
            ),
            (
                "blocked",
                {
                    "status": "blocked",
                    "error_code": "action_denied",
                    "message": "blocked",
                },
                False,
                "blocked",
            ),
            (
                "skipped",
                {"status": "skipped", "message": "skipped"},
                False,
                "blocked",
            ),
        ]
        for name, payload, can_complete, task_status in cases:
            with self.subTest(name=name):
                self.task.status = "running"
                self.task.facts = {}
                self.task.acceptance = {}
                self.task.final_response = ""
                self.task.save()
                AgentStep.objects.filter(task=self.task).delete()
                TaskEvent.objects.filter(task=self.task).delete()
                cmd = f"python x.py --action add_testcase --title {name}"
                self.remote.script = {cmd: payload, "*": payload}
                if name == "unknown":
                    # 保持未知：本用例验证未知回执不得宣称完成
                    set_remote_hooks(
                        lookup=lambda **_k: None, execute=self.remote.execute
                    )
                else:
                    set_remote_hooks(
                        lookup=self.remote.lookup, execute=self.remote.execute
                    )
                result = self._run(self._pending(cmd))
                transition = result["transition"]
                self.task.refresh_from_db()
                self.assertEqual(bool(transition["can_complete"]), can_complete, name)
                self.assertEqual(self.task.status, task_status, name)
                report = (self.task.facts or {}).get("last_final_report") or ""
                if can_complete:
                    self.assertIn("全部动作均有成功回执", report)
                    self.assertNotIn("不能宣称完成", report)
                else:
                    self.assertIn("不能宣称完成", report)
                    self.assertNotEqual(self.task.status, "completed")
                snap = task_snapshot(self.task)
                latest = (snap.get("events") or [])[-1]
                self.assertEqual(snap["status"], self.task.status)
                self.assertEqual(snap["final_report"], report)
                self.assertEqual(
                    latest.get("status") or latest.get("payload", {}).get("status"),
                    latest.get("status"),
                )
                self.assertEqual(
                    int((self.task.facts or {}).get("delivery_version") or 0),
                    int(snap.get("delivery_version") or 0),
                )

    def test_mixed_batch_keeps_success_and_retries_only_failed(self):
        cmd_ok = "python x.py --action add_testcase --title keep"
        cmd_fail = "python x.py --action add_testcase --title retry"
        self.remote.script = {
            cmd_ok: {
                "status": "succeeded",
                "message": "保存成功",
                "testcase": {"id": 21},
            },
            cmd_fail: {"status": "failed", "message": "first fail"},
        }
        pending = {
            "commands": [
                {"skill_name": "loca-stude", "command": cmd_ok},
                {"skill_name": "loca-stude", "command": cmd_fail},
            ]
        }
        first = self._run(pending)
        self.assertFalse(first["transition"]["can_complete"])
        self.task.refresh_from_db()
        self.assertNotEqual(self.task.status, "completed")
        self.assertEqual(self.remote.calls.get(cmd_ok), 1)
        self.assertEqual(self.remote.calls.get(cmd_fail), 1)

        self.remote.script[cmd_fail] = {
            "status": "succeeded",
            "message": "保存成功",
            "testcase": {"id": 22},
        }
        second = self._run(pending)
        self.assertTrue(second["transition"]["can_complete"])
        kept = [
            item
            for item in second["items"]
            if item.get("command") == cmd_ok
        ]
        self.assertTrue(kept and kept[0].get("kept"))
        self.assertEqual(self.remote.calls.get(cmd_ok), 1)
        self.assertEqual(self.remote.calls.get(cmd_fail), 2)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "completed")

    def test_unknown_duplicate_confirm_writes_remote_at_most_once(self):
        cmd = "python x.py --action add_testcase --title unknown-once"
        self.remote.script = {
            cmd: {
                "status": "unknown",
                "message": "timeout",
                "write": True,
            }
        }
        first = self._run(self._pending(cmd))
        self.assertEqual(self.remote.writes, 1)
        self.assertEqual(self.remote.calls.get(cmd), 1)
        second = self._run(self._pending(cmd))
        self.assertEqual(self.remote.writes, 1)
        self.assertEqual(self.remote.calls.get(cmd), 1)
        self.assertGreaterEqual(self.remote.lookups, 1)
        self.task.refresh_from_db()
        if first["transition"]["can_complete"] or second["transition"]["can_complete"]:
            self.assertEqual(self.task.status, "completed")
        else:
            self.assertNotEqual(self.task.status, "completed")
            self.assertIn("不能宣称完成", self.task.facts.get("last_final_report") or "")

    def test_skip_without_credential_cannot_complete(self):
        cmd = "python x.py --action add_testcase --title skip-none"
        self.remote.script = {cmd: {"status": "skipped", "write": False}}
        result = self._run(self._pending(cmd))
        self.assertFalse(result["transition"]["can_complete"])
        self.task.refresh_from_db()
        self.assertNotEqual(self.task.status, "completed")
        self.assertIn("不能宣称完成", self.task.facts.get("last_final_report") or "")

    def test_skip_with_matching_success_credential_can_reuse(self):
        cmd = "python x.py --action add_testcase --title skip-cred"
        pending = self._pending(cmd)
        self.remote.script = {
            cmd: {
                "status": "succeeded",
                "message": "保存成功",
                "testcase": {"id": 33},
            }
        }
        first = self._run(pending)
        self.assertTrue(first["ok"])
        self.task.status = "running"
        self.task.save(update_fields=["status"])
        self.remote.script = {cmd: {"status": "skipped", "write": False}}
        second = execute_approved_pending(
            pending,
            user_id=self.user.id,
            task=self.task,
            executor=lambda c: self.remote.execute(c),
        )
        self.assertTrue(second["ok"])
        self.assertEqual(second["items"][0]["status"], "success")

    def test_refresh_snapshot_matches_latest_event_and_report(self):
        cmd = "python x.py --action add_testcase --title refresh"
        self.remote.script = {
            cmd: {"status": "failed", "message": "nope"}
        }
        self._run(self._pending(cmd))
        self.task.refresh_from_db()
        snap = task_snapshot(self.task)
        latest = TaskEvent.objects.filter(task=self.task).order_by("-sequence").first()
        self.assertIsNotNone(latest)
        self.assertEqual(snap["status"], self.task.status)
        self.assertEqual(snap["final_report"], self.task.facts.get("last_final_report"))
        self.assertEqual(snap["final_report"], self.task.final_response)
        self.assertEqual(latest.event_type, "task_failed")
        self.assertEqual(latest.status, self.task.status)

    def test_same_transition_used_by_first_execute_and_auto_resume(self):
        item = classify_item_receipt(
            '{"status":"succeeded","message":"保存成功","testcase":{"id":44}}',
            skill_name="loca-stude",
            command="python x.py --action add_testcase --title first",
        )
        first = apply_action_receipts(
            self.task,
            [item],
            source="first_execute",
            finalize=False,
            persist_steps=True,
        )
        self.assertTrue(first["ok"])
        self.task.refresh_from_db()
        v1 = int(self.task.facts.get("delivery_version") or 0)
        auto = apply_action_receipts(
            self.task,
            [item],
            source="auto_resume",
            finalize=False,
            persist_steps=True,
        )
        self.task.refresh_from_db()
        self.assertGreater(int(self.task.facts.get("delivery_version") or 0), v1)
        self.assertEqual(auto["source"], "auto_resume")
        self.assertEqual(
            (self.task.facts.get("last_receipt_source") or ""),
            "auto_resume",
        )

    def test_approval_records_consent_only(self):
        pending = self._pending("python x.py --action add_testcase --title consent")
        interrupt = build_write_confirm_interrupt(
            session_id="sess-ar1",
            thread_id="th-ar1",
            tool_name="execute_skill_script",
            confirmation={"status": "needs_confirmation", "pending": pending},
        )
        consumed = consume_approval(
            interrupt["interrupt_id"],
            user_id=self.user.id,
            decision="approve",
            session_id="sess-ar1",
        )
        self.assertTrue(consumed["ok"])
        args = consumed.get("action_args") or {}
        self.assertTrue(args.get("approval_records_consent_only"))
        self.assertEqual(len(args.get("agreed_actions") or []), 1)
        self.task.refresh_from_db()
        self.assertNotEqual(self.task.status, "completed")
