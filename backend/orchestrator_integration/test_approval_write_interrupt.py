"""P0-4：审批写入中断后先核对，再决定是否重发。"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from langgraph_integration.models import ChatSession
from orchestrator_integration.action_receipt import (
    apply_action_receipts,
    build_item_idempotency_key,
    clear_remote_hooks,
    set_remote_hooks,
)
from orchestrator_integration.models import AgentTask, ApprovalRequest
from orchestrator_integration.write_confirmation import (
    consume_approval,
    execute_approved_pending,
    persist_dispatch_intent,
)


WRITE_CMD = "python loca_stude_tools.py --action add_testcase --name interrupt-a"


class CrashRemote:
    def __init__(self):
        self.records = {}
        self.writes = 0
        self.lookups = 0
        self.keys = []
        self.crash_after_write = False
        self.crash_before_write = False

    def execute(self, cmd, **_kwargs):
        command = str((cmd or {}).get("command") or "")
        key = str((cmd or {}).get("idempotency_key") or "")
        op_id = str((cmd or {}).get("operation_id") or "")
        self.keys.append(key)
        if self.crash_before_write:
            self.crash_before_write = False
            raise RuntimeError("crash_before_write")
        if command not in self.records:
            self.writes += 1
            self.records[command] = {
                "id": f"remote-{self.writes}",
                "status": "success",
                "command": command,
                "idempotency_key": key,
                "operation_id": op_id,
            }
        if self.crash_after_write:
            self.crash_after_write = False
            raise RuntimeError("crash_after_write")
        rec = self.records[command]
        return json.dumps(
            {
                "status": "succeeded",
                "message": "保存成功",
                "testcase": {"id": rec["id"]},
                "remote_object_id": rec["id"],
                "operation_id": rec["operation_id"],
                "idempotency_key": rec["idempotency_key"],
            },
            ensure_ascii=False,
        )

    def lookup(self, **kwargs):
        self.lookups += 1
        command = str(kwargs.get("command") or "")
        rec = self.records.get(command)
        if rec is None:
            key = str(kwargs.get("idempotency_key") or "")
            rec = next(
                (
                    row
                    for row in self.records.values()
                    if key and row.get("idempotency_key") == key
                ),
                None,
            )
        if rec is None:
            op_id = str(kwargs.get("operation_id") or "")
            rec = next(
                (
                    row
                    for row in self.records.values()
                    if op_id and row.get("operation_id") == op_id
                ),
                None,
            )
        if not rec:
            return None
        return {
            "status": rec.get("status") or "success",
            "remote_object_id": rec.get("id"),
            "operation_id": rec.get("operation_id") or rec.get("id"),
            "receipt": rec,
        }


class ApprovalWriteInterruptTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="awi", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-awi", title="awi"
        )
        self.remote = CrashRemote()
        set_remote_hooks(lookup=self.remote.lookup, execute=self.remote.execute)

    def tearDown(self):
        clear_remote_hooks()

    def _task(self, public_id="awi0000001", **extra):
        payload = {
            "session": self.chat,
            "user": self.user,
            "public_task_id": public_id,
            "goal": "写入用例",
            "status": "running",
            "facts": {},
        }
        payload.update(extra)
        return AgentTask.objects.create(**payload)

    def _run(self, task):
        return execute_approved_pending(
            {"skill_name": "loca-stude", "command": WRITE_CMD},
            user_id=self.user.id,
            task=task,
            executor=lambda cmd: self.remote.execute(cmd),
        )

    def test_persist_intent_before_dispatch_includes_key_and_digest(self):
        task = self._task("awiintent1")
        seen = {}
        states = []
        original = persist_dispatch_intent

        def tracking_persist(task_obj, item):
            states.append(str(item.get("dispatch_state") or ""))
            return original(task_obj, item)

        def executor(cmd):
            task.refresh_from_db()
            seen["ledger"] = (task.facts or {}).get("action_receipts") or {}
            seen["key"] = cmd.get("idempotency_key")
            return self.remote.execute(cmd)

        with patch(
            "orchestrator_integration.write_confirmation.persist_dispatch_intent",
            side_effect=tracking_persist,
        ):
            execute_approved_pending(
                {"skill_name": "loca-stude", "command": WRITE_CMD},
                user_id=self.user.id,
                task=task,
                executor=executor,
            )
        self.assertTrue(seen.get("key"))
        self.assertEqual(states[0], "pending_dispatch")
        self.assertEqual(states[1], "dispatched")
        item = next(iter((seen.get("ledger") or {}).values()))
        self.assertEqual(item.get("dispatch_state"), "dispatched")
        self.assertTrue(item.get("operation_id"))
        self.assertTrue(item.get("input_digest"))
        self.assertEqual(item.get("idempotency_key"), seen.get("key"))

    def test_crash_after_remote_write_does_not_rewrite(self):
        task = self._task("awicrash01")
        self.remote.crash_after_write = True
        first = self._run(task)
        self.assertEqual(self.remote.writes, 1)
        self.assertTrue(all(self.remote.keys))
        self.assertIn(
            (first.get("items") or [{}])[0].get("status"),
            {"success", "unknown"},
        )
        task.refresh_from_db()
        second = self._run(task)
        self.assertEqual(self.remote.writes, 1)
        self.assertEqual(len(self.remote.keys), 1)
        self.assertEqual((second.get("items") or [{}])[0].get("status"), "success")
        self.assertGreaterEqual(self.remote.lookups, 1)

    def test_intent_recorded_before_send_can_dispatch_once(self):
        task = self._task("awibefore1")
        key = build_item_idempotency_key(
            task, skill_name="loca-stude", command=WRITE_CMD
        )
        persist_dispatch_intent(
            task,
            {
                "status": "unknown",
                "dispatch_state": "pending_dispatch",
                "operation_id": "op-before-send",
                "input_digest": "digest-before",
                "idempotency_key": key,
                "skill_name": "loca-stude",
                "command": WRITE_CMD,
            },
        )
        result = self._run(task)
        self.assertEqual(self.remote.writes, 1)
        self.assertTrue(result.get("ok"))
        self.assertEqual(self.remote.keys, [key])

    def test_crash_after_send_without_remote_record_stays_unknown(self):
        task = self._task("awiaftersd")
        self.remote.crash_before_write = True
        first = self._run(task)
        self.assertEqual(self.remote.writes, 0)
        self.assertEqual((first.get("items") or [{}])[0].get("status"), "unknown")
        second = self._run(task)
        self.assertEqual(self.remote.writes, 0)
        self.assertEqual((second.get("items") or [{}])[0].get("status"), "unknown")

    def test_unverifiable_unknown_stays_unknown(self):
        task = self._task("awiunkn001")
        key = build_item_idempotency_key(
            task, skill_name="loca-stude", command=WRITE_CMD
        )
        persist_dispatch_intent(
            task,
            {
                "status": "unknown",
                "dispatch_state": "dispatched",
                "operation_id": "op-missing",
                "idempotency_key": key,
                "skill_name": "loca-stude",
                "command": WRITE_CMD,
            },
        )
        set_remote_hooks(lookup=lambda **_k: None, execute=self.remote.execute)
        result = self._run(task)
        self.assertEqual(self.remote.writes, 0)
        self.assertEqual((result.get("items") or [{}])[0].get("status"), "unknown")

    def test_persist_failure_does_not_dispatch(self):
        task = self._task("awipersist")
        with patch(
            "orchestrator_integration.write_confirmation.persist_dispatch_intent",
            return_value=False,
        ):
            result = self._run(task)
        self.assertEqual(self.remote.writes, 0)
        self.assertEqual(
            (result.get("items") or [{}])[0].get("dispatch_state"),
            "not_dispatched",
        )

    def test_empty_idempotency_key_is_not_persisted(self):
        task = self._task("awinokey01")
        self.assertFalse(
            persist_dispatch_intent(
                task,
                {
                    "status": "unknown",
                    "dispatch_state": "pending_dispatch",
                    "idempotency_key": "",
                    "command": WRITE_CMD,
                },
            )
        )

    def test_readback_required_does_not_complete_on_write_only(self):
        task = self._task(
            "awireadbk1",
            goal="按授权保存并回读",
            facts={
                "task_plan": {
                    "nodes": [
                        {
                            "stage_id": "persist",
                            "acceptance": "实体 ID 回读成功",
                        }
                    ]
                }
            },
        )
        result = self._run(task)
        self.assertTrue(result.get("ok"))
        transition = apply_action_receipts(
            task,
            result.get("items") or [],
            source="approval_resume",
            finalize=True,
            persist_steps=True,
        )
        task.refresh_from_db()
        self.assertNotEqual(task.status, "completed")
        self.assertEqual(
            (task.acceptance or {}).get("root_cause"), "readback_required"
        )
        self.assertFalse(transition.get("can_complete") and task.status == "completed")

    def test_approval_states_remain_distinct(self):
        task = self._task("awiapprove")
        pending = ApprovalRequest.objects.create(
            interrupt_id="write_confirm_pending",
            task=task,
            user=self.user,
            action_name="add_testcase",
            action_args={"pending": {"skill_name": "loca-stude", "command": WRITE_CMD}},
            status="pending",
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        expired = ApprovalRequest.objects.create(
            interrupt_id="write_confirm_expired",
            task=task,
            user=self.user,
            action_name="add_testcase",
            action_args={"pending": {"skill_name": "loca-stude", "command": WRITE_CMD}},
            status="pending",
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        consumed = consume_approval(
            pending.interrupt_id, user_id=self.user.id, decision="approve"
        )
        self.assertTrue(consumed.get("ok"))
        again = consume_approval(
            pending.interrupt_id, user_id=self.user.id, decision="approve"
        )
        self.assertEqual(again.get("error_code"), "approval_consumed")
        expired_out = consume_approval(
            expired.interrupt_id, user_id=self.user.id, decision="approve"
        )
        self.assertEqual(expired_out.get("error_code"), "approval_expired")
        rejected = ApprovalRequest.objects.create(
            interrupt_id="write_confirm_reject",
            task=task,
            user=self.user,
            action_name="add_testcase",
            action_args={"pending": {"skill_name": "loca-stude", "command": WRITE_CMD}},
            status="pending",
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        rejected_out = consume_approval(
            rejected.interrupt_id, user_id=self.user.id, decision="reject"
        )
        self.assertTrue(rejected_out.get("ok"))
        rejected_again = consume_approval(
            rejected.interrupt_id, user_id=self.user.id, decision="approve"
        )
        self.assertEqual(rejected_again.get("error_code"), "approval_rejected")
