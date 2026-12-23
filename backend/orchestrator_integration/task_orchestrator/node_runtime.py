"""编排节点运行时：验收启发、输出提取、阶段推进与同轮 Skill 扩权。"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from orchestrator_integration.task_orchestrator.execution_refs import (
    bind_execution_ref,
    call_success_is_not_test_pass,
    make_case_ref,
    update_execution_status,
)
from orchestrator_integration.task_orchestrator.flag import STRATEGY_VERSION
from orchestrator_integration.task_orchestrator.plan import (
    NODE_DONE,
    NODE_FAILED,
    NODE_RUNNING,
    TASK_FAILED,
    TASK_RUNNING,
    TaskPlan,
    plan_from_dict,
)
from orchestrator_integration.task_orchestrator.runtime_bridge import (
    advance_plan_node,
    apply_orchestrator_mount,
)


_ID_PATTERNS = (
    ("record_id", re.compile(r'"record_id"\s*:\s*(\d+)|record_id\s*[:=]\s*(\d+)', re.I)),
    (
        "execution_id",
        re.compile(
            r'"execution_id"\s*:\s*"([^"]+)"|execution_id\s*[:=]\s*([A-Za-z0-9_-]+)',
            re.I,
        ),
    ),
    (
        "task_execution_id",
        re.compile(
            r'"task_execution_id"\s*:\s*"?([^",}\s]+)"?|task_execution_id\s*[:=]\s*([A-Za-z0-9_-]+)',
            re.I,
        ),
    ),
    (
        "testcase_id",
        re.compile(r'"testcase_id"\s*:\s*(\d+)|testcase_id\s*[:=]\s*(\d+)', re.I),
    ),
    ("case_id", re.compile(r'"case_id"\s*:\s*(\d+)|case_id\s*[:=]\s*(\d+)', re.I)),
    (
        "object_id",
        re.compile(
            r'"object_id"\s*:\s*"?([^",}\s]+)"?|object_id\s*[:=]\s*([A-Za-z0-9_-]+)',
            re.I,
        ),
    ),
    (
        "order_sn",
        re.compile(
            r'"order_sn"\s*:\s*"([^"]+)"|order_sn\s*[:=]\s*([A-Za-z0-9_-]+)',
            re.I,
        ),
    ),
    (
        "cart_id",
        re.compile(
            r'"cart_id"\s*:\s*"([^"]+)"|cart_id\s*[:=]\s*([A-Za-z0-9_-]+)',
            re.I,
        ),
    ),
    (
        "cart_item_id",
        re.compile(
            r'"cart_item_id"\s*:\s*"([^"]+)"|cart_item_id\s*[:=]\s*([A-Za-z0-9_-]+)',
            re.I,
        ),
    ),
)

# 节点 output_keys / 跨工具事实字段（F07／F12）
_FACT_VALUE_KEYS = (
    "record_id",
    "execution_id",
    "task_execution_id",
    "testcase_id",
    "case_id",
    "object_id",
    "prepared_object_ids",
    "parametrize_results",
    "test_result",
    "cleanup_status",
    "cleanup_errors",
    "order_sn",
    "cart_id",
    "cart_item_id",
    "entry_url",
    "product_url",
    "product_hint",
    "test_image",
    "extracted_vars",
    "upload_ok",
    "preview_ok",
    "env_base_url",
    "page_ok",
    "amount",
    "rules",
    "failed_steps",
    "passed_steps",
)

_TEST_OUTCOME_VALUES = frozenset(
    {"passed", "failed", "error", "skipped", "pass", "fail"}
)
_TOOL_CALL_SUCCESS = frozenset({"success", "succeeded", "ok", "true"})
_TOOL_CALL_FAILURE = frozenset({"failed", "error", "false"})


def extract_structured_blob(text: str) -> Dict[str, Any]:
    """从工具输出中尽量解析 JSON 对象（取最后一个可解析块）。"""
    if not text:
        return {}
    # 整段即 JSON
    try:
        data = json.loads(text.strip())
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    # 扫描 {...}
    blobs: List[Dict[str, Any]] = []
    depth = 0
    start = -1
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                chunk = text[start : i + 1]
                try:
                    obj = json.loads(chunk)
                    if isinstance(obj, dict):
                        blobs.append(obj)
                except Exception:
                    pass
                start = -1
    return blobs[-1] if blobs else {}


def _merge_blob_layers(blob: Dict[str, Any]) -> Dict[str, Any]:
    """顶层 + data.* 合并；内层测试态优先于外层调用态（F02／F12）。"""
    if not isinstance(blob, dict):
        return {}
    merged = dict(blob)
    nested = blob.get("data")
    if isinstance(nested, dict):
        for k, v in nested.items():
            if v in (None, ""):
                continue
            if k == "status":
                # 内层 status 记为 test/data 态，外层保留为 tool 调用态
                merged.setdefault("inner_status", v)
                if str(v).lower() in _TEST_OUTCOME_VALUES or str(v).lower() in {
                    "failed",
                    "error",
                    "running",
                    "completed",
                }:
                    merged["inner_status"] = v
            elif k not in merged or merged[k] in (None, ""):
                merged[k] = v
            elif k in _FACT_VALUE_KEYS:
                merged[k] = v
    return merged


def extract_execution_ids(text: str) -> Dict[str, Any]:
    blob = _merge_blob_layers(extract_structured_blob(text))
    out: Dict[str, Any] = {}
    for key in _FACT_VALUE_KEYS:
        if key in blob and blob[key] not in (None, ""):
            out[key] = blob[key]
    # 外层调用 status 与内层测试 status 分离
    if "status" in blob and blob["status"] not in (None, ""):
        out["status"] = blob["status"]
    if "inner_status" in blob and blob["inner_status"] not in (None, ""):
        out["inner_status"] = blob["inner_status"]
    for key, pat in _ID_PATTERNS:
        if key not in out:
            m = pat.search(text or "")
            if m:
                val = next((g for g in m.groups() if g is not None), None)
                if val is not None:
                    out[key] = (
                        int(val)
                        if key.endswith("_id") and str(val).isdigit()
                        else val
                    )
    return out


def _looks_like_tool_failure(joined: str, ids: Dict[str, Any]) -> bool:
    """结构化失败：外层/内层 status=failed|error，或明确 error 载荷。"""
    st = str(ids.get("inner_status") or ids.get("status") or "").lower()
    if st in _TOOL_CALL_FAILURE or st in {"failed", "error"}:
        return True
    if re.search(
        r'(?i)"status"\s*:\s*"(failed|error)"|"ok"\s*:\s*false|"success"\s*:\s*false',
        joined or "",
    ):
        return True
    if re.search(r'(?i)"error"\s*:\s*"[^"]{3,}"', joined or "") and not re.search(
        r'(?i)"status"\s*:\s*"(success|succeeded|passed)"', joined or ""
    ):
        # 纯错误对象且无成功态
        if "case_id" not in (joined or "") and "testcase_id" not in (joined or ""):
            return True
        if re.search(r"(?i)failed:|service unavailable|assertions missing", joined or ""):
            return True
    return False


_GATEWAY_ERROR_RE = re.compile(
    r"(?i)(?:\bstatus\s*=\s*(?:502|503|504)\b|\b(?:502|503|504)\s+Bad Gateway\b|"
    r"Bad Gateway|Service Unavailable|Gateway Timeout)"
)
_REACHABILITY_PROBE_RE = re.compile(r"(?i)\bPROBE_(?:OK|FAIL)\b")
_HEALTHY_HTTP_RE = re.compile(
    r"(?i)(?:\bstatus\s*=\s*2\d\d\b|\bHTTP\s*[:=]?\s*2\d\d\b)"
)


def _specific_product_url(url: Any) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        from urllib.parse import urlparse

        from orchestrator_integration.goal_artifacts import is_admin_url

        if is_admin_url(raw):
            return False
        path = (urlparse(raw).path or "").strip("/")
    except Exception:
        return False
    if not path:
        return False
    low = path.lower()
    if low in {"index.html", "index.htm", "home"}:
        return False
    if "goods-list" in low or "/admin/" in f"/{low}/":
        return False
    return True


def _blob_has_specific_product(blob: str) -> bool:
    for raw in re.findall(r"https?://[^\s'\"\\)]+", blob or ""):
        if _specific_product_url(raw.rstrip(".,;）)'\"")):
            return True
    return False


def _check_executable_probe_incomplete(blob: str, ids: Dict[str, Any]) -> str:
    """可达性探测、网关错误、站点首页都还不能证明目标商品可操作。"""
    text = blob or ""
    # 只认本轮输出里的商品页。facts 里的历史 product_url 不能让一次探测过关。
    has_product = _blob_has_specific_product(text)
    gateway = bool(_GATEWAY_ERROR_RE.search(text))
    healthy = bool(_HEALTHY_HTTP_RE.search(text))
    if gateway and not (has_product and healthy):
        return "check_executable_entry_unavailable"
    if _REACHABILITY_PROBE_RE.search(text) and not has_product:
        return "check_executable_probe_only"
    product = ids.get("product_url")
    if (
        product
        and not _specific_product_url(product)
        and not has_product
        and not _truthy_flag(ids.get("page_ok"))
    ):
        return "check_executable_product_unlocated"
    return ""


def _truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if val in (None, ""):
        return False
    return str(val).strip().lower() in {"1", "true", "yes", "ok", "passed", "success"}


def _latest_attempt(tool_results: Optional[List[str]]) -> str:
    """取最近一次工具结果；二层备用成功后不应被历史失败永久阻断（X03）。"""
    attempts = [str(x) for x in (tool_results or []) if x]
    return attempts[-1] if attempts else ""


def _evaluate_assertions_payload(text: str) -> Optional[bool]:
    """逐项核对 assertions。

    Returns:
        True: 存在非空断言且全部 passed
        False: 有 assertions 字段但为空，或任一项失败
        None: 无 assertions 字段（改用其他证据）
    """
    blob = _merge_blob_layers(extract_structured_blob(text or ""))
    if "assertions" not in blob:
        # 顶层未出现时再扫原文，避免误把别的数组当断言
        if not re.search(r'(?i)"assertions"\s*:', text or ""):
            return None
        return False
    assertions = blob.get("assertions")
    if not isinstance(assertions, list):
        return False
    if len(assertions) == 0:
        return False  # X02：空数组不算完成核验
    for item in assertions:
        if not isinstance(item, dict):
            return False
        if "passed" in item:
            if not _truthy_flag(item.get("passed")):
                return False  # X01
            continue
        if "ok" in item:
            if not _truthy_flag(item.get("ok")):
                return False
            continue
        result = str(item.get("result") or item.get("status") or "").lower()
        if result in {"failed", "fail", "error", "false"}:
            return False
        if result not in {"passed", "pass", "success", "ok", "true"}:
            # 无明确通过字段 → 不完整
            return False
    return True


def _accumulate_ids_from_attempts(
    attempts: List[str],
    *,
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """跨多次工具输出累积正向标识；后续非空值覆盖先前值。"""
    acc: Dict[str, Any] = {}
    for a in attempts:
        extracted = extract_execution_ids(a)
        for k, v in extracted.items():
            if v not in (None, ""):
                acc[k] = v
    facts = facts or {}
    # 已持久化的发现/绑定优先补缺（不得被空最新输出冲掉）
    for k in (
        "entry_url",
        "product_url",
        "env_base_url",
        "case_id",
        "testcase_id",
        "page_ok",
    ):
        if k not in acc and facts.get(k) not in (None, ""):
            acc[k] = facts[k]
    case_ref = facts.get("case_ref")
    if isinstance(case_ref, dict):
        if "case_id" not in acc and case_ref.get("case_id") not in (None, ""):
            acc["case_id"] = case_ref.get("case_id")
        if "testcase_id" not in acc and case_ref.get("testcase_id") not in (None, ""):
            acc["testcase_id"] = case_ref.get("testcase_id")
    disc = facts.get("discovery_evidence")
    if isinstance(disc, dict):
        cids = disc.get("case_ids") or []
        if cids and "case_id" not in acc:
            acc["case_id"] = cids[0]
        urls = disc.get("urls") or []
        if urls and "entry_url" not in acc:
            acc["entry_url"] = urls[0]
    return acc


def orch_node_acceptance(
    stage_id: str,
    tool_results: Optional[List[str]] = None,
    *,
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """编排节点专用验收（可推进则 ok）。

    最近一次尝试的失败仍否决本轮（X03）；正向证据可来自本阶段全部工具输出
    与已持久化 facts（发现结果入账后，后续 get_env/nudge 不得冲掉 case/URL）。
    """
    attempts = [str(x) for x in (tool_results or []) if x]
    latest = attempts[-1] if attempts else ""
    joined = latest
    sid = stage_id or ""
    ids_latest = extract_execution_ids(latest)
    ids = _accumulate_ids_from_attempts(attempts, facts=facts)
    # 合并：累积正向 ID，但保留 latest 的 status/inner_status 供失败判定
    for k in ("status", "inner_status"):
        if k in ids_latest:
            ids[k] = ids_latest[k]

    def _is_readonly_plan(fx: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(fx, dict):
            return False
        auth = fx.get("authorization_scope") or fx.get("auth_scope") or {}
        if isinstance(auth, dict) and (
            auth.get("readonly_verify")
            or auth.get("forbid_case_execution")
            or "execute_testcase" in (auth.get("deny_actions") or [])
        ):
            return True
        # 任务计划含只读业务三步 / verify_ui_coverage 也视为只读。
        # 执行计划同样有 query_cases，但后面还有 run_or_browser，不能套只读详情闸门。
        plan = fx.get("task_plan") if isinstance(fx.get("task_plan"), dict) else {}
        nodes = plan.get("nodes") if isinstance(plan.get("nodes"), list) else []
        nids = {
            str(n.get("node_id") or "")
            for n in nodes
            if isinstance(n, dict)
        }
        if nids & {
            "run_or_browser",
            "prepare_data",
            "api_prepare_or_run",
            "execute",
            "execute_testcase",
            "assert_and_deliver",
            "cleanup_data",
        }:
            return False
        return bool(
            nids
            & {
                "kb_rules",
                "query_modules",
                "query_case_list",
                "query_case_detail",
                "query_cases",
                "verify_ui_coverage",
                "verify_readonly",
            }
        )

    readonly_plan = _is_readonly_plan(facts if isinstance(facts, dict) else None)

    # 详情归属硬冲突：除列表采集阶段外否决推进（父子口径 soft 不拦截）
    conflict = (facts or {}).get("data_conflict") if isinstance(facts, dict) else None
    if (
        isinstance(conflict, dict)
        and conflict.get("conflicts")
        and not conflict.get("soft")
        and sid
        not in {
            "query_cases",
            "query_case_list",
            "query_case_detail",
            "fetch_conditions",
            "kb_rules",
            "query_modules",
        }
    ):
        return {
            "ok": False,
            "reason": "data_conflict",
            "stage_id": sid,
            "ids": ids,
            "conflict": conflict,
        }

    if sid in {"kb_rules"}:
        disc = (
            (facts or {}).get("discovery_evidence")
            if isinstance(facts, dict)
            else None
        )
        cache = (
            (facts or {}).get("knowledge_search_cache")
            if isinstance(facts, dict)
            else None
        )
        assess = {}
        if isinstance(facts, dict):
            assess = dict(
                facts.get("kb_rules_assessment")
                or (
                    (disc or {}).get("kb_rules_assessment")
                    if isinstance(disc, dict)
                    else {}
                )
                or {}
            )
        # 无评估时再扫正文；命中 ≠ 满足
        if not assess and joined:
            try:
                from orchestrator_integration.execute_flow_guard import (
                    assess_kb_rules_satisfaction,
                )

                assess = assess_kb_rules_satisfaction(joined)
            except Exception:
                assess = {}
        has_kb_hit = bool(
            assess.get("hit")
            or (isinstance(cache, dict) and cache)
            or (isinstance(disc, dict) and disc.get("urls"))
            or re.search(
                r"(?i)knowledge_search|相似度|来源:|命中|操作要点|规则",
                joined or "",
            )
        )
        if assess.get("satisfies_checkpoint"):
            return {
                "ok": True,
                "reason": "kb_rules_satisfied",
                "stage_id": sid,
                "ids": ids,
                "kb_grade": assess.get("grade") or "full",
            }
        if has_kb_hit or assess.get("grade") in {"partial", "miss"}:
            return {
                "ok": False,
                "reason": "kb_rules_partial_or_miss",
                "stage_id": sid,
                "ids": ids,
                "kb_grade": assess.get("grade") or "partial",
                "hint": (
                    "检索命中 ≠ 内容满足检查点；需含模块/用例列表/详情查询规则，"
                    "无关商城/支付文档不得标通过"
                ),
            }
        return {
            "ok": False,
            "reason": "kb_rules_incomplete",
            "stage_id": sid,
            "ids": ids,
        }

    if sid in {"query_modules"}:
        disc = (
            (facts or {}).get("discovery_evidence")
            if isinstance(facts, dict)
            else None
        )
        ctx = (
            (facts or {}).get("query_context")
            if isinstance(facts, dict)
            else None
        )
        struct = (
            (facts or {}).get("structured_results")
            if isinstance(facts, dict)
            else None
        )
        # 优先 get_modules 成功列表；零星 module_id 不足
        has_mod_list = bool(
            isinstance(disc, dict)
            and (
                disc.get("module_list_ids")
                or disc.get("module_list_count")
                or disc.get("modules_operation_id")
            )
        ) or bool(
            isinstance(struct, dict)
            and (
                struct.get("module_list_ids")
                or struct.get("modules_operation_id")
                or (
                    int(struct.get("module_count") or 0) > 0
                    and struct.get("modules_operation_id")
                )
            )
        )
        has_mod = bool(
            has_mod_list
            or (
                isinstance(disc, dict)
                and (disc.get("module_ids") or disc.get("module_names"))
            )
            or (
                isinstance(ctx, dict)
                and (
                    ctx.get("module_id") not in (None, "")
                    or ctx.get("project_id") not in (None, "")
                )
            )
            or ids.get("module_id") not in (None, "")
            or re.search(
                r'(?i)"module_id"\s*:\s*\d+|get_modules|module_name',
                joined or "",
            )
        )
        mop = (
            (disc or {}).get("modules_operation_id")
            if isinstance(disc, dict)
            else ""
        ) or (
            (struct or {}).get("modules_operation_id")
            if isinstance(struct, dict)
            else ""
        )
        if has_mod and mop:
            return {
                "ok": True,
                "reason": "modules_bound",
                "stage_id": sid,
                "ids": ids,
                "modules_operation_id": mop,
            }
        if has_mod and not mop:
            return {
                "ok": False,
                "reason": "modules_missing_operation_id",
                "stage_id": sid,
                "ids": ids,
                "hint": "模块数无 modules_operation_id，不得宣称完成",
            }
        return {
            "ok": False,
            "reason": "modules_incomplete",
            "stage_id": sid,
            "ids": ids,
        }

    if sid in {"query_case_list"}:
        disc = (
            (facts or {}).get("discovery_evidence")
            if isinstance(facts, dict)
            else {}
        )
        struct = (
            (facts or {}).get("structured_results")
            if isinstance(facts, dict)
            else {}
        )
        from orchestrator_integration.list_objects import (
            goal_list_object,
            is_generic_list_object,
            object_list_ready,
        )

        goal_now = (
            (facts or {}).get("task_goal")
            if isinstance(facts, dict)
            else {}
        )
        if is_generic_list_object(goal_list_object(goal_now if isinstance(goal_now, dict) else {})):
            if object_list_ready(facts if isinstance(facts, dict) else {}):
                record = (
                    ((facts or {}).get("discovery_evidence") or {}).get("object_list")
                    if isinstance(facts, dict)
                    else {}
                ) or {}
                return {
                    "ok": True,
                    "reason": "readonly_list_ok",
                    "stage_id": sid,
                    "ids": ids,
                    "list_operation_id": record.get("operation_id") or "",
                }
            return {
                "ok": False,
                "reason": "readonly_list_required",
                "stage_id": sid,
                "ids": ids,
                "hint": "缺少成功的目标对象列表",
            }
        list_ok = bool(
            (
                isinstance(disc, dict)
                and disc.get("list_query_ok")
                and disc.get("list_operation_id")
                and not disc.get("list_query_failed")
                and (
                    disc.get("list_case_ids")
                    or disc.get("list_empty_confirmed")
                )
            )
            or (
                isinstance(struct, dict)
                and struct.get("list_query_ok")
                and struct.get("list_operation_id")
                and (
                    struct.get("case_ids")
                    or struct.get("list_empty_confirmed")
                )
            )
        )
        if list_ok:
            return {
                "ok": True,
                "reason": "readonly_list_ok",
                "stage_id": sid,
                "ids": ids,
                "list_operation_id": (
                    (disc or {}).get("list_operation_id")
                    if isinstance(disc, dict)
                    else ""
                )
                or (
                    (struct or {}).get("list_operation_id")
                    if isinstance(struct, dict)
                    else ""
                ),
            }
        if isinstance(disc, dict) and disc.get("list_query_failed"):
            return {
                "ok": False,
                "reason": "list_query_failed",
                "stage_id": sid,
                "ids": ids,
            }
        return {
            "ok": False,
            "reason": "readonly_list_required",
            "stage_id": sid,
            "ids": ids,
            "hint": "缺少成功用例列表（含 list_operation_id）",
        }

    if sid in {"query_case_detail"}:
        disc = (
            (facts or {}).get("discovery_evidence")
            if isinstance(facts, dict)
            else {}
        )
        struct = (
            (facts or {}).get("structured_results")
            if isinstance(facts, dict)
            else {}
        )
        detail_reads = list((disc or {}).get("detail_reads") or []) if isinstance(disc, dict) else []
        detail_ops = list(
            (disc or {}).get("detail_operation_ids")
            or (struct or {}).get("detail_operation_ids")
            or []
        )
        detail_fields = (
            (disc or {}).get("detail_fields")
            if isinstance(disc, dict)
            else None
        ) or (
            (struct or {}).get("detail_fields")
            if isinstance(struct, dict)
            else None
        ) or {}
        hard_conflict = (
            isinstance(conflict, dict)
            and conflict.get("conflicts")
            and not conflict.get("soft")
        )
        if hard_conflict:
            return {
                "ok": False,
                "reason": "readonly_list_detail_conflict",
                "stage_id": sid,
                "ids": ids,
                "conflict": conflict,
                "hint": "详情归属硬冲突，检查点未完成",
            }
        if not detail_reads or not detail_ops:
            return {
                "ok": False,
                "reason": "readonly_detail_required",
                "stage_id": sid,
                "ids": ids,
                "hint": "详情须有 operation_id 与 case 读取记录，禁止仅写「已核详情」",
            }
        if isinstance(detail_fields, dict) and detail_fields.get("complete") is False:
            return {
                "ok": False,
                "reason": "readonly_detail_fields_incomplete",
                "stage_id": sid,
                "ids": ids,
                "detail_fields": detail_fields,
                "hint": (
                    "详情缺字段: "
                    + ",".join(detail_fields.get("missing") or ["步骤/预期结果"])
                ),
            }
        return {
            "ok": True,
            "reason": "readonly_detail_ok",
            "stage_id": sid,
            "ids": ids,
            "detail_operation_ids": detail_ops[:10],
        }

    if sid in {"query_cases"}:
        if _looks_like_tool_failure(latest, ids_latest):
            return {
                "ok": False,
                "reason": "query_failed",
                "stage_id": sid,
                "ids": ids_latest,
            }
        disc = (
            (facts or {}).get("discovery_evidence")
            if isinstance(facts, dict)
            else {}
        )
        struct = (
            (facts or {}).get("structured_results")
            if isinstance(facts, dict)
            else {}
        )
        list_failed = bool(
            (isinstance(disc, dict) and disc.get("list_query_failed"))
            or (isinstance(struct, dict) and struct.get("list_query_failed"))
        )
        list_ok = bool(
            (
                isinstance(disc, dict)
                and disc.get("list_query_ok")
                and disc.get("list_case_ids")
            )
            or (
                isinstance(struct, dict)
                and struct.get("list_query_ok")
                and struct.get("case_ids")
            )
        )
        # 列表 ID 与成功 operation_id 仍在时，旁路失败清掉标志也不能否定已查到的用例
        if not list_ok and not list_failed:
            recovered_ids = []
            recovered_op = ""
            if isinstance(disc, dict):
                recovered_ids = list(disc.get("list_case_ids") or [])
                recovered_op = str(disc.get("list_operation_id") or "")
            if not recovered_ids and isinstance(struct, dict):
                recovered_ids = list(struct.get("case_ids") or [])
            if not recovered_op and isinstance(struct, dict):
                recovered_op = str(struct.get("list_operation_id") or "")
            recovered_ids = [
                x for x in recovered_ids if x not in (None, "", "browser_fallback")
            ]
            if recovered_ids and recovered_op:
                list_ok = True
                if isinstance(disc, dict) and not disc.get("first_case_id"):
                    disc = dict(disc)
                    disc["first_case_id"] = recovered_ids[0]
        if readonly_plan and list_failed and not list_ok:
            return {
                "ok": False,
                "reason": "list_query_failed",
                "stage_id": sid,
                "ids": ids_latest,
                "hint": (
                    "用例列表业务拒绝，不得标通过；"
                    "需成功列表 operation_id 证据后再读详情"
                ),
            }
        # 必须有真实数值 case 标识；占位 browser_fallback / 动作名不算（F04）
        def _real_case_id(val: Any) -> bool:
            if val in (None, "", "browser_fallback", "ad_hoc_browser"):
                return False
            s = str(val).strip()
            return s.isdigit() or bool(re.fullmatch(r"[A-Za-z0-9_-]{2,64}", s)) and s not in {
                "browser_fallback",
                "temp_browser_script",
                "ad_hoc_browser",
            }

        has_case = False
        if list_ok:
            first = (
                (disc or {}).get("first_case_id")
                if isinstance(disc, dict)
                else None
            ) or (
                (struct or {}).get("first_case_id")
                if isinstance(struct, dict)
                else None
            )
            has_case = _real_case_id(first) or _real_case_id(
                ids.get("testcase_id")
            ) or _real_case_id(ids.get("case_id"))
            if not has_case and isinstance(disc, dict):
                ids_list = list(disc.get("list_case_ids") or [])
                has_case = bool(ids_list and _real_case_id(ids_list[0]))
        elif not readonly_plan:
            has_case = _real_case_id(ids.get("testcase_id")) or _real_case_id(
                ids.get("case_id")
            )
            blob = "\n".join(attempts)
            if not has_case:
                has_case = bool(
                    re.search(
                        r'"case_id"\s*:\s*\d+|"testcase_id"\s*:\s*\d+', blob or ""
                    )
                )
            if not has_case and isinstance((facts or {}).get("case_ref"), dict):
                cref = facts["case_ref"]
                src = str(cref.get("source_type") or "")
                if src not in {
                    "temp_browser_script",
                    "ad_hoc_browser",
                    "browser_fallback",
                } and _real_case_id(cref.get("case_id") or cref.get("testcase_id")):
                    has_case = True
                    ids = dict(ids)
                    ids.setdefault("case_id", cref.get("case_id"))
        # 只读：必须成功列表 + 成功详情；失败不得通过
        if readonly_plan:
            if not list_ok:
                return {
                    "ok": False,
                    "reason": "readonly_list_required",
                    "stage_id": sid,
                    "ids": ids,
                    "hint": "缺少成功用例列表（含可核对 operation_id），不得标通过",
                }
            detail_reads = list(
                (disc or {}).get("detail_reads") or []
            ) if isinstance(disc, dict) else []
            detail_fails = list(
                (disc or {}).get("detail_read_failures") or []
            ) if isinstance(disc, dict) else []
            detail_failed_flag = bool(
                (facts or {}).get("detail_read_failed")
                if isinstance(facts, dict)
                else False
            )
            detail_ops = list(
                (disc or {}).get("detail_operation_ids")
                or (struct or {}).get("detail_operation_ids")
                or []
            )
            if isinstance(conflict, dict) and conflict.get("conflicts") and not conflict.get("soft"):
                return {
                    "ok": False,
                    "reason": "readonly_list_detail_conflict",
                    "stage_id": sid,
                    "ids": ids,
                    "conflict": conflict,
                    "hint": (
                        "详情归属与列表声明不一致，第三检查点冲突；"
                        "列表/详情成功证据已保留。"
                        f" list_op={conflict.get('list_operation_id') or '-'} "
                        f"detail_op={conflict.get('detail_operation_id') or '-'} "
                        f"case={conflict.get('detail_case_id')} "
                        f"query_module={conflict.get('expected_module_id')} "
                        f"detail_module={conflict.get('detail_module_id')}"
                    ),
                }
            if detail_fails or detail_failed_flag:
                if not detail_reads:
                    return {
                        "ok": False,
                        "reason": "readonly_detail_failed",
                        "stage_id": sid,
                        "ids": ids,
                        "hint": (
                            "详情业务失败，不得记成功；检查点保持未完成，"
                            "请重试首条详情或 report_task_blocked"
                        ),
                    }
            if not detail_reads:
                return {
                    "ok": False,
                    "reason": "readonly_detail_required",
                    "stage_id": sid,
                    "ids": ids,
                    "hint": "列表已观察 ≠ 详情已核；请读取 first_case_id 详情",
                }
            detail_fields = (
                (disc or {}).get("detail_fields")
                if isinstance(disc, dict)
                else None
            ) or (
                (struct or {}).get("detail_fields")
                if isinstance(struct, dict)
                else None
            ) or {}
            if isinstance(detail_fields, dict) and detail_fields.get(
                "complete"
            ) is False:
                return {
                    "ok": False,
                    "reason": "readonly_detail_fields_incomplete",
                    "stage_id": sid,
                    "ids": ids,
                    "detail_fields": detail_fields,
                    "hint": (
                        "详情已返回但缺要求字段: "
                        + ",".join(detail_fields.get("missing") or ["步骤/预期结果"])
                        + "；检查点保持未完成"
                    ),
                }
            return {
                "ok": True,
                "reason": "readonly_list_and_detail",
                "stage_id": sid,
                "ids": ids,
                "list_operation_id": (
                    (disc or {}).get("list_operation_id")
                    if isinstance(disc, dict)
                    else ""
                )
                or (
                    (struct or {}).get("list_operation_id")
                    if isinstance(struct, dict)
                    else ""
                ),
                "detail_operation_ids": detail_ops[:10],
            }
        if has_case:
            return {"ok": True, "reason": "case_ref_found", "stage_id": sid, "ids": ids}
        # 计划允许：无 UiTestCase 时记录可转临时浏览器并进入 run_or_browser
        try:
            from orchestrator_integration.execute_flow_guard import (
                detect_browser_fallback_decision,
            )

            fb = detect_browser_fallback_decision(blob, facts=facts)
            if fb.get("ok"):
                ids = dict(ids)
                ids.setdefault("source_type", "temp_browser_script")
                ids.setdefault("query_outcome", "browser_fallback")
                # 标记一次性只读回退，供推进后预检使用
                if isinstance(facts, dict):
                    facts["query_outcome"] = facts.get("query_outcome") or "browser_fallback"
                return {
                    "ok": True,
                    "reason": "browser_fallback",
                    "stage_id": sid,
                    "ids": ids,
                    "next_hint": "run_or_browser",
                    "browser_oneshot": True,
                }
        except Exception:
            pass
        return {"ok": False, "reason": "missing_case_ref", "stage_id": sid}

    if sid in {"prepare_data", "api_prepare_or_run"}:
        if _looks_like_tool_failure(latest, ids):
            return {
                "ok": False,
                "reason": "prepare_failed",
                "stage_id": sid,
                "ids": ids,
            }
        if (
            ids.get("object_id")
            or ids.get("prepared_object_ids")
            or ids.get("extracted_vars")
            or ids.get("task_execution_id")
            or ids.get("execution_id")
            or any(
                k in latest
                for k in ("prepared_object_ids", "造数", "准备成功", "front_sql")
            )
        ):
            return {"ok": True, "reason": "prepare_evidence", "stage_id": sid, "ids": ids}
        return {"ok": False, "reason": "prepare_incomplete", "stage_id": sid}

    if sid in {"run_or_browser", "execute", "execute_testcase"}:
        try:
            from orchestrator_integration.execution_evidence import (
                acceptance_from_records,
                collect_execution_records,
            )

            structured = acceptance_from_records(
                sid, collect_execution_records(attempts)
            )
            if structured is not None:
                structured.setdefault("ids", ids)
                return structured
        except Exception:
            pass
        if ids.get("record_id") or ids.get("execution_id") or ids.get(
            "task_execution_id"
        ):
            return {
                "ok": True,
                "reason": "run_execution_bound",
                "stage_id": sid,
                "ids": ids,
            }
        if any(
            k in latest
            for k in ("parametrize_results", "终态", "u_case_result")
        ):
            return {
                "ok": True,
                "reason": "run_execution_bound",
                "stage_id": sid,
                "ids": ids,
            }
        return {"ok": False, "reason": "missing_execution_ref", "stage_id": sid}

    if sid in {"verify_readonly", "verify_ui_coverage"}:
        # UI/只读覆盖核验：必须有操作级空查询或覆盖声明；列表用例 ≠ UI 已核
        disc = (
            (facts or {}).get("discovery_evidence")
            if isinstance(facts, dict)
            else None
        )
        empty_ops = {}
        if isinstance(disc, dict):
            empty_ops = dict(disc.get("empty_queries") or {})
            if disc.get("empty_query") and not empty_ops:
                empty_ops = {"legacy": disc.get("empty_query")}
        coverage = ""
        if isinstance(disc, dict):
            coverage = str(disc.get("coverage_claim") or "")
        struct = (
            (facts or {}).get("structured_results")
            if isinstance(facts, dict)
            else None
        )
        if isinstance(struct, dict) and struct.get("coverage_claim"):
            coverage = str(struct.get("coverage_claim") or coverage)
        if (
            isinstance(conflict, dict)
            and conflict.get("conflicts")
            and not conflict.get("soft")
        ):
            return {
                "ok": False,
                "reason": "readonly_conflict_reported",
                "stage_id": sid,
                "ids": ids,
                "conflict": conflict,
                "hint": "归属冲突已登记，检查点不得标通过",
            }
        # 必须显式覆盖结论，禁止仅凭列表 case_ids 通过
        if coverage in {
            "query_no_records",
            "unrelated_scope",
            "unverified",
            "verified_zero",
            "unsupported",
            "has_records",
        } or empty_ops.get("ui_coverage") or empty_ops.get("ui"):
            return {
                "ok": True,
                "reason": "ui_coverage_classified",
                "stage_id": sid,
                "ids": ids,
            }
        if re.search(
            r"(?i)未确证|未发现记录|无关范围|不支持|coverage_claim|"
            r"get_ui_pages|get_ui_modules",
            joined or "",
        ):
            return {
                "ok": True,
                "reason": "ui_coverage_evidence",
                "stage_id": sid,
                "ids": ids,
            }
        return {
            "ok": False,
            "reason": "ui_coverage_incomplete",
            "stage_id": sid,
            "ids": ids,
        }

    if sid in {"assert_and_deliver"}:
        # 只读任务误入此节点时：不得因缺 execution_id 卡死
        readonly = False
        if isinstance(facts, dict):
            auth = facts.get("authorization_scope") or facts.get("auth_scope") or {}
            if isinstance(auth, dict) and (
                auth.get("readonly_verify")
                or auth.get("forbid_case_execution")
                or "execute_testcase" in (auth.get("deny_actions") or [])
            ):
                readonly = True
        if readonly and not (
            ids.get("record_id") or ids.get("execution_id") or ids.get("task_execution_id")
        ):
            return {
                "ok": True,
                "reason": "readonly_assert_without_execution",
                "stage_id": sid,
                "ids": ids,
            }
        if _looks_like_tool_failure(latest, ids):
            return {
                "ok": False,
                "reason": "assert_failed",
                "stage_id": sid,
                "ids": ids,
            }
        assertion_verdict = _evaluate_assertions_payload(latest)
        if assertion_verdict is False:
            return {
                "ok": False,
                "reason": "assert_failed",
                "stage_id": sid,
                "ids": ids,
            }
        if assertion_verdict is True:
            return {
                "ok": True,
                "reason": "assert_evidence",
                "stage_id": sid,
                "ids": ids,
            }
        tr = str(ids.get("test_result") or ids.get("inner_status") or "").lower()
        if tr in {"passed", "pass"}:
            return {"ok": True, "reason": "assert_evidence", "stage_id": sid, "ids": ids}
        if re.search(
            r'(?i)"ok"\s*:\s*true|"test_result"\s*:\s*"passed"|'
            r'assert_task_postcondition[^\n]{0,120}"ok"\s*:\s*true',
            latest or "",
        ) and not re.search(r"(?i)assertions missing", latest or ""):
            return {"ok": True, "reason": "assert_evidence", "stage_id": sid, "ids": ids}
        return {"ok": False, "reason": "assert_incomplete", "stage_id": sid, "ids": ids}

    if sid in {"cleanup_data"}:
        if any(
            k in joined
            for k in (
                "cleanup_status",
                "cleanup_errors",
                "后置",
                "清理",
                "posterior_sql",
                "deleted",
            )
        ) or ids.get("cleanup_status"):
            return {"ok": True, "reason": "cleanup_done", "stage_id": sid, "ids": ids}
        if "无需清理" in joined or "no cleanup" in joined.lower():
            return {"ok": True, "reason": "cleanup_noop", "stage_id": sid}
        return {"ok": False, "reason": "cleanup_incomplete", "stage_id": sid}

    if sid in {"customize_upload", "upload"}:
        if _looks_like_tool_failure(joined, ids):
            return {"ok": False, "reason": "upload_failed", "stage_id": sid, "ids": ids}
        upload_ok = _truthy_flag(ids.get("upload_ok")) or bool(
            re.search(r'(?i)"upload_ok"\s*:\s*true', joined or "")
        )
        preview_ok = _truthy_flag(ids.get("preview_ok")) or bool(
            re.search(r'(?i)"preview_ok"\s*:\s*true', joined or "")
        )
        if upload_ok and preview_ok:
            return {
                "ok": True,
                "reason": "upload_preview_ok",
                "stage_id": sid,
                "ids": ids,
            }
        return {
            "ok": False,
            "reason": "upload_incomplete",
            "stage_id": sid,
            "ids": ids,
        }

    if sid in {"add_to_cart"}:
        if _looks_like_tool_failure(joined, ids):
            return {
                "ok": False,
                "reason": "add_to_cart_failed",
                "stage_id": sid,
                "ids": ids,
            }
        if ids.get("cart_id") or ids.get("cart_item_id"):
            return {
                "ok": True,
                "reason": "cart_bound",
                "stage_id": sid,
                "ids": ids,
            }
        return {
            "ok": False,
            "reason": "missing_cart_id",
            "stage_id": sid,
            "ids": ids,
        }

    if sid in {"submit_order"}:
        if _looks_like_tool_failure(joined, ids):
            return {
                "ok": False,
                "reason": "submit_order_failed",
                "stage_id": sid,
                "ids": ids,
            }
        if ids.get("order_sn"):
            return {"ok": True, "reason": "order_bound", "stage_id": sid, "ids": ids}
        return {
            "ok": False,
            "reason": "missing_order_sn",
            "stage_id": sid,
            "ids": ids,
        }

    if sid in {
        "fetch_conditions",
        "check_executable",
        "deliver",
    }:
        if _looks_like_tool_failure(latest, ids_latest):
            return {
                "ok": False,
                "reason": "browser_node_failed",
                "stage_id": sid,
                "ids": ids_latest,
            }
        all_blob = "\n".join(attempts) if attempts else joined
        if sid == "fetch_conditions":
            # 商品前台地址查询：禁止「任意 https / 后台页」冒充条件已齐
            try:
                from orchestrator_integration.goal_artifacts import lookup_node_gate

                gate = lookup_node_gate(
                    sid,
                    goal="",
                    facts=facts if isinstance(facts, dict) else {},
                    ids=ids,
                    blob=all_blob,
                )
                if gate is not None:
                    ok_gate, reason_gate = gate
                    return {
                        "ok": ok_gate,
                        "reason": reason_gate,
                        "stage_id": sid,
                        "ids": ids,
                        "next_hint": "check_executable" if ok_gate else "",
                    }
            except Exception:
                pass
            # 必须有入口/规则证据才算完成；纯 knowledge 旁白不得长期占住本阶段
            # 证据可来自本阶段历史工具输出或已入账 facts（非仅最新一条）
            if (
                ids.get("entry_url")
                or ids.get("product_url")
                or ids.get("env_base_url")
                or "entry_url" in all_blob
                or bool(re.search(r"https?://\S+", all_blob, re.I))
            ):
                return {
                    "ok": True,
                    "reason": "fetch_conditions_ok",
                    "stage_id": sid,
                    "ids": ids,
                    "next_hint": "check_executable",
                }
            return {
                "ok": False,
                "reason": "fetch_conditions_incomplete",
                "stage_id": sid,
                "ids": ids,
            }
        if sid == "check_executable":
            try:
                from orchestrator_integration.goal_artifacts import lookup_node_gate

                gate = lookup_node_gate(
                    sid,
                    goal="",
                    facts=facts if isinstance(facts, dict) else {},
                    ids=ids,
                    blob=all_blob,
                )
                if gate is not None:
                    ok_gate, reason_gate = gate
                    return {
                        "ok": ok_gate,
                        "reason": reason_gate,
                        "stage_id": sid,
                        "ids": ids,
                    }
            except Exception:
                pass
            probe_gap = _check_executable_probe_incomplete(all_blob, ids)
            if probe_gap:
                return {
                    "ok": False,
                    "reason": probe_gap,
                    "stage_id": sid,
                    "ids": ids,
                }
            product_url = ids.get("product_url")
            if product_url and not _specific_product_url(product_url):
                product_url = ""
            if (
                _truthy_flag(ids.get("page_ok"))
                or product_url
                or "page_ok" in all_blob
                or "page_ok" in all_blob.lower()
            ):
                return {
                    "ok": True,
                    "reason": "check_executable_ok",
                    "stage_id": sid,
                    "ids": ids,
                }
            return {
                "ok": False,
                "reason": "check_executable_incomplete",
                "stage_id": sid,
                "ids": ids,
            }
        if sid in {"deliver"} and all_blob.strip():
            try:
                from orchestrator_integration.execution_evidence import (
                    acceptance_from_records,
                    collect_execution_records,
                )

                structured = acceptance_from_records(
                    sid, collect_execution_records(attempts)
                )
                if structured is not None:
                    structured.setdefault("ids", ids)
                    return structured
            except Exception:
                pass
            compact_blob = (all_blob or "").replace(" ", "")
            if (
                '"reference_content":true' in compact_blob
                and "execution_audit" not in all_blob
                and "browser_observation" not in all_blob
            ):
                return {
                    "ok": False,
                    "reason": "knowledge_not_page_evidence",
                    "stage_id": sid,
                    "ids": ids,
                }
            return {
                "ok": False,
                "reason": "missing_business_assertions",
                "stage_id": sid,
                "ids": ids,
            }
        return {"ok": False, "reason": "no_tool_output", "stage_id": sid}

    return {"ok": False, "reason": "unknown_orch_node", "stage_id": sid}


def resolve_test_result_from_ids(ids: Dict[str, Any]) -> Optional[str]:
    """仅从明确测试态推导 passed/failed；外层 success 不算通过（F01／F02）。"""

    def _failed_steps() -> bool:
        try:
            return int(ids.get("failed_steps") or 0) > 0
        except (TypeError, ValueError):
            return False

    explicit = ids.get("test_result")
    if explicit not in (None, ""):
        val = str(explicit).lower()
        if _failed_steps():
            return "failed"
        if val in {"passed", "pass"}:
            return "passed"
        if val in {"failed", "fail"}:
            return "failed"
        if val == "error":
            return "error"
        if val == "skipped":
            return "skipped"
        # UI 执行器常把 test_result/status 写成 success：不等于 passed
        return None

    inner = str(ids.get("inner_status") or "").lower()
    if _failed_steps() or inner in {"failed", "fail"}:
        return "failed"
    if inner in {"passed", "pass"}:
        return "passed"
    if inner == "error":
        return "error"
    if inner == "skipped":
        return "skipped"
    # 外层 status=success／failed：不映射为测试通过
    return None


def merge_ids_into_facts(
    facts: Dict[str, Any],
    ids: Dict[str, Any],
    *,
    skill_name: str = "",
    tool_succeeded: bool = True,
) -> Tuple[Dict[str, Any], str]:
    """把执行标识与节点输出写入 facts；调用 success ≠ 测试 passed。"""
    out = dict(facts or {})
    note = ""
    if ids.get("testcase_id") or ids.get("case_id"):
        case_id = ids.get("testcase_id") or ids.get("case_id")
        source = "ui_testcase"
        if ids.get("task_execution_id") and not ids.get("record_id"):
            source = "api_interface_case"
        out["case_ref"] = make_case_ref(
            source_type=source,
            case_id=case_id,
            project_id=(out.get("case_ref") or {}).get("project_id")
            if isinstance(out.get("case_ref"), dict)
            else None,
        )
    if any(k in ids for k in ("record_id", "execution_id", "task_execution_id")):
        out = bind_execution_ref(
            out,
            execution_id=ids.get("execution_id") or ids.get("task_execution_id"),
            record_id=ids.get("record_id"),
            case_ref=out.get("case_ref")
            if isinstance(out.get("case_ref"), dict)
            else None,
            status="running",
            skill_name=skill_name,
        )
        if ids.get("task_execution_id"):
            out["task_execution_id"] = ids.get("task_execution_id")

    for k in _FACT_VALUE_KEYS:
        if k in {
            "testcase_id",
            "case_id",
            "record_id",
            "execution_id",
            "task_execution_id",
            "test_result",
            "status",
            "failed_steps",
            "passed_steps",
        }:
            continue
        if k in ids and ids[k] not in (None, ""):
            out[k] = ids[k]
            # 结构化溯源（F12）
            from orchestrator_integration.task_orchestrator.execution_refs import (
                _now as _fact_now,
            )

            sources = dict(out.get("fact_sources") or {})
            sources[k] = {
                "value": ids[k],
                "skill_name": skill_name or "",
                "updated_at": _fact_now(),
            }
            out["fact_sources"] = sources

    test_result = resolve_test_result_from_ids(ids)
    if test_result:
        out = update_execution_status(
            out, status="completed", test_result=test_result
        )
    note = call_success_is_not_test_pass(tool_succeeded, out.get("test_result"))
    outer = str(ids.get("status") or "").lower()
    if tool_succeeded or outer in _TOOL_CALL_SUCCESS:
        if not test_result:
            note = note or (
                "工具调用 succeeded 仅表示受理/调用成功，不是测试通过。"
                "须读取本次 execution_id 对应断言与业务终态后再判定 passed/failed。"
            )
    return out, note


def expand_commission_skills(commission: Any, skills: Set[str]) -> None:
    if commission is None or not skills:
        return
    try:
        commission.primary_skills = frozenset(
            set(commission.primary_skills or []) | set(skills)
        )
        commission.granted_auxiliary = set(commission.granted_auxiliary or []) | set(
            skills
        )
    except Exception:
        pass


def advance_orchestrator_on_task(
    task,
    *,
    tool_results: Optional[List[str]] = None,
    force: bool = False,
    failed: bool = False,
) -> Dict[str, Any]:
    """编排路径阶段推进：同步 TaskPlan、扩权下一节点 Skill、写回 facts。"""
    from django.utils import timezone

    from orchestrator_integration.models import AgentTask
    from orchestrator_integration.agent_runtime import append_event

    # 取消中禁止推进：避免 Stop 后在途 finalize 锁库数分钟
    if str(getattr(task, "status", "") or "") == "cancelling" and not force:
        return {
            "advanced": False,
            "current_stage": getattr(task, "current_stage", "") or "",
            "reason": "task_cancelling",
        }

    facts = dict(task.facts or {})
    if not facts.get("goal"):
        facts["goal"] = str(getattr(task, "goal", "") or "")
    raw_plan = facts.get("task_plan")
    if not isinstance(raw_plan, dict):
        return {
            "advanced": False,
            "current_stage": task.current_stage or "",
            "reason": "no_task_plan",
        }
    plan = plan_from_dict(raw_plan)
    # 与 DB current_stage 对齐
    cur_stage = task.current_stage or plan.current_node
    if cur_stage and cur_stage != plan.current_node:
        for n in plan.nodes:
            if n.node_id == cur_stage:
                plan.current_node = cur_stage
                if n.status not in {NODE_DONE, NODE_FAILED}:
                    n.status = NODE_RUNNING
                break

    cur = plan.current()
    if cur is None:
        return {
            "advanced": False,
            "current_stage": plan.current_node or "",
            "reason": "no_current_node",
        }

    verdict = orch_node_acceptance(cur.node_id, tool_results, facts=facts)
    # 合并本轮提取到的 ids 进 facts（推进前后都登记）
    ids = verdict.get("ids") or extract_execution_ids(
        "\n".join(str(x) for x in (tool_results or []) if x)
    )
    facts, note = merge_ids_into_facts(facts, ids, tool_succeeded=True)
    # 发现结果入账（即使本轮未推进，也保留模块/用例/URL 证据）
    try:
        from orchestrator_integration.execute_flow_guard import (
            absorb_discovery_into_facts,
        )

        joined_for_absorb = "\n".join(str(x) for x in (tool_results or []) if x)
        absorb_cmd = ""
        absorb_op = ""
        absorb_skill = ""
        absorb_ok: Optional[bool] = None
        for raw in tool_results or []:
            try:
                payload = json.loads(str(raw)) if isinstance(raw, str) else raw
            except Exception:
                payload = None
            if not isinstance(payload, dict):
                continue
            absorb_op = str(
                payload.get("operation_id") or absorb_op or ""
            )
            st = str(payload.get("status") or "").lower()
            if st in {"succeeded", "success", "ok"}:
                absorb_ok = True
            elif st in {"failed", "error", "blocked"} and absorb_ok is None:
                absorb_ok = False
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            ev = (
                payload.get("evidence")
                if isinstance(payload.get("evidence"), dict)
                else {}
            )
            absorb_cmd = str(
                data.get("command")
                or ev.get("command")
                or payload.get("command")
                or absorb_cmd
                or ""
            )
            absorb_skill = str(
                data.get("skill_name")
                or ev.get("skill_name")
                or payload.get("skill_name")
                or absorb_skill
                or ""
            )
            # ToolResult summary 常含 --action …
            if not absorb_cmd and payload.get("summary"):
                absorb_cmd = str(payload.get("summary") or "")[:240]
        # 正文里兜底提取 action
        if not absorb_cmd:
            m = re.search(
                r"(?i)(?:--action\s+)?(get_modules|get_testcases|get_testcase_detail"
                r"|list_testcases|get_testcase)\b[^\n]{0,120}",
                joined_for_absorb,
            )
            if m:
                absorb_cmd = m.group(0)
        facts = absorb_discovery_into_facts(
            facts,
            joined_for_absorb,
            skill_name=absorb_skill,
            command=absorb_cmd,
            stage_id=str(cur.node_id or ""),
            tool_succeeded=absorb_ok,
            operation_id=absorb_op,
        )
    except Exception:
        pass

    if not force and not failed and not verdict.get("ok"):
        # 仍写回已提取 facts（标识尽早绑定）
        AgentTask.objects.filter(pk=task.pk).update(
            facts=facts, updated_at=timezone.now()
        )
        task.facts = facts
        return {
            "advanced": False,
            "current_stage": cur.node_id,
            "reason": "stage_not_accepted",
            "verdict": verdict,
            "note": note,
        }

    from_id = cur.node_id
    # 推进前：若下一节点缺少 input_refs，硬拦（force 可越过）
    if verdict.get("ok") and not failed and not force:
        try:
            from orchestrator_integration.task_orchestrator.gates import (
                check_input_refs,
            )

            probe = advance_plan_node(
                plan_from_dict(plan.to_dict()),
                accepted=True,
                failed=False,
            )
            nxt_probe = probe.current()
            if nxt_probe and nxt_probe.node_id != from_id:
                gate_err = check_input_refs(probe, nxt_probe, facts)
                if gate_err:
                    AgentTask.objects.filter(pk=task.pk).update(
                        facts=facts, updated_at=timezone.now()
                    )
                    task.facts = facts
                    return {
                        "advanced": False,
                        "current_stage": from_id,
                        "reason": "input_refs_blocked",
                        "verdict": verdict,
                        "gate_error": gate_err,
                        "note": note,
                    }
        except Exception:
            pass

    plan = advance_plan_node(
        plan, accepted=bool(verdict.get("ok") or force), failed=failed
    )
    activated = set(facts.get("activated_fallbacks") or [])
    mount = apply_orchestrator_mount(plan, activated_fallbacks=activated)
    facts["task_plan"] = plan.to_dict()
    facts["strategy_version"] = STRATEGY_VERSION
    facts["activated_fallbacks"] = sorted(activated | set(mount.activated_fallbacks))
    # 无 UI 用例 → 浏览器只读回退：推进时激活一次性计划
    if (
        (verdict.get("browser_oneshot") or verdict.get("reason") == "browser_fallback")
        and not failed
    ):
        facts["query_outcome"] = facts.get("query_outcome") or "browser_fallback"
        try:
            from orchestrator_integration.execution_loop_control import (
                ensure_browser_oneshot_plan,
            )

            task.facts = facts
            ensure_browser_oneshot_plan(task)
            facts = dict(task.facts or facts)
        except Exception:
            facts["browser_oneshot"] = {
                "active": True,
                "mode": "readonly_reachability",
                "attempts": 0,
                "max_attempts": 4,
            }
    completed = set(facts.get("completed_stage_ids") or [])
    # 有冲突/详情失败/列表失败时禁止把当前节点标 passed
    disc_hb = (
        facts.get("discovery_evidence")
        if isinstance(facts.get("discovery_evidence"), dict)
        else {}
    )
    hard_block = bool(
        facts.get("data_conflict")
        or facts.get("detail_read_failed")
        or (
            disc_hb.get("list_query_failed")
            and not (
                disc_hb.get("list_query_ok") and disc_hb.get("list_case_ids")
            )
        )
    )
    if (
        from_id
        and (verdict.get("ok") or force)
        and not failed
        and not hard_block
    ):
        completed.add(from_id)
        try:
            from orchestrator_integration.execute_flow_guard import (
                sync_structured_results,
                update_checkpoint_evidence,
            )

            disc_ev = dict(facts.get("discovery_evidence") or {})
            struct_ev = dict(facts.get("structured_results") or {})
            facts = update_checkpoint_evidence(
                facts,
                stage_id=from_id,
                status="passed",
                evidence={
                    "reason": verdict.get("reason") or "accepted",
                    "summary": str(verdict.get("reason") or "accepted")[:200],
                    "op_kind": from_id,
                    "object_id": str(
                        ids.get("case_id")
                        or ids.get("testcase_id")
                        or ids.get("module_id")
                        or ""
                    ),
                    "detail_reads": list(disc_ev.get("detail_reads") or [])[:10],
                    "case_ids": list(
                        struct_ev.get("case_ids")
                        or disc_ev.get("list_case_ids")
                        or disc_ev.get("case_ids")
                        or []
                    )[:10]
                    if (
                        struct_ev.get("list_query_ok")
                        or disc_ev.get("list_query_ok")
                        or from_id != "query_cases"
                    )
                    else [],
                    "first_case_id": struct_ev.get("first_case_id")
                    or disc_ev.get("first_case_id"),
                    "list_operation_id": struct_ev.get("list_operation_id")
                    or disc_ev.get("list_operation_id")
                    or verdict.get("list_operation_id")
                    or "",
                    "detail_operation_ids": list(
                        struct_ev.get("detail_operation_ids")
                        or disc_ev.get("detail_operation_ids")
                        or verdict.get("detail_operation_ids")
                        or []
                    )[:10],
                    "modules_operation_id": struct_ev.get("modules_operation_id")
                    or disc_ev.get("modules_operation_id")
                    or verdict.get("modules_operation_id")
                    or "",
                    "kb_grade": (
                        (facts.get("kb_rules_assessment") or {}).get("grade")
                        if isinstance(facts.get("kb_rules_assessment"), dict)
                        else ""
                    )
                    or verdict.get("kb_grade")
                    or "",
                    "screenshot_confirmed": int(
                        struct_ev.get("screenshot_confirmed") or 0
                    ),
                    "ids": {
                        k: ids.get(k)
                        for k in (
                            "case_id",
                            "testcase_id",
                            "module_id",
                            "execution_id",
                            "record_id",
                        )
                        if ids.get(k) not in (None, "")
                    },
                },
                reason=str(verdict.get("reason") or "accepted"),
            )
            facts = sync_structured_results(facts)
        except Exception:
            pass
    elif hard_block and from_id:
        try:
            from orchestrator_integration.execute_flow_guard import (
                sync_structured_results,
                update_checkpoint_evidence,
            )

            block_reason = (
                "data_conflict"
                if facts.get("data_conflict")
                else (
                    "detail_read_failed"
                    if facts.get("detail_read_failed")
                    else "list_query_failed"
                )
            )
            facts = update_checkpoint_evidence(
                facts,
                stage_id=from_id,
                status="blocked" if block_reason == "data_conflict" else "failed",
                evidence={
                    "reason": block_reason,
                    "conflict": facts.get("data_conflict"),
                    "summary": "归属冲突、列表失败或详情失败，不得标检查点通过",
                    "list_failed_operation_id": disc_hb.get(
                        "list_failed_operation_id"
                    )
                    or "",
                },
                reason=block_reason,
            )
            facts = sync_structured_results(facts)
        except Exception:
            pass
    if failed:
        failed_ids = set(facts.get("failed_stage_ids") or [])
        failed_ids.add(from_id)
        facts["failed_stage_ids"] = sorted(failed_ids)
        # 主流程失败仍可能转到 cleanup
        if plan.current_node == "cleanup_data" and plan.status == TASK_RUNNING:
            facts["main_flow_failed"] = True
    facts["completed_stage_ids"] = sorted(completed)

    new_version = int(task.plan_version or 1) + 1
    budget = dict(task.budget or {})
    plan_just_done = bool(
        plan.status == "done"
        and from_id
        and (verdict.get("ok") or force)
        and not failed
    )
    if (plan.status == TASK_RUNNING and plan.current_node != from_id) or plan_just_done:
        # 查询前台地址：未拿到匹配商品+前台 URL 时禁止灌业务进度
        allow_biz = True
        try:
            from orchestrator_integration.goal_artifacts import (
                evaluate_lookup_artifacts,
                is_product_frontend_lookup_goal,
            )

            if is_product_frontend_lookup_goal("", facts):
                arts = evaluate_lookup_artifacts(
                    goal="", facts=facts, ids=ids
                )
                facts["business_artifacts"] = {
                    "matched_product": arts.get("matched_product") or {},
                    "frontend_url": arts.get("frontend_url") or "",
                    "target_url_key": arts.get("target_url_key") or "",
                    "status": arts.get("status") or "missing",
                    "note": "工具 succeeded ≠ 业务产物完成",
                }
                if from_id in {"check_executable", "deliver", "verify_deliver"} and not arts.get(
                    "complete"
                ):
                    allow_biz = False
        except Exception:
            allow_biz = True
        if allow_biz:
            done = int(budget.get("completed_business_steps") or 0) + 1
            expected = int(
                budget.get("expected_business_steps") or plan.estimated_nodes or 0
            )
            budget["completed_business_steps"] = (
                min(done, expected) if expected else done
            )
            try:
                from orchestrator_integration.execution_loop_control import (
                    mark_business_progress,
                )

                mark_business_progress(task)
            except Exception:
                pass
        else:
            facts["business_progress_blocked"] = (
                "lookup_frontend_url_incomplete: 未匹配目标商品/前台 URL，"
                "不增加 completed_business_steps"
            )

    auth = dict(task.auth_scope or {})
    auth.update(mount.to_auth_scope_patch())

    nxt = plan.current_node
    advanced = nxt != from_id or plan.status in {TASK_FAILED, "done"}
    # 「推进到下一节点」才算 advanced；同节点等待不算
    node_changed = nxt != from_id

    AgentTask.objects.filter(pk=task.pk).update(
        current_stage=nxt or from_id,
        plan_version=new_version if node_changed else task.plan_version,
        budget=budget,
        facts=facts,
        auth_scope=auth,
        # 节点只记录计划进度。completed/failed 由 apply_acceptance 在步骤落库后提交。
        # 计划 done 时若先写成 completed，后续步骤和验收会被当成迟到回包丢掉。
        status=task.status,
        updated_at=timezone.now(),
    )
    task.current_stage = nxt or from_id
    if node_changed:
        task.plan_version = new_version
    task.budget = budget
    task.facts = facts
    task.auth_scope = auth

    remount_skills = set(mount.skill_allowlist)
    evt = None
    if node_changed:
        evt = append_event(
            task,
            "stage_changed",
            status="running" if plan.status == TASK_RUNNING else plan.status,
            payload={
                "from_stage": from_id,
                "to_stage": nxt,
                "plan_version": task.plan_version,
                "verdict": verdict,
                "remount_skills": sorted(remount_skills),
                "orchestrator": True,
                "main_flow_failed": bool(facts.get("main_flow_failed")),
                "note": note,
            },
        )
    return {
        "advanced": node_changed,
        "from_stage": from_id,
        "current_stage": nxt or from_id,
        "plan_version": task.plan_version,
        "verdict": verdict,
        "remount_skills": sorted(remount_skills),
        "orchestrator": True,
        "plan_status": plan.status,
        "event": evt,
        "note": note,
        "reason": "orch_advanced" if node_changed else "orch_same_node",
    }


def apply_remount_to_context(remount_skills: List[str] | Set[str]) -> None:
    """同轮扩权：更新 commission + telemetry（execute_skill_script 以 commission 为准）。

    同时持久化到任务 auth_scope/facts，避免同轮 granted 后门禁仍读空主类。
    若原分区为 kb_qa，获批执行类 Skill 后提升 zone，使分区越权门与白名单一致放行。
    """
    skills = {s for s in (remount_skills or []) if s}
    if not skills:
        return
    try:
        from orchestrator_integration.skill_governance import (
            elevate_zone_for_authorized_execute,
        )
        from orchestrator_integration.telemetry_context import get_telemetry_context

        ctx = get_telemetry_context()
        persisted = {"ok": True, "retry_blocked_step": False}
        task = None
        try:
            from orchestrator_integration.models import AgentTask
            from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
                persist_granted_skills,
            )

            if getattr(ctx, "runtime_task_id", None):
                task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
            if task is not None:
                persisted = persist_granted_skills(
                    task, skills, commission=ctx.commission
                )
        except Exception:
            persisted = {"ok": False, "retry_blocked_step": False}

        # 有任务时必须先落库成功，才更新内存授权
        if task is not None and not persisted.get("ok"):
            return

        expand_commission_skills(ctx.commission, skills)
        ctx.granted_skills = set(ctx.granted_skills or []) | skills
        if ctx.orchestrator_mount is not None:
            try:
                ctx.orchestrator_mount.skill_allowlist = set(
                    ctx.orchestrator_mount.skill_allowlist or []
                ) | skills
                ctx.orchestrator_mount.activated_fallbacks = set(
                    getattr(ctx.orchestrator_mount, "activated_fallbacks", None)
                    or []
                ) | skills
            except Exception:
                pass
        # kb_qa → browser/execute：否则同轮重试仍被「禁止 execute」硬拦
        try:
            live = set(ctx.granted_skills or [])
            if ctx.commission is not None:
                live |= set(ctx.commission.effective_allowlist() or [])
            ctx.zone = elevate_zone_for_authorized_execute(
                ctx.zone or "",
                authorized_skills=live,
                mount_execute=True,
            )
        except Exception:
            pass
        if task is not None and persisted.get("retry_blocked_step"):
            try:
                facts = dict(getattr(task, "facts", None) or {})
                facts["expansion_awaiting_retry"] = True
                facts["auth_gate_reject_streak"] = 0
                task.facts = facts
                type(task).objects.filter(pk=task.pk).update(facts=facts)
            except Exception:
                pass
    except Exception:
        pass
