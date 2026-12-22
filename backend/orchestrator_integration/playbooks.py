"""高频确定性剧本：命中后注入强制步骤，减少模型自由选工具。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from orchestrator_integration.intent_router import (
    INTENT_PLATFORM,
    INTENT_WEB,
    INTENT_WRITE,
    IntentDecision,
    KbAccessPolicy,
    is_testcase_execute_intent,
)
from orchestrator_integration.skill_zones import (
    ZONE_BROWSER,
    ZONE_EXECUTE,
    ZONE_PLATFORM,
    ZONE_TICKET_KB,
    ZONE_WEB,
    SkillZone,
)

PLAYBOOK_TICKET_KB = "ticket_kb_upsert"
PLAYBOOK_TESTCASE_EXECUTE = "testcase_execute"
PLAYBOOK_URL_READ = "url_read"
PLAYBOOK_BROWSER_ACT = "browser_act"
PLAYBOOK_PLATFORM_WRITE = "platform_write"
PLAYBOOK_PLATFORM_READ = "platform_read"


@dataclass(frozen=True)
class Playbook:
    playbook_id: str
    title: str
    steps: Sequence[str]
    skip: Sequence[str]
    preferred_skills: Sequence[str]


def resolve_playbook(
    message: str,
    zone: SkillZone,
    decision: IntentDecision,
    kb_policy: Optional[KbAccessPolicy] = None,
    *,
    task_goal: Any = None,
) -> Optional[Playbook]:
    text = (message or "").strip()

    if zone.zone_id == ZONE_TICKET_KB or (
        kb_policy and "ticket" in (kb_policy.reason or "")
    ):
        want_upsert = any(
            h in text
            for h in (
                "沉淀到知识库",
                "写入知识库",
                "知识沉淀",
                "同步到知识库",
                "upsert_knowledge",
            )
        )
        if want_upsert:
            return Playbook(
                PLAYBOOK_TICKET_KB,
                "工单知识沉淀入库",
                steps=(
                    "禁止 url-reader / knowledge_search（Teambition 是登录态 SPA）",
                    "read_skill_content(workorder-knowledge)",
                    "用 playwright-skill 只读打开工单并采集字段",
                    "调用写入后由服务端弹出「确认写入」按钮；简述摘要即可，勿要求用户打字",
                    "用户点允许后 resume 再 execute_skill_script(…, user_confirmed=true)",
                ),
                skip=("url-reader", "knowledge_search", "无关 ui-automation"),
                preferred_skills=(
                    "workorder-knowledge",
                    "playwright-skill",
                    "loca-stude",
                ),
            )
        return Playbook(
            PLAYBOOK_TICKET_KB,
            "查看/采集工单",
            steps=(
                "禁止 url-reader / knowledge_search（Teambition/钉钉工单是登录态 SPA）",
                "read_skill_content(workorder-knowledge)",
                "用 playwright-skill 打开工单链接，只读采集标题/描述/评论/关联文档",
                "汇总工单信息给用户；未要求沉淀时不要 upsert 知识库",
            ),
            skip=("url-reader", "knowledge_search", "未确认的 upsert"),
            preferred_skills=("workorder-knowledge", "playwright-skill"),
        )

    if zone.zone_id == ZONE_EXECUTE or (
        kb_policy and kb_policy.reason == "testcase_execute"
    ) or is_testcase_execute_intent(text, decision, task_goal=task_goal):
        return Playbook(
            PLAYBOOK_TESTCASE_EXECUTE,
            "执行测试用例/自动化",
            steps=(
                "同会话若已读过 ui-automation：直接查询/execute，不要再反复 read_skill_content",
                "先 get_testcases(loca) 定位功能用例，再 get_testcases(ui-automation) 判断是否有可跑脚本",
                "若有 UiTestCase：立刻一条 execute_testcase --testcase_id <N> --wait_result；成功后直接汇总，禁止紧跟 get_execution_records",
                "loca 功能 case_id 不是 UiTestCase；禁止拿去 execute_testcase，禁止用 get_testcase_detail/list_files/get_env 空转代替执行",
                "若 UI 用例/页面/步骤为 0：禁止只写「无法执行」或 report_task_blocked；同轮改 playwright，按功能步骤实测并交截图",
                "缺入口 URL：knowledge_search 只查环境地址后立刻 goto；禁止问用户「是否按推导地址试」",
                "完成 execute_testcase 或浏览器实测前禁止 assert_task_postcondition / report_task_blocked",
                "若用户还要求生成 UI 自动化脚本：先完成浏览器实测汇报；create_ui_* 写入走确认按钮，勿中途问「下一步」",
            ),
            skip=(
                "workorder-knowledge",
                "url-reader",
                "未确认的 create_ui_*/set_case_steps",
                "无 UI 用例就停问用户",
                "假路径 A/B 等确认",
                "只查不跑就 blocked",
            ),
            preferred_skills=(
                "ui-automation",
                "playwright-skill",
                "loca-stude",
                "api-automation",
            ),
        )

    if zone.zone_id == ZONE_BROWSER:
        return Playbook(
            PLAYBOOK_BROWSER_ACT,
            "浏览器交互操作",
            steps=(
                "先用知识库预检索/knowledge_search（最多 2 次）拿到入口 URL；禁止本机扫盘/读日志猜地址；入口已定则禁止再查库",
                "知识库只有换算规则+分支名、没有现成 URL：自行推导域名并立刻 playwright goto 实测；标注「规则推导，页面验证中」；禁止问用户是否采用推导地址",
                "预检索/知识库已给出分支域名或 PDP 链接时：禁止再 Escape Hatch 调 ui-automation 扫配置；立刻 playwright goto",
                "禁止 url-reader；禁止只用知识库结论交差——页面结果必须以本次浏览器观察为准",
                "read_skill_content(playwright-skill)（同会话已读过可跳过）；禁止反复只读 Skill 不操作",
                "用户要「所见即所得/传图」时：必须选带 Upload Photo 的商品；禁止改做刻字/戒指/仅填名字的品交差",
                "默认短链（目标 ≤8 次工具调用完成加购）：goto 目标站 → 进所见即所得 PDP → Size/必填文本 → 传图成功 → Add To Cart → 交付 cart_id/角标",
                "上传：filechooser 优先，失败再 setInputFiles；每种策略最多 1 次；计数器停在 0/1 或仍 upload.svg 视为失败，不得宣称加购成功",
                "禁止空转：禁止纯 wait/轮询超 15s 且无状态变化；禁止连续 ≥3 次仅 dump DOM/截图不推进；AI 流程弹窗失败则 Cancel 后换图重试或 blocked",
                "自主自愈：若加购报 Please upload your photo / 角标仍 0，立即同轮按上序重试（最多再 2 次）；禁止写成「下一步请续跑」等用户确认",
                "同一失败策略用尽仍失败 → report_task_blocked（写清技术阻塞）；禁止换品类凑 cart_id；加购成功前禁止问邮箱/是否下单",
                "只授权加购时不得提交订单；支付/写库才走确认；知识库示例编号不得充当本次结果",
            ),
            skip=(
                "url-reader",
                "本机考古",
                "未确认的平台写入",
                "非目标品类交差",
                "假下一步等用户续跑",
                "入口已知仍扫 ui-automation",
                "长等待空转",
            ),
            preferred_skills=("playwright-skill", "ui-automation"),
        )

    if zone.zone_id == ZONE_WEB or (
        INTENT_WEB in decision.intents and zone.zone_id != ZONE_BROWSER
    ):
        return Playbook(
            PLAYBOOK_URL_READ,
            "读取网页",
            steps=(
                "只使用 url-reader",
                "read_skill_content(url-reader)",
                'execute_skill_script(skill_name=url-reader, command=python scripts/read_url.py "URL")',
                "失败时把错误原文告知用户；不要改调 playwright/browser-use",
            ),
            skip=("playwright-skill", "browser-use", "playwright-cli"),
            preferred_skills=("url-reader",),
        )

    if zone.zone_id == ZONE_PLATFORM and INTENT_WRITE in decision.intents:
        return Playbook(
            PLAYBOOK_PLATFORM_WRITE,
            "平台写入/落库",
            steps=(
                "read_skill_content(loca-stude)",
                "必要时只读 get_/list_ 查询后直接尝试写入（未确认会被服务端拦截并弹按钮）",
                "简述待写入字段后结束本轮；勿要求用户打字确认",
                "用户点「确认写入」后 resume：一条 commands 串行写入（parallel=false, user_confirmed=true）",
            ),
            skip=("并行写入", "跨区浏览器"),
            preferred_skills=("loca-stude", "ui-automation", "api-automation"),
        )

    if zone.zone_id == ZONE_PLATFORM and INTENT_PLATFORM in decision.intents:
        return Playbook(
            PLAYBOOK_PLATFORM_READ,
            "平台只读查询",
            steps=(
                "read_skill_content(loca-stude)",
                "execute_skill_script 执行 get_/list_ 只读命令",
                "汇总真实查询结果；不要顺手写入",
            ),
            skip=("写入 action",),
            preferred_skills=("loca-stude",),
        )

    return None


def playbook_hint(playbook: Optional[Playbook]) -> str:
    if not playbook:
        return ""
    lines = [
        f"# 本轮剧本（服务端强制）: {playbook.playbook_id} — {playbook.title}",
        "## 必须按序执行",
    ]
    for i, step in enumerate(playbook.steps, 1):
        lines.append(f"{i}. {step}")
    if playbook.preferred_skills:
        lines.append(
            "- 优先 Skill: " + ", ".join(playbook.preferred_skills)
        )
    if playbook.skip:
        lines.append("- 禁止/跳过: " + ", ".join(playbook.skip))
    lines.append("- 不要偏离剧本自由探索其它 Skill。")
    lines.append(
        "- 自主：同轮内自行抉择与自愈；发现可执行改法必须立刻继续调用工具，"
        "禁止用「下一步/可直接续跑」把决策推回用户。"
    )
    if playbook.playbook_id == PLAYBOOK_BROWSER_ACT:
        lines.append(
            "- 步数纪律：工具额度有限；每步必须推进「开页/传图/加购」之一；"
            "重复探查无进展 → 换策略或 report_task_blocked，禁止耗尽额度后才汇报。"
        )
    return "\n".join(lines)
