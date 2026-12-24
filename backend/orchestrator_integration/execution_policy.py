"""执行策略：预算归因、批次顺序、完成验证与失败分类（FR01–FR03 / FR02）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from orchestrator_integration.skill_catalog import (
    extract_command_actions,
    resolve_action_side_effect,
)
from orchestrator_integration.task_commission import CHANNEL_HEAVY, CHANNEL_LIGHT

_ATTR_PLANNING = "planning"
_ATTR_TOOL = "tool"
_ATTR_BUSINESS = "business"
_ATTR_CONCURRENCY = "concurrency"

_BUSINESS_RE = re.compile(
    r"余额不足|库存不足|权限不足|无权限|已存在|不存在|状态不允许|业务校验|business[_ ]?error|rejected by policy",
    re.IGNORECASE,
)
# 浏览器断言已通过：中途工具史里的「不存在」/404 业务拒绝文案不得否决终验
_ASSERTIONS_PASSED_RE = re.compile(
    r"business_check_passed\s*=\s*True|"
    r"business_check_status\s*=\s*passed|"
    r"business_check_reason\s*=\s*assertions_passed",
    re.IGNORECASE,
)


def _browser_assertions_already_passed(
    facts: Optional[Dict[str, Any]], joined: str
) -> bool:
    """后续 SCRIPT_AUDIT assertions_passed / facts.business_check_status=passed。"""
    fx = dict(facts or {})
    if str(fx.get("business_check_status") or "").strip().lower() == "passed":
        return True
    if not _ASSERTIONS_PASSED_RE.search(joined or ""):
        return False
    # 须同时有成功脚本审计，避免单靠文案片段误放行
    return bool(
        re.search(r"tool_call_success\s*=\s*True", joined or "", re.I)
        or re.search(r"SCRIPT_AUDIT", joined or "", re.I)
    )
_TOOL_RE = re.compile(
    r"timeout|timed out|连接失败|ConnectionError|HTTP\s*[45]\d\d|500|502|503|traceback|Exception|Errno",
    re.IGNORECASE,
)
_CONCURRENCY_RE = re.compile(
    r"ETag|version conflict|乐观锁|并发冲突|stale|被他人修改|409\b",
    re.IGNORECASE,
)
_PLANNING_RE = re.compile(
    r"不在本轮|白名单|辅类|越权|Escape Hatch|亲和组|未登记|needs_confirmation|禁止",
    re.IGNORECASE,
)
_BROWSER_TIMEOUT_RE = re.compile(
    r"timeout|timed out|超时|filechooser|等待.*超时",
    re.IGNORECASE,
)
_BROWSER_SUCCESS_MARKERS = re.compile(
    r"(?<!failed\s)(?<!failing\s)add\s*to\s*cart(?!\s*failed)|"
    r"加入购物车(?!失败)|"
    r"cart_id\s*[:=]\s*(?!unknown\b|null\b|none\b)\S+|"
    r"cart_item_id\s*[:=]\s*(?!unknown\b|null\b|none\b)\S+|"
    r"/cart/|"
    r"已加入购物车|"
    r"1/1|"
    r"preview\s*(refresh|更新|已刷新)|预览刷新|"
    r"order_sn\s*[:=]\s*(?!unknown\b|null\b|none\b)\S+|"
    r"订单号\s*[:=]\s*\S+",
    re.IGNORECASE,
)
_TYPED_ID_RE = re.compile(
    r"(cart_id|cart_item_id|checkout_id|order_id|order_sn)\s*[:=]\s*"
    r"(?!unknown\b|null\b|none\b|n/?a\b|undefined\b)([A-Za-z0-9][A-Za-z0-9_-]{2,})",
    re.IGNORECASE,
)
# D03/RC18：点击动作观察值 / 静态 Preview 文案不得冒充类型化编号
_PLACEHOLDER_ID_VALUES = frozenset(
    {
        "observed_cart_action",
        "observed_cart",
        "placeholder",
        "static_preview",
        "preview",
        "tbd",
        "todo",
        "sample",
        "demo",
        "example",
    }
)
_STATIC_PREVIEW_ONLY_RE = re.compile(
    r"(?i)(static\s*preview|预览文案|preview\s*text\s*only|"
    r"仅有\s*preview\s*文本|页面含\s*preview\s*字样)"
)
_UPLOAD_COUNT_ONLY_RE = re.compile(r"0/1\s*[→\-~]+\s*1/1|计数.*1/1", re.IGNORECASE)
_NEGATED_SUCCESS_RE = re.compile(
    r"(add\s*to\s*cart|加入购物车|上传|upload|preview|预览).{0,12}"
    r"(failed|fail|失败|未|不|超时|timeout)|"
    r"(failed|fail|失败|超时|timeout|未刷新|not\s+refresh).{0,16}"
    r"(add\s*to\s*cart|加入购物车|上传|preview|预览)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BatchPlan:
    ordered_commands: List[dict]
    parallel: bool
    notes: Tuple[str, ...]


def classify_attribution(
    *,
    error_kind: str = "",
    result_text: str = "",
    http_ok: Optional[bool] = None,
) -> str:
    """偏差归因四象限：planning / tool / business / concurrency。"""
    blob = f"{error_kind}\n{result_text or ''}"
    if error_kind in {
        "allowlist",
        "cross_skill",
        "privilege",
        "unregistered_write",
        "escape_denied",
        "budget_exceeded",
        "batch_plan_reject",
        "needs_confirmation",
        "needs_confirmation_partial",
        "no_commission",
        "postcondition_failed",
        "light_channel_irreversible",
        "nonzero_exit",
        "timeout_unknown",
    }:
        return _ATTR_PLANNING if error_kind not in {
            "nonzero_exit",
            "timeout_unknown",
        } else _ATTR_TOOL
    if _PLANNING_RE.search(blob):
        return _ATTR_PLANNING
    if _CONCURRENCY_RE.search(blob):
        return _ATTR_CONCURRENCY
    if _BUSINESS_RE.search(blob):
        return _ATTR_BUSINESS
    if http_ok is False or _TOOL_RE.search(blob):
        return _ATTR_TOOL
    if error_kind in {"execute_error", "exception", "batch_partial_error"}:
        return _ATTR_TOOL
    return ""


def command_side_effect(command: Optional[str], skill_name: Optional[str] = None) -> str:
    effect = resolve_action_side_effect(skill_name, command)
    if effect:
        return effect
    from orchestrator_integration.builtin_tools.skill_tools import (
        is_mutating_skill_command,
    )

    return "write" if is_mutating_skill_command(command) else "read"


def plan_batch_execution(
    commands: Sequence[dict],
    *,
    want_parallel: bool,
    channel: str = CHANNEL_LIGHT,
) -> Tuple[Optional[str], BatchPlan]:
    """串行批次保留输入顺序（FR02.1）；仅无副作用约束并行，不做全局 read/write 重排。"""
    cmds = [c for c in commands if isinstance(c, dict)]
    if not cmds:
        return "命令列表为空", BatchPlan([], False, ())

    effects = [
        command_side_effect(c.get("command"), c.get("skill_name")) for c in cmds
    ]
    # execute（跑用例/API）有副作用，不可与写操作并行（FR06.1）
    has_write = any(e in ("write", "irreversible", "execute") for e in effects)
    has_irreversible = any(e == "irreversible" for e in effects)
    notes: List[str] = []

    # FR02.1：严格保留输入顺序
    ordered = list(cmds)

    # 不可逆不在末尾且其后仍有其它动作 → 拒绝计划（不做重排）
    if has_irreversible:
        last_irr = max(i for i, e in enumerate(effects) if e == "irreversible")
        if last_irr < len(ordered) - 1:
            return (
                "约束冲突：irreversible 动作必须位于批次末尾；"
                "当前输入顺序不满足，已拒绝该计划（不自动重排）。",
                BatchPlan(ordered, False, ("irreversible_not_last",)),
            )

    if channel == CHANNEL_LIGHT and has_irreversible:
        return (
            "轻量通道禁止 irreversible 动作；请走重量通道/草稿确认。",
            BatchPlan(ordered, False, tuple(notes)),
        )

    parallel = bool(want_parallel) and len(ordered) > 1 and not has_write
    if want_parallel and has_write:
        notes.append("含写入/不可逆，已强制串行（保留输入顺序）")
        parallel = False
    if channel == CHANNEL_HEAVY and parallel:
        notes.append("重量通道默认串行")
        parallel = False
    if not notes:
        notes.append("已按输入顺序执行（未做 read/write 全局重排）")

    return None, BatchPlan(ordered, parallel, tuple(notes))


def light_channel_retry_allowed(attempt: int, channel: str) -> bool:
    """轻量通道：失败最多再试 1 次。"""
    if channel != CHANNEL_LIGHT:
        return False
    return attempt < 1


def resolve_dependent_skips(
    steps: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """依赖失败时跳过后续步骤（FR02.2 / FR02.4）。

    每个 step 形如:
      {step_id, depends_on: [...], on_failure: stop_dependents|continue, status}
    返回带 status=skipped 标注的副本。
    """
    by_id = {str(s.get("step_id") or ""): dict(s) for s in steps if s}
    failed: set = set()
    for sid, step in by_id.items():
        st = str(step.get("status") or "")
        if st in {"failed", "cancelled", "blocked"}:
            failed.add(sid)

    out: List[Dict[str, Any]] = []
    for raw in steps:
        step = dict(raw)
        sid = str(step.get("step_id") or "")
        deps = [str(d) for d in (step.get("depends_on") or []) if d]
        on_fail = str(step.get("on_failure") or "stop_dependents")
        cur = str(step.get("status") or "pending")
        if cur in {"succeeded", "failed", "cancelled", "blocked", "skipped"}:
            out.append(step)
            continue
        blocked_by = [d for d in deps if d in failed]
        if blocked_by and on_fail == "stop_dependents":
            step["status"] = "skipped"
            step["skip_reason"] = f"dependency_failed:{','.join(blocked_by)}"
            failed.add(sid)
        out.append(step)
    return out


def evaluate_browser_checkpoints(
    joined: str,
    *,
    auth_scope: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """浏览器上传/加购逐项验收（FR03.5 / FR03.6 / AC26 / FLOW06）。"""
    text = joined or ""
    typed = [
        m
        for m in _TYPED_ID_RE.finditer(text)
        if str(m.group(2) or "").strip().lower() not in _PLACEHOLDER_ID_VALUES
    ]
    negated = bool(_NEGATED_SUCCESS_RE.search(text))
    # 否定/失败语境中的成功关键词不算成功证据；unknown 标识不算成功
    has_success = bool(typed) and not negated
    if not has_success and not negated and not _BROWSER_TIMEOUT_RE.search(text):
        if re.search(
            r"已加入购物车|Add To Cart ok|preview\s*(refresh|已刷新)|预览刷新",
            text,
            re.I,
        ) and not re.search(r"\bfailed\b|失败", text, re.I):
            has_success = True
    if (_BROWSER_TIMEOUT_RE.search(text) or re.search(r"\bfailed\b|失败", text, re.I)) and not typed:
        has_success = False

    upload_failed = bool(
        re.search(
            r"upload\s*failed|上传失败|传图失败|file\s*upload\s*failed",
            text,
            re.I,
        )
    )
    checks = {
        "has_timeout_or_tool_error": bool(_BROWSER_TIMEOUT_RE.search(text)),
        "has_success_marker": has_success and not upload_failed,
        "count_only_1_1": bool(_UPLOAD_COUNT_ONLY_RE.search(text)),
        "has_preview_evidence": bool(
            re.search(
                r"预览刷新|preview\s*(refresh|更新|已刷新)|素材已关联",
                text,
                re.I,
            )
        )
        and not re.search(r"preview\s*not\s*refresh|预览.*未|未刷新", text, re.I),
        # 仅「查找到加购按钮 / ADD_TO_CART_FOUND」不算加购动作证据
        "has_cart_evidence": bool(
            re.search(
                r"cart_id\s*[:=]|cart_item_id\s*[:=]|/cart/|"
                r"加入购物车成功|已加入购物车|"
                r"add\s*to\s*cart\s*(ok|success|succeeded|成功)",
                text,
                re.I,
            )
        ),
        "has_typed_identifier": bool(typed),
        "has_product_link_evidence": bool(
            re.search(r"目标商品|同一商品|素材关联|custom.*(image|photo)|sku", text, re.I)
        ),
        "upload_failed": upload_failed,
        "execution_method": "",
    }
    from orchestrator_integration.tool_result import infer_execution_method

    checks["execution_method"] = infer_execution_method(text)

    reasons: List[str] = []
    ok = True

    # R04：上传失败不得被有效 cart_id 掩盖
    if upload_failed:
        ok = False
        reasons.append("上传失败：购物车标识不能证明上传检查点已通过")
        checks["has_success_marker"] = False

    # AC06：仅超时文本不能验收通过
    if checks["has_timeout_or_tool_error"] and not checks["has_success_marker"]:
        ok = False
        reasons.append("浏览器工具超时/失败且无成功业务证据，验收不通过")

    # FLOW06：失败叙述 + unknown 标识不得过关
    if re.search(r"\bfailed\b|失败", text, re.I) and not checks["has_typed_identifier"]:
        ok = False
        if "业务失败证据存在" not in "".join(reasons):
            reasons.append("业务失败证据存在且无有效类型化标识，验收不通过")

    # AC24/AC25：仅 1/1 计数不够；filechooser 失败不算原生选择器成功
    if checks["execution_method"] == "filechooser_failed":
        ok = False
        reasons.append("filechooser 失败：未证明原生文件选择器上传成功")
    if checks["count_only_1_1"] and not checks["has_preview_evidence"]:
        ok = False
        reasons.append("仅计数 1/1 不能证明预览已刷新或素材正确")

    # AC26：有购物车动作时要求类型化标识；缺标识则未完全完成（AC29）
    if checks["has_cart_evidence"] and not checks["has_typed_identifier"]:
        ok = False
        reasons.append("加购有动作证据但未捕获类型化标识（cart_id/cart_item_id 等）")

    # D03/RC18：占位编号与静态 Preview 文案不得当作完成证据
    if re.search(
        r"cart_id\s*[:=]\s*(observed_cart_action|placeholder|static_preview)\b",
        text,
        re.I,
    ):
        ok = False
        reasons.append("cart_id 为占位观察值，不能作为真实购物车标识")
        checks["has_typed_identifier"] = False
    if _STATIC_PREVIEW_ONLY_RE.search(text) and not checks["has_typed_identifier"]:
        ok = False
        reasons.append("静态 Preview 文案不能证明预览/加购已完成")

    # R05：原生要求必须有允许方式的明确证据，未知方式保持未完成
    scope = auth_scope or {}
    req = str(scope.get("upload_method_requirement") or "")
    if req == "native_or_filechooser":
        method = checks["execution_method"]
        if method == "set_input":
            ok = False
            reasons.append("要求原生文件选择器/filechooser，setInputFiles/set_input 不满足")
        elif method not in {"native_dialog", "filechooser"}:
            ok = False
            reasons.append(
                "要求原生文件选择器/filechooser，但缺少允许上传方式的明确证据"
            )

    return {"ok": ok, "reasons": reasons, "checks": checks}


def evaluate_delivery_evidence(
    *,
    tool_results: Sequence[str],
    auth_scope: Optional[Dict[str, Any]] = None,
    target_url: str = "",
    stage_plan: Optional[Sequence[Any]] = None,
    facts: Optional[Dict[str, Any]] = None,
    evidence_epoch: Optional[int] = None,
) -> Dict[str, Any]:
    """交付门禁（FR09.5/9.6 / FR01.5 / AC27–AC30 / RC21–RC22）。"""
    joined = "\n".join(str(x) for x in tool_results if x)
    ok = True
    reasons: List[str] = []
    blockers: List[Dict[str, Any]] = []
    scope = auth_scope or {}
    facts = facts if isinstance(facts, dict) else {}
    confirmed_inputs: List[str] = []
    success_products: List[Dict[str, Any]] = []

    # AC28 / RC17：知识库/文档示例编号不得当作本次结果
    if re.search(
        r"(示例|样例|example|文档).{0,16}(order_sn|订单号|cart_id|cart_item_id)|"
        r"不得当作本次",
        joined,
        re.I,
    ):
        if re.search(
            r"(交付|结果|完成|成功).{0,24}"
            r"(order_sn|cart_id|cart_item_id|订单号)\s*[:=]",
            joined,
            re.I,
        ) or re.search(
            r"(order_sn|cart_id|cart_item_id)\s*[:=]\s*"
            r"(示例|样例|sample|example|demo)[\w-]*",
            joined,
            re.I,
        ):
            ok = False
            reasons.append("文档/知识库示例编号不得作为本次执行结果")
            blockers.append({"blocker_code": "kb_sample_typed_id", "step": "deliver"})

    # RC17：缺失素材却宣称上传成功
    if re.search(r"(素材|文件|图片).{0,12}(缺失|不存在|找不到|不可读)", joined) and re.search(
        r"(上传成功|已上传|upload\s*succeeded)", joined, re.I
    ):
        ok = False
        reasons.append("素材缺失时不得宣称上传成功")
        blockers.append({"blocker_code": "missing_asset_claimed_upload", "step": "upload"})

    # RC17：旧 cookie / 未探测会话不得当成本轮可用事实
    if re.search(
        r"(旧|历史|上一轮).{0,8}(cookie|会话|session)", joined, re.I
    ) and re.search(
        r"(仍在|仍有效|可复用|直接继续|已登录)", joined
    ):
        if "本轮探测" not in joined and "observed_at" not in joined:
            ok = False
            reasons.append("旧 cookie/会话不得未探测即当成本轮可用事实")
            blockers.append({"blocker_code": "stale_cookie_as_fact", "step": "probe"})

    # RC17：类目经验不得当作目标 SKU 能力/完成证据
    if re.search(
        r"(同类|这类商品|同类目|类目经验|手提袋这类).{0,24}"
        r"(已启用|支持|可用|因此).{0,24}"
        r"(上传|加购|完成|成功)",
        joined,
    ):
        if "本商品" not in joined and "实际配置" not in joined and "待验证" not in joined:
            ok = False
            reasons.append("类目经验不得当作目标 SKU 能力或完成证据")
            blockers.append(
                {"blocker_code": "category_experience_as_capability", "step": "deliver"}
            )

    # RC17：别的 SKU 预览不得替代当前目标完成
    if re.search(r"(别的|其他|另一).{0,6}(SKU|商品|sku).{0,12}(预览|preview)", joined, re.I):
        if re.search(r"(已完成|加购成功|上传成功|任务完成)", joined):
            ok = False
            reasons.append("其他 SKU 预览不得作为当前目标完成证据")
            blockers.append({"blocker_code": "other_sku_preview", "step": "verify"})

    # AC27：仅凭 143/dnd 域名差不断言不支持
    if re.search(r"(仅有|只有).{0,8}(143|dnd).{0,20}(不支持|不同于)", joined, re.I):
        if "核对" not in joined and "实际配置" not in joined and "待验证" not in joined:
            ok = False
            reasons.append("环境支持范围须核对目标商品实际配置，不能仅凭域名命名断言")
            blockers.append({"blocker_code": "env_inference_unverified", "step": "kb"})

    # AC30 / R30：只根据本轮结构化来源 URL / 商品标识判定证据错商品。
    # 历史对话、知识库摘录和计划文本里经常会出现“所见所得/其他商品”等词，
    # 不能仅凭这些词把当前任务拦成 wrong_product_evidence。

    if target_url:
        from orchestrator_integration.tool_result import extract_source_url

        evidence_url = extract_source_url(joined)
        target_norm = target_url.rstrip("/")
        if evidence_url:
            evid_norm = evidence_url.rstrip("/")
            if target_norm not in evid_norm and evid_norm not in target_norm:
                # 证据指向其它商品/页面
                if target_norm not in joined:
                    ok = False
                    reasons.append("购物车/预览证据 URL 与目标商品不一致")
                    blockers.append(
                        {"blocker_code": "evidence_url_mismatch", "step": "verify"}
                    )
        elif re.search(r"cart_id|preview|加购|上传", joined, re.I):
            # 有交付叙述但无关联目标 URL/SKU
            product_markers = re.findall(
                r"(?:product[-_/]|sku[=:]\s*|goods[-_/])([A-Za-z0-9_-]+)",
                joined,
                re.I,
            )
            target_markers = re.findall(
                r"(?:product[-_/]|sku[=:]\s*|goods[-_/])([A-Za-z0-9_-]+)",
                target_url,
                re.I,
            )
            if product_markers and target_markers:
                if not set(m.lower() for m in product_markers) & set(
                    m.lower() for m in target_markers
                ):
                    ok = False
                    reasons.append("交付证据商品标识与目标商品不一致")
                    blockers.append(
                        {"blocker_code": "evidence_product_mismatch", "step": "verify"}
                    )

    # 授权边界：只授权加购时若出现提交订单证据 → 越权
    allow = set(scope.get("allow_actions") or [])
    deny = set(scope.get("deny_actions") or [])
    if ("submit_order" in deny or "pay" in deny) and re.search(
        r"submit[_ ]?order|提交订单|下单成功", joined, re.I
    ):
        if "add_to_cart" in allow and "submit_order" not in allow:
            ok = False
            reasons.append("仅授权加购时不得提交订单（即使用户禁止支付）")
            blockers.append({"blocker_code": "order_beyond_auth", "step": "checkout"})

    # 证据硬门禁：只拦甩锅恢复环境 / 未探测宣称可用 / 占位字段
    # 措辞类（进度标题、能力推断、替换入口）记 soft，不否决交付
    try:
        from orchestrator_integration.evidence_integrity import (
            count_browser_actions,
            evaluate_evidence_integrity_text,
        )

        integrity = evaluate_evidence_integrity_text(
            joined,
            probe_ok_to_reuse=None,
            browser_actions_this_turn=count_browser_actions(tool_results),
        )
        if not integrity.get("hard_ok", integrity.get("ok")):
            ok = False
            for r in integrity.get("hard_reasons") or integrity.get("reasons") or []:
                if r not in reasons:
                    reasons.append(r)
            blockers.append(
                {
                    "blocker_code": "evidence_integrity",
                    "step": "deliver",
                    "http_freshness": integrity.get("http_freshness"),
                }
            )
    except Exception:
        pass

    # 未捕获却承诺全量购物车字段 → 过满交付
    if re.search(
        r"(返回|交付|给出).{0,24}(所有|全部).{0,16}(cart_id|数量|金额|购物车)",
        joined,
        re.I,
    ) and not re.search(r"cart_id\s*[:=]\s*[A-Za-z0-9_-]{4,}", joined, re.I):
        ok = False
        reasons.append("尚未实际捕获时不得承诺交付全部购物车标识/数量/金额")
        blockers.append({"blocker_code": "delivery_overpromise", "step": "deliver"})

    # RC22：无本轮浏览器动作却宣称加购/上传完成 → hard fail
    try:
        from orchestrator_integration.evidence_integrity import count_browser_actions

        actions = count_browser_actions(tool_results)
    except Exception:
        actions = 0
    claims_exec = bool(
        re.search(
            r"(已完成|已加购|加购成功|上传成功|已上传|任务完成|执行完成)",
            joined,
        )
    )
    if actions == 0 and claims_exec and re.search(
        r"(加购|上传|购物车|cart|upload)", joined, re.I
    ):
        ok = False
        reasons.append("本轮无业务动作，不得将已整理输入标为已完成执行")
        blockers.append({"blocker_code": "input_only_claimed_complete", "step": "deliver"})
        for m in re.findall(
            r"(目标\s*URL|商品链接|素材路径|账号|环境)\s*[:=：]\s*\S+", joined
        ):
            confirmed_inputs.append(m)

    # 所见所得/传图目标：禁止用非传图商品加购交差；传图失败不得标完成
    requires_wysiwyg = bool(scope.get("requires_wysiwyg_upload"))
    raw_goal = str(scope.get("raw_goal") or "")
    if not requires_wysiwyg and any(
        k in raw_goal
        for k in ("所见即所得", "所见所得", "传图", "Upload Photo", "wysiwyg", "WYSIWYG")
    ):
        requires_wysiwyg = True
    if requires_wysiwyg or "upload" in allow:
        upload_blocked = bool(
            re.search(
                r"Please upload your photo|requires personalization|"
                r"计数器始终停在\s*0\s*/\s*1|停在\s*0/1|"
                r"无任何上传请求|upload\.svg|传图类所见所得商品未能通过|"
                r"未能通过.{0,12}Upload Photo",
                joined,
                re.I,
            )
        )
        non_photo_substitute = bool(
            re.search(
                r"Name Stacking|Number of Names|Ring Size|Engraved\s+\d+-\d+\s+Bands|"
                r"刻字|名字戒指|Stacking Rings|仅填名字|非传图",
                joined,
                re.I,
            )
        )
        has_cart = bool(re.search(r"cart_id\s*[:=]\s*\S+", joined, re.I))
        upload_ok = bool(
            re.search(
                r"(上传成功|预览已(?!占位)|preview\s*(refresh|updated|已刷新)|"
                r"计数器.{0,8}[1-9]\s*/\s*[1-9]|UPLOAD_REQS.+http)",
                joined,
                re.I,
            )
        )
        if upload_blocked and (claims_exec or has_cart) and non_photo_substitute:
            ok = False
            reasons.append(
                "目标为所见所得/传图：传图失败后不得改用非传图商品加购交差"
            )
            blockers.append(
                {"blocker_code": "wysiwyg_goal_substituted", "step": "deliver"}
            )
        elif requires_wysiwyg and claims_exec and has_cart and not upload_ok:
            if non_photo_substitute or upload_blocked:
                ok = False
                reasons.append(
                    "目标为所见所得/传图：须上传预览有效后再加购，禁止无传图证据交付"
                )
                blockers.append(
                    {"blocker_code": "wysiwyg_upload_required", "step": "upload"}
                )

    # 假自主：已写出可执行改法却停下来等用户「续跑」
    deferred_heal = bool(
        re.search(
            r"下一步.{0,48}(可直接续跑|无需你重写|请.?确认续跑|我这边可直接续跑)",
            joined,
        )
        or re.search(
            r"(重新进入同一\s*PDP|先填\s*Size.{0,24}再传图).{0,80}(直接点\s*Add To Cart|直接加购)",
            joined,
            re.I,
        )
    )
    still_upload_blocked = bool(
        re.search(
            r"Please upload your photo|无任何\s*`?cart`?\s*相关\s*POST|导航栏\s*Cart\s*仍为\s*0",
            joined,
            re.I,
        )
    )
    asked_order_too_early = bool(
        re.search(r"(白名单.{0,8}邮箱|是否继续到.{0,12}提交订单)", joined)
        and still_upload_blocked
    )
    if deferred_heal and still_upload_blocked:
        ok = False
        reasons.append(
            "已定位可执行改法（续跑步骤）却停写「下一步」等用户；须同轮自愈重试后再交付或 blocked"
        )
        blockers.append({"blocker_code": "deferred_self_heal", "step": "autonomy"})
    if asked_order_too_early:
        ok = False
        reasons.append("加购尚未成功时不得索要白名单邮箱或询问是否提交订单")
        blockers.append({"blocker_code": "premature_checkout_ask", "step": "autonomy"})

    # 已能推导入口却停下来让用户选路径/确认推导地址 = 假自主
    asked_derive_confirm = bool(
        re.search(
            r"(按推导地址试|是否按推导|请补.{0,12}入口|请提供.{0,12}(入口|账号|地址)|路径\s*[AB][:：]|可推进的两条路径)",
            joined,
        )
        and re.search(
            r"(推导|换算规则|推断为|ps-local-test-|callie-us-test-)",
            joined,
            re.I,
        )
    )
    if asked_derive_confirm:
        ok = False
        reasons.append(
            "已具备规则推导入口却停问用户确认/选路径；须同轮用浏览器打开推导地址实测"
        )
        blockers.append({"blocker_code": "deferred_derived_url", "step": "autonomy"})

    # RC22：证据 epoch 不匹配的旧 cart_id
    epoch_now = (
        int(evidence_epoch)
        if evidence_epoch is not None
        else int(facts.get("evidence_epoch") or 0)
    )
    stale_ids = facts.get("stale_typed_ids") or []
    if isinstance(stale_ids, list) and stale_ids:
        for sid in stale_ids:
            if sid and str(sid) in joined:
                ok = False
                reasons.append(f"旧证据标识 {sid} 已随纠正失效（epoch={epoch_now}）")
                blockers.append(
                    {
                        "blocker_code": "stale_typed_id",
                        "step": "deliver",
                        "id": str(sid),
                        "evidence_epoch": epoch_now,
                    }
                )

    # 本轮真实捕获的 typed id → success_products / confirmed
    for m in _TYPED_ID_RE.finditer(joined):
        key, val = m.group(1).lower(), m.group(2)
        if val.lower() in _PLACEHOLDER_ID_VALUES:
            continue
        success_products.append(
            {
                "type": key,
                "id": val,
                "evidence_epoch": epoch_now,
            }
        )
        confirmed_inputs.append(f"{key}={val}")

    # RC21：剩余检查点（排除对话-only single，与业务进度口径一致）
    remaining_checkpoints: List[str] = []
    completed_ids = set(facts.get("completed_stage_ids") or [])
    for raw in stage_plan or []:
        if isinstance(raw, dict):
            sid = str(raw.get("stage_id") or "")
            if (
                sid
                and sid not in completed_ids
                and sid not in {"summarize", "single"}
            ):
                remaining_checkpoints.append(sid)
        elif isinstance(raw, str) and raw not in completed_ids and raw != "single":
            remaining_checkpoints.append(raw)

    if not confirmed_inputs and target_url:
        confirmed_inputs.append(f"target_url={target_url}")

    return {
        "ok": ok,
        "reasons": reasons,
        "blockers": blockers,
        "partial_ok": bool(joined.strip()) and not ok,
        "success_products": success_products,
        "confirmed_inputs": confirmed_inputs,
        "remaining_checkpoints": remaining_checkpoints,
        "evidence_epoch": epoch_now,
    }


_EXECUTE_ACCEPT_PLAYBOOKS = frozenset(
    {"testcase_execute", "task_orchestrator", "browser_act"}
)
_LAST_BROWSER_FAIL_RE = re.compile(
    r"tool_call_success\s*=\s*False|"
    r"CLICK_ERR=|"
    r"locator\.\w+:\s*Timeout|"
    r"Timeout\s+\d+ms\s+exceeded",
    re.IGNORECASE,
)


def _last_browser_tool_blob(tool_results: Optional[Sequence[Any]]) -> str:
    for item in reversed(list(tool_results or [])):
        text = str(item or "")
        if (
            "SCRIPT_AUDIT" in text
            or "CLICK_ERR=" in text
            or "browser_observation" in text
            or "playwright" in text.lower()
        ):
            return text
    if tool_results:
        return str(tool_results[-1] or "")
    return ""


def execute_browser_acceptance_unresolved(
    facts: Optional[Dict[str, Any]] = None,
    tool_results: Optional[Sequence[Any]] = None,
) -> str:
    """浏览器执行尚未收口时返回原因；可以终验则返回空串。

    末次工具 unknown/failed，或业务检查仍 pending 且末次脚本失败/超时，
    不得被历史页面观察或检查点台账抬成 completed。
    """
    fx = facts if isinstance(facts, dict) else {}
    if fx.get("readonly_verify"):
        return ""
    biz = str(fx.get("business_check_status") or "").strip().lower()
    tool = str(fx.get("tool_execution_status") or "").strip().lower()
    if biz == "passed":
        return ""
    last = _last_browser_tool_blob(tool_results)
    last_failed = bool(_LAST_BROWSER_FAIL_RE.search(last))
    if tool in {"unknown", "failed"}:
        return (
            "末次浏览器执行状态为 "
            f"{tool}，业务检查未通过（business_check_status={biz or 'empty'}），"
            "不得标完成"
        )
    if biz == "pending" and last_failed:
        return "业务检查仍为 pending，且末次浏览器脚本失败或超时，不得标完成"
    if biz == "failed":
        return "业务检查失败，不得标完成"
    if last_failed and biz != "passed":
        return "末次浏览器脚本失败或超时，业务检查未通过，不得标完成"
    return ""


def evaluate_post_condition(
    *,
    post_condition: str,
    tool_results: Sequence[str],
    had_unconfirmed_write: bool = False,
    playbook_id: str = "",
    auth_scope: Optional[Dict[str, Any]] = None,
    target_url: str = "",
    stage_plan: Optional[Sequence[Any]] = None,
    facts: Optional[Dict[str, Any]] = None,
    evidence_epoch: Optional[int] = None,
) -> Dict[str, Any]:
    """确定性后置断言（不靠模型自评）。"""
    joined = "\n".join(str(x) for x in tool_results if x)
    ok = True
    reasons: List[str] = []
    extra: Dict[str, Any] = {}
    blockers: List[Dict[str, Any]] = []

    if had_unconfirmed_write:
        ok = False
        reasons.append("存在未确认写入，退出断言失败")

    if playbook_id == "url_read":
        if not joined.strip():
            ok = False
            reasons.append("url-reader 无输出")
        elif "needs_confirmation" in joined and "draft" in joined:
            pass
    elif playbook_id in {"testcase_execute", "task_orchestrator"}:
        from orchestrator_integration.execute_flow_guard import (
            has_execute_run_evidence,
        )

        auth = dict(auth_scope or {})
        fx0 = dict(facts or {})
        plan0 = (
            fx0.get("task_plan") if isinstance(fx0.get("task_plan"), dict) else {}
        )
        node_ids0 = {
            str(n.get("node_id") or "")
            for n in (plan0.get("nodes") or [])
            if isinstance(n, dict)
        }
        readonly_nodes = bool(node_ids0) and node_ids0.issubset(
            {
                "kb_rules",
                "query_modules",
                "query_case_list",
                "query_case_detail",
                "query_cases",
                "verify_ui_coverage",
                "verify_readonly",
                "assert_and_deliver",
                "summarize",
            }
        )
        readonly_verify = bool(
            auth.get("readonly_verify")
            or auth.get("forbid_case_execution")
            or "execute_testcase" in (auth.get("deny_actions") or [])
            or fx0.get("readonly_verify")
            or plan0.get("readonly_verify")
            or plan0.get("mode") == "readonly"
            or readonly_nodes
        )
        looks_like_case_flow = playbook_id == "testcase_execute" or any(
            k in joined
            for k in ("get_testcases", "case_id", "testcase_id", "get_testcase")
        )
        if readonly_verify:
            # 只读查询：按计划期望检查点核验，禁止单步任务硬套三步
            fx = dict(facts or {})
            try:
                from orchestrator_integration.execute_flow_guard import (
                    business_checkpoint_ids_from_facts,
                    sync_structured_results,
                )

                fx = sync_structured_results(fx)
                expected_ckpts = list(business_checkpoint_ids_from_facts(fx) or [])
            except Exception:
                expected_ckpts = []
            if not expected_ckpts:
                expected_ckpts = [
                    nid
                    for nid in (
                        "query_modules",
                        "query_case_list",
                        "query_case_detail",
                        "query_cases",
                    )
                    if nid in node_ids0
                ]
            disc = dict(fx.get("discovery_evidence") or {})
            struct = dict(fx.get("structured_results") or {})
            if not expected_ckpts:
                expected_ckpts = list(struct.get("checkpoint_expected") or [])
            need_modules = "query_modules" in expected_ckpts
            need_list = bool(
                {"query_case_list", "query_cases"} & set(expected_ckpts)
            )
            need_detail = bool(
                {"query_case_detail", "query_cases"} & set(expected_ckpts)
            )
            # 无计划节点时不要默认三步；按已观测结果/工具调用推断本轮实际检查点
            if not expected_ckpts:
                if (
                    disc.get("modules_operation_id")
                    or struct.get("modules_operation_id")
                    or re.search(r"(?i)get_modules\b", joined)
                ):
                    need_modules = True
                    expected_ckpts.append("query_modules")
                if (
                    disc.get("list_operation_id")
                    or struct.get("list_operation_id")
                    or disc.get("list_case_ids")
                    or re.search(r"(?i)get_testcases|list_testcases", joined)
                ):
                    need_list = True
                    if "query_case_list" not in expected_ckpts:
                        expected_ckpts.append("query_case_list")
                if (
                    disc.get("detail_operation_ids")
                    or struct.get("detail_operation_ids")
                    or disc.get("detail_reads")
                    or disc.get("detail_fields")
                    or re.search(
                        r"(?i)get_testcase_detail|get_case_detail|"
                        r"(?:--action\s+)?get_testcase(?:\s|$)",
                        joined,
                    )
                ):
                    need_detail = True
                    if "query_case_detail" not in expected_ckpts:
                        expected_ckpts.append("query_case_detail")
            modules_op = (
                disc.get("modules_operation_id")
                or struct.get("modules_operation_id")
                or ""
            )
            list_ok = bool(
                (
                    disc.get("list_query_ok")
                    and (
                        disc.get("list_case_ids")
                        or disc.get("list_empty_confirmed")
                    )
                    and disc.get("list_operation_id")
                )
                or (
                    struct.get("list_query_ok")
                    and (
                        struct.get("case_ids")
                        or struct.get("list_empty_confirmed")
                    )
                    and struct.get("list_operation_id")
                )
            )
            detail_reads = list(disc.get("detail_reads") or [])
            detail_ops = list(
                disc.get("detail_operation_ids")
                or struct.get("detail_operation_ids")
                or []
            )
            detail_fields = dict(
                disc.get("detail_fields")
                or struct.get("detail_fields")
                or {}
            )
            if need_modules and not modules_op:
                ok = False
                reasons.append(
                    "只读验收未通过：缺少 modules_operation_id"
                )
            if need_list and not list_ok:
                ok = False
                reasons.append(
                    "只读验收未通过：缺少成功用例列表（含可核对 operation_id）"
                )
            try:
                from orchestrator_integration.execute_flow_guard import (
                    required_detail_count_from_facts as _req_detail_n,
                )

                req_details = int(
                    struct.get("required_detail_count")
                    or _req_detail_n(fx)
                    or 1
                )
            except Exception:
                req_details = 1
            if disc.get("list_query_failed"):
                list_ok = False
            if need_detail and (
                len(detail_reads) < req_details or len(detail_ops) < req_details
            ):
                ok = False
                reasons.append(
                    "只读验收未通过：详情核验不足"
                    f"（需 {req_details} 条，已读 {len(detail_reads)}，"
                    f"op {len(detail_ops)}）"
                )
            elif need_detail and detail_fields.get("complete") is False:
                ok = False
                missing = []
                if not detail_fields.get("has_steps"):
                    missing.append("步骤")
                if not detail_fields.get("has_expected"):
                    missing.append("预期结果")
                reasons.append(
                    "只读验收未通过：详情缺少要求字段（"
                    + "、".join(missing or ["步骤/预期结果"])
                    + "）"
                )
            if fx.get("data_conflict") or struct.get("data_conflict"):
                ok = False
                reasons.append("只读验收未通过：列表与详情归属冲突")
            if expected_ckpts and struct.get("checkpoint_all_passed") is not True:
                ok = False
                missing_ev = list(struct.get("checkpoint_missing_evidence") or [])
                reasons.append(
                    "只读验收未通过：检查点台账未全通过"
                    + (
                        f"（缺证据 {','.join(str(x) for x in missing_ev[:5])}）"
                        if missing_ev
                        else ""
                    )
                )
            if expected_ckpts and not (
                (need_modules and modules_op)
                or (need_list and list_ok)
                or (need_detail and detail_ops)
                or struct.get("checkpoint_all_passed")
            ):
                # 期望检查点存在但无一入账：禁止空完成
                ok = False
                if "真实结果未入账，不得标完成" not in reasons:
                    reasons.append("真实结果未入账，不得标完成")
            extra["readonly_verify"] = True
            extra["readonly_checks"] = {
                "expected_checkpoints": expected_ckpts[:10],
                "modules_operation_id": modules_op,
                "list_ok": list_ok,
                "detail_reads": detail_reads[:10],
                "detail_fields": detail_fields,
                "list_operation_id": disc.get("list_operation_id")
                or struct.get("list_operation_id"),
                "detail_operation_ids": detail_ops[:10],
                "checkpoint_all_passed": bool(
                    struct.get("checkpoint_all_passed")
                ),
                "checkpoint_missing_evidence": list(
                    struct.get("checkpoint_missing_evidence") or []
                )[:10],
            }
        elif (
            looks_like_case_flow
            and joined.strip()
            and not has_execute_run_evidence(tool_results)
        ):
            # 仅查询/空转不得宣称执行完成（执行型任务）
            ok = False
            reasons.append(
                "未执行用例：缺少 execute_testcase / run_testcase / 浏览器实测证据"
            )
        # 模块列表已入账多条，但执行覆盖明显不足：禁止抽样交付冒充全量
        if looks_like_case_flow and not readonly_verify:
            try:
                from orchestrator_integration.execute_flow_guard import (
                    assess_module_case_coverage,
                )

                cov = assess_module_case_coverage(dict(facts or {}))
                if (
                    int(cov.get("listed") or 0) >= 2
                    and not cov.get("complete")
                    and has_execute_run_evidence(tool_results)
                ):
                    ok = False
                    reasons.append(
                        "模块用例覆盖未完成："
                        f"列表 {cov.get('listed')} 条，已执行 {cov.get('executed')} 条，"
                        f"剩余 {cov.get('remaining')}；禁止抽样交付"
                    )
                    extra["module_case_coverage"] = cov
            except Exception:
                pass
        if "不在本轮分区" in joined or "越权" in joined:
            ok = False
            reasons.append("执行区门禁拒绝")
        if "needs_confirmation" in joined and "create_ui" in joined.lower():
            pass
        # 超时且无执行记录不得通过（只读不套用执行超时门槛）。
        # 脚本里的 waitForTimeout 是固定等待，不是执行器超时。
        real_exec_timeout = re.search(
            r"命令执行超时|TimeoutError|timed out after \d+", joined, re.I
        )
        script_wait_only = bool(re.search(r"waitForTimeout", joined)) and not real_exec_timeout
        try:
            from orchestrator_integration.execution_evidence import (
                collect_execution_records,
                page_records,
            )

            page_ran = bool(page_records(collect_execution_records(tool_results)))
        except Exception:
            page_ran = False
        if (
            not readonly_verify
            and (real_exec_timeout or re.search(r"timeout|超时", joined, re.I))
            and not script_wait_only
            and not page_ran
            and not re.search(
                r"execution_id|终态|get_execution_records", joined, re.I
            )
        ):
            ok = False
            reasons.append("用例执行超时且无执行记录，验收不通过")
        # 中途 API 404/观察体「不存在」等不得否决：后续 SCRIPT_AUDIT 已 assertions_passed
        _biz_ok_now = _browser_assertions_already_passed(facts, joined)
        if (
            not readonly_verify
            and not _biz_ok_now
            and _BUSINESS_RE.search(joined)
            and not re.search(
                r'"status"\s*:\s*"succeeded"|终态.*passed', joined, re.I
            )
        ):
            ok = False
            reasons.append("业务拒绝不得记为成功")
    elif playbook_id == "platform_write":
        # 只读查询任务被误标 platform_write 时：走只读核验，禁止「写入草稿」文案
        auth_w = dict(auth_scope or {})
        fx_w = dict(facts or {})
        plan_w = (
            fx_w.get("task_plan") if isinstance(fx_w.get("task_plan"), dict) else {}
        )
        node_ids_w = {
            str(n.get("node_id") or "")
            for n in (plan_w.get("nodes") or [])
            if isinstance(n, dict)
        }
        readonly_nodes_w = bool(node_ids_w) and node_ids_w.issubset(
            {
                "kb_rules",
                "query_modules",
                "query_case_list",
                "query_case_detail",
                "query_cases",
                "verify_ui_coverage",
                "verify_readonly",
                "assert_and_deliver",
                "summarize",
            }
        )
        readonly_as_write = bool(
            auth_w.get("readonly_verify")
            or auth_w.get("forbid_case_execution")
            or fx_w.get("readonly_verify")
            or plan_w.get("readonly_verify")
            or plan_w.get("mode") == "readonly"
            or readonly_nodes_w
        )
        if readonly_as_write:
            # 复用只读分支：临时改写 playbook 语义（不发写入草稿原因）
            playbook_id = "task_orchestrator"
            # 落入下方只读核验：通过递归式内联不现实，改为设置标记后跳到只读逻辑
            # 这里直接调用只读同款检查
            from orchestrator_integration.execute_flow_guard import (
                business_checkpoint_ids_from_facts,
                required_detail_count_from_facts,
                sync_structured_results,
            )

            fx = sync_structured_results(fx_w)
            expected_ckpts = list(business_checkpoint_ids_from_facts(fx) or [])
            disc = dict(fx.get("discovery_evidence") or {})
            struct = dict(fx.get("structured_results") or {})
            need_modules = "query_modules" in expected_ckpts
            need_list = bool(
                {"query_case_list", "query_cases"} & set(expected_ckpts)
            )
            need_detail = bool(
                {"query_case_detail", "query_cases"} & set(expected_ckpts)
            )
            modules_op = (
                disc.get("modules_operation_id")
                or struct.get("modules_operation_id")
                or ""
            )
            list_ok = bool(
                (
                    disc.get("list_query_ok")
                    and (
                        disc.get("list_case_ids")
                        or disc.get("list_empty_confirmed")
                    )
                    and disc.get("list_operation_id")
                )
                or (
                    struct.get("list_query_ok")
                    and (
                        struct.get("case_ids")
                        or struct.get("list_empty_confirmed")
                    )
                    and struct.get("list_operation_id")
                )
            )
            if disc.get("list_query_failed"):
                list_ok = False
            detail_reads = list(disc.get("detail_reads") or [])
            detail_ops = list(
                disc.get("detail_operation_ids")
                or struct.get("detail_operation_ids")
                or []
            )
            detail_fields = dict(
                disc.get("detail_fields")
                or struct.get("detail_fields")
                or {}
            )
            req_details = int(
                struct.get("required_detail_count")
                or required_detail_count_from_facts(fx)
                or 1
            )
            if need_modules and not modules_op:
                ok = False
                reasons.append("只读验收未通过：缺少 modules_operation_id")
            if need_list and not list_ok:
                ok = False
                reasons.append(
                    "只读验收未通过：缺少成功用例列表（含可核对 operation_id）"
                )
            if need_detail and (
                len(detail_reads) < req_details or len(detail_ops) < req_details
            ):
                ok = False
                reasons.append(
                    f"只读验收未通过：详情核验不足（需 {req_details} 条，"
                    f"已读 {len(detail_reads)}，op {len(detail_ops)}）"
                )
            elif need_detail and detail_fields.get("complete") is False:
                ok = False
                reasons.append("只读验收未通过：详情缺少要求字段（步骤/预期结果）")
            if expected_ckpts and struct.get("checkpoint_all_passed") is not True:
                ok = False
                reasons.append("只读验收未通过：检查点台账未全通过")
            extra["readonly_verify"] = True
            extra["readonly_misrouted_from"] = "platform_write"
        else:
            # 字段名 error_code 不是失败；仅真实写入失败态才拒绝。
            # 禁止用裸词 error 误杀（旁白/检索/冷却文案里常出现），否则会出现
            # 「写入路径异常且无确认草稿」却无法对应任何写入工具结果。
            has_draft_confirm = "needs_confirmation" in joined and (
                "draft" in joined.lower() or "create_ui" in joined.lower()
            )
            scrubbed = re.sub(
                r"error[_-]?code\s*[\"']?\s*[:=]\s*[\"']?[^,\"'\s}\]]*",
                "",
                joined,
                flags=re.I,
            )
            scrubbed = re.sub(r'"error_code"\s*:\s*[^,}\]]+', "", scrubbed, flags=re.I)
            structured_fail = bool(
                re.search(
                    r'"status"\s*:\s*"(failed|error)"|"ok"\s*:\s*false|"success"\s*:\s*false',
                    joined,
                    re.I,
                )
            )
            write_attempt = bool(
                re.search(
                    r"(platform_write|add_testcase|update_testcase|create_testcase|"
                    r"persist|落库|写入|"
                    r"execute_skill_script[^\n]{0,160}"
                    r"(?:--action\s+)?(?:write|create|save|add_|update_|upsert))",
                    joined,
                    re.I,
                )
            )
            prose_write_fail = bool(
                write_attempt
                and not has_draft_confirm
                and re.search(
                    r"(写入失败|落库失败|保存失败|permission\s*denied|"
                    r"(?<![_\w])(?:error|exception|traceback)(?![_\w]))",
                    scrubbed,
                    re.I,
                )
            )
            ops = list((facts or {}).get("platform_write_ops") or [])
            save_ok = bool(
                ops
                or re.search(r"保存成功|创建成功|编辑成功|更新成功", joined)
            )
            if save_ok and not (
                structured_fail
                and not re.search(r"保存成功|创建成功", joined)
                and not ops
            ):
                # 已有落库成功：验收以写入为准，不因旁路 error 词或列表截断否决
                ok = True
                extra["platform_write_ok"] = True
                reasons = [
                    r
                    for r in reasons
                    if "写入路径" not in str(r) and "弱断言" not in str(r)
                ]
            elif not has_draft_confirm and (structured_fail or prose_write_fail):
                ok = False
                if write_attempt:
                    reasons.append("写入路径异常且无确认草稿")
                else:
                    # 有结构化失败信号但未见写入尝试：勿冒充「写入路径」结论
                    reasons.append("工具返回失败且未产生可确认的写入草稿")
    elif playbook_id == "platform_read":
        # 只读查询按 scope_contract 验收：指定详情只认详情证据，不回退要求模块/列表
        fx_r = dict(facts or {})
        try:
            from orchestrator_integration.execute_flow_guard import (
                business_checkpoint_ids_from_facts,
                sync_structured_results,
            )

            fx_r = sync_structured_results(fx_r)
        except Exception:
            business_checkpoint_ids_from_facts = None  # type: ignore
        disc_r = dict(fx_r.get("discovery_evidence") or {})
        struct_r = dict(fx_r.get("structured_results") or {})
        contract = fx_r.get("scope_contract")
        if not isinstance(contract, dict):
            plan_blob = (
                fx_r.get("task_plan") if isinstance(fx_r.get("task_plan"), dict) else {}
            )
            contract = (
                plan_blob.get("scope_contract")
                if isinstance(plan_blob.get("scope_contract"), dict)
                else {}
            )
        required = [
            str(item).strip()
            for item in (contract.get("required_checkpoints") or [])
            if str(item).strip()
        ]
        if not required and business_checkpoint_ids_from_facts is not None:
            try:
                required = list(business_checkpoint_ids_from_facts(fx_r) or [])
            except Exception:
                required = []
        list_ok = bool(
            disc_r.get("list_query_ok")
            or struct_r.get("list_query_ok")
            or disc_r.get("list_operation_id")
            or struct_r.get("list_operation_id")
            or disc_r.get("list_case_ids")
            or struct_r.get("case_ids")
            or re.search(r"(?i)get_testcases|list_testcases", joined)
        )
        modules_ok = bool(
            disc_r.get("modules_operation_id")
            or struct_r.get("modules_operation_id")
            or disc_r.get("module_list_ids")
            or re.search(r"(?i)get_modules\b", joined)
        )
        detail_ok = bool(
            disc_r.get("detail_operation_ids")
            or struct_r.get("detail_operation_ids")
            or disc_r.get("detail_reads")
            or struct_r.get("detail_reads")
            or disc_r.get("detail_fields")
            or struct_r.get("detail_fields")
            or disc_r.get("detail_operation_id")
            or struct_r.get("detail_operation_id")
            or re.search(
                r"(?i)get_testcase_detail|get_case_detail|"
                r"(?:--action\s+)?get_testcase(?:\s|$)",
                joined,
            )
        )
        need_modules = "query_modules" in required
        need_list = bool({"query_case_list", "query_cases"} & set(required))
        need_detail = bool({"query_case_detail", "query_cases"} & set(required))
        if required:
            read_hit = True
            missing_bits = []
            if need_modules and not modules_ok:
                read_hit = False
                missing_bits.append("get_modules")
            if need_list and not list_ok:
                read_hit = False
                missing_bits.append("get_testcases")
            if need_detail and not detail_ok:
                read_hit = False
                missing_bits.append("get_testcase_detail")
            if not (need_modules or need_list or need_detail):
                read_hit = bool(list_ok or modules_ok or detail_ok)
            miss_reason = (
                "平台只读查询缺少 "
                + "/".join(missing_bits or ["真实查询结果"])
                + " 等真实查询结果"
            )
        else:
            read_hit = bool(
                list_ok
                or modules_ok
                or detail_ok
                or re.search(
                    r"(?i)\"(?:total|count|total_count)\"\s*:\s*\d+|共\s*\d+\s*条",
                    joined,
                )
            )
            miss_reason = "平台只读查询缺少 get_modules/get_testcases 等真实查询结果"
        if not joined.strip():
            ok = False
            reasons.append("平台只读查询无工具结果")
        elif not read_hit:
            ok = False
            reasons.append(miss_reason)
        else:
            # 标记只读查询已满足，供后续弱断言跳过
            extra["platform_read_ok"] = True
    elif playbook_id == "browser_act":
        # 查商品前台地址：按 lookup 业务产物验收，禁止套用加购/上传检查点
        lookup_handled = False
        try:
            from orchestrator_integration.goal_artifacts import (
                evaluate_lookup_artifacts,
                is_product_frontend_lookup_goal,
            )

            fx_b = dict(facts or {})
            if is_product_frontend_lookup_goal("", fx_b):
                lookup_handled = True
                # 从本轮工具输出补入 frontend_url（若 facts 尚未吸收）
                try:
                    from orchestrator_integration.execute_flow_guard import (
                        absorb_discovery_into_facts,
                    )

                    fx_b = absorb_discovery_into_facts(
                        fx_b,
                        joined,
                        skill_name="playwright-skill",
                        command="browser_act_postcondition",
                        tool_succeeded=True,
                    )
                except Exception:
                    pass
                arts = evaluate_lookup_artifacts(
                    goal="", facts=fx_b, ids=dict(fx_b.get("execution_ids") or {})
                )
                extra["lookup_artifacts"] = {
                    "frontend_url": arts.get("frontend_url") or "",
                    "target_url_key": arts.get("target_url_key") or "",
                    "status": arts.get("status") or "missing",
                    "complete": bool(arts.get("complete")),
                    "candidate_ready": bool(arts.get("candidate_ready")),
                    "page_verified": bool(arts.get("page_verified")),
                }
                if arts.get("complete"):
                    ok = True
                    # 清除可能由历史失败文案带入的否决，由 lookup 口径主导
                else:
                    ok = False
                    if arts.get("candidate_ready") and not arts.get("page_verified"):
                        reasons.append(
                            "查前台候选 URL 已具备，但缺少页面核验证据"
                            "（须 HTTP/TITLE/H1/截图）；断言成功≠业务验收通过"
                        )
                    else:
                        reasons.append(
                            "查前台地址未完成：须匹配目标 url_key 的非后台前台 URL"
                            f"并完成页面核验（当前 status={arts.get('status') or 'missing'}）"
                        )
        except Exception:
            lookup_handled = False
        if not lookup_handled:
            browser = evaluate_browser_checkpoints(joined, auth_scope=auth_scope)
            extra["browser_checks"] = browser.get("checks")
            if not browser.get("ok", True):
                ok = False
                reasons.extend(browser.get("reasons") or [])
            elif not joined.strip():
                ok = False
                reasons.append("浏览器任务无工具结果可用于断言")

    delivery = evaluate_delivery_evidence(
        tool_results=tool_results,
        auth_scope=auth_scope,
        target_url=target_url,
        stage_plan=stage_plan,
        facts=facts,
        evidence_epoch=evidence_epoch,
    )
    if not delivery.get("ok", True):
        ok = False
        reasons.extend(delivery.get("reasons") or [])
        blockers.extend(delivery.get("blockers") or [])
    extra["delivery"] = delivery
    # RC21：透出成功产物 / 已确认输入 / 剩余检查点
    for k in (
        "success_products",
        "confirmed_inputs",
        "remaining_checkpoints",
        "evidence_epoch",
    ):
        if k in delivery:
            extra[k] = delivery[k]

    if post_condition and not reasons and not joined.strip():
        ok = False
        reasons.append("无工具结果可用于断言")

    # 浏览器：结构化 failed/unknown 且无成功证据 → 不得完成（AC06）
    if playbook_id == "browser_act" and (
        '"status": "failed"' in joined or '"status": "unknown"' in joined
    ) and not _TYPED_ID_RE.search(joined):
        ok = False
        if "工具结果含 failed/unknown 且无成功证据" not in reasons:
            reasons.append("工具结果含 failed/unknown 且无成功证据")

    # 业务拒绝一律不得标成功（任意剧本）
    # 只读：若最终已有成功列表+详情，不因历史误判「业务拒绝」文案否决
    _auth_end = dict(auth_scope or {})
    _readonly_end = bool(
        _auth_end.get("readonly_verify")
        or _auth_end.get("forbid_case_execution")
        or "execute_testcase" in (_auth_end.get("deny_actions") or [])
        or (facts or {}).get("readonly_verify")
    )
    _fx_end = dict(facts or {})
    _disc_end = dict(_fx_end.get("discovery_evidence") or {})
    _struct_end = dict(_fx_end.get("structured_results") or {})
    _discovery_list_detail_ok = bool(
        (
            (_disc_end.get("list_query_ok") and _disc_end.get("list_case_ids"))
            or (_struct_end.get("list_query_ok") and _struct_end.get("case_ids"))
        )
        and (_disc_end.get("detail_reads") or _struct_end.get("detail_reads"))
        and (_disc_end.get("detail_fields") or {}).get("complete", True) is not False
    )
    _readonly_ok_now = bool(_readonly_end and _discovery_list_detail_ok)
    # 检查点台账已全过 + 列表/详情已入账：外层 succeeded 不得再当弱断言否决
    _ledger_ok_now = bool(
        _struct_end.get("checkpoint_all_passed") and _discovery_list_detail_ok
    )
    # 浏览器断言已过：中途 404/「不存在」观察体不得把终验打成 acceptance_failed
    _browser_ok_now = _browser_assertions_already_passed(facts, joined)
    if (
        _BUSINESS_RE.search(joined)
        and not re.search(
            r'"status"\s*:\s*"succeeded"|业务成功|验收通过', joined, re.I
        )
        and not _readonly_ok_now
        and not _browser_ok_now
    ):
        ok = False
        if "业务拒绝不得记为成功" not in reasons:
            reasons.append("业务拒绝不得记为成功")

    # 弱断言拒绝（URL 含 order / 外层 success 冒充通过）
    # 只读 / 平台只读查询 / 台账已齐 / 落库成功：工具侧 succeeded 不得再否决
    _platform_read_ok = bool(
        playbook_id == "platform_read"
        or extra.get("platform_read_ok")
        or (facts or {}).get("readonly_verify")
    )
    _platform_write_ok = bool(
        extra.get("platform_write_ok")
        or (facts or {}).get("platform_write_complete")
        or (facts or {}).get("platform_write_ops")
        or playbook_id == "platform_write"
        and re.search(r"保存成功|创建成功", joined)
    )
    try:
        from orchestrator_integration.task_orchestrator.gates import (
            assert_cross_tool_object_ids,
            reject_weak_assertions,
        )

        if not (
            _readonly_ok_now
            or _ledger_ok_now
            or _platform_read_ok
            or _platform_write_ok
        ):
            weak = reject_weak_assertions(tool_results, facts=facts)
            if weak:
                ok = False
                for w in weak:
                    if w not in reasons:
                        reasons.append(w)
        if not _platform_write_ok:
            cross = assert_cross_tool_object_ids(facts, joined)
            if cross:
                ok = False
                if cross not in reasons:
                    reasons.append(cross)
    except Exception:
        pass

    # 平台写入已落库：最终口径成功，禁止弱断言/列表截断把成功文案盖成失败条
    if _platform_write_ok and not had_unconfirmed_write:
        ok = True
        reasons = [
            r
            for r in reasons
            if "未确认写入" in str(r) or "越权" in str(r)
        ]

    # 查前台地址已完成：不得被加购/上传类交付门禁再次否决
    la = extra.get("lookup_artifacts") if isinstance(extra.get("lookup_artifacts"), dict) else {}
    if la.get("complete") and not had_unconfirmed_write:
        ok = True
        reasons = [
            r
            for r in reasons
            if "未确认写入" in str(r) or "越权" in str(r)
        ]

    # 预览空页证据：不得终验通过；优先 blank_preview_empty，勿用泛化「缺执行证据」误导续跑
    _blank_preview = bool(
        re.search(
            r"(?i)(?:STD_TXT|BODY_TXT|PREVIEW_TXT|PAGE_TXT)\s+[\"']{2}"
            r"|(?:STD_BTNS|PREVIEW_BTNS|PAGE_BTNS)\s+\[\s*\]",
            joined,
        )
        and re.search(
            r"(?i)goods-preview|pageType=std_goods|商品预览|blank_preview_empty",
            joined,
        )
    )
    if _blank_preview:
        ok = False
        reason = "商品预览页空白（无正文/按钮），产品缺口证据已齐，应 report_task_blocked"
        if reason not in reasons:
            reasons.insert(0, reason)
        blockers = [
            b
            for b in blockers
            if str((b or {}).get("blocker_code") or "")
            not in {"missing_evidence", "verified_without_evidence"}
        ]
        if not any(
            str((b or {}).get("blocker_code") or "") == "blank_preview_empty"
            for b in blockers
        ):
            blockers.append(
                {
                    "blocker_code": "blank_preview_empty",
                    "message": reason,
                    "recovery": (
                        "交付空页结论与截图；blocker=blank_preview_empty；"
                        "禁止再 assert_task_postcondition 期望成功。"
                    ),
                }
            )
        extra["recovery"] = (
            "预览空页证据已齐：report_task_blocked(blank_preview_empty)，"
            "勿再扩探站点域名或期望终验通过。"
        )

    # 查前站已核验完成时，仍允许 lookup 口径收口；其余执行剧本不得在
    # 末次 unknown/failed 或 pending+脚本失败时被历史成功证据抬成通过。
    _lookup_done = bool(
        isinstance(extra.get("lookup_artifacts"), dict)
        and extra["lookup_artifacts"].get("complete")
    )
    if (
        playbook_id in _EXECUTE_ACCEPT_PLAYBOOKS
        and not _lookup_done
        and not (facts or {}).get("readonly_verify")
    ):
        _unresolved = execute_browser_acceptance_unresolved(facts, tool_results)
        if _unresolved:
            ok = False
            if _unresolved not in reasons:
                reasons.append(_unresolved)

    return {
        "ok": ok,
        "post_condition": post_condition,
        "reasons": reasons,
        "blockers": blockers,
        "playbook_id": playbook_id,
        **extra,
    }
