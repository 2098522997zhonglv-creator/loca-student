"""跨轮任务上下文（FR08.4 / FR08.5）：分类与工具裁剪前加载未完成任务。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

TURN_NONE = "none"
TURN_CONTINUE = "continue"
TURN_SUPPLEMENT = "supplement"
TURN_NEW = "new_question"
TURN_CANCEL = "cancel"
TURN_AMBIGUOUS = "ambiguous"
TURN_CORRECT = "correct"

_OPEN_STATUSES = (
    "queued",
    "pending",
    "running",
    "awaiting_approval",
    "blocked",
    "paused",
    "cancelling",
)

_CONTINUE_CUES = ("继续", "接着", "剩下的", "复用 session_id", "按上面的方案")
_CANCEL_CUES = ("取消任务", "停止任务", "终止任务", "算了不做了", "不要继续了")
_SUPPLEMENT_CUES = (
    "测试环境",
    "生产环境",
    "预发",
    "预发布",
    "美站",
    "欧站",
    "中站",
    "站点",
    "后台",
    "环境",
    "账号",
    "店铺",
    "用测试",
    "用生产",
    "选美",
    "选欧",
    "选中",
)
_NEW_QUESTION_MARKERS = (
    "另外问",
    "另问",
    "新任务",
    "换个问题",
    "别的问题",
    "无关的",
    "先问一下",
)
# pending 未空时禁止「重新 discovery」话术开新单
_REDISCOVERY_CUES = re.compile(
    r"(?i)重新(查|拉|枚举|discovery)|再\s*get_modules|重新拉模块|"
    r"先查(一遍)?模块|重新获取用例列表|再枚举"
)
_PURE_QA_TAIL = re.compile(
    r"(是什么|是啥|什么意思|怎么理解|如何理解|为什么|解释一下|有什么区别|"
    r"必填吗|是否必填|是不是.{0,12}必填|变为必填|必填了|"
    r"怎么用|如何用|怎么配|如何配置|规则是什么|什么规则)"
    r"[？?\s]*$"
)
# 任务进度/阻塞类追问：仍绑回执行任务；领域概念问答不得绑回长浏览器环
_TASK_META_QA_RE = re.compile(
    r"(进度|卡住|阻塞|blocker|门禁|acceptance|"
    r"为什么.{0,12}(没|未).{0,8}(跑|执行)|其余用例|当前任务)"
)
# 粘贴整份需求正文：不得因文中「站点/环境」被当成补参绑回浏览器环
_REQUIREMENT_PASTE_RE = re.compile(
    r"(需求背景|需求描述|目标用户|使用场景|设计目的|"
    r"【需求背景】|【需求描述】|字段导入逻辑|"
    r"以下预览和导入导出|preview_langs)"
)
_EXEC_STAGES = frozenset(
    {
        "browser_interact",
        "execute",
        "execute_testcase",
        "run_or_browser",
        "persist",
        "generate_draft",
        # 只读三检查点：阻塞后「继续」必须续接原任务，不能当僵尸 QA 开新单
        "query_modules",
        "query_case_list",
        "query_case_detail",
        "query_cases",
        "verify_readonly",
        "verify_ui_coverage",
    }
)
# A task can be durably blocked before its first executable node starts (for
# example, tool budget exhaustion while ``fetch_conditions`` is current).  In
# that case current_stage alone is not enough to decide whether a bare
# continuation should restore the execution route.  Require a concrete
# executable node in the persisted plan so old KB/QA shells stay excluded.
_EXECUTABLE_PLAN_STAGES = frozenset(
    {
        "browser_interact",
        "check_executable",
        "customize_upload",
        "add_to_cart",
        "submit_order",
        "verify_deliver",
        "execute",
        "execute_testcase",
        "run_or_browser",
        "persist",
        "generate_draft",
        "query_modules",
        "query_case_list",
        "query_case_detail",
        "query_cases",
        "verify_readonly",
        "verify_ui_coverage",
    }
)
BROWSER_ACTIONS = frozenset(
    {"upload", "add_to_cart", "submit_order", "checkout", "pay"}
)


@dataclass
class PriorTaskContext:
    """用户/会话范围内当前未完成任务快照。"""

    task_pk: int
    public_task_id: str
    goal: str
    current_stage: str
    stage_plan: List[Dict[str, Any]] = field(default_factory=list)
    auth_scope: Dict[str, Any] = field(default_factory=dict)
    task_scope: Dict[str, Any] = field(default_factory=dict)
    status: str = ""
    session_id: str = ""
    waiting_captcha: bool = False
    # 未完成 execute_ledger（pending 或未到 deliver）：防误开新单
    has_incomplete_execute_ledger: bool = False

    @property
    def allow_actions(self) -> Set[str]:
        return set((self.auth_scope or {}).get("allow_actions") or [])

    @property
    def is_browser_authorized(self) -> bool:
        if self.current_stage == "browser_interact":
            return True
        return bool(self.allow_actions & BROWSER_ACTIONS)

    @property
    def is_readonly_verify(self) -> bool:
        auth = self.auth_scope or {}
        scope = self.task_scope or {}
        return bool(
            auth.get("readonly_verify")
            or scope.get("readonly_verify")
            or auth.get("deny_actions")
            and "execute_testcase" in set(auth.get("deny_actions") or [])
            and any(
                str(s.get("stage_id") or s.get("node_id") or "")
                in {
                    "query_modules",
                    "query_case_list",
                    "query_case_detail",
                    "query_cases",
                    "verify_readonly",
                }
                for s in (self.stage_plan or [])
                if isinstance(s, dict)
            )
        )

    @property
    def is_executable_stage(self) -> bool:
        if self.current_stage in _EXEC_STAGES:
            return True
        if self.allow_actions:
            return True
        # 只读验收任务即使停在 kb_rules/assert 也要允许「继续」续接
        if self.is_readonly_verify and self.status in _OPEN_STATUSES:
            return True
        if self.status not in {"blocked", "paused"}:
            return False
        # A blocked task may still be resumable when progress accounting left
        # it on a planning node. Only restore it when its persisted plan has a
        # real business/action node; a blocked KB-only task remains excluded.
        return any(
            isinstance(stage, dict)
            and str(stage.get("stage_id") or stage.get("node_id") or "")
            in _EXECUTABLE_PLAN_STAGES
            for stage in (self.stage_plan or [])
        )


def _incomplete_execute_ledger(task) -> bool:
    facts = dict(getattr(task, "facts", None) or {})
    try:
        from orchestrator_integration.execute_step_ledger import (
            STEP_DELIVER,
            run_cases_pending_active,
            seed_execute_ledger,
        )

        fx = seed_execute_ledger(facts)
        led = dict(fx.get("execute_ledger") or {})
        if not led.get("enabled"):
            return False
        if run_cases_pending_active(fx):
            return True
        step = str(led.get("current_step") or "")
        return bool(step) and step != STEP_DELIVER
    except Exception:
        led = dict(facts.get("execute_ledger") or {})
        if not led.get("enabled"):
            return False
        pending = list(led.get("pending_case_ids") or [])
        return bool(pending) or str(led.get("current_step") or "") not in (
            "",
            "deliver",
        )


def _task_to_prior(task, session_id: str = "") -> PriorTaskContext:
    return PriorTaskContext(
        task_pk=int(task.pk),
        public_task_id=str(task.public_task_id or task.pk),
        goal=str(task.goal or ""),
        current_stage=str(task.current_stage or ""),
        stage_plan=list(task.stage_plan or []),
        auth_scope=dict(task.auth_scope or {}),
        task_scope=dict(task.task_scope or {}),
        status=str(task.status or ""),
        session_id=session_id
        or str(getattr(getattr(task, "session", None), "session_id", "") or ""),
        waiting_captcha=_task_waiting_captcha(task),
        has_incomplete_execute_ledger=_incomplete_execute_ledger(task),
    )


def _task_waiting_captcha(task) -> bool:
    facts = dict(getattr(task, "facts", None) or {})
    if facts.get("captcha_wait"):
        return True
    blocker = facts.get("unique_blocker") or {}
    return str(blocker.get("blocker_code") or "") == "waiting_user_captcha"


_TASK_ID_RE = re.compile(r"^[0-9a-f]{8,32}$", re.I)
_TASK_ID_LABELED_RE = re.compile(
    r"(?i)(?:task[_\s-]*id|任务\s*id|任务号)\s*[:：=]\s*([0-9a-f]{8,32})"
)


def named_task_id(message: str) -> str:
    """用户整句只回了一个 task_id 时，按这个 id 续跑，不当成新补充。"""
    text = (message or "").strip()
    if _TASK_ID_RE.fullmatch(text):
        return text
    return ""


def requested_task_id(message: str) -> str:
    """整句 id，或 task_id:xxxx 这种显式标注。句中多个不同 id 时不猜测。"""
    text = (message or "").strip()
    bare = named_task_id(text)
    if bare:
        return bare
    labeled = _TASK_ID_LABELED_RE.findall(text)
    unique = []
    for item in labeled:
        key = item.lower()
        if key not in unique:
            unique.append(item)
    if len(unique) == 1:
        return unique[0]
    return ""


def resume_binding_error(task, *, session_id: str = "", user_id: int = 0) -> str:
    """指定 task_id 必须属于当前会话、当前用户，且尚未终态。"""
    if task is None:
        return "task_not_found"
    status = str(getattr(task, "status", "") or "")
    if status in {"cancelled", "completed", "failed"}:
        return "task_not_recoverable"
    owner = int(getattr(task, "user_id", 0) or 0)
    if owner and user_id and owner != int(user_id):
        return "task_not_in_session"
    sess = ""
    try:
        sess = str(getattr(getattr(task, "session", None), "session_id", "") or "")
    except Exception:
        sess = ""
    if session_id and sess and sess != str(session_id):
        return "task_not_in_session"
    return ""


_CAPTCHA_REPLY_RE = re.compile(r"^[A-Za-z0-9]{3,8}$")
_CAPTCHA_LABELED_RE = re.compile(
    r"^(?:验证码|captcha)\s*[:：]?\s*([A-Za-z0-9]{3,8})$",
    re.I,
)
# 登录时要验证码截图：这是让执行环去登录并交付截图，不是「美站」这类补参
_LOGIN_CAPTCHA_SHOT_RE = re.compile(
    r"(?:"
    r"(?:登录|登陆).{0,40}(?:验证码|captcha).{0,16}(?:截图|截一张|给我|发我)|"
    r"(?:验证码|captcha).{0,16}(?:截图|截一张|给我|发我)|"
    r"(?:截图|截一张).{0,16}(?:验证码|captcha)"
    r")",
    re.I,
)


def looks_like_captcha_reply(message: str) -> bool:
    """整句是一段验证码时，回到暂停中的验证码任务，而不是新开任务。"""
    text = (message or "").strip().strip("。.")
    if named_task_id(text):
        return False
    if _CAPTCHA_REPLY_RE.fullmatch(text):
        return True
    return bool(_CAPTCHA_LABELED_RE.fullmatch(text))


def looks_like_login_captcha_screenshot_ask(message: str) -> bool:
    """用户要求登录时把验证码截图交出来。须续跑执行环，不得 keep_blocked 短路。"""
    text = (message or "").strip()
    if not text or len(text) > 80:
        return False
    if looks_like_captcha_reply(text):
        return False
    if is_domain_knowledge_qa(text):
        return False
    return bool(_LOGIN_CAPTCHA_SHOT_RE.search(text))


def captcha_resume_target(
    tasks: Optional[List[PriorTaskContext]],
) -> Optional[PriorTaskContext]:
    """优先回到 status=paused 且正在等验证码的任务；多条时取最近一条。"""
    waiting = [t for t in (tasks or []) if t is not None and t.waiting_captcha]
    paused = [t for t in waiting if str(t.status or "") == "paused"]
    pool = paused or waiting
    if not pool:
        return None
    return pool[0]


def latest_paused_captcha_task(
    *,
    session_id: str,
    user_id: int,
) -> Optional[PriorTaskContext]:
    """不按项目过滤，找回本会话里暂停等验证码的任务。"""
    if not session_id or not user_id:
        return None
    from langgraph_integration.models import ChatSession
    from orchestrator_integration.models import AgentTask

    chat = (
        ChatSession.objects.filter(session_id=session_id, user_id=user_id)
        .order_by("-updated_at")
        .first()
    )
    if chat is None:
        chat = ChatSession.objects.filter(session_id=session_id).first()
        if chat is None or int(getattr(chat, "user_id", 0) or 0) != int(user_id):
            return None
    rows = AgentTask.objects.filter(session=chat, status="paused").order_by(
        "-updated_at"
    )[:8]
    for task in rows:
        if _task_waiting_captcha(task):
            return _task_to_prior(task, session_id)
    return None


def list_open_task_contexts(
    *,
    session_id: str,
    user_id: int,
    project_id: Optional[int] = None,
    limit: int = 10,
) -> List[PriorTaskContext]:
    """RC20：列出同会话未完成任务（按更新时间倒序）。"""
    if not session_id or not user_id:
        return []
    from django.db.models import Q
    from langgraph_integration.models import ChatSession
    from orchestrator_integration.models import AgentTask

    chat = (
        ChatSession.objects.filter(session_id=session_id, user_id=user_id)
        .order_by("-updated_at")
        .first()
    )
    if chat is None:
        chat = ChatSession.objects.filter(session_id=session_id).first()
        if chat is None or int(getattr(chat, "user_id", 0) or 0) != int(user_id):
            return []
    qs = AgentTask.objects.filter(session=chat, status__in=_OPEN_STATUSES)
    if project_id is not None:
        qs = qs.filter(Q(project_id=project_id) | Q(project_id__isnull=True))
    rows = list(qs.order_by("-updated_at")[: max(1, int(limit))])
    return [_task_to_prior(t, session_id) for t in rows]


def load_open_task_context(
    *,
    session_id: str,
    user_id: int,
    project_id: Optional[int] = None,
    resume_task_id: str = "",
) -> Optional[PriorTaskContext]:
    """按 session（及用户/项目）加载最近一条未完成任务；可显式指定 task_id。"""
    if not session_id or not user_id:
        return None
    from langgraph_integration.models import ChatSession
    from orchestrator_integration.models import AgentTask

    chat = (
        ChatSession.objects.filter(session_id=session_id, user_id=user_id)
        .order_by("-updated_at")
        .first()
    )
    if chat is None:
        chat = ChatSession.objects.filter(session_id=session_id).first()
        if chat is None or int(getattr(chat, "user_id", 0) or 0) != int(user_id):
            return None

    from django.db.models import Q

    # RC20：显式 task_id 优先（含已取消则返回 None，禁止复活）
    if resume_task_id:
        task = (
            AgentTask.objects.filter(public_task_id=resume_task_id).first()
            or AgentTask.objects.filter(pk=resume_task_id).first()
        )
        if task is None:
            return None
        if str(task.status or "") in {"cancelled", "completed", "failed"}:
            return None
        if task.user_id and int(task.user_id) != int(user_id):
            return None
        return _task_to_prior(task, session_id)

    qs = AgentTask.objects.filter(session=chat, status__in=_OPEN_STATUSES)
    if project_id is not None:
        qs = qs.filter(Q(project_id=project_id) | Q(project_id__isnull=True))
    rows = list(qs.order_by("-updated_at")[:10])
    task = rows[0] if rows else None
    if task is None:
        # 同用户同项目兜底：无 session 关联时仍可挂最近开放任务
        qs2 = AgentTask.objects.filter(user_id=user_id, status__in=_OPEN_STATUSES)
        if project_id is not None:
            qs2 = qs2.filter(project_id=project_id)
        rows = list(qs2.order_by("-updated_at")[:10])
        task = rows[0] if rows else None
        if task is None:
            return None

    latest = _task_to_prior(task, session_id)
    priors = [_task_to_prior(row, session_id) for row in rows]
    return prefer_case_execute_prior(latest, priors)


_CORRECT_CUES = (
    "换商品",
    "换一个商品",
    "改成这个商品",
    "换成这个",
    "换素材",
    "换图",
    "改用这张",
    "新素材",
    "纠正",
    "不是这个商品",
)
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
_FILE_RE = re.compile(
    r"(?:[/\\][\w.\-]+)+\.(?:png|jpe?g|gif|webp|pdf|svg)", re.I
)
# 执行中途用户指出地址可达、结论不对：属于对当前任务的补充，不是新问题
_FOLLOWUP_REACH_RE = re.compile(
    r"(可以进入|进不去|打不开|无法进入|订单管理|后台地址|前台地址|"
    r"不是可以|不是能进|登不进去|登不进|拼不出来地址|拼不出地址|"
    r"地址为何|地址不对|为什么登)"
)


def is_case_execute_prior(prior: Optional[PriorTaskContext]) -> bool:
    """未完成的用例执行任务：有执行账本，或目标是执行模块/用例且停在执行阶段。"""
    if prior is None:
        return False
    if prior.has_incomplete_execute_ledger:
        return True
    goal = prior.goal or ""
    if not re.search(r"执行.{0,80}(模块|用例)", goal):
        return False
    return bool(
        prior.is_executable_stage
        or prior.status in {"blocked", "paused", "running", "awaiting_approval"}
    )


def prefer_case_execute_prior(
    latest: Optional[PriorTaskContext],
    open_tasks: Optional[List[PriorTaskContext]],
) -> Optional[PriorTaskContext]:
    """同会话有未完成用例任务时，优先于最近的问答壳或旁路浏览器任务。"""
    cases = [t for t in (open_tasks or []) if is_case_execute_prior(t)]
    if not cases:
        return latest
    if latest is not None and is_case_execute_prior(latest):
        return latest
    return cases[0]


def executable_open_tasks(
    tasks: Optional[List[PriorTaskContext]],
) -> List[PriorTaskContext]:
    """仅保留可继续执行的未完成任务（排除僵尸 QA/空阶段）。"""
    out: List[PriorTaskContext] = []
    for t in tasks or []:
        if t is None:
            continue
        if t.is_executable_stage:
            out.append(t)
    return out


_CONTINUE_QUEUE_EXECUTE_RE = re.compile(
    r"^(?:请)?(?:继续|接着).{0,16}"
    r"(?:队首用例|当前用例|(?:测试)?用例\s*[#＃]?\s*\d+)"
    r"\s*$"
)


def looks_like_continue_queue_execute(text: str) -> bool:
    """「继续执行队首用例 683」是续跑未完成执行，不是另开一轮模块执行。"""
    t = (text or "").strip()
    if not t:
        return False
    return bool(_CONTINUE_QUEUE_EXECUTE_RE.search(t))


def looks_like_new_execute_command(text: str) -> bool:
    """完整「执行…用例/模块」指令：即使含「继续推进」也是新任务，不是续跑旧任务。"""
    if looks_like_continue_queue_execute(text):
        return False
    try:
        from orchestrator_integration.intent_router import (
            looks_like_execution_diagnosis_ask,
            looks_like_testcase_execute_keywords,
        )

        if looks_like_execution_diagnosis_ask(text):
            return False
        return bool(looks_like_testcase_execute_keywords(text))
    except Exception:
        return bool(
            re.search(r"执行.{0,120}(全部)?(用例|测试用例|套件)", text)
            or re.search(r"模块\s*\d*.{0,40}(全部)?用例", text)
        )


def looks_like_execution_diagnosis_ask(text: str) -> bool:
    """跨模块兼容入口：诊断追问绑定 prior 执行卡。"""
    try:
        from orchestrator_integration.intent_router import (
            looks_like_execution_diagnosis_ask as _ask,
        )

        return bool(_ask(text))
    except Exception:
        return bool(
            re.search(
                r"(为什么|为何).{0,40}(没有|没|未)(运行|跑|执行)",
                text or "",
            )
        )


def is_bare_continue_phrase(text: str) -> bool:
    """短续跑口令；长句里夹「继续」不算。"""
    t = (text or "").strip()
    if not t:
        return False
    if t in _CONTINUE_CUES or t in ("继续。", "继续吧", "请继续", "接着做", "接着干", "继续呀"):
        return True
    if looks_like_continue_queue_execute(t):
        return False
    # 极短且以继续类词为主
    if len(t) <= 10 and any(k in t for k in _CONTINUE_CUES):
        return True
    return False


def is_requirement_paste(text: str) -> bool:
    """粘贴的需求正文/工单描述：应开新分析任务，不得当补参续跑。"""
    t = (text or "").strip()
    if not t or len(t) < 80:
        return False
    if _REQUIREMENT_PASTE_RE.search(t):
        return True
    # 长文 + 常见需求章节标题
    if len(t) >= 200 and re.search(r"(?m)^[\d]+[、.．]", t) and (
        "属性" in t or "预览" in t or "导入" in t or "翻译" in t
    ):
        return True
    return False


def looks_like_open_execute_followup(text: str) -> bool:
    """未完成执行任务上的纠正、补地址、可达性更正。

    这类话必须绑回原任务。超过 80 字或夹带网址时，不能因为没有「继续」
    就记成新问题，否则执行检查点上的对话会整段丢掉。
    """
    t = (text or "").strip()
    if not t:
        return False
    if any(k in t for k in _NEW_QUESTION_MARKERS):
        return False
    if is_requirement_paste(t) or looks_like_new_execute_command(t):
        return False
    if is_domain_knowledge_qa(t):
        return False
    try:
        from orchestrator_integration.behavior_memory import (
            looks_like_user_correction,
        )

        if looks_like_user_correction(t):
            return True
    except Exception:
        if any(k in t for k in ("不对", "不是", "错了", "应该是", "纠正", "更正")):
            return True
    if _URL_RE.search(t):
        return True
    return bool(_FOLLOWUP_REACH_RE.search(t))


def _looks_like_question(text: str) -> bool:
    """问句：以是什么/怎么用等收尾，或短句带问号。"""
    t = (text or "").strip()
    if not t:
        return False
    if _PURE_QA_TAIL.search(t):
        return True
    return bool(re.search(r"[？?]$", t) and len(t) <= 80)


def is_domain_knowledge_qa(text: str) -> bool:
    """领域概念问答：不得被 pending 账本强制绑回浏览器执行环。

    任务进度/阻塞诊断追问返回 False，仍续跑原执行卡。
    问「站点地址是什么」仍是知识问答；只有「美站」「站点选美站」这类补参才排除。
    """
    t = (text or "").strip()
    if not t or len(t) < 4:
        return False
    if is_requirement_paste(t):
        return False
    if _TASK_META_QA_RE.search(t):
        return False
    if looks_like_execution_diagnosis_ask(t):
        return False
    if looks_like_new_execute_command(t):
        return False
    if any(k in t for k in _CONTINUE_CUES):
        return False
    asking = _looks_like_question(t)
    # 短句补参 cue 才排除；问句里出现「站点/环境」仍按问答处理
    if (not asking) and len(t) <= 80 and any(k in t for k in _SUPPLEMENT_CUES):
        return False
    if _PURE_QA_TAIL.search(t):
        return True
    # 短问句（如「翻译标识必填吗？」）
    if re.search(r"[？?]$", t) and len(t) <= 80:
        return True
    return False


# 兼容旧私有名
_looks_like_new_execute_command = looks_like_new_execute_command
_is_bare_continue_phrase = is_bare_continue_phrase


def classify_turn_relation(
    message: str,
    prior: Optional[PriorTaskContext],
    *,
    open_count: int = 1,
    resume_task_id: str = "",
) -> str:
    """识别本轮相对未完成任务的关系：继续 / 补充 / 纠正 / 消歧 / 新问题 / 取消。

    open_count 应为「可执行未完成任务」数量（见 executable_open_tasks），
    不要把无阶段的僵尸任务算进去，否则短句「继续」会被误消歧并静默结束。
    """
    text = (message or "").strip()
    if not prior and open_count <= 0:
        return TURN_NONE
    if any(k in text for k in _CANCEL_CUES):
        return TURN_CANCEL

    # 「为什么其余用例没有运行」：绑回 prior 执行卡，禁止当 new_question 重开 discovery
    if prior and looks_like_execution_diagnosis_ask(text):
        if (
            prior.is_executable_stage
            or prior.waiting_captcha
            or prior.status
            in {
                "paused",
                "blocked",
                "running",
                "awaiting_approval",
            }
        ):
            return TURN_CONTINUE

    new_execute = _looks_like_new_execute_command(text)
    # pending 未完成时：禁止「重新 discovery」话术开新单，绑回 prior
    if (
        prior
        and prior.has_incomplete_execute_ledger
        and _REDISCOVERY_CUES.search(text)
        and not any(k in text for k in _NEW_QUESTION_MARKERS)
    ):
        return TURN_CONTINUE
    # 「继续执行队首用例 683」绑回未完成执行，禁止因含「执行…用例」开新单
    if looks_like_continue_queue_execute(text) and prior and (
        prior.is_executable_stage
        or prior.has_incomplete_execute_ledger
        or prior.waiting_captcha
        or prior.status
        in {
            "paused",
            "blocked",
            "running",
            "awaiting_approval",
        }
    ):
        return TURN_CONTINUE
    # 完整执行用例指令优先：不因含「继续」被当成续跑/消歧
    if new_execute and not resume_task_id:
        return TURN_NEW if prior else TURN_NONE

    # RC20：≥2 可执行未完成且说短「继续」但未指定 task_id → 消歧
    if (
        open_count >= 2
        and not resume_task_id
        and _is_bare_continue_phrase(text)
    ):
        return TURN_AMBIGUOUS
    if prior and any(k in text for k in _CORRECT_CUES):
        return TURN_CORRECT
    if prior and (
        _URL_RE.search(text)
        and "http" in (prior.goal or "").lower()
        and any(k in text for k in ("换", "改成", "改用", "纠正", "不是"))
    ):
        return TURN_CORRECT
    if not prior:
        return TURN_NONE
    if resume_task_id and (
        requested_task_id(text).lower() == str(resume_task_id).lower()
        or (prior.waiting_captcha and looks_like_captcha_reply(text))
    ):
        if prior.is_executable_stage or prior.waiting_captcha or prior.status in {
            "paused",
            "blocked",
            "running",
        }:
            return TURN_CONTINUE
    if _is_bare_continue_phrase(text) or (
        any(k in text for k in _CONTINUE_CUES) and not new_execute
    ):
        # 非可执行 prior 上的「继续」不续跑，避免绑到 fetch_conditions 等僵尸阶段；
        # 但有未完成 execute_ledger 时必须续跑，禁止误开 discovery。
        if (
            not prior.is_executable_stage
            and not prior.has_incomplete_execute_ledger
        ):
            return TURN_NEW
        return TURN_CONTINUE
    if any(k in text for k in _NEW_QUESTION_MARKERS):
        return TURN_NEW
    # 粘贴整份需求 → 新任务（禁止文中「站点/环境」触发 SUPPLEMENT）
    if is_requirement_paste(text):
        return TURN_NEW
    # 未完成 execute_ledger：即使停在非可执行 stage，也不当新 QA 开单
    if not prior.is_executable_stage and not prior.has_incomplete_execute_ledger:
        # 调用方应先把 prior 换成同会话仍可执行的用例任务；这里只在确实没有时开新问题
        return TURN_NEW

    # 补参 cue 仅短句生效；长文里出现「站点」不得整篇当补参
    asking = _looks_like_question(text)
    supplement_hit = (
        (not asking)
        and len(text) <= 80
        and any(k in text for k in _SUPPLEMENT_CUES)
    )
    pure_qa = bool(_PURE_QA_TAIL.search(text))
    # 短知识问句（如「是否翻译是什么意思」「166站点地址是什么」）不得落到 SUPPLEMENT→长浏览器环
    if pure_qa and len(text) >= 4:
        # 仅任务进度/阻塞类追问绑回执行；领域概念问答开短 kb_qa
        if prior.has_incomplete_execute_ledger and _TASK_META_QA_RE.search(text):
            return TURN_CONTINUE
        return TURN_NEW
    # 登录验证码截图是执行动作，绑回未完成任务并真正续跑
    if looks_like_login_captcha_screenshot_ask(text) and (
        prior.has_incomplete_execute_ledger
        or prior.is_executable_stage
        or prior.waiting_captcha
        or prior.status in {"paused", "blocked", "running", "awaiting_approval"}
    ):
        return TURN_CONTINUE
    if supplement_hit:
        return TURN_SUPPLEMENT
    # 短补参、无新目标动词 → 视为对原任务的约束补充（不必含「继续」）
    if len(text) <= 80 and not re.search(
        r"https?://|帮我|请你|执行用例|生成用例|保存入库", text
    ):
        # 问句/知识口径不当补参（否则 preserve_exec 挂浏览器 → 步数爆炸）
        if re.search(r"[？?]$", text) or _PURE_QA_TAIL.search(text):
            if prior.has_incomplete_execute_ledger and _TASK_META_QA_RE.search(text):
                return TURN_CONTINUE
            return TURN_NEW
        return TURN_SUPPLEMENT
    # 未完成执行任务：纠正、补后台地址、指出页面可进入，绑回原任务。
    # 长句和带网址的纠正不能落到下面的「超过 80 字即新问题」。
    if (
        prior
        and (
            prior.is_executable_stage
            or prior.has_incomplete_execute_ledger
            or prior.waiting_captcha
            or prior.status
            in {"paused", "blocked", "running", "awaiting_approval"}
        )
        and looks_like_open_execute_followup(text)
    ):
        return TURN_SUPPLEMENT
    # 长文无续跑口令 → 新问题，避免默认 SUPPLEMENT 强绑浏览器
    if len(text) > 80:
        return TURN_NEW
    # 默认同会话开放执行任务：优先复用，避免误开新 QA 任务
    return TURN_SUPPLEMENT


def is_turn_control_reply(text: str) -> bool:
    """本轮短回复只用于确认/拒绝/续跑/验证码，不改写任务目标。"""
    t = (text or "").strip()
    if not t:
        return False
    if is_bare_continue_phrase(t) or looks_like_captcha_reply(t):
        return True
    if len(t) > 24:
        return False
    try:
        from orchestrator_integration.builtin_tools.skill_tools import (
            detect_user_write_approval,
        )
        from orchestrator_integration.intent_router import _EXECUTE_APPROVAL_RE
        from orchestrator_integration.builtin_tools.skill_tools import _WRITE_REJECT_RE
    except Exception:
        return False
    if detect_user_write_approval(t):
        return True
    if _WRITE_REJECT_RE.search(t):
        return True
    if _EXECUTE_APPROVAL_RE.search(t):
        return True
    return False


def should_preserve_execution(
    prior: Optional[PriorTaskContext], relation: str
) -> bool:
    if prior is None:
        return False
    if relation not in {TURN_CONTINUE, TURN_SUPPLEMENT, TURN_CORRECT}:
        return False
    if prior.is_executable_stage or prior.has_incomplete_execute_ledger:
        return True
    return False


def extract_goal_correction(message: str) -> Dict[str, str]:
    """RC20：从纠正话术提取新商品 URL / 素材路径。"""
    text = message or ""
    patch: Dict[str, str] = {}
    urls = _URL_RE.findall(text)
    if urls:
        patch["target_url"] = urls[0].rstrip(").,]，」'")
    files = _FILE_RE.findall(text)
    if files:
        patch["material_path"] = files[0]
    elif any(k in text for k in ("换素材", "换图", "改用这张", "新素材")):
        patch["material_changed"] = "1"
    return patch


def routing_text_for_classify(
    message: str,
    prior: Optional[PriorTaskContext],
    relation: str,
) -> str:
    """分类/立项用文本：补充/继续时带上原目标，但不无条件污染每条消息。"""
    text = (message or "").strip()
    if not prior or relation not in {TURN_CONTINUE, TURN_SUPPLEMENT, TURN_CORRECT}:
        return text
    # 不可执行阶段（如 fetch_conditions）的 goal 不能污染新执行指令
    if not prior.is_executable_stage:
        return text
    goal = (prior.goal or "").strip()
    if not goal:
        return text
    return f"{goal}\n用户补充：{text}"


def stage_specs_from_prior(prior: PriorTaskContext):
    """从持久化 stage_plan 恢复 StageSpec 列表；失败则空。"""
    from orchestrator_integration.stage_plan import StageSpec

    specs: List[StageSpec] = []
    for raw in prior.stage_plan or []:
        if not isinstance(raw, dict):
            continue
        sid = str(raw.get("stage_id") or "").strip()
        if not sid:
            continue
        specs.append(
            StageSpec(
                stage_id=sid,
                goal=str(raw.get("goal") or "")[:500],
                tool_capabilities=list(raw.get("tool_capabilities") or []),
                depends_on=list(raw.get("depends_on") or []),
                acceptance=str(raw.get("acceptance") or ""),
                auth_actions=list(raw.get("auth_actions") or []),
            )
        )
    return specs


def extract_constraint_patch(message: str) -> Dict[str, str]:
    """从补充话术提取可落库约束（环境/站点等）。"""
    text = message or ""
    patch: Dict[str, str] = {}
    if "测试环境" in text or "用测试" in text:
        patch["environment"] = "test"
    elif "生产环境" in text or "用生产" in text:
        patch["environment"] = "prod"
    elif "预发" in text:
        patch["environment"] = "staging"
    if "美站" in text or "选美" in text:
        patch["site"] = "us"
    elif "欧站" in text or "选欧" in text:
        patch["site"] = "eu"
    elif "中站" in text or "选中" in text:
        patch["site"] = "cn"
    return patch


def ambiguous_candidates_payload(
    candidates: List[PriorTaskContext],
) -> Dict[str, Any]:
    """RC20：消歧询问最小载荷（只问一次）。"""
    return {
        "error_code": "ambiguous_tasks",
        "message": "当前会话有多个未完成任务，请指定要继续哪一个（task_id）。",
        "candidates": [
            {
                "task_id": c.public_task_id,
                "goal": (c.goal or "")[:120],
                "status": c.status,
                "current_stage": c.current_stage,
            }
            for c in candidates[:5]
        ],
    }
