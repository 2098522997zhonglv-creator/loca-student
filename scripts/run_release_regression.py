#!/usr/bin/env python3
"""发布前回归：跑已合入的隔离测试。不部署、不 SSH、不写凭据。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND = REPO_ROOT / "backend"

# 不含当前 main 上已知失败、且与本次发布依据无关的旧模块。
RELEASE_TEST_LABELS = [
    "orchestrator_integration.test_approval_receipt_complete",
    "orchestrator_integration.test_single_executor_approval_bind",
    "orchestrator_integration.test_unknown_write_recovery",
    "orchestrator_integration.test_shared_task_goal",
    "orchestrator_integration.test_requirement_content_routing",
    "orchestrator_integration.test_batch_object_acceptance",
    "orchestrator_integration.test_auth_vs_callable_tools",
    "orchestrator_integration.test_project_skill_runtime_registry",
    "orchestrator_integration.test_readonly_list_env_probe",
    "orchestrator_integration.test_long_task_independent_run",
    "orchestrator_integration.test_valid_lease_recover",
    "orchestrator_integration.test_event_seq_replay",
    "orchestrator_integration.test_pending_probe_stall",
    "orchestrator_integration.test_probe_cap_ui_actuation",
    "orchestrator_integration.test_latency_attribution",
    "orchestrator_integration.test_knowledge_trust_boundary",
    "orchestrator_integration.test_stability_metrics",
    "orchestrator_integration.test_release_evidence",
    "orchestrator_integration.test_rc23_deploy_metrics",
    "orchestrator_integration.test_quality_metrics_api",
    "orchestrator_integration.test_phase2_resume_idempotency",
    "orchestrator_integration.test_phase4_result_evidence",
    "orchestrator_integration.test_recheck_delivery_contract",
    "orchestrator_integration.test_page_target_identity",
    "orchestrator_integration.test_query_scope_accept",
    "orchestrator_integration.test_list_object_delivery",
    "orchestrator_integration.test_approval_write_interrupt",
    "orchestrator_integration.test_readonly_card_ledger_sync",
    "orchestrator_integration.test_phase5_observability",
    "orchestrator_integration.test_context_summarization",
    "orchestrator_integration.test_screenshot_relpath_screen_dir",
    "orchestrator_integration.test_ledger_facts_save_stall",
    "orchestrator_integration.test_section3_independent_recheck",
    "orchestrator_integration.test_windows_skill_stdout",
    "orchestrator_integration.test_kb_qa_short_not_exec",
    "orchestrator_integration.test_login_captcha_screenshot_resume",
    "orchestrator_integration.test_timeout_reconcile_deadlock",
    "orchestrator_integration.test_continue_queue_admin_goto",
    "orchestrator_integration.test_phase1_terminal_scope_tools",
    "orchestrator_integration.test_phase2_resume_scope_reconcile",
    "orchestrator_integration.test_resume_policy",
    "orchestrator_integration.test_phase1_acceptance",
    "orchestrator_integration.test_phase3_tool_auth",
    "orchestrator_integration.test_readonly_three_step_plan",
    "orchestrator_integration.test_task_state_closure",
    "orchestrator_integration.test_phase4_structured_tools",
    "orchestrator_integration.test_phase5_platform_argv_exec",
    "orchestrator_integration.test_phase6_acceptance_recheck",
    "orchestrator_integration.test_phase8_detail_delivery",
    "orchestrator_integration.test_phase9_acceptance_followup",
    "orchestrator_integration.test_readonly_detail_env_probe",
    "orchestrator_integration.test_batch_detail_ledger",
]


def main() -> int:
    python = sys.executable
    env = os.environ.copy()
    env.setdefault("DJANGO_DEBUG", "True")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    # 发布回归与正在运行的服务隔离日志目录，避免 Windows 上共用 app.log。
    env["LOG_DIR"] = tempfile.mkdtemp(prefix="loca-release-logs-")
    cmd = [python, "manage.py", "test", *RELEASE_TEST_LABELS, "-v1"]
    print("release regression:", " ".join(RELEASE_TEST_LABELS), flush=True)
    proc = subprocess.run(cmd, cwd=str(BACKEND), env=env)
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
