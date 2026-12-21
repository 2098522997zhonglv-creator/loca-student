"""FR03/FR05：结构化任务计划与事实契约。"""

from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from orchestrator_integration.intent_router import (
    INTENT_BROWSER,
    INTENT_PLATFORM,
    INTENT_SEARCH,
    INTENT_WRITE,
    IntentDecision,
)
from orchestrator_integration.stage_plan import infer_auth_scope
from orchestrator_integration.task_orchestrator.budget_presets import (
    LayerBudgetPreset,
    build_layer_budget_preset,
    infer_plan_kind,
)
from orchestrator_integration.task_orchestrator.capability_catalog import (
    capability_exists,
)
from orchestrator_integration.task_orchestrator.flag import STRATEGY_VERSION
from orchestrator_integration.task_goal import (
    PATH_EXECUTE,
    PATH_QA,
    PATH_READONLY,
    TaskGoal,
    parse_task_goal,
    readonly_scope_from_goal,
)

NODE_PENDING = "pending"
NODE_RUNNING = "running"
NODE_DONE = "done"
NODE_WAITING_USER = "waiting_user"
NODE_FAILED = "failed"

TASK_RUNNING = "running"
TASK_WAITING_USER = "waiting_user"
TASK_DONE = "done"
TASK_FAILED = "failed"
TASK_CANCELLED = "cancelled"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class PlanFact:
    key: str
    value: Any
    source: str = ""
    confirmed_at: str = ""
    subject: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PendingAuthAction:
    action_id: str
    task_id: str
    node_id: str
    target: str
    params: Dict[str, Any] = field(default_factory=dict)
    impact_summary: str = ""
    approval: str = "pending"  # pending | approved | denied

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PlanNode:
    node_id: str
    goal: str
    input_refs: List[str] = field(default_factory=list)
    output_keys: List[str] = field(default_factory=list)
    depends_on: List[str] = field(default_factory=list)
    primary_candidates: List[str] = field(default_factory=list)
    fallback_candidates: List[str] = field(default_factory=list)
    pending_auth_actions: List[str] = field(default_factory=list)
    completion_checks: List[str] = field(default_factory=list)
    status: str = NODE_PENDING

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TaskPlan:
    task_id: str
    goal: str
    deliverables: List[str] = field(default_factory=list)
    authorization_scope: Dict[str, Any] = field(default_factory=dict)
    forbidden_actions: List[str] = field(default_factory=list)
    facts: Dict[str, PlanFact] = field(default_factory=dict)
    nodes: List[PlanNode] = field(default_factory=list)
    pending_auth: List[PendingAuthAction] = field(default_factory=list)
    estimated_nodes: int = 0
    current_node: str = ""
    status: str = TASK_RUNNING
    strategy_version: str = STRATEGY_VERSION
    plan_kind: str = ""
    budget_preset: Optional[Dict[str, Any]] = None
    task_goal: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "deliverables": list(self.deliverables),
            "authorization_scope": dict(self.authorization_scope),
            "forbidden_actions": list(self.forbidden_actions),
            "facts": {k: v.to_dict() for k, v in self.facts.items()},
            "nodes": [n.to_dict() for n in self.nodes],
            "pending_auth": [p.to_dict() for p in self.pending_auth],
            "estimated_nodes": self.estimated_nodes,
            "current_node": self.current_node,
            "status": self.status,
            "strategy_version": self.strategy_version,
            "plan_kind": self.plan_kind,
            "budget_preset": dict(self.budget_preset or {}),
            "task_goal": dict(self.task_goal or {}),
        }

    def layer_budget(self) -> Optional[LayerBudgetPreset]:
        raw = self.budget_preset or {}
        if not raw:
            return None
        try:
            return LayerBudgetPreset(
                plan_kind=str(raw.get("plan_kind") or self.plan_kind or ""),
                layer1_preset=int(raw.get("layer1_preset") or 0),
                layer2_reserve=int(raw.get("layer2_reserve") or 0),
                layer3_reserve=int(raw.get("layer3_reserve") or 0),
                estimated_nodes=int(raw.get("estimated_nodes") or self.estimated_nodes),
                case_count=int(raw.get("case_count") or 0),
                max_tool_actions=int(raw.get("max_tool_actions") or 0),
                max_tokens=int(raw.get("max_tokens") or 50_000),
                max_duration_seconds=int(raw.get("max_duration_seconds") or 900),
                max_model_calls=int(raw.get("max_model_calls") or 30),
            )
        except (TypeError, ValueError):
            return None

    def node_by_id(self, node_id: str) -> Optional[PlanNode]:
        for n in self.nodes:
            if n.node_id == node_id:
                return n
        return None

    def current(self) -> Optional[PlanNode]:
        return self.node_by_id(self.current_node) if self.current_node else (
            self.nodes[0] if self.nodes else None
        )


def plan_from_dict(data: Optional[Dict[str, Any]]) -> Optional[TaskPlan]:
    if not isinstance(data, dict) or not data.get("task_id"):
        return None
    facts: Dict[str, PlanFact] = {}
    for k, v in (data.get("facts") or {}).items():
        if isinstance(v, dict):
            facts[k] = PlanFact(
                key=v.get("key") or k,
                value=v.get("value"),
                source=str(v.get("source") or ""),
                confirmed_at=str(v.get("confirmed_at") or ""),
                subject=str(v.get("subject") or ""),
            )
    nodes = []
    for raw in data.get("nodes") or []:
        if not isinstance(raw, dict):
            continue
        nodes.append(
            PlanNode(
                node_id=str(raw.get("node_id") or ""),
                goal=str(raw.get("goal") or ""),
                input_refs=list(raw.get("input_refs") or []),
                output_keys=list(raw.get("output_keys") or []),
                depends_on=list(raw.get("depends_on") or []),
                primary_candidates=list(raw.get("primary_candidates") or []),
                fallback_candidates=list(raw.get("fallback_candidates") or []),
                pending_auth_actions=list(raw.get("pending_auth_actions") or []),
                completion_checks=list(raw.get("completion_checks") or []),
                status=str(raw.get("status") or NODE_PENDING),
            )
        )
    pending = []
    for raw in data.get("pending_auth") or []:
        if not isinstance(raw, dict):
            continue
        pending.append(
            PendingAuthAction(
                action_id=str(raw.get("action_id") or ""),
                task_id=str(raw.get("task_id") or ""),
                node_id=str(raw.get("node_id") or ""),
                target=str(raw.get("target") or ""),
                params=dict(raw.get("params") or {}),
                impact_summary=str(raw.get("impact_summary") or ""),
                approval=str(raw.get("approval") or "pending"),
            )
        )
    return TaskPlan(
        task_id=str(data["task_id"]),
        goal=str(data.get("goal") or ""),
        deliverables=list(data.get("deliverables") or []),
        authorization_scope=dict(data.get("authorization_scope") or {}),
        forbidden_actions=list(data.get("forbidden_actions") or []),
        facts=facts,
        nodes=nodes,
        pending_auth=pending,
        estimated_nodes=int(data.get("estimated_nodes") or len(nodes)),
        current_node=str(data.get("current_node") or (nodes[0].node_id if nodes else "")),
        status=str(data.get("status") or TASK_RUNNING),
        strategy_version=str(data.get("strategy_version") or STRATEGY_VERSION),
        plan_kind=str(data.get("plan_kind") or ""),
        budget_preset=dict(data.get("budget_preset") or {}) or None,
        task_goal=dict(data.get("task_goal") or {}) or None,
    )


def _filter_real(caps: Sequence[str]) -> List[str]:
    out: List[str] = []
    for c in caps:
        cid = (c or "").strip()
        if not cid:
            continue
        if capability_exists(cid) or cid.startswith("mcp:"):
            out.append(cid)
        # 规划阶段允许 skill 名即使 catalog 瞬时缺失（本地未 reload）
        elif re.match(r"^[a-z0-9][a-z0-9_\-]+$", cid):
            out.append(cid)
    # 去重保序
    seen = set()
    uniq = []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def build_task_plan(
    message: str,
    decision: IntentDecision,
    *,
    task_id: Optional[str] = None,
    prior_facts: Optional[Dict[str, Any]] = None,
    auth_scope: Optional[Dict[str, Any]] = None,
    task_goal: Optional[TaskGoal] = None,
) -> TaskPlan:
    """生成可推进的结构化计划；简单任务单节点。"""
    text = (message or "").strip()
    goal_struct = task_goal or parse_task_goal(text)
    tid = (task_id or "").strip() or f"orch-{uuid.uuid4().hex[:12]}"
    scope = dict(auth_scope or infer_auth_scope(text))
    allow = set(scope.get("allow_actions") or [])
    deny = set(scope.get("deny_actions") or [])
    deliver = list(scope.get("deliver_identifiers") or [])

    facts: Dict[str, PlanFact] = {}
    if isinstance(prior_facts, dict):
        for k, v in prior_facts.items():
            if k in {"strategy_version", "task_plan", "ready_stages"}:
                continue
            if isinstance(v, dict) and "value" in v:
                facts[k] = PlanFact(
                    key=k,
                    value=v.get("value"),
                    source=str(v.get("source") or "prior"),
                    confirmed_at=str(v.get("confirmed_at") or _now_iso()),
                    subject=str(v.get("subject") or ""),
                )
            else:
                facts[k] = PlanFact(
                    key=k, value=v, source="prior", confirmed_at=_now_iso()
                )

    nodes = _build_nodes(
        text, decision, allow=allow, deny=deny, facts=facts, task_goal=goal_struct
    )
    # 硬约束：禁止动作与计划节点无交集（权限门控只是兜底，不得靠它纠错计划）
    if deny:
        nodes = [n for n in nodes if str(n.node_id or "") not in deny]
        for n in nodes:
            n.pending_auth_actions = [
                a for a in (n.pending_auth_actions or []) if str(a) not in deny
            ]
            n.depends_on = [d for d in (n.depends_on or []) if str(d) not in deny]
    # 校验并清洗候选能力标识
    for n in nodes:
        n.primary_candidates = _filter_real(n.primary_candidates)
        n.fallback_candidates = _filter_real(n.fallback_candidates)

    pending: List[PendingAuthAction] = []
    for n in nodes:
        for action in n.pending_auth_actions:
            pending.append(
                PendingAuthAction(
                    action_id=f"{n.node_id}:{action}",
                    task_id=tid,
                    node_id=n.node_id,
                    target=action,
                    impact_summary=f"节点「{n.goal}」需要动作 {action}",
                )
            )

    current = nodes[0].node_id if nodes else ""
    # 跳过条件已满足的前缀节点
    known_entry = any(
        k in facts for k in ("entry_url", "site_url", "pdp_url", "base_url")
    )
    if known_entry and nodes and nodes[0].node_id == "fetch_conditions":
        nodes[0].status = NODE_DONE
        current = nodes[1].node_id if len(nodes) > 1 else nodes[0].node_id

    plan_kind = infer_plan_kind(
        node_ids=[n.node_id for n in nodes],
        message=text,
    )
    budget = build_layer_budget_preset(
        plan_kind=plan_kind,
        estimated_nodes=len(nodes),
        message=text,
    )
    return TaskPlan(
        task_id=tid,
        goal=text[:2000] or "完成本轮用户目标",
        deliverables=deliver
        or (
            ["order_sn"]
            if "submit_order" in allow
            else (["cart_id"] if "add_to_cart" in allow else [])
        ),
        authorization_scope=scope,
        forbidden_actions=sorted(deny),
        facts=facts,
        nodes=nodes,
        pending_auth=pending,
        estimated_nodes=len(nodes),
        current_node=current,
        status=TASK_RUNNING,
        strategy_version=STRATEGY_VERSION,
        plan_kind=plan_kind,
        budget_preset=budget.to_dict(),
        task_goal=goal_struct.to_dict(),
    )


def classify_readonly_query_scope(text: str) -> str:
    """按用户目标判定只读查询范围：none / modules / list / detail / three_step。

    单步「查询模块」不得升格为三检查点；仅明确多步/验收口径才返回 three_step。
    执行路径与知识问答不占用只读范围；模块号只作为过滤条件。
    """
    t = (text or "").strip()
    if not t:
        return "none"
    shared = parse_task_goal(t)
    if shared.path in {PATH_EXECUTE, PATH_QA}:
        return "none"
    if shared.path == PATH_READONLY:
        scope = readonly_scope_from_goal(shared)
        if scope and scope != "none":
            return scope

    three_explicit = any(
        k in t
        for k in (
            "三个检查点",
            "三检查点",
            "业务检查点",
            "三步检查点",
            "三步验收",
        )
    )
    full_acceptance = any(
        k in t for k in ("只读验收", "全面真实只读", "真实只读验收", "完整只读验收")
    )

    # 「查询模块2的用例列表」= 列表单步（模块号是过滤条件，不是独立模块检查点）
    list_with_module_filter = bool(
        re.search(
            r"(?:查询|查一下|拉取)?模块\s*\d+\s*.{0,12}(?:用例列表|用例|get_testcases)",
            t,
        )
        or re.search(r"查询模块\s*\d+.*(?:用例|列表)", t)
    )

    wants_modules = any(
        k in t
        for k in (
            "查询模块",
            "查模块",
            "模块列表",
            "get_modules",
            "有哪些模块",
            "模块总数",
            "模块有哪些",
            "列出模块",
        )
    ) or bool(
        re.search(r"(?:查询|查一下|列出|统计).{0,8}模块", t)
        and "用例" not in t
    )
    # 「查询模块2的用例…」：模块号是列表过滤，不算独立 get_modules 检查点
    if list_with_module_filter and not any(
        k in t
        for k in (
            "模块列表",
            "get_modules",
            "有哪些模块",
            "模块总数",
            "模块有哪些",
            "列出模块",
            "当前项目模块",
            "全部模块",
        )
    ):
        # 仅「查询模块N…用例」话术时关掉 wants_modules
        if re.search(r"查询模块\s*\d+", t) and "用例" in t:
            wants_modules = False
    wants_list = any(
        k in t
        for k in (
            "用例列表",
            "查询用例",
            "查用例",
            "get_testcases",
            "list_testcases",
            "拉取用例",
        )
    ) or list_with_module_filter
    wants_detail = any(
        k in t
        for k in (
            "用例详情",
            "get_testcase_detail",
            "读取首条",
            "读取详情",
            "查详情",
            "首条用例详情",
            "详情及归属",
            "详情归属",
            "列表与详情",
            "与详情",
            "核对前",
            "核验前",
            "前三条",
            "前三详",
        )
    ) or bool(
        re.search(r"(?:读取|查看|查询)用例\s*\d*\s*详情", t)
        or re.search(r"用例\s*\d+\s*详情", t)
        or re.search(r"前\s*[一二三四五六七八九十\d]+\s*条", t)
        or (
            re.search(r"详情", t)
            and re.search(r"用例|归属|列表", t)
        )
    )

    if three_explicit:
        return "three_step"
    if full_acceptance and (wants_modules + wants_list + wants_detail) >= 2:
        return "three_step"
    if wants_modules and wants_list and wants_detail:
        return "three_step"
    # 列表+详情（模块号仅为过滤）：两检查点，禁止收成 1/1
    if list_with_module_filter and wants_detail and not wants_modules:
        return "list_detail"
    if wants_list and wants_detail and not wants_modules:
        return "list_detail"
    if list_with_module_filter and not wants_detail and not three_explicit:
        return "list"
    if wants_modules and wants_list and not wants_detail:
        # 「查模块」+「用例列表」若非「模块N的用例」过滤，视为多步验收
        if not list_with_module_filter:
            return "three_step"
        return "list"
    if wants_detail and not wants_modules and not (
        wants_list and "列表" in t and "详情" not in t
    ):
        # 只要详情；若同时点名列表则仍可能是多步
        if wants_list and "详情" in t:
            return "list_detail"
        return "detail"
    if wants_list and not wants_modules:
        return "list"
    if wants_modules and not wants_list and not wants_detail:
        return "modules"
    if full_acceptance:
        return "three_step"
    if any(
        k in t
        for k in ("只读查询", "仅查询", "只要查询", "只核对", "只核验")
    ):
        if wants_detail:
            return "detail"
        if wants_list:
            return "list"
        if wants_modules or "模块" in t:
            return "modules"
        return "three_step"
    return "none"


def _readonly_platform_candidates() -> List[str]:
    return [
        "loca-stude",
        "ui-automation",
        "execute_skill_script",
        "read_skill_content",
    ]


def _node_query_modules(*, depends_on: Optional[List[str]] = None) -> PlanNode:
    return PlanNode(
        node_id="query_modules",
        goal=(
            "只读查询目标项目模块列表（project_id → module_id/模块名/总数）；"
            "必须写入 modules_operation_id 与 module_list_total；"
            "禁止 execute_testcase / 打开浏览器登录"
        ),
        depends_on=list(depends_on or []),
        primary_candidates=_readonly_platform_candidates() + ["knowledge_search"],
        fallback_candidates=["report_task_blocked"],
        output_keys=[
            "module_ids",
            "module_names",
            "module_list_total",
            "modules_operation_id",
            "query_context",
            "discovery_evidence",
        ],
        completion_checks=[
            "已写入 modules_operation_id 与至少一个 module_id 或明确空模块；"
            "无 operation_id 的模块数不得宣称完成"
        ],
    )


def _node_query_case_list(*, depends_on: Optional[List[str]] = None) -> PlanNode:
    deps = list(depends_on) if depends_on is not None else ["query_modules"]
    return PlanNode(
        node_id="query_case_list",
        goal=(
            "只读：按已核/给定模块拉取用例列表；"
            "写入 list_operation_id、case 总数与 first_case_id；"
            "列表命中 ≠ 详情已核；禁止 execute_testcase"
        ),
        depends_on=deps,
        primary_candidates=_readonly_platform_candidates(),
        fallback_candidates=["report_task_blocked"],
        output_keys=[
            "list_case_ids",
            "first_case_id",
            "list_operation_id",
            "discovery_evidence",
            "query_context",
            "structured_results",
        ],
        completion_checks=[
            "成功列表已入账（含 list_operation_id 与 first_case_id）；"
            "空列表标明未发现记录，不得冒充零覆盖"
        ],
    )


def _node_query_case_detail(*, depends_on: Optional[List[str]] = None) -> PlanNode:
    deps = list(depends_on) if depends_on is not None else ["query_case_list"]
    return PlanNode(
        node_id="query_case_detail",
        goal=(
            "只读：对 first_case_id/指定 case 执行 get_testcase_detail；"
            "校验 project_id/module_id/case_id 归属，并核验步骤与预期结果字段；"
            "详情业务失败或硬归属冲突不得记成功；禁止 execute_testcase"
        ),
        depends_on=deps,
        primary_candidates=_readonly_platform_candidates(),
        fallback_candidates=["report_task_blocked"],
        output_keys=[
            "detail_reads",
            "detail_operation_ids",
            "detail_fields",
            "detail_affiliation",
            "discovery_evidence",
            "structured_results",
        ],
        completion_checks=[
            "详情已入账（含 detail operation_id、归属字段、步骤与预期结果）；"
            "无详情正文/op_id 不得仅写「已核详情」"
        ],
    )


def build_readonly_query_nodes(scope: str) -> List[PlanNode]:
    """按范围生成只读查询计划节点（1～3 个），检查点与目标一致。"""
    s = (scope or "").strip() or "three_step"
    if s == "modules":
        return [_node_query_modules(depends_on=[])]
    if s == "list":
        return [_node_query_case_list(depends_on=[])]
    if s == "detail":
        return [_node_query_case_detail(depends_on=[])]
    if s == "list_detail":
        return [
            _node_query_case_list(depends_on=[]),
            _node_query_case_detail(depends_on=["query_case_list"]),
        ]
    # three_step：模块 → 列表 → 详情
    return [
        _node_query_modules(depends_on=[]),
        _node_query_case_list(depends_on=["query_modules"]),
        _node_query_case_detail(depends_on=["query_case_list"]),
    ]


def _build_nodes(
    text: str,
    decision: IntentDecision,
    *,
    allow: set,
    deny: set,
    facts: Dict[str, PlanFact],
    task_goal: Optional[TaskGoal] = None,
) -> List[PlanNode]:
    goal_struct = task_goal or parse_task_goal(text)
    if goal_struct.path == PATH_QA:
        return [
            PlanNode(
                node_id="single",
                goal=text[:200] or "完成本轮用户目标",
                primary_candidates=["knowledge_search"],
                fallback_candidates=["read_skill_content", "report_task_blocked"],
                completion_checks=["完成用户目标且无越权"],
            )
        ]
    if goal_struct.path == PATH_READONLY:
        scope = readonly_scope_from_goal(goal_struct)
        if scope and scope != "none":
            return build_readonly_query_nodes(scope)
    browserish = INTENT_BROWSER in decision.intents or any(
        k in text
        for k in (
            "浏览器",
            "加购",
            "上传",
            "下单",
            "所见即所得",
            "所见所得",
            "callie",
            "playwright",
            "购物车",
            # 商品中心 / UI 回归检查清单（不得落成无业务检查点的 single）
            "回归",
            "检查点",
            "截图",
            "复测",
            "goods-list",
            "商品中心",
            "商品ID",
            "商品 id",
            "编辑展示",
            "定制设置",
            "定制价格",
        )
    )
    # 与 intent_router 对齐：允许「执行…模块N…全部用例」中间夹需求标题
    try:
        from orchestrator_integration.intent_router import (
            looks_like_testcase_execute_keywords,
        )

        executeish = (
            goal_struct.path == PATH_EXECUTE
            or looks_like_testcase_execute_keywords(text)
            or any(
                k in text
                for k in (
                    "执行用例",
                    "执行测试",
                    "执行分支",
                    "跑用例",
                    "testcase",
                    "自动化执行",
                    "用例执行",
                )
            )
        )
    except Exception:
        executeish = goal_struct.path == PATH_EXECUTE or any(
            k in text
            for k in (
                "执行用例",
                "执行测试",
                "执行分支",
                "跑用例",
                "testcase",
                "自动化执行",
                "用例执行",
            )
        )
    if goal_struct.path == PATH_EXECUTE:
        executeish = True
    elif goal_struct.path in {PATH_QA, PATH_READONLY}:
        executeish = False
    searchish = INTENT_SEARCH in decision.intents or any(
        k in text for k in ("知识库", "查规则", "入口", "分支", "tip-")
    )
    platform_write = INTENT_WRITE in decision.intents and INTENT_PLATFORM in decision.intents

    apiish = any(
        k in text
        for k in (
            "接口",
            "api",
            "API",
            "场景用例",
            "task_suite",
            "套件",
            "run_interface",
        )
    )

    # 只读核验：按实际目标生成 1～3 个匹配检查点，禁止单步查询套三检查点
    readonly_scope = classify_readonly_query_scope(text)
    readonly_verify = (
        readonly_scope != "none"
        or "execute_testcase" in deny
        or "run_testcase" in deny
        or any(
            k in text
            for k in (
                "禁止运行用例",
                "禁止执行用例",
                "不要执行用例",
                "不执行用例",
                "勿执行用例",
                "不要跑用例",
                "不跑用例",
                "只读验收",
                "只读查询",
                "只核对",
                "只核验",
                "仅查询",
                "只要查询",
                "知识库规则",
            )
        )
    )
    if goal_struct.path != PATH_EXECUTE and (readonly_verify or readonly_scope != "none"):
        scope = readonly_scope if readonly_scope != "none" else (
            "three_step"
            if any(k in text for k in ("只读验收", "三个检查点", "业务检查点"))
            else "modules"
            if any(k in text for k in ("模块", "get_modules"))
            else "list"
            if any(k in text for k in ("用例", "get_testcase", "testcase"))
            else "three_step"
        )
        # deny-only 且无查询对象：不强制三检查点，落到后面的简单单节点
        if readonly_scope == "none" and scope == "three_step" and not any(
            k in text
            for k in (
                "只读验收",
                "三个检查点",
                "业务检查点",
                "模块",
                "用例",
                "只读查询",
                "仅查询",
                "只要查询",
            )
        ):
            scope = "none"
        if scope != "none":
            return build_readonly_query_nodes(scope)

    # 用例执行路径优先：即使话术带「浏览器实测」，也走执行计划（浏览器在二层备用）
    # P1/R12：prepare → 标识登记 → run → assert → cleanup（主流程失败仍清理）
    # 浏览器任务也会要求核对「接口返回字段」；这不是执行平台接口用例。
    explicit_api_execution = any(
        k in text
        for k in ("执行接口", "接口用例", "接口场景", "场景用例", "接口测试",
                  "API测试", "API 测试", "run_interface", "task_suite", "套件")
    )
    if executeish or (
        apiish
        and (not browserish or explicit_api_execution)
        and any(k in text for k in ("执行", "跑", "断言", "回归"))
    ):
        need_prepare = any(
            k in text
            for k in (
                "准备数据",
                "数据准备",
                "前置",
                "造数",
                "清理",
                "参数化",
                "前后置",
                "prepare",
                "cleanup",
                "复杂用例",
                "复杂测试",
            )
        )
        nodes: List[PlanNode] = [
            PlanNode(
                node_id="query_cases",
                goal="区分来源类型并查询可执行用例/环境（平台/UI/API 标识不混用）；查到后立刻进入执行，禁止 discovery 死循环",
                primary_candidates=[
                    "ui-automation",
                    "loca-stude",
                    "api-automation",
                    "execute_skill_script",
                    "knowledge_search",
                ],
                fallback_candidates=["read_skill_content", "playwright-skill"],
                output_keys=["case_ref", "testcase_id", "env_base_url", "source_type"],
                completion_checks=[
                    "已确认来源类型与可执行方式；无 UiTestCase 时记录可转临时浏览器脚本并进入 run_or_browser"
                ],
            ),
        ]
        if need_prepare:
            nodes.append(
                PlanNode(
                    node_id="prepare_data",
                    goal=(
                        "准备测试数据并登记对象标识到 facts"
                        "（API 造数 / UI front_sql·front_custom / 参数化行）；"
                        "仅引用准备成功的数据"
                    ),
                    depends_on=["query_cases"],
                    primary_candidates=[
                        "api-automation",
                        "ui-automation",
                        "execute_skill_script",
                    ],
                    fallback_candidates=["loca-stude", "request_executor_heal"],
                    input_refs=["case_ref", "testcase_id", "source_type"],
                    output_keys=[
                        "prepared_object_ids",
                        "object_id",
                        "extracted_vars",
                        "parametrize_rows",
                    ],
                    completion_checks=[
                        "准备成功对象已写入 facts；失败对象不得传入主流程；"
                        "区分环境失败与造数失败"
                    ],
                )
            )
            run_dep = ["prepare_data"]
        elif apiish:
            nodes.append(
                PlanNode(
                    node_id="api_prepare_or_run",
                    goal="接口准备数据或执行场景/单接口；绑定本次 task_execution_id",
                    depends_on=["query_cases"],
                    primary_candidates=["api-automation", "execute_skill_script"],
                    fallback_candidates=["loca-stude", "request_executor_heal"],
                    output_keys=[
                        "execution_id",
                        "task_execution_id",
                        "object_id",
                        "extracted_vars",
                    ],
                    completion_checks=[
                        "返回本次执行标识；外层 success 不等于测试 passed；断言结果可核验"
                    ],
                )
            )
            run_dep = ["api_prepare_or_run"]
        else:
            run_dep = ["query_cases"]
        nodes.append(
            PlanNode(
                node_id="run_or_browser",
                goal=(
                    "有 UI 用例则立刻 execute_testcase --wait_result（关联本次 record_id）；"
                    "UI 为空则 playwright 按功能步骤实测；禁止再堆 get_* discovery"
                ),
                depends_on=list(run_dep),
                primary_candidates=[
                    "ui-automation",
                    "playwright-skill",
                    "execute_skill_script",
                    "knowledge_search",
                ],
                fallback_candidates=[
                    "playwright-cli",
                    "request_executor_heal",
                ],
                input_refs=[
                    "case_ref",
                    "object_id",
                    "extracted_vars",
                    "prepared_object_ids",
                ],
                output_keys=[
                    "execution_id",
                    "record_id",
                    "screenshots",
                    "page_facts",
                    "parametrize_results",
                ],
                completion_checks=[
                    "查询/报告只含本次 execution_id／record_id；"
                    "条件假分支为 skipped 非 passed；参数化行结果隔离"
                ],
            )
        )
        nodes.append(
            PlanNode(
                node_id="assert_and_deliver",
                goal="逐项业务断言并交付；区分产品缺陷/环境/工具问题",
                depends_on=["run_or_browser"],
                primary_candidates=[
                    "playwright-skill",
                    "api-automation",
                    "assert_task_postcondition",
                ],
                fallback_candidates=["ui-automation", "report_task_blocked"],
                input_refs=["execution_id", "record_id", "order_sn", "cart_id"],
                output_keys=["assertions", "summary"],
                completion_checks=[
                    "每项预期有实际值与比较结果；禁止弱断言假通过；未取得字段标明原因"
                ],
            )
        )
        if need_prepare:
            nodes.append(
                PlanNode(
                    node_id="cleanup_data",
                    goal=(
                        "清理本次准备对象（保留用户要求保留的产物）；"
                        "主流程失败仍须执行；清理失败与测试失败分报"
                    ),
                    depends_on=["assert_and_deliver"],
                    primary_candidates=[
                        "api-automation",
                        "ui-automation",
                        "execute_skill_script",
                    ],
                    fallback_candidates=["loca-stude", "report_task_blocked"],
                    input_refs=[
                        "prepared_object_ids",
                        "object_id",
                        "execution_id",
                        "record_id",
                    ],
                    output_keys=["cleanup_status", "cleanup_errors"],
                    completion_checks=[
                        "仅清理本次登记对象；清理失败写入 cleanup_errors，"
                        "不得掩盖测试失败结论"
                    ],
                )
            )
        return nodes

    # 浏览器下单参考路径（需求 §5）
    if browserish:
        nodes: List[PlanNode] = []
        if searchish or "entry_url" not in facts:
            nodes.append(
                PlanNode(
                    node_id="fetch_conditions",
                    goal="获取站点入口、目标商品与必要规则",
                    primary_candidates=["knowledge_search", "read_skill_content"],
                    fallback_candidates=["loca-stude", "url-reader"],
                    output_keys=["entry_url", "product_hint", "rules"],
                    completion_checks=["入口或推导规则已具备"],
                )
            )
        dep0 = [nodes[0].node_id] if nodes else []
        nodes.append(
            PlanNode(
                node_id="check_executable",
                goal="检查入口可访问且商品条件可操作",
                depends_on=list(dep0),
                primary_candidates=["playwright-skill", "execute_skill_script"],
                fallback_candidates=["knowledge_search", "playwright-cli"],
                input_refs=["entry_url"],
                output_keys=["page_ok", "product_url"],
                completion_checks=["页面可访问；目标商品可定位"],
            )
        )
        if "upload" in allow or any(
            k in text for k in ("上传", "传图", "所见即所得", "所见所得")
        ):
            nodes.append(
                PlanNode(
                    node_id="customize_upload",
                    goal="定制并上传测试图，核验预览",
                    depends_on=["check_executable"],
                    primary_candidates=["playwright-skill", "execute_skill_script"],
                    fallback_candidates=["playwright-cli", "request_executor_heal"],
                    input_refs=["product_url", "test_image"],
                    output_keys=["upload_ok", "preview_ok"],
                    completion_checks=["上传成功状态；预览与测试图对应"],
                )
            )
            cart_dep = ["customize_upload"]
        else:
            cart_dep = ["check_executable"]

        # 禁止动作优先：不要加购 → 不得因「加购」子串生成加购节点
        if "add_to_cart" not in deny and (
            "add_to_cart" in allow
            or (
                any(k in text for k in ("加购", "加入购物车", "购物车", "下单", "订单"))
                and not any(
                    k in text
                    for k in (
                        "不要加购",
                        "禁止加购",
                        "勿加购",
                        "别加购",
                        "不需要加购",
                        "不加购",
                    )
                )
            )
        ):
            nodes.append(
                PlanNode(
                    node_id="add_to_cart",
                    goal="加入购物车并校验真实返回",
                    depends_on=list(cart_dep),
                    primary_candidates=["playwright-skill", "execute_skill_script"],
                    fallback_candidates=["playwright-cli", "request_executor_heal"],
                    output_keys=["cart_id", "cart_item_id", "amount"],
                    completion_checks=["站点真实购物车标识；不编造 cart_id"],
                )
            )
            order_dep = ["add_to_cart"]
        else:
            order_dep = list(cart_dep)

        if "submit_order" in allow:
            nodes.append(
                PlanNode(
                    node_id="submit_order",
                    goal="提交测试订单（不支付）并取得订单标识",
                    depends_on=list(order_dep),
                    primary_candidates=["playwright-skill", "execute_skill_script"],
                    fallback_candidates=["request_executor_heal"],
                    output_keys=["order_sn"],
                    completion_checks=["真实 order_sn；未执行支付"],
                )
            )
            deliver_dep = ["submit_order"]
        elif "submit_order" not in deny and any(
            k in text for k in ("下单", "提交订单", "订单号")
        ):
            # 用户口头要订单但授权推断未放行 → 三层待授权
            nodes.append(
                PlanNode(
                    node_id="submit_order",
                    goal="提交测试订单（待用户授权）",
                    depends_on=list(order_dep),
                    primary_candidates=[],
                    fallback_candidates=[],
                    pending_auth_actions=["submit_order"],
                    output_keys=["order_sn"],
                    completion_checks=["取得批准后提交并返回 order_sn"],
                )
            )
            deliver_dep = ["submit_order"]
        else:
            deliver_dep = list(order_dep)

        nodes.append(
            PlanNode(
                node_id="verify_deliver",
                goal="核验业务终态并交付约定字段",
                depends_on=list(deliver_dep),
                primary_candidates=["playwright-skill", "assert_task_postcondition"],
                fallback_candidates=["knowledge_search", "report_task_blocked"],
                output_keys=["deliverables"],
                completion_checks=["目标对象、状态、约定字段与证据齐全"],
            )
        )
        return nodes

    if platform_write:
        return [
            PlanNode(
                node_id="platform_draft",
                goal="只读确认后准备平台写入草稿",
                primary_candidates=["loca-stude", "execute_skill_script", "read_skill_content"],
                fallback_candidates=["knowledge_search"],
                pending_auth_actions=["platform_write"] if "确认" not in text else [],
                output_keys=["draft"],
                completion_checks=["写入前已确认或等待批准"],
            )
        ]

    # 简单任务：单节点
    caps = ["knowledge_search"] if searchish else []
    if INTENT_PLATFORM in decision.intents:
        caps = ["loca-stude", "execute_skill_script", "read_skill_content"]
    return [
        PlanNode(
            node_id="single",
            goal=text[:200] or "完成本轮用户目标",
            primary_candidates=_filter_real(caps) or ["knowledge_search"],
            fallback_candidates=["read_skill_content", "report_task_blocked"],
            completion_checks=["完成用户目标且无越权"],
        )
    ]


def revise_affected_nodes(
    plan: TaskPlan,
    *,
    conflict_keys: Optional[Sequence[str]] = None,
    entry_changed: bool = False,
) -> TaskPlan:
    """依赖不成立或入口变化时仅修订受影响节点。"""
    touch = set(conflict_keys or [])
    if entry_changed:
        touch |= {"entry_url", "product_url", "pdp_url"}
    if not touch:
        return plan
    for n in plan.nodes:
        if n.status == NODE_DONE and (
            touch.intersection(n.output_keys) or touch.intersection(n.input_refs)
        ):
            n.status = NODE_PENDING
        if any(d for d in n.depends_on if plan.node_by_id(d) and plan.node_by_id(d).status != NODE_DONE):
            if n.status == NODE_DONE:
                n.status = NODE_PENDING
    # 当前节点回退到第一个未完成
    for n in plan.nodes:
        if n.status != NODE_DONE:
            plan.current_node = n.node_id
            break
    return plan
