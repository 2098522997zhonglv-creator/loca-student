"""Browser-test observations and delivery, stored in the existing AgentTask facts.

A completed test run may contain failed business assertions. A rejected cart
mutation is evidence for that row, not a request to debug another product.
"""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse


def contract_for_goal(goal: str):
    if not re.search(r"测试|验收|验证|test", goal or "", re.I) or not re.search(r"加购|购物车|add.to.cart", goal or "", re.I):
        return None
    # Upload/checkout contracts remain with their existing executors. This
    # adapter handles browser cart tests, never infers an unobserved upload.
    if re.search(r"上传|传图|upload photo", goal, re.I):
        return None
    # This delivery adapter is only for a single-product cart test. Checkout,
    # orders and multiple products must retain their full existing task plan.
    actions = re.sub(r"(?:不|不要|禁止|无需)(?:提交订单|下单|支付|付款)", "", goal)
    if re.search(r"提交订单|下单|支付|付款|checkout|place.?order|\bpay\b", actions, re.I):
        return None
    if len(set(re.findall(r"/[A-Za-z0-9_/-]+-pdp-\d+", goal))) > 1:
        return None
    urls = re.findall(r"https?://[^\s，,；;）)]+", goal)
    if not urls:
        return None
    path = re.search(r"/[A-Za-z0-9_/-]+-pdp-\d+", goal)
    target = urljoin(urls[0], path.group(0)) if path else urls[0]
    if urlparse(target).path in {"", "/"}:
        return None  # Product-discovery tasks keep their existing planning path.
    values = list(dict.fromkeys(re.findall(r"(?:文本|text)(?:\s*[:：=]\s*|\s+)[\"'“]?([\w.-]+)", goal, re.I)))
    rows = [{"key": f"row-{i+1}", "value": value} for i, value in enumerate(values)] or [{"key": "row-1", "value": ""}]
    colors = {value: color.strip() for color, value in re.findall(
        r"(?:颜色|color)\s*[:：=]?\s*([\w -]+?)\s*[、,，]\s*(?:文本|text)(?:\s*[:：=]\s*|\s+)[\"'“]?([\w.-]+)", goal, re.I)}
    quantity = re.search(r"数量\s*(?:各)?\s*(\d+)", goal)
    for row in rows:
        row.update(color=colors.get(row["value"], ""), quantity=int(quantity.group(1)) if quantity else None)
    return {
        "target_url": target, "expected_rows": rows, "rows": {}, "sources": [],
        "knowledge_checked": False, "page_checked": False,
        "requires_empty_check": bool(re.search(r"为空|空文本|空值|empty", goal, re.I)),
        "empty_check": None, "cart_readback": None, "last_inputs": [],
        "requires_screenshot": "截图" in goal, "artifacts": [],
        "no_extras": bool(re.search(r"(?:无需|不要|不加|不需).{0,8}(?:配件|包装)", goal)),
    }


def _expected_rows(state) -> list:
    rows = state.get("expected_rows") if isinstance(state, dict) else None
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _result_rows(state) -> dict:
    rows = state.get("rows") if isinstance(state, dict) else None
    return rows if isinstance(rows, dict) else {}


def is_login_or_list_page(plan) -> bool:
    """inspect_form 停在登录页或后台列表时，不是商品表单。"""
    if not isinstance(plan, dict):
        return False
    kind = str(plan.get("page_kind") or "").strip().lower()
    if kind in {"login", "list", "admin_list"}:
        return True
    message = str(plan.get("message") or "")
    return "登录页" in message and "列表" in message


def observe(state: dict, *, tool_name: str, result: dict, command: str = "") -> dict:
    state = dict(state)
    data = result.get("data") or {}
    plan = data.get("browser_plan") or {}
    if is_login_or_list_page(plan):
        return state
    raw = str(data.get("raw_text") or "")
    if tool_name == "knowledge_search" and result.get("status") == "succeeded" and raw:
        state["knowledge_checked"] = True
        sources = re.findall(r"来源[:：]\s*([^\n)）]+)", raw)
        state["sources"] = list(dict.fromkeys(state.get("sources", []) + sources))[:15]
    if plan:
        state["form_plan"] = {k: plan[k] for k in ("action", "status", "bindings", "message", "snapshot", "duration_ms") if k in plan}
        if state.get("requires_empty_check") and isinstance(plan.get("empty_check"), dict):
            state["empty_check"] = {**plan["empty_check"], "operation_id": result["operation_id"]}
    obs = data.get("browser_observation")
    if not isinstance(obs, dict):
        return state
    page_url = str(obs.get("page_url") or "")
    target_url = str(state.get("target_url") or "")
    navigated = any(r.get("action") == "navigation" and 200 <= r.get("http_status", 0) < 300 for r in obs.get("responses", []))
    if target_url and page_url.rstrip("/") == target_url.rstrip("/") and navigated and obs.get("ready") in {"interactive", "complete"}:
        state["page_checked"] = True
    state["last_inputs"] = obs.get("input_values") or []
    state["artifacts"] = list({x["url"]: x for x in state.get("artifacts", []) + (data.get("artifacts") or []) if isinstance(x, dict) and x.get("url")}.values())
    if state.get("requires_empty_check") and re.search(r"\.click\(|click\(", command):
        errors = obs.get("empty_validation_errors") or (obs.get("validation_errors") if obs.get("empty_validation_blocked") and not obs.get("cart_writes_started") else [])
        if errors:
            state["empty_check"] = {"passed": True, "errors": errors, "operation_id": result["operation_id"]}
    for response in obs.get("responses") or []:
        if response.get("action") != "cart":
            continue
        if response.get("method") == "GET" and response.get("http_status") == 200 and "cart_count" in response:
            state["cart_readback"] = {**response, "operation_id": result["operation_id"]}
        if response.get("method") not in {"POST", "PUT", "PATCH"} or response.get("success") is None:
            continue
        inputs = response.get("request_values") or state.get("last_inputs") or []
        result_rows = _result_rows(state)
        state["rows"] = result_rows
        for row in _expected_rows(state):
            if row.get("value") and row["value"] not in inputs:
                continue
            if ((row.get("color") and row["color"] not in inputs)
                    or (row.get("quantity") is not None and str(response.get("request_quantity")) != str(row["quantity"]))):
                deviation = {**response, "row_key": row.get("key"), "operation_id": result["operation_id"], "expected": row}
                attempts = list(state.get("invalid_attempts") or [])
                if not any(x.get("operation_id") == deviation["operation_id"] and x.get("row_key") == row.get("key") for x in attempts):
                    attempts.append(deviation)
                state["invalid_attempts"] = attempts
                continue
            # Once this row has an explicit non-retryable outcome, later
            # diagnostic calls cannot erase it or silently declare success.
            row_key = row.get("key")
            previous = result_rows.get(row_key)
            if previous and not previous.get("retryable"):
                continue
            result_rows[row_key] = {
                **response, "operation_id": result["operation_id"],
                "result": "passed" if response["success"] else "failed",
                "preview": response.get("previews") or [],
            }
    # Some storefronts render the known empty cart without a new API request.
    # Explicitly rejected writes plus an observed empty cart page are valid
    # negative-test evidence. They can never establish a successful cart row.
    result_rows = _result_rows(state)
    if (not state.get("cart_readback") and obs.get("cart_empty") and navigated
            and target_url
            and urlparse(page_url).netloc == urlparse(target_url).netloc
            and urlparse(page_url).path.rstrip("/") in {"/cart", "/cart/index"}
            and _expected_rows(state)
            and all((result_rows.get(r.get("key")) or {}).get("result") == "failed"
                    and not (result_rows.get(r.get("key")) or {}).get("retryable")
                    for r in _expected_rows(state))):
        state["cart_readback"] = {"http_status": 200, "cart_count": 0, "operation_id": result["operation_id"],
                                  "observed_via": "rendered_cart_page", "page_url": page_url}
    return state


def delivery_ready(state: dict) -> bool:
    result_rows = _result_rows(state)
    expected_rows = _expected_rows(state)
    passed = [x for x in result_rows.values() if isinstance(x, dict) and x.get("result") == "passed"]
    cart = state.get("cart_readback") or {}
    # A transport success cannot finish a positive cart test with an empty cart
    # or without an observed business identifier.
    if passed and (cart.get("cart_count", 0) != len(passed) or not any(
        (x.get("identifiers") or {}).get("cart_id") or (x.get("identifiers") or {}).get("cart_item_id")
        for x in passed + [cart]
    )):
        return False
    # A positive result needs row-level cart evidence as well as a count.
    if passed and any(not any(row.get("value") in item.get("values", [])
                              and (not row.get("color") or row["color"] in item.get("values", []))
                              and str(item.get("quantity")) == str(row.get("quantity") or 1)
                              for item in cart.get("cart_items", []))
                      for row in expected_rows if row.get("value")):
        return False
    return bool(
        state.get("knowledge_checked") and state.get("page_checked")
        and (not state.get("requires_empty_check") or state.get("empty_check"))
        and all(
            r.get("key") in result_rows
            and not (result_rows.get(r.get("key")) or {}).get("retryable")
            for r in expected_rows
        )
        and state.get("cart_readback")
        and (not state.get("requires_screenshot") or state.get("artifacts"))
    )


def plan_precondition_error(state: dict, plan: dict) -> str:
    """Reject an incomplete write plan before it can mutate the cart.

    Read-only knowledge retrieval and page inspection may run independently,
    but the batched cart action must consume their verified outputs and cover
    every still-pending parameter row in the current task contract.
    """
    if not isinstance(plan, dict) or plan.get("action") != "run_form_test":
        return ""
    if not state.get("knowledge_checked"):
        return "前置条件未满足：先查询并记录本任务需要的知识库规则，再执行加购。"
    if not state.get("page_checked"):
        return "前置条件未满足：先检查本任务目标商品页及表单，再执行加购。"

    target = urlparse(state.get("target_url") or "")
    if not plan.get("url"):
        return "加购计划缺少目标商品页；请绑定本任务已检查的 URL。"
    candidate = urlparse(
        urljoin(state.get("target_url") or "", str(plan.get("url") or ""))
    )
    if not target.netloc or (
        candidate.netloc,
        candidate.path.rstrip("/"),
    ) != (target.netloc, target.path.rstrip("/")):
        return "计划目标与本任务已确认的商品页不一致；请修正目标页后再执行。"

    if (
        state.get("requires_empty_check")
        and not (state.get("empty_check") or {}).get("passed")
        and not plan.get("empty_check")
    ):
        return "本任务要求先验证必填项为空时的拦截；请在同一批次计划中包含 empty_check。"
    if state.get("no_extras") and not plan.get("no_extras"):
        return "本任务要求不选额外配件/包装；请在计划中明确 no_extras。"

    expected = {row["key"]: row for row in _expected_rows(state) if row.get("key")}
    completed = _result_rows(state)
    pending = {
        key
        for key in expected
        if key not in completed or (completed.get(key) or {}).get("retryable")
    }
    if not pending:
        return "所有参数行都已有终态；不要再次运行加购计划，继续缺失的核验或结果交付。"
    planned = plan.get("rows") or []
    planned_keys = [row.get("key") for row in planned if isinstance(row, dict)]
    if len(planned_keys) != len(planned) or len(planned_keys) != len(set(planned_keys)):
        return "参数计划缺少唯一行标识；请按任务参数行重新生成批量计划。"
    if set(planned_keys) != pending:
        return "批量计划未覆盖全部未完成参数行，或包含已完成行；请仅提交所有待执行行一次。"
    if any(
        row != expected.get(row.get("key"))
        for row in planned
        if isinstance(row, dict)
    ):
        return "参数计划与用户确认的颜色/文本/数量不一致；请按原任务参数修正。"
    return ""


def directive(state: dict) -> str:
    result_rows = _result_rows(state)
    failures = [
        x for x in result_rows.values()
        if isinstance(x, dict) and x.get("result") == "failed" and not x.get("retryable")
    ]
    deviations = state.get("invalid_attempts") or []
    if not result_rows and not deviations:
        return ""
    expected_rows = _expected_rows(state)
    pending = [
        (f"颜色 {r['color']}，" if r.get("color") else "")
        + f"文本 {r.get('value') or r.get('key')}"
        + (f"，数量 {r['quantity']}" if r.get("quantity") else "")
        for r in expected_rows
        if r.get("key") not in result_rows
        or (result_rows.get(r.get("key")) or {}).get("retryable")
    ]
    if pending:
        if deviations:
            return "实际请求参数与目标行不一致，尚未完成目标参数行。使用精确选项匹配（exact:true 或完整文本正则，Blue 不能匹配 Sky Blue），补做：" + "；".join(pending) + "。保留偏差记录，不重放已完成的正确参数行。"
        return ("该行已有不可重试的真实业务失败。" if failures else "已有参数行完成加购。") + "保留已有证据，直接执行剩余参数行：" + "、".join(pending) + "。不要重放已完成行、查询同一错误或切换对照商品。使用稳定定位器，将剩余行用循环/try-finally 连续完成。"
    if not state.get("cart_readback"):
        return "所有参数行已有结果。现在仅回读本会话购物车并截图，随后交付中文逐项结果。不要再次加购或继续诊断。"
    if state.get("requires_screenshot") and not state.get("artifacts"):
        return "购物车已回读，现在保存当前购物车截图后交付；不要重新加购或诊断。"
    return "证据已齐，交付测试报告。业务失败必须如实报告，不能编造购物车标识。"


def guard_command(state: dict, command: str) -> str:
    terminal = [
        r for r in _result_rows(state).values()
        if isinstance(r, dict) and not r.get("retryable")
    ]
    if not terminal:
        return ""
    target_url = str(state.get("target_url") or "")
    if not target_url:
        return ""
    target = urlparse(target_url)
    for candidate in re.findall(r"\.goto\(\s*['\"]([^'\"]+)", command):
        url = urlparse(urljoin(target_url, candidate))
        if url.netloc != target.netloc or ("-pdp-" in url.path and url.path != target.path):
            return directive(state)
    mutates_cart = bool((re.search(r"add[-_ ]?cart|add to cart", command, re.I) and re.search(r"\.click\(", command)) or re.search(r"method\s*:\s*['\"](?:POST|PUT|PATCH)", command, re.I))
    if not mutates_cart:
        return ""
    result_rows = _result_rows(state)
    pending = [r for r in _expected_rows(state) if r.get("key") not in result_rows]
    if any(r.get("value") and r.get("value") in command for r in pending):
        return ""
    if any(r.get("value") and r.get("value") in state.get("last_inputs", []) for r in pending):
        return ""
    return directive(state)


def _checkpoint_evidence_bound(state: dict, node_id: str) -> bool:
    """检查点须绑定可追溯证据，工具 succeeded 本身不够。"""
    if node_id == "fetch_conditions":
        return bool(
            state.get("knowledge_checked")
            and (state.get("sources") or state.get("target_url"))
        )
    if node_id == "check_executable":
        plan = state.get("form_plan") or {}
        has_page = bool(state.get("page_checked"))
        has_trace = bool(
            plan.get("bindings")
            or plan.get("snapshot")
            or state.get("artifacts")
            or state.get("inspect_url")
        )
        return has_page and has_trace
    if node_id == "add_to_cart":
        result_rows = _result_rows(state)
        return all(
            r.get("key") in result_rows
            and not (result_rows.get(r.get("key")) or {}).get("retryable")
            and (result_rows.get(r.get("key")) or {}).get("operation_id")
            for r in _expected_rows(state)
        )
    if node_id == "verify_deliver":
        return bool(state.get("report_prepared") and delivery_ready(state))
    return False


def completed_nodes(state: dict) -> list[str]:
    nodes = []
    if _checkpoint_evidence_bound(state, "fetch_conditions"):
        nodes.append("fetch_conditions")
    if _checkpoint_evidence_bound(state, "check_executable"):
        nodes.append("check_executable")
    if _checkpoint_evidence_bound(state, "add_to_cart"):
        if not state.get("requires_empty_check") or state.get("empty_check"):
            nodes.append("add_to_cart")
    if _checkpoint_evidence_bound(state, "verify_deliver"):
        nodes.append("verify_deliver")
    return nodes


def report(state: dict) -> str:
    def cell(value):
        return re.sub(r"\s+", " ", str(value)).strip().replace("|", "\\|")

    result_rows = _result_rows(state)
    empty_check = state.get("empty_check") if isinstance(state.get("empty_check"), dict) else {}
    failed = any(
        isinstance(row, dict) and row.get("result") == "failed" for row in result_rows.values()
    ) or bool(empty_check and not empty_check.get("passed"))
    lines = ["真实测试已执行并完成核验。" + ("商城加购用例未通过。" if failed else "加购断言通过。"),
             "", f"目标商品：{state.get('target_url') or ''}", "知识库来源：" + "；".join(state.get("sources") or ["本轮知识库检索，详见执行记录"]), "",
             "| 检查项 | 结果 | 真实证据 |", "|---|---|---|"]
    if state.get("requires_empty_check"):
        check = empty_check
        lines.append("| 空文本必填拦截 | " + ("通过" if check.get("passed") else "失败") + " | " + cell("；".join(check.get("errors") or [])) + " |")
    for expected in _expected_rows(state):
        row = result_rows.get(expected.get("key")) or {}
        if not isinstance(row, dict) or not row:
            continue
        evidence = f"HTTP {row.get('http_status')}；{row.get('error_code') or ''}；{row.get('message') or ''}；operation_id={row.get('operation_id') or ''}"
        evidence += "；标识：" + ("、".join(f"{k}={v}" for k,v in (row.get("identifiers") or {}).items()) or "未生成")
        evidence += "；请求选项：" + "、".join(row.get("request_values") or [])
        evidence += f"；数量：{row.get('request_quantity') if row.get('request_quantity') is not None else '接口未提供'}"
        evidence += "；预览：" + ("、".join(row.get("preview") or []) or "本行未采集，不判通过")
        if row.get("request_product_id") is not None:
            evidence += f"；请求商品标识：{row.get('request_product_id')}"
        lines.append(f"| {cell(expected.get('value') or expected.get('key'))} | {'通过' if row.get('result') == 'passed' else '失败'} | {cell(evidence)} |")
    cart = state.get("cart_readback") if isinstance(state.get("cart_readback"), dict) else {}
    source = "页面空态（HTTP 为页面响应）" if cart.get("observed_via") == "rendered_cart_page" else "接口回读"
    lines += [f"| 购物车回读 | 已核验 | {source}，HTTP {cart.get('http_status')}，商品行数 {cart.get('cart_count')}，商品金额 {cart.get('items_amount', '无商品行，未提供行金额')} |", ""]
    identifiers = dict(cart.get("identifiers") or {})
    for row in result_rows.values():
        if isinstance(row, dict):
            identifiers.update(row.get("identifiers") or {})
    lines.append("真实标识：" + ("，".join(f"{k}={v}" for k, v in identifiers.items()) or "未生成 cart_id/cart_item_id；加购被拒绝，不能用示例标识补齐。"))
    lines.append("平台执行已收敛到结果交付；" + ("商城错误单独列为业务失败。" if failed else "所有加购断言已核验。") + "未提交订单、未支付。")
    if state.get("invalid_attempts"):
        lines.append("参数纠正记录：" + "；".join("实际选项 " + "、".join(x.get("request_values") or []) + " 与目标不符，已另行执行目标参数行（operation_id=" + str(x.get("operation_id") or "") + "）" for x in state.get("invalid_attempts") or []))
    if state.get("artifacts"):
        lines += ["", "截图与证据：" + " · ".join(f"[{a.get('name') or '截图'}]({a.get('url')})" for a in state.get("artifacts") or [] if isinstance(a, dict) and a.get("url"))]
    return "\n".join(lines)


def delivered_acceptance(task):
    state = (task.facts or {}).get("browser_test") or {}
    if not state.get("report_prepared") or not delivery_ready(state) or not state.get("report_content"):
        return None
    result_rows = _result_rows(state)
    empty_check = state.get("empty_check") if isinstance(state.get("empty_check"), dict) else {}
    failures = [x for x in result_rows.values() if isinstance(x, dict) and x.get("result") == "failed"]
    return {"ok": True, "execution_completed": True, "test_result": "failed" if failures or (empty_check and not empty_check.get("passed")) else "passed",
            "external_failures": failures, "reasons": ["测试执行与报告交付完成；商城用例未通过。"] if failures else [],
            "report": state.get("report_content") or "", "evidence_operation_ids": [r.get("operation_id") for r in result_rows.values() if isinstance(r, dict) and r.get("operation_id")]}


def form_execution_hint(state):
    """Bind supported form work to a continuous executor; model interprets KB rules."""
    expected_rows = _expected_rows(state)
    result_rows = _result_rows(state)
    if (
        not state
        or not expected_rows
        or any(not row.get("value") or not row.get("color") or not row.get("quantity") for row in expected_rows)
    ):
        return ""
    import json
    pending = [
        row for row in expected_rows
        if isinstance(row, dict) and row.get("key") not in result_rows
    ]
    plan = state.get("form_plan") or {}
    if plan.get("status") == "needs_binding":
        return "表单执行器遇到未知控件，按返回 snapshot 修复当前节点；保留所有已观察结果，禁止重放未知状态的写请求。"
    if not pending:
        return ""
    payload = {"url": state.get("target_url") or "", "screenshots": state.get("requires_screenshot", False)}
    if plan.get("bindings"):
        payload.update(action="run_form_test", binding_ref="current_dom", rows=pending,
                       empty_check=state.get("requires_empty_check") and not state.get("empty_check"), no_extras=state.get("no_extras", False))
        return "本轮规则已获取，目标 URL、参数和授权来自当前用户指令，无需再查商品目录或分支对照。仅遇到影响下一动作的具体规则缺口时补查。绑定由 Runtime 从当前 DOM 获取，不复制或改写 bindings。直接用 execute_skill_script(skill_name='playwright-skill', browser_plan=以下JSON) 连续执行剩余参数、预览与核验；无需为每一行重新请求模型或插入固定等待：" + json.dumps(payload,ensure_ascii=False)
    payload["action"] = "inspect_form"
    return ("本轮知识库规则已获取，沿用现有来源，直接识别页面；仅遇到具体缺失再补查。" if state.get("knowledge_checked") else "先查询任务所需知识库规则并判断条件。") + "直接用 execute_skill_script(skill_name='playwright-skill', browser_plan=以下JSON) 识别表单；识别后用 run_form_test 连续执行参数行，无需 read_skill_content 或额外授权。未知控件交回原脚本路径修复：" + json.dumps(payload,ensure_ascii=False)
