"""第 3 项：覆盖「请求发出、结果未写回」的时间窗口。"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.db.utils import OperationalError
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from langgraph_integration.models import ChatSession
from orchestrator_integration.action_receipt import clear_remote_hooks, set_remote_hooks
from orchestrator_integration.models import AgentStep, AgentTask
from orchestrator_integration.result_evidence_delivery import (
    _discovery_claim_from_facts,
)
from orchestrator_integration.resume_execution import (
    recover_unresolved_writes,
    resume_preflight_v2,
)
from orchestrator_integration.runtime.lease_service import try_claim_execution
from orchestrator_integration.runtime_progress import finish_call, start_call
from orchestrator_integration.task_state_closure import reconcile_stale_running_tasks


WRITE_CMD = "python x.py --action add_testcase --title window-a"
WRITE_ARGS = {"skill_name": "loca-stude", "command": WRITE_CMD}


class IsolatedRemote:
    def __init__(self):
        self.records = {}
        self.writes = 0
        self.lookups = 0
        self.calls = {}
        self.fail_next = False

    def execute(self, cmd, **_kwargs):
        command = str((cmd or {}).get("command") or cmd or "")
        self.calls[command] = int(self.calls.get(command) or 0) + 1
        if self.fail_next:
            self.fail_next = False
            return {"status": "failed", "message": "write rejected", "write": False}
        if command not in self.records:
            self.writes += 1
            self.records[command] = {
                "id": f"remote-{self.writes}",
                "status": "success",
                "command": command,
            }
        rec = self.records[command]
        return {
            "status": "succeeded",
            "message": "保存成功",
            "testcase": {"id": rec["id"]},
            "remote_object_id": rec["id"],
        }

    def lookup(self, **kwargs):
        self.lookups += 1
        command = str(kwargs.get("command") or "")
        rec = self.records.get(command)
        if rec is None:
            remote_id = str(kwargs.get("remote_object_id") or "")
            rec = next(
                (row for row in self.records.values() if row.get("id") == remote_id),
                None,
            )
        if rec is None:
            op_id = str(kwargs.get("operation_id") or "")
            rec = next(
                (
                    row
                    for row in self.records.values()
                    if row.get("operation_id") == op_id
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


class UnknownWriteRecoveryTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="uw3", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-uw3", title="uw"
        )
        self.remote = IsolatedRemote()
        set_remote_hooks(lookup=self.remote.lookup, execute=self.remote.execute)

    def tearDown(self):
        clear_remote_hooks()

    def _task(self, public_id="uw30000001"):
        return AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id=public_id,
            goal="写入用例",
            status="running",
            current_stage="run_or_browser",
            lease_owner="worker-a",
            lease_expires_at=timezone.now() + timedelta(minutes=10),
            facts={},
        )

    def _stale(self, task):
        AgentTask.objects.filter(pk=task.pk).update(
            updated_at=timezone.now() - timedelta(minutes=20),
            lease_expires_at=timezone.now() - timedelta(minutes=1),
            status="running",
        )
        task.refresh_from_db()

    def test_ids_distinguish_call_attempt_from_business_operation(self):
        task = self._task("uw3ids0001")
        start_call(task.pk, "call-attempt-1", "execute_skill_script", WRITE_ARGS)
        step = AgentStep.objects.get(task=task, step_id="call-attempt-1")
        self.assertEqual(step.step_id, "call-attempt-1")
        self.assertNotEqual(step.operation_id, "call-attempt-1")
        self.assertTrue(step.operation_id)
        evidence = step.evidence or {}
        self.assertEqual(evidence.get("tool_call_id"), "call-attempt-1")
        self.assertEqual(evidence.get("process_instance_id"), task.public_task_id)
        self.assertEqual(evidence.get("operation_id"), step.operation_id)
        self.assertEqual(evidence.get("target"), "run_or_browser")

    def test_reclaim_marks_inflight_write_unknown_and_keeps_operation_id(self):
        task = self._task("uw3reclaim1")
        start_call(task.pk, "call-A", "execute_skill_script", WRITE_ARGS)
        step = AgentStep.objects.get(task=task, step_id="call-A")
        original_op = step.operation_id
        self.remote.execute(WRITE_ARGS)
        self._stale(task)
        result = reconcile_stale_running_tasks(older_than_seconds=60)
        task.refresh_from_db()
        step.refresh_from_db()
        self.assertGreaterEqual(result.get("count") or 0, 1)
        self.assertEqual(task.status, "blocked")
        self.assertEqual(step.status, "unknown")
        self.assertEqual(step.operation_id, original_op)
        pre = resume_preflight_v2(task)
        self.assertTrue(pre.get("must_reconcile"))
        self.assertTrue((task.facts or {}).get("write_verification_entry"))
        claim = try_claim_execution(task, "worker-b")
        self.assertTrue(claim.get("acquired"))
        replay = start_call(task.pk, "call-B", "execute_skill_script", WRITE_ARGS)
        self.assertTrue((replay.get("replay") or {}).get("must_reconcile"))
        self.assertEqual(
            AgentStep.objects.filter(task=task, tool_name="execute_skill_script").count(),
            1,
        )

    def test_list_and_detail_reads_are_recorded_separately(self):
        facts = {
            "discovery_evidence": {
                "list_case_ids": [1, 2, 3],
                "list_operation_id": "list-op-1",
                "list_query_ok": True,
                "detail_operation_ids": ["detail-op-9"],
                "detail_reads": [{"case_id": 1, "operation_id": "detail-op-9"}],
            }
        }
        list_claim = _discovery_claim_from_facts(facts, stage_id="query_case_list")
        detail_claim = _discovery_claim_from_facts(facts, stage_id="query_case_detail")
        self.assertEqual(list_claim.get("operation_id"), "list-op-1")
        self.assertEqual(detail_claim.get("operation_id"), "detail-op-9")
        self.assertNotEqual(
            list_claim.get("operation_id"), detail_claim.get("operation_id")
        )
        only_list = {
            "discovery_evidence": {
                "list_case_ids": [1, 2, 3],
                "list_operation_id": "list-op-1",
                "list_query_ok": True,
            }
        }
        self.assertIsNone(
            _discovery_claim_from_facts(only_list, stage_id="query_case_detail")
        )

    def test_unverified_write_stays_blocked_with_verification_entry(self):
        task = self._task("uw3block01")
        start_call(task.pk, "call-A", "execute_skill_script", WRITE_ARGS)
        self.remote.execute(WRITE_ARGS)
        set_remote_hooks(lookup=lambda **_k: None, execute=self.remote.execute)
        self._stale(task)
        reconcile_stale_running_tasks(older_than_seconds=60)
        claim = try_claim_execution(task, "worker-b")
        self.assertTrue(claim.get("acquired"))
        recovery = recover_unresolved_writes(task, lease_owner="worker-b")
        task.refresh_from_db()
        self.assertTrue(recovery.get("still_unknown"))
        self.assertEqual(task.status, "blocked")
        entry = (task.facts or {}).get("write_verification_entry") or {}
        self.assertEqual(entry.get("cta"), "reconcile_write")
        self.assertTrue(entry.get("operation_id") or entry.get("idempotency_key"))
        self.assertEqual(self.remote.writes, 1)

    def test_confirmed_failure_can_retry_with_same_operation_id(self):
        task = self._task("uw3fail001")
        start_call(task.pk, "call-fail-1", "execute_skill_script", WRITE_ARGS)
        step = AgentStep.objects.get(task=task, step_id="call-fail-1")
        original_op = step.operation_id
        self.remote.fail_next = True
        result = self.remote.execute(WRITE_ARGS)
        finish_call(
            task.pk,
            "call-fail-1",
            "execute_skill_script",
            WRITE_ARGS,
            {
                "status": "failed",
                "operation_id": original_op,
                "summary": "write rejected",
            },
            12,
        )
        step.refresh_from_db()
        self.assertEqual(step.status, "failed")
        self.assertEqual(self.remote.writes, 0)
        retry = start_call(task.pk, "call-fail-2", "execute_skill_script", WRITE_ARGS)
        self.assertFalse(retry.get("replay"))
        retried = AgentStep.objects.get(task=task, step_id="call-fail-2")
        self.assertEqual(retried.operation_id, original_op)
        self.assertNotEqual(retried.step_id, "call-fail-1")
        ok = self.remote.execute(WRITE_ARGS)
        finish_call(
            task.pk,
            "call-fail-2",
            "execute_skill_script",
            WRITE_ARGS,
            {
                "status": "succeeded",
                "operation_id": original_op,
                "summary": "保存成功",
                "remote_object_id": (ok or {}).get("remote_object_id"),
            },
            10,
        )
        retried.refresh_from_db()
        self.assertEqual(retried.status, "succeeded")
        self.assertEqual(self.remote.writes, 1)
        self.assertEqual(result.get("status"), "failed")

    def test_confirmed_write_leaves_only_remaining_checkpoints(self):
        task = self._task("uw3remain1")
        task.facts = {
            "task_plan": {
                "nodes": [
                    {"node_id": "run_or_browser"},
                    {"node_id": "query_case_detail"},
                ]
            },
            "checkpoint_evidence": {
                "run_or_browser": {"status": "pending"},
                "query_case_detail": {"status": "pending"},
            },
        }
        task.save(update_fields=["facts"])
        start_call(task.pk, "call-A", "execute_skill_script", WRITE_ARGS)
        step = AgentStep.objects.get(task=task, step_id="call-A")
        self.remote.execute(WRITE_ARGS)
        self.remote.records[WRITE_CMD]["operation_id"] = step.operation_id
        self._stale(task)
        reconcile_stale_running_tasks(older_than_seconds=60)
        claim = try_claim_execution(task, "worker-b")
        self.assertTrue(claim.get("acquired"))
        recovery = recover_unresolved_writes(task, lease_owner="worker-b")
        task.refresh_from_db()
        self.assertFalse(recovery.get("still_unknown"))
        self.assertEqual(self.remote.writes, 1)
        self.assertEqual(recovery.get("remaining_checkpoints"), ["query_case_detail"])
        evidence = (task.facts or {}).get("checkpoint_evidence") or {}
        self.assertEqual((evidence.get("run_or_browser") or {}).get("status"), "passed")
        self.assertNotEqual(
            (evidence.get("query_case_detail") or {}).get("status"), "passed"
        )


class UnknownWriteRestartContinueTests(TransactionTestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="uw3c", password="x")
        self.chat = ChatSession.objects.create(
            user=self.user, session_id="sess-uw3c", title="uwc"
        )
        self.remote = IsolatedRemote()
        set_remote_hooks(lookup=self.remote.lookup, execute=self.remote.execute)

    def tearDown(self):
        clear_remote_hooks()

    def _continue(self, task_id, owner):
        last_error = None
        for _ in range(12):
            close_old_connections()
            try:
                task = AgentTask.objects.get(pk=task_id)
                claim = try_claim_execution(task, owner)
                if not claim.get("acquired"):
                    if claim.get("error_code") == "version_conflict":
                        continue
                    return {
                        "owner": owner,
                        "claim": claim,
                        "writes_attempted": False,
                    }
                task.refresh_from_db()
                recovery = recover_unresolved_writes(task, lease_owner=owner)
                task.refresh_from_db()
                writes_attempted = False
                if not recovery.get("still_unknown"):
                    started = start_call(
                        task.pk,
                        f"call-{owner}",
                        "execute_skill_script",
                        WRITE_ARGS,
                    )
                    replay = started.get("replay") or {}
                    if not replay and not started.get("reject"):
                        writes_attempted = True
                        payload = self.remote.execute(WRITE_ARGS)
                        finish_call(
                            task.pk,
                            f"call-{owner}",
                            "execute_skill_script",
                            WRITE_ARGS,
                            {
                                "status": payload.get("status") or "succeeded",
                                "summary": payload.get("message") or "",
                                "remote_object_id": payload.get("remote_object_id")
                                or "",
                            },
                            8,
                        )
                return {
                    "owner": owner,
                    "claim": claim,
                    "recovery": recovery,
                    "writes_attempted": writes_attempted,
                }
            except OperationalError as exc:
                last_error = exc
                close_old_connections()
                time.sleep(0.05)
        raise last_error

    def test_restart_and_concurrent_continue_does_not_rewrite_success(self):
        task = AgentTask.objects.create(
            session=self.chat,
            user=self.user,
            public_task_id="uw3conc001",
            goal="写入用例",
            status="running",
            current_stage="run_or_browser",
            lease_owner="worker-a",
            lease_expires_at=timezone.now() + timedelta(minutes=10),
            facts={},
        )
        start_call(task.pk, "call-A", "execute_skill_script", WRITE_ARGS)
        step = AgentStep.objects.get(task=task, step_id="call-A")
        original_op = step.operation_id
        payload = self.remote.execute(WRITE_ARGS)
        self.remote.records[WRITE_CMD]["operation_id"] = original_op
        self.assertEqual(self.remote.writes, 1)
        # 远端已写入，连接在结果写回前断开
        AgentTask.objects.filter(pk=task.pk).update(
            updated_at=timezone.now() - timedelta(minutes=20),
            lease_expires_at=timezone.now() - timedelta(minutes=1),
            status="running",
        )
        reconcile_stale_running_tasks(older_than_seconds=60)
        task.refresh_from_db()
        step.refresh_from_db()
        self.assertEqual(step.status, "unknown")
        self.assertEqual(step.operation_id, original_op)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(self._continue, task.pk, "worker-b"),
                pool.submit(self._continue, task.pk, "worker-c"),
            ]
            results = [f.result() for f in futures]

        acquired = [r for r in results if (r.get("claim") or {}).get("acquired")]
        held = [
            r
            for r in results
            if (r.get("claim") or {}).get("error_code") == "lease_held"
        ]
        self.assertEqual(len(acquired), 1, results)
        self.assertEqual(len(held), 1, results)
        self.assertFalse(acquired[0].get("writes_attempted"))
        self.assertEqual(self.remote.writes, 1)
        self.assertGreaterEqual(self.remote.lookups, 1)
        self.assertEqual(self.remote.calls.get(WRITE_CMD), 1)

        task.refresh_from_db()
        steps = list(AgentStep.objects.filter(task=task).order_by("step_number"))
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].status, "succeeded")
        self.assertEqual(steps[0].operation_id, original_op)
        ledger = (task.facts or {}).get("action_receipts") or {}
        self.assertTrue(ledger)
        success_items = [
            item
            for item in ledger.values()
            if isinstance(item, dict) and item.get("status") == "success"
        ]
        self.assertTrue(success_items)
        self.assertEqual(success_items[0].get("operation_id"), original_op)
        self.assertTrue(
            success_items[0].get("remote_object_id")
            or success_items[0].get("credential_ok")
        )
        self.assertEqual(payload.get("remote_object_id"), "remote-1")
