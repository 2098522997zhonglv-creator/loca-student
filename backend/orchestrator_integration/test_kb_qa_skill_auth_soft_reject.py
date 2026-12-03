"""kb_qa + knowledge hits: optional Skill 拒权不得覆盖问答终答。"""

from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.test import TestCase


class KbQaSkillAuthSoftRejectTests(TestCase):
    RESULTS = []

    @classmethod
    def tearDownClass(cls):
        print("\n===== KB QA Skill Auth Soft Reject =====")
        for row in cls.RESULTS:
            print(json.dumps(row, ensure_ascii=False))
        print("===== END =====\n")
        super().tearDownClass()

    def _record(self, case_id: str, ok: bool, detail: str):
        self.RESULTS.append({"case": case_id, "ok": ok, "detail": detail})
        self.assertTrue(ok, msg=f"{case_id}: {detail}")

    def _task(self, **kwargs):
        from langgraph_integration.models import ChatSession
        from orchestrator_integration.models import AgentTask

        User = get_user_model()
        n = AgentTask.objects.count()
        user = User.objects.create_user(username=f"kbqa_soft_{n}", password="x")
        chat = ChatSession.objects.create(
            user=user, session_id=f"kbqa-soft-{n}", title="kbqa"
        )
        defaults = dict(
            session=chat,
            user=user,
            public_task_id=f"kbqas{n:07d}",
            goal="常规品相关的测试点给我列出来",
            status="running",
            current_stage="single",
            stage_plan=[
                {
                    "stage_id": "single",
                    "tool_capabilities": ["knowledge_search"],
                }
            ],
            auth_scope={"granted_skills": []},
            facts={
                "zone_id": "kb_qa",
                "stage_skills_frozen": True,
                "stage_skill_requirements": {},
                "knowledge_search_cache": {
                    "abcd": {
                        "query": "常规品 测试点",
                        "text": "常规品测试点：价格校验、库存、上下架、规格组合……",
                        "updated_at": "2026-01-01T00:00:00+00:00",
                    }
                },
            },
            budget={
                "max_tool_actions": 20,
                "used_tool_actions": 3,
                "expected_business_steps": 1,
                "completed_business_steps": 0,
            },
        )
        defaults.update(kwargs)
        return AgentTask.objects.create(**defaults)

    def test_optional_knowledge_search_does_not_block_execute(self):
        from orchestrator_integration.execution_loop_control import (
            block_skill_not_authorized,
            has_unique_blocker,
        )

        task = self._task(
            goal="执行该模块用例",
            current_stage="query_cases",
            facts={
                "zone_id": "execute",
                "stage_skills_frozen": True,
                "stage_skill_requirements": {
                    "query_cases": ["loca-stude", "ui-automation"],
                },
            },
        )
        out = block_skill_not_authorized(task, skill_name="knowledge_search")
        task.refresh_from_db()
        self._record(
            "KB-OPT-01",
            out.get("soft_reject") is True and not has_unique_blocker(task),
            "未授权且未配置知识库时不得 unique block",
        )
        self.assertIn("loca-stude", out.get("recovery") or "")
        self.assertTrue((task.facts or {}).get("kb_unavailable"))

    def test_soft_reject_optional_skill_with_kb_hits(self):
        from orchestrator_integration.execution_loop_control import (
            block_skill_not_authorized,
            has_unique_blocker,
        )
        from orchestrator_integration.telemetry_context import (
            TelemetryContext,
            set_telemetry_context,
        )

        task = self._task()
        set_telemetry_context(
            TelemetryContext(zone="kb_qa", runtime_task_id=task.pk)
        )
        out = block_skill_not_authorized(
            task,
            skill_name="loca-stude",
            message="Skill「loca-stude」不在本任务主类授权内。主类: (无)。",
        )
        task.refresh_from_db()
        self._record(
            "KBQA-SOFT-V1-no-unique-blocker",
            out.get("soft_reject") is True
            and not has_unique_blocker(task, "waiting_skill_authorization")
            and task.status == "running",
            f"out={out} status={task.status} "
            f"unique={(task.facts or {}).get('unique_blocker')}",
        )

    def test_required_skill_still_hard_blocks(self):
        from orchestrator_integration.execution_loop_control import (
            block_skill_not_authorized,
            has_unique_blocker,
        )
        from orchestrator_integration.telemetry_context import (
            TelemetryContext,
            set_telemetry_context,
        )

        task = self._task(
            facts={
                "zone_id": "kb_qa",
                "stage_skills_frozen": True,
                "stage_skill_requirements": {
                    "check_executable": ["playwright-skill"],
                },
                "knowledge_search_cache": {
                    "x": {"text": "有命中", "updated_at": "t"}
                },
            },
            budget={
                "max_tool_actions": 40,
                "used_tool_actions": 5,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            },
            current_stage="fetch_conditions",
        )
        set_telemetry_context(
            TelemetryContext(zone="kb_qa", runtime_task_id=task.pk)
        )
        out = block_skill_not_authorized(
            task,
            skill_name="playwright-skill",
            message="Skill「playwright-skill」不在本任务主类授权内。",
        )
        task.refresh_from_db()
        self._record(
            "KBQA-SOFT-V2-required-still-blocks",
            out.get("soft_reject") is not True
            and has_unique_blocker(task, "waiting_skill_authorization")
            and task.status == "blocked",
            f"out={out.get('action')} status={task.status}",
        )

    def test_close_delivers_kb_qa_answer_instead_of_auth_block(self):
        from orchestrator_integration.task_state_closure import close_task_after_stream
        from orchestrator_integration.telemetry_context import (
            TelemetryContext,
            set_telemetry_context,
        )

        task = self._task()
        set_telemetry_context(
            TelemetryContext(zone="kb_qa", runtime_task_id=task.pk)
        )
        # 人为写入 unique_blocker（绕过 soft），模拟线上已卡住的卡
        from django.utils import timezone as _tz

        facts = dict(task.facts or {})
        facts["unique_blocker"] = {
            "blocker_code": "waiting_skill_authorization",
            "skill_name": "loca-stude",
            "wait_kind": "waiting_skill_authorization",
            "reasons": ["Skill「loca-stude」不在本任务主类授权内。"],
            "updated_at": _tz.now().isoformat(),
        }
        facts["halt_agent_loop"] = True
        task.facts = facts
        task.status = "blocked"
        task.acceptance = {
            "ok": False,
            "unique_blocker_code": "waiting_skill_authorization",
            "root_cause": "waiting_skill_authorization",
        }
        task.save(update_fields=["facts", "status", "acceptance"])

        answer = (
            "根据知识库，常规品相关测试点包括：价格校验、库存扣减、"
            "上下架状态、规格组合、促销互斥等。来源：产品说明文档。"
        )
        closure = close_task_after_stream(
            task,
            acceptance={"ok": False, "final_report": answer},
        )
        task.refresh_from_db()
        self._record(
            "KBQA-SOFT-V3-close-delivers",
            closure.get("status") == "completed"
            and bool(
                closure.get("kb_qa_skill_auth_dismissed")
                or closure.get("kb_qa_from_knowledge")
            )
            and task.status == "completed"
            and not (task.facts or {}).get("unique_blocker")
            and int((task.budget or {}).get("completed_business_steps") or 0)
            >= int((task.budget or {}).get("expected_business_steps") or 0),
            f"closure={closure.get('status')}/{closure.get('action')} "
            f"flags={closure.get('kb_qa_skill_auth_dismissed')}/"
            f"{closure.get('kb_qa_from_knowledge')} "
            f"task={task.status} unique={(task.facts or {}).get('unique_blocker')} "
            f"biz={(task.budget or {}).get('completed_business_steps')}/"
            f"{(task.budget or {}).get('expected_business_steps')}",
        )

    def test_execute_zone_optional_still_blocks_without_kb_qa(self):
        from orchestrator_integration.execution_loop_control import (
            block_skill_not_authorized,
            has_unique_blocker,
        )
        from orchestrator_integration.telemetry_context import (
            TelemetryContext,
            set_telemetry_context,
        )

        task = self._task(
            facts={
                "zone_id": "execute",
                "stage_skills_frozen": True,
                "stage_skill_requirements": {},
                # 即使有 KB 命中，execute 区非 kb_qa 且 expected>1 仍硬阻塞
                "knowledge_search_cache": {
                    "a": {"text": "入口 URL https://example.com", "updated_at": "t"}
                },
            },
            budget={
                "max_tool_actions": 40,
                "used_tool_actions": 4,
                "expected_business_steps": 3,
                "completed_business_steps": 0,
            },
            current_stage="fetch_conditions",
        )
        set_telemetry_context(
            TelemetryContext(zone="execute", runtime_task_id=task.pk)
        )
        out = block_skill_not_authorized(
            task,
            skill_name="url-reader",
            message="Skill「url-reader」不在本任务主类授权内。",
        )
        task.refresh_from_db()
        self._record(
            "KBQA-SOFT-V4-execute-still-blocks",
            out.get("soft_reject") is not True
            and has_unique_blocker(task, "waiting_skill_authorization")
            and task.status == "blocked",
            f"out={out.get('action')} soft={out.get('soft_reject')} status={task.status}",
        )

    def test_book_prefetch_excerpt_enables_kb_qa_complete(self):
        """预检索正文入账后，即使无 unique_blocker / biz=0，也应 completed。"""
        from orchestrator_integration.execution_loop_control import (
            book_knowledge_excerpt_into_facts,
            task_has_knowledge_hits,
        )
        from orchestrator_integration.task_state_closure import close_task_after_stream
        from orchestrator_integration.telemetry_context import (
            TelemetryContext,
            set_telemetry_context,
        )

        task = self._task(
            facts={
                "zone_id": "kb_qa",
                "stage_skills_frozen": True,
                "stage_skill_requirements": {},
            },
            budget={
                "max_tool_actions": 20,
                "used_tool_actions": 4,
                "expected_business_steps": 1,
                "completed_business_steps": 0,
            },
        )
        set_telemetry_context(
            TelemetryContext(zone="kb_qa", runtime_task_id=task.pk)
        )
        excerpt = (
            "[结果1] (相似度: 96.1%, 来源: 商品中心操作流程2)\n"
            "常规品测试点：单行文本必填、多行文本字数、多选项互斥、贴图规格……"
        )
        facts = book_knowledge_excerpt_into_facts(
            dict(task.facts or {}),
            excerpt,
            query="常规品 测试内容",
            source="kb_prefetch",
        )
        task.facts = facts
        task.save(update_fields=["facts"])
        task.refresh_from_db()
        self._record(
            "KBQA-BOOK-V1-prefetch-hits",
            task_has_knowledge_hits(task) is True,
            f"facts_keys={list((task.facts or {}).keys())} "
            f"cache={bool((task.facts or {}).get('knowledge_search_cache'))} "
            f"hits={((task.facts or {}).get('discovery_evidence') or {}).get('kb_hits')}",
        )

        answer = (
            "常规品对应测试内容如下：\n"
            "1. 定制项必填校验\n2. 属性组/属性项预览\n"
            "3. 单行/多行文本与多选项\n4. 贴图规格与橱窗图。"
        )
        closure = close_task_after_stream(
            task,
            acceptance={"ok": False, "final_report": answer},
        )
        task.refresh_from_db()
        self._record(
            "KBQA-BOOK-V2-close-completes-without-blocker",
            closure.get("status") == "completed"
            and task.status == "completed"
            and bool(closure.get("kb_qa_from_knowledge") or closure.get("acceptance")),
            f"closure={closure.get('status')}/{closure.get('action')} "
            f"task={task.status} biz={(task.budget or {}).get('completed_business_steps')}",
        )
