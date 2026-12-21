"""复合任务阶段计划（FR08）。"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

from orchestrator_integration.intent_router import (
    INTENT_BROWSER,
    INTENT_PLATFORM,
    INTENT_SEARCH,
    INTENT_WEB,
    INTENT_WRITE,
    IntentDecision,
)

_COMPOSITE_MARKERS = (
    "生成用例",
    "保存",
    "落库",
    "执行用例",
    "执行测试",
    "再汇总",
    "然后执行",
    "保存后执行",
    "查规则",
    "根据知识库",
)


@dataclass
class StageSpec:
    stage_id: str
    goal: str
    tool_capabilities: List[str] = field(default_factory=list)
    depends_on: List[str] = field(default_factory=list)
    acceptance: str = ""
    auth_actions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def is_composite_request(message: str, decision: Optional[IntentDecision] = None) -> bool:
    text = message or ""
    hits = sum(1 for m in _COMPOSITE_MARKERS if m in text)
    if hits >= 2:
        return True
    if decision and INTENT_WRITE in decision.intents and INTENT_SEARCH in decision.intents:
        return True
    if decision and INTENT_WRITE in decision.intents and "执行" in text:
        return True
    # 浏览器任务依赖知识库事实时按复合主链：先取证再交互
    if decision and INTENT_BROWSER in decision.intents and INTENT_SEARCH in decision.intents:
        return True
    if decision and INTENT_BROWSER in decision.intents and any(
        k in text for k in ("知识库", "根据文档", "分支", "tip-", "CALLIE", "callie")
    ):
        return True
    return False


def build_stage_plan(
    message: str,
    decision: IntentDecision,
    *,
    playbook_id: str = "",
) -> List[StageSpec]:
    """生成有序阶段；单阶段请求返回单元素计划。

    复合任务不得被 actual_route 剧本压成单阶段（FR08）。
    """
    text = message or ""
    composite = is_composite_request(text, decision)
    if not composite:
        if playbook_id == "browser_act" or INTENT_BROWSER in decision.intents:
            # 单阶段：允许一次知识取证；复合任务则拆到 kb_research，浏览器阶段不再挂 KB
            return [
                StageSpec(
                    stage_id="browser_interact",
                    goal="先取证入口再完成页面交互并交付真实标识",
                    tool_capabilities=[
                        "knowledge_search",
                        "playwright-skill",
                        "read_skill_content",
                        "execute_skill_script",
                    ],
                    acceptance="入口明确；若目标为所见所得/传图则须上传预览有效后再加购",
                    auth_actions=["knowledge_search", "upload", "add_to_cart"],
                )
            ]
        if playbook_id == "testcase_execute":
            return [
                StageSpec(
                    stage_id="execute_testcase",
                    goal="执行测试用例并回报终态",
                    tool_capabilities=[
                        "ui-automation",
                        "loca-stude",
                        "execute_skill_script",
                    ],
                    acceptance="执行记录终态可查",
                    auth_actions=["execute_testcase"],
                )
            ]
        return [
            StageSpec(
                stage_id="single",
                goal=text[:200] or "完成本轮用户目标",
                tool_capabilities=[],
                acceptance="完成用户目标且无越权",
            )
        ]

    stages: List[StageSpec] = []
    if (
        any(k in text for k in ("知识库", "查规则", "根据文档", "检索", "分支", "tip-"))
        or INTENT_SEARCH in decision.intents
        or INTENT_BROWSER in decision.intents
    ):
        stages.append(
            StageSpec(
                stage_id="kb_research",
                goal="检索入口 URL/分支环境/规则并记录来源",
                tool_capabilities=["knowledge_search"],
                acceptance="有效内容与来源（含可打开的入口）",
                auth_actions=["knowledge_search"],
            )
        )
    if any(k in text for k in ("生成", "草稿", "用例")):
        stages.append(
            StageSpec(
                stage_id="generate_draft",
                goal="生成结构化草稿",
                tool_capabilities=["read_skill_content"],
                depends_on=[s.stage_id for s in stages[-1:]] if stages else [],
                acceptance="草稿字段完整",
                auth_actions=["generate"],
            )
        )
    if any(k in text for k in ("保存", "落库", "写入", "创建")) or INTENT_WRITE in decision.intents:
        stages.append(
            StageSpec(
                stage_id="persist",
                goal="按授权保存并回读",
                tool_capabilities=["loca-stude", "execute_skill_script"],
                depends_on=[s.stage_id for s in stages[-1:]] if stages else [],
                acceptance="实体 ID 回读成功",
                auth_actions=["write"],
            )
        )
    if any(k in text for k in ("执行用例", "执行测试", "跑一遍", "执行")) and (
        INTENT_BROWSER not in decision.intents
    ):
        stages.append(
            StageSpec(
                stage_id="execute",
                goal="用产物 ID 启动执行并查终态",
                tool_capabilities=["ui-automation", "execute_skill_script"],
                depends_on=[s.stage_id for s in stages if s.stage_id == "persist"]
                or ([s.stage_id for s in stages[-1:]] if stages else []),
                acceptance="执行记录终态",
                auth_actions=["execute_testcase"],
            )
        )
    if INTENT_BROWSER in decision.intents or playbook_id == "browser_act":
        stages.append(
            StageSpec(
                stage_id="browser_interact",
                goal="按已取证入口完成页面交互并交付真实标识；禁止再查知识库",
                tool_capabilities=[
                    "playwright-skill",
                    "read_skill_content",
                    "execute_skill_script",
                ],
                depends_on=[s.stage_id for s in stages if s.stage_id == "kb_research"]
                or ([s.stage_id for s in stages[-1:]] if stages else []),
                acceptance="所见所得/传图须预览有效；禁止用非传图商品加购交差",
                auth_actions=["upload", "add_to_cart"],
            )
        )
    stages.append(
        StageSpec(
            stage_id="summarize",
            goal="验收并汇总来源与未完成项",
            tool_capabilities=[],
            depends_on=[s.stage_id for s in stages[-1:]] if stages else [],
            acceptance="最终答复含产物与验收状态",
            auth_actions=[],
        )
    )
    return stages


_BUILTIN_CAPS = frozenset(
    {
        "knowledge_search",
        "read_skill_content",
        "execute_skill_script",
        "generate",
        "request_tool_expansion",
        "request_executor_heal",
        "assert_task_postcondition",
        "report_task_blocked",
    }
)
_META_ALWAYS = frozenset(
    {
        "request_tool_expansion",
        "request_executor_heal",
        "assert_task_postcondition",
        "report_task_blocked",
        "read_skill_content",
        "execute_skill_script",
    }
)


def stage_tool_allowlist(stages: Sequence[StageSpec], current_stage_id: str) -> Optional[set]:
    """当前阶段可挂载 Skill 名；None 表示不额外限制。"""
    policy = stage_mount_policy(stages, current_stage_id)
    if not policy.get("restrict"):
        return None
    skills = set(policy.get("skill_names") or [])
    return skills or set()


def stage_mount_policy(
    stages: Sequence[StageSpec], current_stage_id: str
) -> Dict[str, Any]:
    """阶段挂载策略：Skill 白名单 + 内置工具名。

    restrict=False 表示单阶段/空能力，不额外裁剪。
    """
    by_id = {s.stage_id: s for s in stages}
    cur = by_id.get(current_stage_id)
    if not cur:
        return {"restrict": False, "skill_names": set(), "builtin_tools": set()}
    caps = set(cur.tool_capabilities or [])
    for dep in cur.depends_on or []:
        prev = by_id.get(dep)
        if prev:
            # knowledge_search 只属于取证阶段，不随 depends_on 继承到 browser_interact
            for c in prev.tool_capabilities or []:
                if c == "knowledge_search" and cur.stage_id != "kb_research":
                    continue
                caps.add(c)
    if not caps and cur.stage_id in {"single", "summarize"}:
        return {"restrict": False, "skill_names": set(), "builtin_tools": set()}
    skills = {c for c in caps if c not in _BUILTIN_CAPS}
    builtins = {c for c in caps if c in _BUILTIN_CAPS} | set(_META_ALWAYS)
    # 有 Skill 能力时默认挂载读写脚本工具
    if skills:
        builtins |= {"read_skill_content", "execute_skill_script"}
    return {
        "restrict": True,
        "skill_names": skills,
        "builtin_tools": builtins,
        "stage_id": cur.stage_id,
        "acceptance": cur.acceptance,
    }


def format_stage_plan_hint(
    stages: Sequence[StageSpec], current_stage_id: str = ""
) -> str:
    if not stages:
        return ""
    cur = current_stage_id or (stages[0].stage_id if stages else "")
    lines = ["# 阶段计划（服务端）"]
    for i, s in enumerate(stages, 1):
        mark = "→" if s.stage_id == cur else "·"
        deps = f" depends_on={','.join(s.depends_on)}" if s.depends_on else ""
        lines.append(
            f"{mark} [{i}/{len(stages)}] {s.stage_id}: {s.goal}"
            f"{deps} | 验收: {s.acceptance or '完成目标'}"
        )
    lines.append(
        "- 当前阶段未完成前不要跳到后续写入/执行；依赖失败则跳过依赖方并说明。"
    )
    try:
        from orchestrator_integration.goal_artifacts import shortest_path_hint_for_goal

        goal_blob = " ".join(str(s.goal or "") for s in stages)
        sp = shortest_path_hint_for_goal(goal_blob)
        if sp:
            lines.append(sp)
    except Exception:
        pass
    return "\n".join(lines)


def ready_stages(
    stages: Sequence[StageSpec],
    *,
    completed_ids: Optional[Set[str]] = None,
    failed_ids: Optional[Set[str]] = None,
) -> List[str]:
    """RC21：依赖已满足（或无依赖）的就绪阶段；失败依赖使下游 waiting。"""
    done = set(completed_ids or set())
    failed = set(failed_ids or set())
    ready: List[str] = []
    for s in stages or []:
        sid = s.stage_id
        if not sid or sid in done or sid in failed:
            continue
        deps = list(s.depends_on or [])
        if any(d in failed for d in deps):
            continue
        if all(d in done for d in deps):
            ready.append(sid)
    return ready


def advance_stage(
    stages: Sequence[StageSpec],
    current_stage_id: str,
    *,
    accepted: bool,
    completed_ids: Optional[Set[str]] = None,
    failed_ids: Optional[Set[str]] = None,
) -> str:
    """验收通过后推进到下一个就绪阶段；失败则停在当前。"""
    if not stages or not accepted:
        return current_stage_id or ""
    ids = [s.stage_id for s in stages]
    if current_stage_id not in ids:
        return ids[0]
    done = set(completed_ids or set())
    done.add(current_stage_id)
    ready = ready_stages(stages, completed_ids=done, failed_ids=failed_ids)
    # 优先选计划顺序中当前之后的第一个就绪阶段
    idx = ids.index(current_stage_id)
    for sid in ids[idx + 1 :]:
        if sid in ready:
            return sid
    # 否则任意就绪（独立可并行分支）
    for sid in ready:
        if sid != current_stage_id:
            return sid
    return current_stage_id


def infer_auth_scope(message: str) -> Dict[str, Any]:
    """从用户原话推断授权/禁止动作（FR05.5）。"""
    text = message or ""
    allow = []
    deny = []
    shared_readonly = False
    try:
        from orchestrator_integration.task_goal import (
            PATH_BROWSER,
            PATH_READONLY,
            parse_task_goal,
        )

        shared = parse_task_goal(text)
        shared_readonly = bool(
            shared.path == PATH_READONLY
            or (
                (shared.do_not_execute or shared.explain_only)
                and shared.path != PATH_BROWSER
            )
        )
    except Exception:
        shared_readonly = False
    # 只读验收 / 禁止写入：明确 allow navigate，deny 登录与写操作
    readonly_goal = shared_readonly or any(
        k in text
        for k in (
            "只读",
            "禁止保存",
            "禁止编辑",
            "禁止发布",
            "禁止删除",
            "禁止加购",
            "不要加购",
            "勿加购",
            "别加购",
            "不需要加购",
            "禁止下单",
            "禁止支付",
            "不要登录",
            "禁止登录",
            "不登录",
            "勿登录",
            "抽样验收",
            "页面核验",
            "只读浏览器",
            "禁止运行用例",
            "禁止执行用例",
            "不要执行用例",
            "不执行用例",
            "勿执行用例",
            "禁止打开浏览器",
            "不要打开浏览器",
            "只读查询",
            "只读验收",
            "只核对",
            "只核验",
            "仅查询",
            "只要查询",
            "查询模块",
            "查询用例",
            "用例列表",
            "用例详情",
            "知识库规则",
            "三个检查点",
            "业务检查点",
            "不要跑用例",
            "不跑用例",
        )
    )
    if readonly_goal:
        allow.append("navigate")
        for d in (
            "login",
            "add_to_cart",
            "submit_order",
            "pay",
            "upload",
            "save",
            "edit",
            "publish",
            "delete",
            "execute_testcase",
            "run_testcase",
            "batch_run",
        ):
            deny.append(d)
        # 标记：验收条件不得强制执行用例/浏览器实测
        scope_flags = {"readonly_verify": True, "forbid_case_execution": True}
    else:
        scope_flags = {}
    # 否定优先：不要加购 / 不要下单 / 不要支付 —— 先解析禁止，再谈允许
    deny_cart = any(
        k in text
        for k in (
            "不要加购",
            "禁止加购",
            "勿加购",
            "别加购",
            "不需要加购",
            "不加购",
            "不要加入购物车",
            "禁止加入购物车",
            "勿加入购物车",
            "不要加购物车",
            "禁止加购物车",
        )
    )
    if any(
        k in text
        for k in (
            "加购",
            "加入购物车",
            "放进购物车",
            "加入购车",
            "Add To Cart",
            "add to cart",
            "add_to_cart",
        )
    ) and not deny_cart:
        allow.append("add_to_cart")
    if any(k in text for k in ("上传", "传图", "Upload Photo", "upload")) and not any(
        k in text for k in ("禁止上传", "不要上传", "勿上传")
    ):
        allow.append("upload")
    requires_wysiwyg = any(
        k in text
        for k in (
            "所见即所得",
            "所见所得",
            "传图",
            "Upload Photo",
            "wysiwyg",
            "WYSIWYG",
            "上传照片",
            "上传图片",
        )
    )
    if requires_wysiwyg and "upload" not in allow:
        allow.append("upload")

    # 否定优先：不要下单/不要支付 不得因子串「下单」「支付」被误授权
    deny_order = any(
        k in text
        for k in (
            "不要下单",
            "不要提交订单",
            "不提交订单",
            "不提交测试订单",
            "禁止下单",
            "不下单",
            "不要结算",
            "不结算",
            "勿下单",
            "勿提交订单",
            "禁止提交订单",
            "不要提交",
        )
    )
    deny_pay = any(
        k in text for k in ("不要支付", "不需要支付", "不支付", "禁止支付", "勿支付",
                            "不付款", "不要付款", "禁止付款", "勿付款")
    )
    deny_login = any(
        k in text
        for k in ("不要登录", "禁止登录", "不登录", "勿登录", "无需登录", "只读")
    )
    if deny_cart:
        deny.append("add_to_cart")
    if deny_order:
        deny.append("submit_order")
    if deny_pay:
        deny.append("pay")
    if deny_login:
        deny.append("login")
    if any(k in text for k in ("禁止保存", "不要保存", "勿保存")):
        deny.append("save")
    if any(k in text for k in ("禁止发布", "不要发布", "勿发布")):
        deny.append("publish")
    if any(k in text for k in ("禁止删除", "不要删除", "勿删除")):
        deny.append("delete")
    if any(k in text for k in ("禁止编辑", "不要编辑", "勿编辑", "禁止编辑提交")):
        deny.append("edit")
    # R06：按动作局部语义；「不要支付」不得吞掉明确「提交订单」授权
    def _action_locally_denied(action_terms: tuple[str, ...]) -> bool:
        for term in action_terms:
            for neg in ("不要", "禁止", "勿", "别", "不需要", "无需", "不"):
                if f"{neg}{term}" in text or f"{neg} {term}" in text:
                    return True
        return False

    if (
        not deny_order
        and any(
            k in text
            for k in (
                "提交订单",
                "提交测试订单",
                "下单",
                "结算",
                "拿 order_sn",
                "order_sn",
                "给我订单号",
            )
        )
        and not _action_locally_denied(("提交订单", "提交测试订单", "下单", "结算"))
    ):
        allow.append("submit_order")
    if (
        not deny_pay
        and any(k in text for k in ("支付", "付款"))
        and not _action_locally_denied(("支付", "付款"))
        and not deny_pay
    ):
        allow.append("pay")
    # 只说加购/不要支付 → 默认不授权 submit_order
    if "add_to_cart" in allow and "submit_order" not in allow:
        deny.append("submit_order")
    # deny 覆盖 allow
    allow = [a for a in allow if a not in deny]
    deliver = []
    if any(k in text for k in ("订单号", "order_sn", "oid")):
        deliver.append("order_sn")
    # 「不要加购」含「加购」子串：不得因否定短语误加入 cart 交付物
    if (
        any(k in text for k in ("购物车", "cart", "加购", "加入购物车"))
        and not deny_cart
        and "add_to_cart" in allow
    ):
        deliver.append("cart_id")
    method = ""
    if any(k in text for k in ("真实文件选择", "原生", "filechooser", "文件选择器")):
        method = "native_or_filechooser"
    out = {
        "allow_actions": sorted(set(allow)),
        "deny_actions": sorted(set(deny)),
        "deliver_identifiers": sorted(set(deliver)),
        "upload_method_requirement": method,
        "requires_wysiwyg_upload": requires_wysiwyg,
        "raw_goal": text[:2000],
    }
    out.update(scope_flags if isinstance(scope_flags, dict) else {})
    return out
