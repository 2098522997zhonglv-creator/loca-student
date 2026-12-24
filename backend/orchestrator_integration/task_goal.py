"""用户原话只解析一次：意图识别与计划构建共用的结构化任务目标。"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

PATH_QA = "qa"
PATH_READONLY = "readonly"
PATH_EXECUTE = "execute"
PATH_WRITE = "write"
PATH_BROWSER = "browser"
PATH_WEB = "web"
PATH_OTHER = "other"

ACTION_EXPLAIN = "explain"
ACTION_RETRIEVE = "retrieve"
ACTION_QUERY_MODULES = "query_modules"
ACTION_LIST = "list"
ACTION_READ_DETAIL = "read_detail"
ACTION_QUERY_HISTORY = "query_history"
ACTION_EXECUTE = "execute"
ACTION_WRITE = "write"
ACTION_BROWSE = "browse"

_CN_NUM = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}
_COUNT_TOKEN = r"(?:[二三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九]|\d+)"

_FIRST_N_RE = re.compile(
    rf"前\s*({_COUNT_TOKEN})(?!\d)(?:\s*条)?(?!\s*个?\s*模块)"
)
_MODULE_N_RE = re.compile(
    rf"(?:前\s*)?({_COUNT_TOKEN})\s*个\s*模块"
)
_N_DETAIL_RE = re.compile(
    rf"(?:核验|核对|读取|查看|查|读)\s*(?:前\s*)?({_COUNT_TOKEN})\s*条"
    r".{0,8}详情"
    rf"|({_COUNT_TOKEN})\s*条.{{0,6}}详情"
)
_MODULE_ID_RE = re.compile(r"模块\s*(\d+)")
_PROJECT_ID_RE = re.compile(r"项目\s*(\d+)")
_CASE_ID_RE = re.compile(
    r"(?:测试)?用例\s*[#＃]?\s*(\d+)"
    r"|执行(?:ID为|id\s*=?\s*|编号)?\s*(\d+).{0,10}(?:测试)?用例"
    r"|(?:指定查|指定查询|查|查询|读取|核对|核验)\s*(?:用例\s*)?(?:ID|id|编号)\s*[=:：]?\s*(\d+)"
    r"|用例\s*(?:ID|id|编号)\s*[=:：]?\s*(\d+)",
    re.IGNORECASE,
)
_LEVEL_RE = re.compile(r"(?<![A-Za-z0-9])(P[0-3])(?![A-Za-z0-9])", re.IGNORECASE)
_VERSION_RE = re.compile(r"(?<![a-z0-9])v?\d+\.\d+(?:\.\d+)*", re.IGNORECASE)

_EXPLAIN_ONLY_RE = re.compile(
    r"只解释|仅解释|只说明|仅说明|解释一下|说明一下|"
    r"不要执行|别执行|勿执行|禁止执行|不用执行|"
    r"不要运行|别运行|勿运行|禁止运行|"
    r"不要跑|别跑|勿跑"
)
_DO_NOT_EXECUTE_RE = re.compile(
    r"(?:不要|禁止|勿|别|不用|无需|不)(?:再)?(?:执行|运行|跑)(?:用例|测试|自动化)?"
    r"|只读|仅查询|只要查询|只核对|只核验|只读验收|只读查询"
)
_DOC_RETRIEVE_RE = re.compile(
    r"钉钉文档|知识库|需求.{0,12}(?:内容|说明|文档)|只查.{0,10}(?:钉钉|文档|知识库)|"
    r"仅查.{0,10}(?:钉钉|文档|知识库)"
)
_PROCESS_QUESTION_RE = re.compile(
    r"(?:流程|步骤|方法|怎么做|如何做|怎样做|是什么|什么意思)"
    r"|[？?]$"
)
_IMPERATIVE_EXECUTE_RE = re.compile(
    r"(?:帮我|请|确认|开始|直接)?(?:执行|运行|跑一?下|跑一下|跑下|启动)"
    r".{0,120}(?:全部|所有)?(?:用例|测试用例|套件|自动化|场景|模块)"
    r"|(?:用例|测试用例|套件|自动化)(?!.{0,24}(?:没有|并未|未|没)(?:执行|运行|跑))"
    r".{0,24}(?:执行|运行|跑一?下|跑一下|跑下)"
    r"|执行(?:ID为|id\s*=?\s*|编号)?\s*\d+.{0,10}(?:测试)?用例"
    r"|执行用例\s*[#＃]?\s*\d+"
    r"|跑(?:一?下)?用例\s*[#＃]?\s*\d+"
    r"|帮我(?:执行|跑|运行).{0,40}用例"
    r"|执行.{0,80}模块\s*\d+"
    r"|execute_testcase|run_testcase|batch_run"
    r"|执行\s*skill|继续推进执行"
)
_QUERY_ONLY_RE = re.compile(
    r"查询|查一下|查下|列出|列一下|列前|列\s*前|读取|查看|核对|核验|有哪些|详情|列表"
)
_HISTORY_QUERY_RE = re.compile(
    r"执行历史|执行记录|运行历史|运行记录|测试结果|返回历史|最近.{0,8}(?:条)?(?:执行)?记录|"
    r"(?:查询|查一下|查下|查)历史"
)
_REAL_EXECUTE_RE = re.compile(
    r"(?:帮我|请你|确认|开始|直接)?(?:执行|运行|跑)(?:一?下)?(?:测试)?用例"
    r"|执行(?:ID为|id\s*=?\s*|编号)?\s*\d+"
    r"|execute_testcase|run_testcase|batch_run"
    r"|帮我(?:执行|跑|运行)"
)
_KB_ONLY_RE = re.compile(r"知识库|只按知识|仅按知识|只查知识")
_SORT_ASC_RE = re.compile(r"升序|从小到大|从低到高|ID\s*升序|按\s*ID\s*升")
_SORT_DESC_RE = re.compile(r"降序|从大到小|从高到低|ID\s*降序|按\s*ID\s*降")
_DELIVER_ALL_RE = re.compile(
    r"逐条列出|列出所有|所有\s*ID|全部\s*ID|完整列出|全部用例\s*ID|所有用例编号|"
    r"全部列出|全部列出来|列出全部|用例全部列出|用例全部列出来"
)
_REGRESSION_EXECUTE_RE = re.compile(
    r"全量回归|功能回归|分支\s*回归|模块回归|做\s*回归|开展回归"
)
_DIAGNOSIS_RE = re.compile(
    r"(?:为什么|为何|怎么|咋).{0,40}(?:其余|剩下|其他|其它)?.{0,12}"
    r"(?:用例|测试用例|任务|执行|自动化).{0,24}(?:没有|没|未)(?:运行|跑|执行|完成|跑完)"
    r"|(?:其余|剩下|其他|其它).{0,12}(?:用例|测试用例).{0,24}(?:没有|没|未)(?:运行|跑|执行|完成)"
    r"|(?:没有|没|未)(?:运行|跑|执行).{0,16}(?:具体原因|什么原因|原因是)"
)
_WRITE_RE = re.compile(
    r"保存|写入|入库|落库|创建用例|添加用例|新建用例|删除用例|更新用例|"
    r"创建模块|新建模块|写入平台|同步到平台|确认写入|确认保存"
)
_BROWSER_RE = re.compile(
    r"加购|加入购物车|下单|提交订单|打开浏览器|playwright|截图|传图|上传图片"
)
_WEB_RE = re.compile(r"https?://|读网页|读取网页|url-reader")
_QA_ASK_RE = re.compile(
    r"是什么|什么是|怎么|如何|怎样|为什么|为何|流程|步骤|有哪些标准|[？?]$"
)
_REQUIREMENT_CONTENT_RE = re.compile(
    r"内容|说明|文档|业务规则|接口设计|写了什么|讲了什么|"
    r"(?<![a-z0-9])v?\d+\.\d+(?:\.\d+)*",
    re.IGNORECASE,
)
# 平台对象和平台动作。不要把「有哪些 / 列出 / 统计 / 多少」本身当成平台对象，
# 这些词在文档问答里只是在问改动或指定输出条数。
_REQUIREMENT_PLATFORM_RE = re.compile(
    r"用例|模块|项目|套件|执行记录|执行历史|测试结果|评审|缺陷|页面步骤|元素|"
    r"自动化|截图|附件|文件|平台|"
    r"需求\s*(?:id|编号|详情)|需求列表|需求文档列表|有哪些需求|列出需求|"
    r"(?:创建|添加|新建|删除|更新)用例",
    re.IGNORECASE,
)
_ANSWER_ITEM_COUNT_RE = re.compile(
    rf"列出\s*({_COUNT_TOKEN})\s*(?:项|点|条)"
)
_LIST_VERB_RE = re.compile(
    r"列出|列一下|列前|列\s*前|用例列表|用例清单|查询用例|查用例|拉取用例|"
    r"有哪些用例|get_testcases|list_testcases"
)
_DETAIL_VERB_RE = re.compile(
    r"用例详情|读取首条|读取详情|查详情|读前|读\s*前|核对前|核验前|前三详|"
    r"get_testcase_detail|(?<!页)详情(?!页)"
)
_MODULE_QUERY_RE = re.compile(
    r"查询模块|查模块|模块列表|模块清单|get_modules|有哪些模块|模块总数|模块有哪些(?!\s*用例)|列出模块|"
    r"有几个模块|多少个模块|模块数量|"
    r"(?:查询|查一下|列出|统计).{0,8}模块(?!\s*\d*\s*的?用例)"
)
_READ_VERB_RE = re.compile(
    r"查看|查询|查一下|查下|查查|看看|看下|看一下|列出|列一下|有哪些|已有|现有|多少|统计|详情|打开|列前|读前|读\s*前|列\s*前"
)


def _parse_count_token(tok: str) -> int:
    raw = (tok or "").strip()
    if raw.isdigit():
        return max(1, int(raw))
    if raw in _CN_NUM:
        return max(1, int(_CN_NUM[raw]))
    if "十" in raw:
        left, _, right = raw.partition("十")
        tens = _CN_NUM.get(left, 1) if left else 1
        ones = _CN_NUM.get(right, 0) if right else 0
        return max(1, tens * 10 + ones)
    return 1


def _assign_action_counts(text: str) -> Tuple[Optional[int], Optional[int], bool]:
    """分开记录列表数量与详情数量，避免把「列前 20 条」当成 20 条详情。"""
    list_count: Optional[int] = None
    detail_count: Optional[int] = None
    matches = list(_FIRST_N_RE.finditer(text))
    for m in matches:
        n = _parse_count_token(m.group(1))
        before = text[max(0, m.start() - 8) : m.start()]
        after = text[m.end() : min(len(text), m.end() + 8)]
        # 后一分句里的「详情/步骤」不属于当前这个「前 N 条」。
        after_clause = re.split(
            r"[，,。；;]|并且|并|再|然后|以及|和", after, maxsplit=1
        )[0]
        # 「只读」里的「读」不是详情动词。
        detailish = any(k in after_clause for k in ("详情", "步骤", "预期")) or bool(
            re.search(r"读取|核对|核验|读前|读\s*前|(?<!只)读", before)
        )
        listish = any(v in before for v in ("列", "列出", "列表")) or "列表" in after_clause
        module_only = "模块" in text and "用例" not in text and "列表" not in text
        if detailish:
            detail_count = n
        elif not module_only and (
            listish
            or _parse_ordering(text)
            or any(k in text for k in ("列", "列表", "用例", "条", "筛选"))
            or re.fullmatch(
                rf"(?:要|列|列出)?\s*前\s*(?:{_COUNT_TOKEN})",
                text.strip(),
            )
        ):
            list_count = n if list_count is None else list_count
    if detail_count is None:
        m_detail = _N_DETAIL_RE.search(text)
        if m_detail:
            tok = next((g for g in m_detail.groups() if g), "")
            if tok:
                detail_count = _parse_count_token(tok)
    if detail_count is None and any(k in text for k in ("核对前", "核验前", "前三详")):
        detail_count = 3
    if (
        list_count is None
        and detail_count is None
        and re.search(r"前\s*(?:三|3)\s*条", text)
        and "详情" not in text
    ):
        list_count = 3
    if (
        list_count is None
        and detail_count is None
        and _parse_ordering(text)
        and "详情" not in text
        and re.fullmatch(r".{0,12}(?:从小到大|从大到小|升序|降序).{0,8}", text.strip())
    ):
        from orchestrator_integration.list_objects import (
            detect_list_object,
            is_generic_list_object,
        )

        listed = detect_list_object(text)
        if not is_generic_list_object(listed):
            list_count = 3
    recent = re.search(rf"最近\s*({_COUNT_TOKEN})\s*条", text)
    if recent and list_count is None:
        list_count = _parse_count_token(recent.group(1))
    execute_all = bool(
        re.search(r"(?:全部|所有)(?:测试)?用例", text)
        or re.search(r"(?:测试)?用例.{0,8}全部", text)
        or _DELIVER_ALL_RE.search(text)
    )
    return list_count, detail_count, execute_all


def _parse_ordering(text: str) -> str:
    if _SORT_ASC_RE.search(text or ""):
        return "id"
    if _SORT_DESC_RE.search(text or ""):
        return "-id"
    return ""


def _has_requirement_document_object(text: str) -> bool:
    """需求正文、版本说明或需求文档是文档对象，不是平台记录查询。"""
    return bool("需求" in text and _REQUIREMENT_CONTENT_RE.search(text))


def _is_requirement_content_query(text: str) -> bool:
    """只查知识库文档：先认文档对象，再排除平台对象和写入/执行。"""
    if not _has_requirement_document_object(text):
        return False
    if _REQUIREMENT_PLATFORM_RE.search(text):
        return False
    from orchestrator_integration.list_objects import (
        OBJECT_REQUIREMENT,
        detect_list_object,
    )

    if detect_list_object(text) == OBJECT_REQUIREMENT:
        return False
    if _write_intent(text) or _looks_like_execute(text):
        return False
    return True


def _answer_item_count(text: str) -> Optional[int]:
    match = _ANSWER_ITEM_COUNT_RE.search(text or "")
    if not match:
        return None
    return _parse_count_token(match.group(1))


def _explicit_module_listing(text: str) -> bool:
    """独立的模块清单查询，不含「模块N的用例」这种过滤话术。"""
    query_text = _DO_NOT_EXECUTE_RE.sub(" ", text or "")
    if any(
        k in query_text
        for k in (
            "模块列表",
            "get_modules",
            "有哪些模块",
            "模块总数",
            "全部模块",
            "模块清单",
        )
    ):
        return True
    if re.search(r"模块有哪些(?!\s*用例)", query_text):
        return True
    if re.search(r"当前项目模块(?!\s*\d*\s*的?用例)", query_text):
        return True
    if re.search(r"列出模块(?!\s*\d)", query_text):
        return True
    return bool(
        re.search(
            r"(?:查询|查一下|查|列出|统计).{0,8}模块(?!\s*\d)(?!\s*的?用例)",
            query_text,
        )
    )


_EXCLUSION_CLAUSE_RE = re.compile(
    r"^(?:请)?(?:不要|禁止|勿|别|不用|无需|不得|不可)"
)


def positive_intent_text(text: str) -> str:
    """去掉「不要查询列表 / 不要写入 / 不要执行」这类排除句，只保留正向目标。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    kept: List[str] = []
    for part in re.split(r"[；;。\n]", raw):
        for sub in re.split(r"[，,]", part):
            clause = sub.strip()
            if not clause or _EXCLUSION_CLAUSE_RE.match(clause):
                continue
            kept.append(clause)
    return "，".join(kept) if kept else raw


def _write_intent(text: str) -> bool:
    return bool(_WRITE_RE.search(positive_intent_text(text) or text or ""))


def _readonly_flags(text: str) -> Tuple[bool, bool, bool]:
    text = positive_intent_text(text) or (text or "")
    if _is_requirement_content_query(text):
        # 「列出两项」在文档问答里是输出格式，不是用例列表查询。
        return False, False, False
    list_with_module_filter = bool(
        re.search(
            r"(?:查询|查一下|拉取)?模块\s*\d+\s*.{0,12}(?:用例列表|用例|get_testcases)",
            text,
        )
        or re.search(r"查询模块\s*\d+.*(?:用例|列表)", text)
    )
    wants_modules = bool(_MODULE_QUERY_RE.search(text)) and not (
        list_with_module_filter
        and "用例" in text
        and not _explicit_module_listing(text)
    )
    query_text = _DO_NOT_EXECUTE_RE.sub(" ", text)
    if "模块" in query_text and "用例" not in query_text and (
        _READ_VERB_RE.search(text) or re.search(r"几个|清单|数量", text)
    ):
        wants_modules = True
    wants_list = bool(_LIST_VERB_RE.search(text) or list_with_module_filter)
    # 「列出当前项目的模块」里的「列出」是模块查询，不是用例列表。
    # 「不要跑用例」里的「用例」只是禁止项，不改变查询对象。
    if (
        wants_list
        and wants_modules
        and "用例" not in query_text
        and not list_with_module_filter
    ):
        wants_list = False
    if re.search(
        rf"列\s*前\s*(?:{_COUNT_TOKEN})(?!\d)(?:\s*条)?(?!\s*个?\s*模块)",
        text,
    ):
        wants_list = True
    # 原型验收里的「前 20」「前 21 条」「要前 25」是列表数量，不是空计划。
    if (
        re.search(
            rf"(?:要)?前\s*(?:{_COUNT_TOKEN})(?!\d)(?:\s*条)?(?!\s*个?\s*模块)",
            text,
        )
        and "详情" not in text
        and not re.search(r"步骤|预期", text)
        and not ("模块" in text and "用例" not in text and "列表" not in text)
    ):
        wants_list = True
    if _DELIVER_ALL_RE.search(text) or re.search(
        r"(?:全部|所有)(?:测试)?用例|(?:测试)?用例.{0,8}全部", text
    ):
        wants_list = True
    if (_SORT_ASC_RE.search(text) or _SORT_DESC_RE.search(text)) and (
        "用例" in text
        or "列表" in text
        or "条" in text
        or text.strip() in {"从小到大", "从大到小", "升序", "降序"}
    ):
        wants_list = True
    wants_detail = bool(
        _DETAIL_VERB_RE.search(text)
        or re.search(r"(?:读取|查看|查询)用例\s*\d*\s*详情", text)
        or re.search(r"用例\s*\d+\s*详情", text)
        or (
            re.search(rf"前\s*(?:{_COUNT_TOKEN})(?:\s*条)?", text)
            and "详情" in text
        )
        or (
            re.search(r"(?<!页)详情(?!页)", text)
            and re.search(r"用例|归属|列表", text)
        )
        or re.search(r"用例\s*(?:ID|id|编号)?\s*\d+.{0,16}(?:步骤|预期)", text)
        or (
            re.search(r"(?:步骤与预期|步骤和预期|步骤及预期)", text)
            and re.search(r"用例|核对|核验|读取|查看|查询", text)
        )
        or (
            re.search(rf"前\s*(?:{_COUNT_TOKEN})(?:\s*条)?", text)
            and re.search(r"步骤|预期", text)
        )
    )
    # 「查询用例18详情」是指定对象的详情，不是先列列表再读详情。
    # 「列出模块和用例18详情」里的「列出」只作用于模块。
    if (
        wants_detail
        and re.search(r"用例\s*(?:ID|id|编号)?\s*\d+", text)
        and not re.search(r"用例列表|列出用例|列前|列\s*前", text)
        and not re.search(rf"前\s*(?:{_COUNT_TOKEN})(?:\s*条)?", text)
    ):
        wants_list = False
    if (
        re.search(r"(?:读取|查看|查询|查)用例\s*\d+", text)
        and "列表" not in text
        and not re.search(r"执行历史|执行记录|运行历史|运行记录", text)
    ):
        wants_detail = True
        wants_list = False
    from orchestrator_integration.list_objects import detect_list_object, is_generic_list_object

    listed_object = detect_list_object(text)
    if is_generic_list_object(listed_object) and not (
        "详情" in text and "列表" not in text
    ):
        wants_list = True
        if listed_object != "testcase":
            wants_detail = False
    return wants_modules, wants_list, wants_detail


def _readonly_scope(text: str, wants_modules: bool, wants_list: bool, wants_detail: bool) -> str:
    three_explicit = any(
        k in text
        for k in ("三个检查点", "三检查点", "业务检查点", "三步检查点", "三步验收")
    )
    full_acceptance = any(
        k in text for k in ("只读验收", "全面真实只读", "真实只读验收", "完整只读验收")
    )
    list_with_module_filter = bool(
        re.search(
            r"(?:查询|查一下|拉取)?模块\s*\d+\s*.{0,12}(?:用例列表|用例|get_testcases)",
            text,
        )
        or re.search(r"查询模块\s*\d+.*(?:用例|列表)", text)
    )
    if three_explicit:
        return "three_step"
    if full_acceptance and (wants_modules + wants_list + wants_detail) >= 2:
        return "three_step"
    if wants_modules and wants_list and wants_detail:
        return "three_step"
    if list_with_module_filter and wants_detail and not wants_modules:
        return "list_detail"
    if wants_list and wants_detail and not wants_modules:
        return "list_detail"
    if wants_modules and wants_list and not wants_detail:
        return "modules_list"
    if wants_modules and wants_detail and not wants_list:
        return "modules_detail"
    if list_with_module_filter and not wants_detail and not three_explicit:
        return "list"
    if wants_detail and not wants_modules:
        if wants_list and "详情" in text:
            return "list_detail"
        return "detail"
    if wants_list and not wants_modules:
        return "list"
    if wants_modules and not wants_list and not wants_detail:
        return "modules"
    if full_acceptance:
        return "three_step"
    if any(k in text for k in ("只读查询", "仅查询", "只要查询", "只核对", "只核验")):
        if wants_detail:
            return "detail"
        if wants_list:
            return "list"
        if wants_modules or "模块" in text:
            return "modules"
        return "three_step"
    return "none"


@dataclass
class GoalAction:
    action: str
    object: str = ""
    filters: Dict[str, Any] = field(default_factory=dict)
    count: Optional[int] = None
    count_all: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TaskGoal:
    raw: str
    path: str = PATH_OTHER
    actions: List[GoalAction] = field(default_factory=list)
    objects: List[str] = field(default_factory=list)
    filters: Dict[str, Any] = field(default_factory=dict)
    counts: Dict[str, Any] = field(default_factory=dict)
    prohibitions: List[str] = field(default_factory=list)
    acceptance: List[str] = field(default_factory=list)
    explain_only: bool = False
    do_not_execute: bool = False
    retrieve_docs: bool = False
    readonly_scope: str = "none"
    module_id: Optional[int] = None
    project_id: Optional[int] = None
    list_count: Optional[int] = None
    detail_count: Optional[int] = None
    execute_all: bool = False
    lookup_storefront: bool = False
    url_key: str = ""
    branch_token: str = ""
    api_execute: bool = False
    explicit_api_execution: bool = False
    need_prepare: bool = False
    api_run_intent: bool = False
    wants_order: bool = False
    allow_actions: List[str] = field(default_factory=list)
    deny_actions: List[str] = field(default_factory=list)
    deliver_identifiers: List[str] = field(default_factory=list)
    upload_method_requirement: str = ""
    requires_wysiwyg_upload: bool = False
    readonly_verify: bool = False
    needs_kb_research: bool = False
    wants_generate_draft: bool = False
    wants_persist: bool = False
    wants_execute_stage: bool = False
    composite_marker_hits: int = 0
    ticket_workorder: bool = False
    ticket_upsert: bool = False
    chitchat: bool = False
    meta_question: bool = False
    force_kb_search: bool = False
    defer_write: bool = False
    platform_record: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "raw": self.raw,
            "path": self.path,
            "actions": [a.to_dict() for a in self.actions],
            "objects": list(self.objects),
            "filters": dict(self.filters),
            "counts": dict(self.counts),
            "prohibitions": list(self.prohibitions),
            "acceptance": list(self.acceptance),
            "explain_only": self.explain_only,
            "do_not_execute": self.do_not_execute,
            "retrieve_docs": self.retrieve_docs,
            "readonly_scope": self.readonly_scope,
            "module_id": self.module_id,
            "project_id": self.project_id,
            "list_count": self.list_count,
            "detail_count": self.detail_count,
            "execute_all": self.execute_all,
            "lookup_storefront": self.lookup_storefront,
            "url_key": self.url_key,
            "branch_token": self.branch_token,
            "api_execute": self.api_execute,
            "explicit_api_execution": self.explicit_api_execution,
            "need_prepare": self.need_prepare,
            "api_run_intent": self.api_run_intent,
            "wants_order": self.wants_order,
            "allow_actions": list(self.allow_actions),
            "deny_actions": list(self.deny_actions),
            "deliver_identifiers": list(self.deliver_identifiers),
            "upload_method_requirement": self.upload_method_requirement,
            "requires_wysiwyg_upload": self.requires_wysiwyg_upload,
            "readonly_verify": self.readonly_verify,
            "needs_kb_research": self.needs_kb_research,
            "wants_generate_draft": self.wants_generate_draft,
            "wants_persist": self.wants_persist,
            "wants_execute_stage": self.wants_execute_stage,
            "composite_marker_hits": self.composite_marker_hits,
            "ticket_workorder": self.ticket_workorder,
            "ticket_upsert": self.ticket_upsert,
            "chitchat": self.chitchat,
            "meta_question": self.meta_question,
            "force_kb_search": self.force_kb_search,
            "defer_write": self.defer_write,
            "platform_record": self.platform_record,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> Optional["TaskGoal"]:
        if not isinstance(data, dict) or not data:
            return None
        actions = []
        for raw in data.get("actions") or []:
            if not isinstance(raw, dict):
                continue
            actions.append(
                GoalAction(
                    action=str(raw.get("action") or ""),
                    object=str(raw.get("object") or ""),
                    filters=dict(raw.get("filters") or {}),
                    count=raw.get("count"),
                    count_all=bool(raw.get("count_all")),
                )
            )
        goal = cls(
            raw=str(data.get("raw") or ""),
            path=str(data.get("path") or PATH_OTHER),
            actions=actions,
            objects=list(data.get("objects") or []),
            filters=dict(data.get("filters") or {}),
            counts=dict(data.get("counts") or {}),
            prohibitions=list(data.get("prohibitions") or []),
            acceptance=list(data.get("acceptance") or []),
            explain_only=bool(data.get("explain_only")),
            do_not_execute=bool(data.get("do_not_execute")),
            retrieve_docs=bool(data.get("retrieve_docs")),
            readonly_scope=str(data.get("readonly_scope") or "none"),
            module_id=data.get("module_id"),
            project_id=data.get("project_id"),
            list_count=data.get("list_count"),
            detail_count=data.get("detail_count"),
            execute_all=bool(data.get("execute_all")),
            lookup_storefront=bool(data.get("lookup_storefront")),
            url_key=str(data.get("url_key") or ""),
            branch_token=str(data.get("branch_token") or ""),
            api_execute=bool(data.get("api_execute")),
            explicit_api_execution=bool(data.get("explicit_api_execution")),
            need_prepare=bool(data.get("need_prepare")),
            api_run_intent=bool(data.get("api_run_intent")),
            wants_order=bool(data.get("wants_order")),
            allow_actions=list(data.get("allow_actions") or []),
            deny_actions=list(data.get("deny_actions") or []),
            deliver_identifiers=list(data.get("deliver_identifiers") or []),
            upload_method_requirement=str(data.get("upload_method_requirement") or ""),
            requires_wysiwyg_upload=bool(data.get("requires_wysiwyg_upload")),
            readonly_verify=bool(data.get("readonly_verify")),
            needs_kb_research=bool(data.get("needs_kb_research")),
            wants_generate_draft=bool(data.get("wants_generate_draft")),
            wants_persist=bool(data.get("wants_persist")),
            wants_execute_stage=bool(data.get("wants_execute_stage")),
            composite_marker_hits=int(data.get("composite_marker_hits") or 0),
            ticket_workorder=bool(data.get("ticket_workorder")),
            ticket_upsert=bool(data.get("ticket_upsert")),
            chitchat=bool(data.get("chitchat")),
            meta_question=bool(data.get("meta_question")),
            force_kb_search=bool(data.get("force_kb_search")),
            defer_write=bool(data.get("defer_write")),
            platform_record=bool(data.get("platform_record")),
        )
        if (
            "allow_actions" not in data
            or "lookup_storefront" not in data
            or "needs_kb_research" not in data
            or "ticket_workorder" not in data
            or "platform_record" not in data
        ):
            _finalize_parsed_goal(goal)
        return goal


def _collect_filters(text: str) -> Dict[str, Any]:
    filters: Dict[str, Any] = {}
    m = _MODULE_ID_RE.search(text)
    if m:
        filters["module_id"] = int(m.group(1))
    p = _PROJECT_ID_RE.search(text)
    if p:
        filters["project_id"] = int(p.group(1))
    case_ids: List[int] = []
    for cm in _CASE_ID_RE.finditer(text):
        tok = next((g for g in cm.groups() if g), "")
        if tok:
            case_ids.append(int(tok))
    if case_ids:
        filters["case_ids"] = case_ids
    level = _LEVEL_RE.search(text)
    if level:
        filters["level"] = level.group(1).upper()
    ver = _VERSION_RE.search(text)
    if ver:
        filters["version"] = ver.group(0)
    ordering = _parse_ordering(text)
    if ordering:
        filters["ordering"] = ordering
    if _DELIVER_ALL_RE.search(text) or re.search(
        r"(?:全部|所有)(?:测试)?用例|(?:测试)?用例.{0,8}全部", text
    ):
        filters["deliver_all"] = True
    return filters


def _looks_like_execute(text: str) -> bool:
    text = positive_intent_text(text) or (text or "")
    if _DIAGNOSIS_RE.search(text):
        return False
    history_query = bool(_HISTORY_QUERY_RE.search(text))
    real_execute = bool(_REAL_EXECUTE_RE.search(text))
    # 查历史、查记录是只读信息，不是发起执行。
    if history_query and not real_execute:
        return False
    # 模块号只限定范围：没有执行动词的「模块N + 用例」是查询，不是执行。
    if _IMPERATIVE_EXECUTE_RE.search(text):
        if history_query and not real_execute:
            return False
        if _QUERY_ONLY_RE.search(text) and not re.search(
            r"执行|运行|跑一?下|跑一下|跑下|启动|确认执行|execute_testcase|run_testcase|batch_run",
            text,
        ):
            return False
        if history_query and real_execute:
            return True
        return True
    regression_ask = bool(
        re.search(r"有哪些|是什么|什么标准|怎么写|如何写|如何定义|文档在哪|标准是", text)
    )
    if (
        "回归" in text
        and not regression_ask
        and any(
            cue in text
            for cue in (
                "测试",
                "功能",
                "用例",
                "常规品",
                "模块",
                "商品",
                "检查点",
                "截图",
                "商品中心",
                "分支",
                "全量",
            )
        )
        and (
            re.search(r"执行|开始|运行|跑|验证|复测|开展|帮我|请你|恢复执行|待办", text)
            or _REGRESSION_EXECUTE_RE.search(text)
        )
    ):
        return True
    if any(k in text for k in ("商品中心", "goods-list", "编辑展示", "定制设置", "定制价格")) and re.search(
        r"检查点|截图|复测|验证|商品ID|商品\s*id", text, re.I
    ):
        # 只问检查点或要求按知识库回答，不是发起浏览器执行。
        if _KB_ONLY_RE.search(text) or (
            re.search(r"有哪些|是什么|什么是", text)
            and not re.search(r"帮我|请你|开始|执行|复测|截图|验证一下", text)
        ):
            return False
        return True
    return False


def _parse_task_goal_body(message: str) -> TaskGoal:
    text = (message or "").strip()
    goal = TaskGoal(raw=text)
    if not text:
        goal.path = PATH_QA
        goal.actions = [GoalAction(action=ACTION_EXPLAIN, object="knowledge")]
        goal.objects = ["knowledge"]
        return goal

    filters = _collect_filters(text)
    goal.filters = filters
    goal.module_id = filters.get("module_id")
    goal.project_id = filters.get("project_id")
    list_count, detail_count, execute_all = _assign_action_counts(text)
    goal.list_count = list_count
    goal.detail_count = detail_count
    goal.execute_all = execute_all
    if list_count is not None:
        goal.counts["list"] = list_count
    if detail_count is not None:
        goal.counts["detail"] = detail_count
    if execute_all:
        goal.counts["execute"] = "all"
    module_need = None
    module_match = _MODULE_N_RE.search(text)
    if module_match and "用例" not in text:
        module_need = _parse_count_token(module_match.group(1))
    if module_need is not None:
        goal.counts["modules"] = module_need
    elif re.search(r"全部模块|所有模块|模块全部|模块清单|模块列表", text) or (
        execute_all and "模块" in text and "用例" not in text
    ):
        goal.counts["modules"] = "all"

    explain_marker = bool(_EXPLAIN_ONLY_RE.search(text))
    do_not_execute = bool(_DO_NOT_EXECUTE_RE.search(text) or explain_marker)
    requirement_doc_only = _is_requirement_content_query(text)
    retrieve_docs = bool(_DOC_RETRIEVE_RE.search(text) or requirement_doc_only)
    process_question = bool(_PROCESS_QUESTION_RE.search(text) or _QA_ASK_RE.search(text))
    wants_modules, wants_list, wants_detail = _readonly_flags(text)
    executeish = _looks_like_execute(text)
    if wants_list and list_count is None and not executeish:
        filters["deliver_all"] = True
        goal.filters = filters
        goal.counts["list"] = "all"
    if (
        _HISTORY_QUERY_RE.search(text)
        and list_count is None
        and not executeish
    ):
        filters["deliver_all"] = True
        goal.filters = filters
        goal.counts["list"] = "all"
    diagnosis = bool(_DIAGNOSIS_RE.search(text))

    # 「执行用例的流程是什么」是在问过程，不是下达执行指令。
    process_about_execute = bool(
        process_question
        and re.search(r"执行|运行|跑", text)
        and re.search(r"流程|步骤|方法|怎么|如何|怎样|是什么", text)
        and not re.search(r"(?:帮我|请你|确认|开始执行|直接执行)", text)
    )
    explain_only = bool(
        explain_marker
        or process_about_execute
        or (retrieve_docs and process_question and not executeish)
        or (retrieve_docs and re.search(r"只查|仅查", text))
    )
    if diagnosis:
        explain_only = False
        executeish = False
        goal.path = PATH_OTHER
        goal.objects = ["testcase"]
        return goal

    goal.explain_only = explain_only
    goal.do_not_execute = bool(do_not_execute or explain_only)
    goal.retrieve_docs = retrieve_docs or requirement_doc_only
    answer_items = _answer_item_count(text) if requirement_doc_only else None
    if answer_items is not None:
        goal.counts["answer_items"] = answer_items

    objects: List[str] = []
    if retrieve_docs or "钉钉" in text or "文档" in text or "知识库" in text:
        objects.append("knowledge_doc")
    if requirement_doc_only or ("需求" in text and retrieve_docs):
        objects.append("requirement_doc")
    if not requirement_doc_only and (wants_modules or ("模块" in text and not executeish)):
        objects.append("module")
    from orchestrator_integration.list_objects import (
        detect_list_object,
        is_generic_list_object,
    )

    listed_object = detect_list_object(text)
    if not requirement_doc_only and is_generic_list_object(listed_object):
        objects.append(listed_object)
    elif not requirement_doc_only and (
        wants_list or wants_detail or "用例" in text or executeish
    ):
        objects.append("testcase")
    if not objects and (_QA_ASK_RE.search(text) or retrieve_docs):
        objects.append("knowledge")
    goal.objects = list(dict.fromkeys(objects))

    prohibitions: List[str] = []
    if goal.explain_only:
        prohibitions.append("explain_only")
    if goal.do_not_execute:
        prohibitions.append("do_not_execute")
        prohibitions.append("execute_testcase")
    if any(k in text for k in ("不要加购", "禁止加购")):
        prohibitions.append("add_to_cart")
    goal.prohibitions = prohibitions

    acceptance: List[str] = []
    if list_count is not None:
        acceptance.append(f"list_first_{list_count}")
    if detail_count is not None:
        acceptance.append(f"detail_first_{detail_count}")
    if execute_all and not goal.do_not_execute:
        acceptance.append("execute_all_in_scope")
    if goal.module_id is not None:
        acceptance.append(f"scope_module_{goal.module_id}")
    goal.acceptance = acceptance

    readonly_scope = _readonly_scope(
        positive_intent_text(text) or text, wants_modules, wants_list, wants_detail
    )
    action_filters = dict(filters)

    # 先识别文档对象和只查知识库的意图，再解释「列出两项」这类输出格式。
    if requirement_doc_only:
        goal.path = PATH_QA
        goal.readonly_scope = "none"
        goal.retrieve_docs = True
        goal.actions = [
            GoalAction(
                action=ACTION_RETRIEVE,
                object="requirement_doc",
                filters=action_filters,
                count=answer_items,
            )
        ]
        return goal

    explicit_query = bool(
        re.search(r"查询|查一下|查下|列出|列前|读取|查看|核对|核验|详情|列表|有哪些|只读", text)
        or wants_detail
        or wants_modules
    )

    # 明确的「只解释 / 不要执行」优先于子串里的「执行用例」。
    if goal.explain_only and not explicit_query:
        goal.path = PATH_QA
        goal.readonly_scope = "none"
        goal.actions = [
            GoalAction(
                action=ACTION_RETRIEVE if goal.retrieve_docs else ACTION_EXPLAIN,
                object=goal.objects[0] if goal.objects else "knowledge",
                filters=action_filters,
            )
        ]
        return goal

    if goal.do_not_execute and explicit_query:
        goal.path = PATH_READONLY
        goal.readonly_scope = readonly_scope if readonly_scope != "none" else (
            "list_detail" if wants_list and wants_detail else
            "modules_detail" if wants_modules and wants_detail else
            "detail" if wants_detail else
            "list" if wants_list else
            "modules"
        )
        executeish = False
    elif goal.do_not_execute and not executeish:
        goal.path = PATH_QA
        goal.actions = [
            GoalAction(action=ACTION_EXPLAIN, object="knowledge", filters=action_filters)
        ]
        return goal

    if executeish and not goal.do_not_execute:
        goal.path = PATH_EXECUTE
        goal.readonly_scope = "none"
        case_ids = list(action_filters.get("case_ids") or [])
        exec_count = None
        exec_all = bool(execute_all)
        if case_ids:
            exec_count = len(case_ids)
            exec_all = False
        elif list_count is not None:
            exec_count = list_count
            exec_all = False
        goal.actions = [
            GoalAction(
                action=ACTION_EXECUTE,
                object="testcase",
                filters=action_filters,
                count=exec_count,
                count_all=exec_all,
            )
        ]
        if _HISTORY_QUERY_RE.search(text):
            goal.actions.append(
                GoalAction(
                    action=ACTION_QUERY_HISTORY,
                    object="execution_record",
                    filters=action_filters,
                )
            )
        return goal

    # 浏览器/写入/网页任务优先于只读查询，避免「详情页」被当成用例详情。
    # 「禁止打开浏览器」属于只读禁止项，不得把已判定的只读目标改写成浏览器路径。
    if goal.path != PATH_READONLY and (
        _BROWSER_RE.search(text)
        or (
            _WEB_RE.search(text)
            and re.search(r"加购|加入购物车|传图|下单|详情页|购物车", text)
        )
    ):
        goal.path = PATH_BROWSER
        goal.actions = [GoalAction(action=ACTION_BROWSE, object="site", filters=action_filters)]
        return goal
    if goal.path != PATH_READONLY and _write_intent(text):
        goal.path = PATH_WRITE
        goal.actions = [GoalAction(action=ACTION_WRITE, object="testcase", filters=action_filters)]
        return goal
    if goal.path != PATH_READONLY and _WEB_RE.search(text):
        goal.path = PATH_WEB
        goal.actions = [GoalAction(action=ACTION_RETRIEVE, object="web", filters=action_filters)]
        return goal

    history_query = bool(
        _HISTORY_QUERY_RE.search(text) and not _looks_like_execute(text)
    )
    mixed_history = bool(
        history_query
        and (
            wants_detail
            or wants_modules
            or (
                bool(re.search(r"列表|列出|列前|列\s*前", text))
                and ("用例" in text or "模块" in text or "用例列表" in text)
            )
        )
    )
    if history_query and not mixed_history:
        goal.path = PATH_READONLY
        goal.readonly_scope = "history"
        goal.do_not_execute = True
        if "do_not_execute" not in goal.prohibitions:
            goal.prohibitions.append("do_not_execute")
            goal.prohibitions.append("execute_testcase")
        if list_count is None:
            filters["deliver_all"] = True
            goal.filters = filters
            goal.counts["list"] = "all"
            action_filters = dict(filters)
        goal.actions = [
            GoalAction(
                action=ACTION_QUERY_HISTORY,
                object="execution_record",
                filters=action_filters,
                count=list_count,
                count_all=list_count is None,
            )
        ]
        return goal

    if (
        readonly_scope != "none"
        or wants_list
        or wants_detail
        or wants_modules
        or (
            (_READ_VERB_RE.search(text) or list_count or detail_count)
            and (
                "用例" in text
                or "列表" in text
                or "模块" in text
                or bool(re.search(r"(?<!页)详情(?!页)", text))
            )
        )
    ) and not _is_requirement_content_query(text) and not _write_intent(text):
        if readonly_scope == "none":
            if wants_list and wants_detail:
                readonly_scope = "list_detail"
            elif wants_detail or detail_count:
                if wants_modules and not wants_list:
                    readonly_scope = "modules_detail"
                else:
                    readonly_scope = "list_detail" if (wants_list or list_count) else "detail"
            elif wants_list or list_count:
                readonly_scope = "list"
            elif wants_modules:
                readonly_scope = "modules"
        goal.path = PATH_READONLY
        goal.readonly_scope = readonly_scope
        actions: List[GoalAction] = []
        if readonly_scope in {"modules", "modules_list", "modules_detail", "three_step"}:
            module_count = (goal.counts or {}).get("modules")
            actions.append(
                GoalAction(
                    action=ACTION_QUERY_MODULES,
                    object="module",
                    filters=action_filters,
                    count=module_count if isinstance(module_count, int) else None,
                    count_all=module_count == "all" or module_count is None,
                )
            )
        if readonly_scope in {"list", "modules_list", "list_detail", "three_step"}:
            list_object = listed_object if is_generic_list_object(listed_object) else "testcase"
            actions.append(
                GoalAction(
                    action=ACTION_LIST,
                    object=list_object,
                    filters=action_filters,
                    count=list_count,
                    count_all=bool(
                        execute_all
                        or filters.get("deliver_all")
                        or list_count is None
                    ),
                )
            )
        if readonly_scope in {"detail", "list_detail", "modules_detail", "three_step"}:
            actions.append(
                GoalAction(
                    action=ACTION_READ_DETAIL,
                    object="testcase",
                    filters=action_filters,
                    count=detail_count if detail_count is not None else 1,
                )
            )
        if history_query:
            actions.append(
                GoalAction(
                    action=ACTION_QUERY_HISTORY,
                    object="execution_record",
                    filters=action_filters,
                    count=list_count,
                )
            )
            if readonly_scope == "none":
                readonly_scope = "history"
                goal.readonly_scope = "history"
        goal.actions = actions
        if "do_not_execute" not in goal.prohibitions:
            goal.prohibitions.append("do_not_execute")
            goal.do_not_execute = True
        return goal

    if _write_intent(text):
        goal.path = PATH_WRITE
        goal.actions = [GoalAction(action=ACTION_WRITE, object="testcase", filters=action_filters)]
        return goal
    if _BROWSER_RE.search(text):
        goal.path = PATH_BROWSER
        goal.actions = [GoalAction(action=ACTION_BROWSE, object="site", filters=action_filters)]
        return goal
    if _WEB_RE.search(text):
        goal.path = PATH_WEB
        goal.actions = [GoalAction(action=ACTION_RETRIEVE, object="web", filters=action_filters)]
        return goal
    if _QA_ASK_RE.search(text) or retrieve_docs or _is_requirement_content_query(text):
        goal.path = PATH_QA
        goal.actions = [
            GoalAction(
                action=ACTION_RETRIEVE if goal.retrieve_docs else ACTION_EXPLAIN,
                object=goal.objects[0] if goal.objects else "knowledge",
                filters=action_filters,
            )
        ]
        return goal

    goal.path = PATH_OTHER
    return goal


_LOOKUP_GOAL_RE = re.compile(
    r"(前[台站](?:地址|链接|url)|商品前台|商品前站|storefront|pdp[_\s-]?url|"
    r"url[_\s-]?key|商品.?url.?key|根据.{0,12}url.?key|"
    r"找到该商品的前[台站]|前[台站]访问地址)",
    re.I,
)
_BRANCH_HOST_RE = re.compile(
    r"(?i)\b((?:[a-z0-9-]+-)?(?:test|dev|staging)[-a-z0-9]*\d*)\.(?:local\.)?bomiv\.com\b"
)
_URL_KEY_RE = re.compile(
    r"(?i)(?:url[_\s-]?key|商品[_\s-]?key|key)\s*[=:：]\s*([A-Za-z0-9_\-./]+)"
)
_URL_KEY_BARE_RE = re.compile(
    r"(?i)url[_\s-]?key\s*[「\"']?([A-Za-z0-9_\-./]{3,})",
)
_URL_KEY_SPOKEN_RE = re.compile(
    r"(?i)([A-Za-z0-9][A-Za-z0-9_\-]{8,})\s*(?:这是|即为|就是).{0,24}url[_\s-]?key"
)

_API_MARKERS = (
    "接口",
    "api",
    "API",
    "场景用例",
    "task_suite",
    "套件",
    "run_interface",
)
_EXPLICIT_API_MARKERS = (
    "执行接口",
    "接口用例",
    "接口场景",
    "场景用例",
    "接口测试",
    "API测试",
    "API 测试",
    "run_interface",
    "task_suite",
    "套件",
)
_PREPARE_MARKERS = (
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
_API_RUN_MARKERS = ("执行", "跑", "断言", "回归")


def _extract_url_key_from_text(text: str) -> str:
    m = (
        _URL_KEY_RE.search(text or "")
        or _URL_KEY_BARE_RE.search(text or "")
        or _URL_KEY_SPOKEN_RE.search(text or "")
    )
    return m.group(1).strip() if m else ""


def _extract_branch_token_from_text(text: str) -> str:
    m = _BRANCH_HOST_RE.search(text or "")
    if not m:
        return ""
    host = m.group(1)
    parts = host.split("-")
    for i, p in enumerate(parts):
        if p in {"test", "dev", "staging"} or re.match(r"test\d*$", p):
            return "-".join(parts[i:])
        if "test" in p and any(ch.isdigit() for ch in host):
            return "-".join(parts[i:])
    return host


def _action_locally_denied(text: str, action_terms: Tuple[str, ...]) -> bool:
    for term in action_terms:
        for neg in ("不要", "禁止", "勿", "别", "不需要", "无需", "不"):
            if f"{neg}{term}" in text or f"{neg} {term}" in text:
                return True
    return False


def _fill_auth_actions(goal: TaskGoal) -> None:
    """授权细项只在解析目标时从原话提取一次。"""
    text = goal.raw or ""
    allow: List[str] = []
    deny: List[str] = []
    shared_readonly = bool(
        goal.path == PATH_READONLY
        or (
            (goal.do_not_execute or goal.explain_only)
            and goal.path != PATH_BROWSER
        )
    )
    if "add_to_cart" in (goal.prohibitions or []):
        deny.append("add_to_cart")
    if shared_readonly:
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
        k in text
        for k in (
            "不要支付",
            "不需要支付",
            "不支付",
            "禁止支付",
            "勿支付",
            "不付款",
            "不要付款",
            "禁止付款",
            "勿付款",
        )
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
        and not _action_locally_denied(text, ("提交订单", "提交测试订单", "下单", "结算"))
    ):
        allow.append("submit_order")
    if (
        not deny_pay
        and any(k in text for k in ("支付", "付款"))
        and not _action_locally_denied(text, ("支付", "付款"))
    ):
        allow.append("pay")
    if "add_to_cart" in allow and "submit_order" not in allow:
        deny.append("submit_order")
    allow = [a for a in allow if a not in deny]
    deliver: List[str] = []
    if any(k in text for k in ("订单号", "order_sn", "oid")):
        deliver.append("order_sn")
    if (
        any(k in text for k in ("购物车", "cart", "加购", "加入购物车"))
        and not deny_cart
        and "add_to_cart" in allow
    ):
        deliver.append("cart_id")
    method = ""
    if any(k in text for k in ("真实文件选择", "原生", "filechooser", "文件选择器")):
        method = "native_or_filechooser"
    goal.allow_actions = sorted(set(allow))
    goal.deny_actions = sorted(set(deny))
    goal.deliver_identifiers = sorted(set(deliver))
    goal.upload_method_requirement = method
    goal.requires_wysiwyg_upload = requires_wysiwyg
    goal.readonly_verify = shared_readonly
    goal.wants_order = bool(
        any(k in text for k in ("下单", "提交订单", "订单号")) and not deny_order
    )


_ROUTE_TICKET_RE = re.compile(
    r"teambition\.com/(?:task|project|sprint)/"
    r"|TEAMBITION_SESSIONID|TB_ACCESS_TOKEN|teambition\.com"
    r"|更换\s*cookie|更新\s*cookie|换\s*cookie|cookie\s*更换"
    r"|登录钉钉|钉钉账号|钉钉扫码|钉钉登录"
    r"|只读采集.{0,12}(?:工单|Teambition|teambition)"
    r"|(?:浏览器|playwright).{0,16}(?:工单|Teambition|teambition)"
    r"|(查看|打开|读|看|打开下|看下|查看下).{0,8}工单"
    r"|这个工单|该工单|工单链接|钉钉工单|teambition\s*工单"
    r"|工单采集|工单需求|workorder-knowledge|知识沉淀|沉淀到知识库|upsert_knowledge",
    re.IGNORECASE,
)
_ROUTE_TICKET_UPSERT = (
    "沉淀到知识库",
    "写入知识库",
    "知识沉淀",
    "同步到知识库",
    "upsert_knowledge",
)
_ROUTE_SPA_RE = re.compile(
    r"(?i)https?://[^\s]*(?:callie\.cc|bomiv\.com|teambition\.com|dingtalk\.com)\b"
)
_ROUTE_STATIC_READ = ("读网页", "读取网页", "url-reader", "抓取正文", "看源码", "只要 html")
_ROUTE_INTERACTIVE = (
    "加购", "加入购物车", "购物车", "下单", "下一单", "传图", "上传图片",
    "所见即所得", "所见所得", "提交订单", "结算", "填表", "扫码登录",
)
_ROUTE_ACTION = (
    "帮我", "给我", "去下单", "去加购", "订单号", "不要支付", "不需要支付",
    "不支付", "打开浏览器", "用浏览器", "用 playwright", "执行 skill",
)
_ROUTE_BROWSER_HINTS = (
    "浏览器", "playwright", "点击按钮", "页面登录", "截图验证", "打开浏览器", "用浏览器",
)
_ROUTE_BROWSER_SESSION_RE = re.compile(
    r"(?i)(?:session_id\s*=|PERSISTENT_SESSION|继续用上一会话|复用.*会话|"
    r"callie_wysiwyg|上一轮的浏览器会话)"
)
_ROUTE_CHITCHAT_RE = re.compile(
    r"^(你好|您好|嗨|哈喽|hi|hello|hey|在吗|在不在|谢谢|感谢|多谢|好的|嗯|哦|ok|okay|收到|明白了|知道了|没事了)[\s!！。.~～？?]*$",
    re.IGNORECASE,
)
_ROUTE_META = (
    "为什么你", "你刚才", "你之前", "你怎么没", "你为什么", "刚才为什么",
    "再说详细", "展开说说", "换个说法", "用更简单", "总结一下刚才", "你说的意思",
)
_PLATFORM_READ_VERB_RE = re.compile(
    r"查看|查询|查一下|查下|查查|看看|看下|看一下|列出|列一下|有哪些|已有|现有|多少|统计|详情|打开"
)
_PLATFORM_ENTITY_RE = re.compile(
    r"用例|模块|项目|需求|套件|执行记录|执行历史|测试结果|评审|缺陷|页面步骤|元素|ui自动化|UI自动化|截图|附件|文件"
)
_ROUTE_FORCE_KB = (
    "再查一下", "再查下", "重新查", "重新检索", "查知识库", "问知识库", "搜知识库",
    "再搜", "搜索知识库", "知识库搜", "检索一下", "换个答案", "不是这个",
)


def _browser_route(text: str) -> bool:
    if _ROUTE_SPA_RE.search(text) and not any(h in text for h in _ROUTE_STATIC_READ):
        return True
    if _ROUTE_BROWSER_SESSION_RE.search(text):
        return True
    if any(h in text.lower() for h in ("playwright",)) or any(
        h in text for h in _ROUTE_BROWSER_HINTS
    ):
        return True
    interactive = any(h in text for h in _ROUTE_INTERACTIVE)
    action = any(c in text for c in _ROUTE_ACTION) or bool(re.search(r"https?://", text))
    if interactive and action:
        return True
    return bool(_BROWSER_RE.search(text))


def _fill_route_fields(goal: TaskGoal) -> None:
    """分区所需的浏览器/写入/网页/工单标记，只在解析目标时提取一次。"""
    text = goal.raw or ""
    goal.chitchat = bool(_ROUTE_CHITCHAT_RE.match(text.strip()))
    goal.meta_question = any(h in text for h in _ROUTE_META)
    goal.ticket_workorder = bool(_ROUTE_TICKET_RE.search(text)) or (
        "workorder-knowledge" in text or "upsert_knowledge" in text
    )
    goal.ticket_upsert = any(h in text for h in _ROUTE_TICKET_UPSERT) or (
        "upsert_knowledge" in text
    )
    goal.platform_record = bool(
        _PLATFORM_READ_VERB_RE.search(text)
        and _PLATFORM_ENTITY_RE.search(text)
        and not _is_requirement_content_query(text)
        and not goal.ticket_workorder
    )
    correction = False
    try:
        from orchestrator_integration.behavior_memory import looks_like_user_correction

        correction = bool(looks_like_user_correction(text))
    except Exception:
        correction = False
    goal.force_kb_search = (
        any(h in text for h in _ROUTE_FORCE_KB)
        or bool(goal.retrieve_docs)
        or correction
    )
    goal.defer_write = bool(
        re.search(r"https?://|读网页|读取网页", text)
        and re.search(r"是否保存|问我是否|总结后.*问|先总结|问我要不要", text)
    )
    if goal.chitchat or goal.meta_question:
        return
    if goal.path in {PATH_READONLY, PATH_EXECUTE} or goal.explain_only:
        return
    if goal.ticket_workorder:
        goal.path = PATH_WRITE if goal.ticket_upsert else PATH_BROWSER
        goal.actions = [
            GoalAction(
                action=ACTION_WRITE if goal.ticket_upsert else ACTION_BROWSE,
                object="ticket",
            )
        ]
        return
    if goal.defer_write:
        goal.path = PATH_WEB
        goal.actions = [GoalAction(action=ACTION_RETRIEVE, object="web")]
        return
    if _browser_route(text) and goal.path != PATH_WRITE:
        goal.path = PATH_BROWSER
        goal.actions = [GoalAction(action=ACTION_BROWSE, object="site")]


def _finalize_parsed_goal(goal: TaskGoal) -> TaskGoal:
    text = goal.raw or ""
    goal.lookup_storefront = bool(_LOOKUP_GOAL_RE.search(text))
    goal.url_key = _extract_url_key_from_text(text)
    goal.branch_token = _extract_branch_token_from_text(text)
    goal.api_execute = any(k in text for k in _API_MARKERS)
    goal.explicit_api_execution = any(k in text for k in _EXPLICIT_API_MARKERS)
    goal.need_prepare = any(k in text for k in _PREPARE_MARKERS)
    goal.api_run_intent = any(k in text for k in _API_RUN_MARKERS)
    goal.needs_kb_research = any(
        k in text
        for k in ("知识库", "查规则", "根据文档", "检索", "分支", "tip-", "CALLIE", "callie")
    )
    goal.wants_generate_draft = any(k in text for k in ("生成", "草稿", "用例"))
    goal.wants_persist = any(k in text for k in ("保存", "落库", "写入", "创建"))
    goal.wants_execute_stage = any(
        k in text for k in ("执行用例", "执行测试", "跑一遍", "执行")
    )
    goal.composite_marker_hits = sum(
        1
        for m in (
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
        if m in text
    )
    _fill_route_fields(goal)
    _fill_auth_actions(goal)
    return goal


def _parse_task_goal_uncached(message: str) -> TaskGoal:
    return _finalize_parsed_goal(_parse_task_goal_body(message))


@lru_cache(maxsize=256)
def parse_task_goal(message: str) -> TaskGoal:
    """同一句用户原话只解析一次，返回可共享的结构化目标。"""
    return _parse_task_goal_uncached(message or "")


def coerce_task_goal(data: Any) -> Optional[TaskGoal]:
    if isinstance(data, TaskGoal):
        return data
    return TaskGoal.from_dict(data if isinstance(data, dict) else None)


def stored_task_goal(
    facts: Optional[Dict[str, Any]] = None,
    plan: Optional[Dict[str, Any]] = None,
) -> Optional[TaskGoal]:
    """读取已落盘目标：facts.task_goal，其次 task_plan.task_goal。"""
    facts = facts if isinstance(facts, dict) else {}
    stored = coerce_task_goal(facts.get("task_goal"))
    if stored is not None:
        return stored
    nested = facts.get("task_plan") if isinstance(facts.get("task_plan"), dict) else {}
    stored = coerce_task_goal(nested.get("task_goal"))
    if stored is not None:
        return stored
    if isinstance(plan, dict):
        return coerce_task_goal(plan.get("task_goal"))
    return None


def resolve_task_goal(
    message: str = "",
    *,
    task_goal: Any = None,
    facts: Optional[Dict[str, Any]] = None,
    plan: Optional[Dict[str, Any]] = None,
    parse_if_missing: bool = True,
) -> TaskGoal:
    """优先返回已解析/已落盘目标；仅在缺失时才解析原话。"""
    coerced = coerce_task_goal(task_goal)
    if coerced is not None:
        return coerced
    stored = stored_task_goal(facts, plan)
    if stored is not None:
        return stored
    if parse_if_missing:
        text = (message or "").strip()
        if not text:
            blob = facts if isinstance(facts, dict) else {}
            text = str(blob.get("goal") or blob.get("raw_goal") or "").strip()
            if not text and isinstance(plan, dict):
                text = str(plan.get("goal") or "").strip()
        return parse_task_goal(text)
    return TaskGoal(raw=(message or "").strip())


def select_shared_task_goal(
    current_message: str = "",
    *,
    prior_facts: Optional[Dict[str, Any]] = None,
    prior_goal_text: str = "",
    turn_relation: str = "",
    preserve_exec: bool = False,
    control_reply: bool = False,
) -> Tuple[TaskGoal, bool]:
    """续跑复用已落盘目标；新的用户要求只解析当前话术一次。

    返回 (goal, is_new_requirement)。确认/拒绝短回复不得重判目标。
    """
    stored = stored_task_goal(prior_facts)
    relation = str(turn_relation or "")
    new_requirement = stored is None or relation in {"new_question", "correct"}
    if stored is not None and not new_requirement and (
        control_reply or relation == "continue" or preserve_exec
    ):
        return stored, False
    if stored is not None and (control_reply or relation == "continue"):
        return stored, False
    # 旧任务没有落盘目标：续跑/确认回退 facts.goal 或 task.goal，不按当前短回复重判。
    if stored is None and relation not in {"new_question", "correct"}:
        facts = prior_facts if isinstance(prior_facts, dict) else {}
        fallback = str(facts.get("goal") or facts.get("raw_goal") or "").strip()
        fallback = fallback or (prior_goal_text or "").strip()
        if fallback and (
            control_reply
            or preserve_exec
            or relation in {"continue", "supplement"}
        ):
            return parse_task_goal(fallback), False
    text = (current_message or "").strip() or (prior_goal_text or "").strip()
    return parse_task_goal(text), True


_GOAL_RECORD_KEYS = (
    "checkpoint_evidence",
    "discovery_evidence",
    "structured_results",
    "readonly_query_scope",
    "claimed_checkpoint",
    "independent_recovery",
)


def goal_record_identity(goal: Optional[TaskGoal]) -> Tuple[Any, ...]:
    """能决定查询记录是否仍属于同一目标的字段。模块、范围或条数不同即视为不同目标。"""
    if goal is None:
        return ()
    filters = dict(goal.filters or {})
    case_ids = tuple(int(x) for x in (filters.get("case_ids") or []) if str(x).isdigit() or isinstance(x, int))
    return (
        str(goal.path or ""),
        str(goal.readonly_scope or ""),
        goal.module_id,
        goal.project_id,
        goal.list_count,
        goal.detail_count,
        case_ids,
        str((goal.filters or {}).get("ordering") or ""),
        next(
            (
                str(action.object or "")
                for action in (goal.actions or [])
                if action.action == ACTION_LIST
            ),
            "",
        ),
    )


def goals_share_query_records(
    left: Optional[TaskGoal], right: Optional[TaskGoal]
) -> bool:
    if left is None or right is None:
        return False
    return goal_record_identity(left) == goal_record_identity(right)


def _goal_case_ids(goal: Optional[TaskGoal]) -> Tuple[int, ...]:
    if goal is None:
        return ()
    return tuple(
        int(x)
        for x in ((goal.filters or {}).get("case_ids") or [])
        if str(x).isdigit() or isinstance(x, int)
    )


def _goal_ordering(goal: Optional[TaskGoal]) -> str:
    if goal is None:
        return ""
    return str((goal.filters or {}).get("ordering") or "")


def _goal_level(goal: Optional[TaskGoal]) -> str:
    if goal is None:
        return ""
    filters = dict(goal.filters or {})
    return str(filters.get("level") or filters.get("priority") or "")


def _same_query_object(left: TaskGoal, right: TaskGoal) -> bool:
    return (
        str(left.path or "") == str(right.path or "")
        and left.module_id == right.module_id
        and left.project_id == right.project_id
    )


def _listed_ids(disc: Dict[str, Any]) -> List[int]:
    out: List[int] = []
    for item in disc.get("list_case_ids") or []:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _detail_read_ids(disc: Dict[str, Any]) -> List[int]:
    out: List[int] = []
    for row in disc.get("detail_reads") or []:
        if not isinstance(row, dict):
            continue
        raw = row.get("case_id")
        try:
            out.append(int(raw))
        except (TypeError, ValueError):
            continue
    return out


def _list_still_covers(stored: TaskGoal, goal: TaskGoal, disc: Dict[str, Any]) -> bool:
    if not disc.get("list_query_ok"):
        return False
    if _goal_ordering(stored) != _goal_ordering(goal):
        return False
    if _goal_level(stored) != _goal_level(goal):
        return False
    if _goal_case_ids(stored) != _goal_case_ids(goal):
        return False
    listed = _listed_ids(disc)
    need = goal.list_count
    if need is None:
        return True
    if len(listed) >= int(need):
        return True
    total = disc.get("list_case_count_platform")
    try:
        total_n = int(total)
    except (TypeError, ValueError):
        total_n = None
    return total_n is not None and total_n <= len(listed) and total_n <= int(need)


def _required_detail_ids(goal: TaskGoal, disc: Dict[str, Any]) -> List[int]:
    explicit = list(_goal_case_ids(goal))
    if explicit:
        return explicit
    listed = _listed_ids(disc)
    need = int(goal.detail_count or 0)
    if need <= 0:
        return []
    return listed[:need]


def retain_overlapping_goal_records(
    facts: Optional[Dict[str, Any]], stored: TaskGoal, goal: TaskGoal
) -> Dict[str, Any]:
    """范围变化后，只留下新旧目标都仍然适用的查询证据。"""
    out = dict(facts or {})
    if not _same_query_object(stored, goal):
        for key in _GOAL_RECORD_KEYS:
            out.pop(key, None)
        return out

    disc = dict(out.get("discovery_evidence") or {})
    ckpt = dict(out.get("checkpoint_evidence") or {})
    keep_list = _list_still_covers(stored, goal, disc)
    if not keep_list:
        for key in (
            "list_case_ids",
            "list_query_ok",
            "list_operation_id",
            "list_case_count_platform",
            "list_truncated",
        ):
            disc.pop(key, None)
        ckpt.pop("query_case_list", None)
        ckpt.pop("query_cases", None)

    required = set(_required_detail_ids(goal, disc if keep_list else {}))
    kept_reads = []
    for row in disc.get("detail_reads") or []:
        if not isinstance(row, dict):
            continue
        try:
            case_id = int(row.get("case_id"))
        except (TypeError, ValueError):
            continue
        if case_id in required:
            kept_reads.append(row)
    if kept_reads:
        disc["detail_reads"] = kept_reads
        kept_ops = [
            str(row.get("operation_id") or "")
            for row in kept_reads
            if row.get("operation_id")
        ]
        if kept_ops:
            disc["detail_operation_ids"] = kept_ops
        else:
            disc.pop("detail_operation_ids", None)
    else:
        disc.pop("detail_reads", None)
        disc.pop("detail_operation_ids", None)
        ckpt.pop("query_case_detail", None)

    if required and set(_detail_read_ids({"detail_reads": kept_reads})) >= required:
        prev = dict(ckpt.get("query_case_detail") or {})
        if str(prev.get("status") or "") == "passed":
            ckpt["query_case_detail"] = prev
    elif "query_case_detail" in ckpt and required:
        ckpt.pop("query_case_detail", None)

    if disc:
        out["discovery_evidence"] = disc
    else:
        out.pop("discovery_evidence", None)
    if ckpt:
        out["checkpoint_evidence"] = ckpt
    else:
        out.pop("checkpoint_evidence", None)
    out.pop("structured_results", None)
    out.pop("readonly_query_scope", None)
    out.pop("claimed_checkpoint", None)
    out.pop("independent_recovery", None)
    return out


def isolate_conflicting_goal_records(
    facts: Optional[Dict[str, Any]], goal: TaskGoal
) -> Dict[str, Any]:
    """新目标与已落盘目标范围不一致时，只复用仍然适用的查询记录。"""
    out = dict(facts or {})
    stored = stored_task_goal(out)
    if stored is None or goals_share_query_records(stored, goal):
        return out
    return retain_overlapping_goal_records(out, stored, goal)


def persist_task_goal_into_facts(
    facts: Optional[Dict[str, Any]], goal: TaskGoal, *, operator: str = ""
) -> Dict[str, Any]:
    """把同一份已解析目标写入 facts 与 task_plan。

    新模块目标不得继续共用原任务目标下互相矛盾的检查点、发现结果和范围记录。
    """
    stored = stored_task_goal(facts)
    original_ckpt = dict((facts or {}).get("checkpoint_evidence") or {})
    out = isolate_conflicting_goal_records(facts, goal)
    if stored is not None and not goals_share_query_records(stored, goal):
        out["plan_version"] = int(out.get("plan_version") or 1) + 1
        out["plan_scope_change"] = {
            "from": stored.to_dict(),
            "to": goal.to_dict(),
            "plan_version": out["plan_version"],
            "operator": str(operator or ""),
        }
    payload = goal.to_dict()
    out["task_goal"] = payload
    plan_version = int(out.get("plan_version") or 1)
    contract = scope_contract_from_goal(goal, plan_version=plan_version)
    if contract:
        out["scope_contract"] = contract
    if stored is not None and not goals_share_query_records(stored, goal):
        if original_ckpt:
            history = list(out.get("checkpoint_evidence_history") or [])
            history.append(
                {
                    "plan_version": int((facts or {}).get("plan_version") or 1),
                    "checkpoint_evidence": original_ckpt,
                }
            )
            out["checkpoint_evidence_history"] = history[-8:]
        required = set((contract or {}).get("required_checkpoints") or [])
        current_ckpt = dict(out.get("checkpoint_evidence") or {})
        kept = {
            key: value
            for key, value in current_ckpt.items()
            if not required or key in required
        }
        if kept:
            out["checkpoint_evidence"] = kept
        else:
            out.pop("checkpoint_evidence", None)
    plan = out.get("task_plan")
    if isinstance(plan, dict):
        plan = dict(plan)
        plan["task_goal"] = payload
        if contract:
            plan["scope_contract"] = contract
        out["task_plan"] = plan
    return out


def task_goal_is_execute(goal: TaskGoal) -> bool:
    return bool(
        goal.path == PATH_EXECUTE
        and not goal.explain_only
        and not goal.do_not_execute
    )


def task_goal_from_mapping(data: Any, fallback_text: str = "") -> TaskGoal:
    coerced = coerce_task_goal(data)
    if coerced is not None:
        return coerced
    return parse_task_goal(fallback_text)


def readonly_scope_from_goal(goal: TaskGoal) -> str:
    if goal.path != PATH_READONLY:
        return "none"
    scope = goal.readonly_scope or "none"
    if scope == "history":
        return "history"
    return scope


_SCOPE_CHECKPOINTS = {
    "modules": ["query_modules"],
    "list": ["query_case_list"],
    "detail": ["query_case_detail"],
    "history": ["query_execution_history"],
    "modules_list": ["query_modules", "query_case_list"],
    "list_detail": ["query_case_list", "query_case_detail"],
    "modules_detail": ["query_modules", "query_case_detail"],
    "three_step": ["query_modules", "query_case_list", "query_case_detail"],
}


def scope_contract_from_goal(
    goal: Optional[TaskGoal], *, plan_version: int = 1
) -> Dict[str, Any]:
    """计划、检查点和验收共用的范围契约。排除动作不会进入必需检查点。"""
    if goal is None:
        return {}
    scope = readonly_scope_from_goal(goal) if goal.path == PATH_READONLY else "none"
    required = list(_SCOPE_CHECKPOINTS.get(scope) or [])
    excluded: List[str] = []
    raw = str(goal.raw or "")
    positive = positive_intent_text(raw)
    if re.search(r"不要|禁止|勿|别", raw):
        if "模块" in raw and "模块" not in positive and "query_modules" not in required:
            excluded.append("query_modules")
        if re.search(r"列表|列出用例", raw) and "query_case_list" not in required:
            if not re.search(r"列表|列出用例|用例列表", positive):
                excluded.append("query_case_list")
        if re.search(r"执行|跑用例", raw) and goal.do_not_execute:
            excluded.append("execute_testcase")
        if re.search(r"写入|保存|落库", raw):
            excluded.append("write")
    case_ids = list((goal.filters or {}).get("case_ids") or [])
    return {
        "target_case_ids": [int(x) for x in case_ids if str(x).isdigit() or isinstance(x, int)],
        "actions": [a.action for a in (goal.actions or [])],
        "excluded_actions": excluded,
        "required_checkpoints": required,
        "readonly_scope": scope,
        "plan_version": int(plan_version or 1),
    }


def detail_count_from_goal(goal: TaskGoal, *, default: int = 1, cap: int = 0) -> int:
    if goal.detail_count is not None:
        n = max(1, int(goal.detail_count))
        if cap and cap > 0:
            return min(cap, n)
        return n
    return default
