"""
Skill 工具

提供渐进式加载的 Skill 系统：
- read_skill_content: 读取 Skill 的 SKILL.md 内容（按需加载）
- execute_skill_script: 执行 Skill 的 shell 命令（支持持久化浏览器会话）
"""

import logging
import subprocess
import os
import shutil
import sys
import threading
import json
import time
import mimetypes
import re
from typing import Any, Dict, Optional, Union

from langchain_core.tools import tool as langchain_tool
from django.conf import settings

from .output_sanitizer import strip_terminal_control_sequences
from .persistent_playwright import PlaywrightSessionManager, extract_runjs_args

logger = logging.getLogger("orchestrator_integration")

_playwright_session_manager: Optional[PlaywrightSessionManager] = None
_playwright_session_manager_lock = threading.Lock()


class SkillExecutionCancelled(Exception):
    """用户停止信号打断子进程（FR07.3）。"""


def _current_stop_session_id() -> str:
    try:
        from orchestrator_integration.telemetry_context import get_telemetry_context

        return (get_telemetry_context().session_id or "").strip()
    except Exception:
        return ""


def _should_stop_execution(session_id: str = "") -> bool:
    try:
        from orchestrator_integration.stop_signal import should_stop

        sid = session_id or _current_stop_session_id()
        return bool(sid and should_stop(sid))
    except Exception:
        return False


def _run_shell_cancellable(
    exec_command,
    *,
    cwd: str,
    env: dict,
    timeout: int = 120,
    text_mode: bool = True,
    session_id: str = "",
):
    """可取消执行：平台 Skill 走 argv，其余命令仍走 shell。并发读管道 + 轮询停止信号。"""
    import signal
    import threading

    sid = session_id or _current_stop_session_id()
    if _should_stop_execution(sid):
        raise SkillExecutionCancelled("任务已停止，拒绝启动新的工具动作")

    use_shell = not isinstance(exec_command, (list, tuple))
    popen_kwargs = {
        "args": list(exec_command) if not use_shell else exec_command,
        "shell": use_shell,
        "cwd": cwd,
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "start_new_session": True,
    }
    if text_mode:
        popen_kwargs.update({"text": True, "encoding": "utf-8", "errors": "replace"})

    proc = subprocess.Popen(**popen_kwargs)
    deadline = time.time() + max(1, int(timeout))
    chunks_out: list = []
    chunks_err: list = []

    def _drain(stream, bucket):
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                bucket.append(chunk)
        except Exception:
            pass

    readers = []
    if proc.stdout is not None:
        t = threading.Thread(target=_drain, args=(proc.stdout, chunks_out), daemon=True)
        t.start()
        readers.append(t)
    if proc.stderr is not None:
        t = threading.Thread(target=_drain, args=(proc.stderr, chunks_err), daemon=True)
        t.start()
        readers.append(t)

    def _join_output():
        for t in readers:
            t.join(timeout=1)
        if text_mode:
            return "".join(chunks_out), "".join(chunks_err)
        return b"".join(chunks_out), b"".join(chunks_err)

    def _kill_group(sig=signal.SIGTERM):
        try:
            os.killpg(proc.pid, sig)
        except Exception:
            if sig == signal.SIGTERM:
                proc.terminate()
            else:
                proc.kill()

    try:
        while True:
            if _should_stop_execution(sid):
                _kill_group(signal.SIGTERM)
                try:
                    proc.wait(timeout=3)
                except Exception:
                    _kill_group(signal.SIGKILL)
                _join_output()
                raise SkillExecutionCancelled("任务已停止，子进程已终止")
            rc = proc.poll()
            if rc is not None:
                stdout, stderr = _join_output()
                return subprocess.CompletedProcess(
                    args=exec_command, returncode=rc, stdout=stdout, stderr=stderr
                )
            if time.time() >= deadline:
                _kill_group(signal.SIGTERM)
                try:
                    proc.wait(timeout=3)
                except Exception:
                    _kill_group(signal.SIGKILL)
                _join_output()
                raise subprocess.TimeoutExpired(exec_command, timeout)
            time.sleep(0.2)
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
            _join_output()
_ARTIFACT_EXTENSIONS = {
    ".drawio",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".pdf",
    ".html",
    ".htm",
    ".txt",
    ".json",
    ".csv",
    ".xml",
    ".zip",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
}
_MAX_ARTIFACT_SIZE_BYTES = 50 * 1024 * 1024
_ARTIFACT_TOKEN_RE = re.compile(
    r"(?P<path>(?:[A-Za-z]:)?[^\s<>\"'`|]+?\.(?:drawio|png|jpe?g|gif|svg|pdf|html?|txt|json|csv|xml|zip|docx?|xlsx?|pptx?))",
    re.IGNORECASE,
)
_QUOTED_ARTIFACT_TOKEN_RE = re.compile(
    r"[`'\"](?P<path>[^`'\"]+?\.(?:drawio|png|jpe?g|gif|svg|pdf|html?|txt|json|csv|xml|zip|docx?|xlsx?|pptx?))[`'\"]",
    re.IGNORECASE,
)

# --action 采用只读白名单：不在白名单里的 action 一律视为写入，避免 edit_/approve_ 等新动词漏网。
# execute_/run_/sync_/login_/verify_ 等为读或会话动作，不改平台数据，放行。
_ACTION_RE = re.compile(r"(?i)--action[\s=]+['\"]?(?P<action>[\w-]+)")
_READONLY_ACTION_RE = re.compile(
    r"(?i)^(?:get|list|search|query|find|read|view|show|count|describe|detail|check|fetch"
    r"|download|export|preview|validate|help|stat|stats|execute|run"
    r"|sync|login|verify|inspect|probe|wait|status|health|ping|bind"
    r"|quick|debug|quick_debug)(?:[_-]|$)"
)
# 无 --action：仅匹配独立入口/调用名，避免路径或字段（update_time、/create_xxx）误伤
_MUTATING_FUNC_RE = re.compile(
    r"(?:^|[\s;|&])(?:batch_)?(?:add|create|update|edit|delete|save|insert|remove|upsert)_[\w-]+(?=\s|$|\()"
)

_NO_ASK_APPROVAL_RE = re.compile(r"(不用|无需|不需要|不要|别)(再)?(问我|确认|询问)")
# 「确认执行用例」不算同意写入；写入须出现写入/保存/创建等语义（含口语新增/修改/删除）
_EXPLICIT_WRITE_APPROVAL_RE = re.compile(
    r"(确认|同意|允许|可以|直接|授权)(写入|入库|落库|保存|创建|提交|执行写入|新增|修改|删除|更新|编辑)"
    r"|直接(写|存|建|保存|入库|新增|修改|删除|更新|编辑|执行)"
    r"|(继续|接着|剩下的?|其余的?)(也|都)?(更新|修改|改|编辑|写入|保存|创建|添加|新增|处理|删除)"
    r"|(帮我|请|麻烦|给我)(直接)?(新增|创建|修改|更新|删除|编辑|写入|保存|添加|改|删)"
    r"|你直接(新增|修改|删除|更新|编辑|写入|执行|改|删)"
    r"|直接(改|删)(掉|了|除)?"
    # 「且我授权修改…并保存」「授权对 Callie-US 提交覆盖」
    r"|(?:我)?授权(?:去|进行|做)?(?:修改|更新|编辑|写入|保存|删除|提交|覆盖)"
    r"|授权.{0,24}(?:修改|更新|编辑|写入|保存|提交|覆盖)"
    # 「授权订单相关操作」「授权提交订单」——操作/订单本身即写入语义
    r"|授权.{0,32}(?:操作|订单|下单)"
)

# 内网/本地域名不走系统代理；保留 HTTP(S)_PROXY 供外网 url-reader / playwright
_DEFAULT_NO_PROXY = (
    "127.0.0.1,localhost,::1,"
    "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,"
    "*.local,*.bomiv.com,*.netflying.net,*.callie.cc"
)
# 授权门连续拒绝升阈：过低会两步锁死；扩权后仍拒仍立即升级
_AUTH_GATE_ESCALATE_STREAK = 4
# 肯定词后须紧跟标点/空白/结尾，避免“可以帮我执行用例35吗”被当成同意
# 注意：裸「继续/接着/往下」是续跑指令，不是写入授权（见 _BARE_CONTINUE_RE）
_SHORT_APPROVAL_RE = re.compile(
    r"^\s*(?:(?:确认|同意|可以|好的?|好滴|行|是的?|对的?|没问题|ok|okay|yes|y)(?:$|[\s。.!！~，,、;；])"
    r"|(?:执行|写入|保存|开始|写)吧?\s*[。.!！~]*\s*$)",
    re.IGNORECASE,
)
_SHORT_APPROVAL_MAX_CHARS = 20
# 裸续跑短句：不得因 _SHORT_APPROVAL 误开写入授权
_BARE_CONTINUE_RE = re.compile(
    r"^\s*(?:继续|接着|往下|继续执行|接着执行|请继续|继续吧|接着吧)"
    r"(?:执行|跑|测|测试|用例)?\s*[。.!！~]*\s*$",
    re.IGNORECASE,
)
_WRITE_REJECT_RE = re.compile(r"不要|不用了|别写|先不|暂不|取消|不同意|不确认|不可以|不行|算了")


def windows_shell_command(command: str) -> str:
    """cmd.exe 不吃单引号。--arg='val'、--arg 'val' 和位置参数都转成双引号。"""
    text = command or ""

    def collapse_multiline(match: re.Match) -> str:
        collapsed = " ".join(
            line.strip() for line in match.group(1).split("\n") if line.strip()
        )
        return f'"{collapsed}"'

    text = re.sub(r'"([^"]*\n[^"]*)"', collapse_multiline, text)

    def convert_quotes(match: re.Match) -> str:
        escaped = match.group(2).replace('"', '\\"')
        return f'{match.group(1)}"{escaped}"'

    text = re.sub(r"(--[\w-]+\s+)'([^']*)'", convert_quotes, text)
    text = re.sub(r"(--[\w-]+=)'([^']*)'", convert_quotes, text)
    text = re.sub(
        r"(?<![\w=])'([^']*)'",
        lambda match: '"' + match.group(1).replace('"', '\\"') + '"',
        text,
    )
    return text


# Windows cmd 对内联 JSON 的转义极脆；执行前把这些 flag 落到文件。
_MATERIALIZE_JSON_FLAGS = ("steps",)


def materialize_inline_json_flags(command: str, directory: str) -> str:
    """把 --steps '[...]' 改写成 --steps_file <path>，避免 shell/cmd 拆坏 JSON。"""
    text = command or ""
    if not text.strip() or not directory:
        return text
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        return text

    import uuid

    def _rewrite(flag: str, source: str) -> str:
        patterns = (
            rf"(--{flag}\s+)(?P<q>')(?P<body>(?:\\'|[^'])*)(?P=q)",
            rf"(--{flag}\s+)(?P<q>\")(?P<body>(?:\\\"|[^\"])*)(?P=q)",
            rf"(--{flag}=)(?P<q>')(?P<body>(?:\\'|[^'])*)(?P=q)",
            rf"(--{flag}=)(?P<q>\")(?P<body>(?:\\\"|[^\"])*)(?P=q)",
        )

        def repl(match: re.Match) -> str:
            body = match.group("body") or ""
            if match.group("q") == '"':
                body = body.replace('\\"', '"').replace("\\\\", "\\")
            stripped = body.strip()
            if not stripped or stripped[0] not in "[{":
                return match.group(0)
            path = os.path.join(
                directory, f"{flag}_{uuid.uuid4().hex[:12]}.json"
            )
            try:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(stripped)
            except OSError:
                return match.group(0)
            # Windows 路径含空格时用双引号；posix 同样安全。
            return f'--{flag}_file "{path}"'

        out = source
        for pattern in patterns:
            out, count = re.subn(pattern, repl, out, count=1, flags=re.DOTALL)
            if count:
                break
        return out

    rewritten = text
    for flag in _MATERIALIZE_JSON_FLAGS:
        if re.search(rf"--{flag}(?:\s|=)", rewritten):
            rewritten = _rewrite(flag, rewritten)
    return rewritten


def missing_steps_file_refs(
    command: str, directory: str = ""
) -> list:
    """找出命令里指向不存在文件的 --steps_file（模型臆造文件名）。"""
    text = command or ""
    missing: list = []
    for m in re.finditer(
        r"""--steps_file(?:\s+|=)(?P<q>["']?)(?P<path>[^\s"']+)(?P=q)""",
        text,
    ):
        path = (m.group("path") or "").strip()
        if not path:
            continue
        candidates = [path]
        if directory and not os.path.isabs(path):
            candidates.append(os.path.join(directory, path))
        if not any(os.path.isfile(p) for p in candidates):
            missing.append(path)
    return missing


def steps_file_guard_error(command: str, directory: str = "") -> str:
    """假 steps_file 提前拦截：要求改用内联 --steps JSON。"""
    missing = missing_steps_file_refs(command, directory)
    if not missing:
        return ""
    names = ", ".join(missing[:4])
    return (
        "命令引用了不存在的 steps_file（"
        f"{names}）。禁止臆造文件名；请改用内联 "
        "--steps '[{\"step_number\":1,...}]'，"
        "由运行时自动落到真实 steps_file。"
    )


def merge_no_proxy(existing: str = "") -> str:
    """把内网段和内部域名并进 NO_PROXY，保留已有名单，不把名单收成 *。"""
    parts = [
        item.strip()
        for item in f"{existing or ''},{_DEFAULT_NO_PROXY}".split(",")
        if item.strip() and item.strip() != "*"
    ]
    seen: set[str] = set()
    merged: list[str] = []
    for item in parts:
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return ",".join(merged)


def detect_user_write_approval(message: Optional[str]) -> bool:
    """按用户原话判定本轮是否明确同意写入（≠ 同意执行用例）。"""
    text = (message or "").strip()
    if not text:
        return False
    if _NO_ASK_APPROVAL_RE.search(text):
        return True
    if _WRITE_REJECT_RE.search(text):
        return False
    # 裸「继续」= 续跑同一任务，不等于同意平台写入
    if _BARE_CONTINUE_RE.match(text):
        return False
    # 执行用例意图且未说写入/保存/创建：不算写入授权（防执行区越权）
    # 用关键字判定，避免与 classify→detect_user_write_approval 递归
    from orchestrator_integration.intent_router import (
        looks_like_testcase_execute_keywords,
    )
    from orchestrator_integration.skill_governance import (
        message_has_explicit_write_intent,
    )

    if looks_like_testcase_execute_keywords(text) and not message_has_explicit_write_intent(
        text
    ):
        return False
    if _EXPLICIT_WRITE_APPROVAL_RE.search(text):
        return True
    return len(text) <= _SHORT_APPROVAL_MAX_CHARS and bool(_SHORT_APPROVAL_RE.match(text))


def normalize_commands_arg(raw: str) -> list[dict[str, Any]]:
    """把 JSON 字符串形式的 commands 解析为列表；单个对象包装成单元素列表。"""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"commands 必须是列表（JSON 数组），解析失败: {exc}。"
            '正确示例: commands=[{"skill_name": "loca-stude", "command": "python ..."}]'
        ) from exc
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list) or not all(isinstance(c, dict) for c in data):
        raise ValueError("commands 必须是由 {skill_name, command} 对象组成的列表")
    return data


def _execute_skill_script_validation_error(exc: Exception) -> str:
    """参数校验失败必须记为失败，并给出明确原因。"""
    reason = str(exc or "").strip() or "工具参数不符合定义"
    return json.dumps(
        {
            "status": "failed",
            "error_code": "param_validation_failed",
            "error_kind": "param_validation_failed",
            "error": reason[:800],
            "message": f"工具参数校验失败：{reason[:400]}",
        },
        ensure_ascii=False,
    )


def _write_allowed(user_confirmed: bool, user_write_approved: Optional[bool]) -> bool:
    """user_write_approved 为 None 时（无用户原话可判定）沿用模型的 user_confirmed；
    否则只认服务端按用户原话的判定，模型无法自行放行。"""
    if user_write_approved is None:
        return bool(user_confirmed)
    return user_write_approved


def _platform_read_playbook_active() -> bool:
    """platform_read 剧本禁止顺手写入；应硬拒绝而非 needs_confirmation。"""
    try:
        from orchestrator_integration.telemetry_context import get_telemetry_context

        ctx = get_telemetry_context()
        commission = getattr(ctx, "commission", None)
        pb = str(getattr(commission, "playbook_id", "") or "").strip()
        if pb == "platform_read":
            return True
        task = getattr(ctx, "task", None)
        if task is not None:
            facts = dict(getattr(task, "facts", None) or {})
            if str(facts.get("playbook_id") or "").strip() == "platform_read":
                return True
            auth = dict(getattr(task, "auth_scope", None) or {})
            if str(auth.get("playbook_id") or "").strip() == "platform_read":
                return True
    except Exception:
        pass
    return False


def _reject_write_on_platform_read(*, count: int = 1) -> str:
    msg = (
        "本轮剧本为 platform_read（只读查询），禁止 add_testcase/写入类动作；"
        f"已跳过 {count} 条写入。请直接汇报已查询到的模块/用例结果；"
        "若用户明确要求落库，须新开写入意图后再确认。"
    )
    logger.info("[execute_skill_script] %s", msg)
    return json.dumps(
        {
            "status": "skipped",
            "error_code": "platform_read_write_forbidden",
            "message": msg,
            "skipped_writes": count,
        },
        ensure_ascii=False,
    )

_HTTP_URL_RE = re.compile(r"https?://[^\s\"'`<>]+", re.IGNORECASE)
_BROWSER_NAV_HINT_RE = re.compile(
    r"(?i)\b(goto|new_tab|page\.goto|navigate|chromium\.launch|wait_for_load|page_info)\b"
)
_BROWSER_SKILLS = frozenset(
    {"browser-use", "playwright-skill", "playwright-cli"}
)


# 浏览器自动化里的 add_cookies / add_to_cart / save_screenshot / create_context 等
# 会误命中 _MUTATING_FUNC_RE；这些是页面操作，不是平台/数据库写入，不得弹「确认写入」。
_BROWSER_CMD_RE = re.compile(
    r"(?:^|[\s/\"'`])(?:node\s+run\.js|npx\s+playwright|playwright-cli\b|"
    r"playwright-skill|browser-use)|"
    r"\bpage\.(?:goto|click|fill|type|setinputfiles|locator|evaluate)\b|"
    r"\[PERSISTENT_SESS|PERSISTENT_SESSION\b",
    re.IGNORECASE,
)


# 浏览器自由脚本中的平台写 / 不可逆下单支付：仍走写确认 HITL
# 注意：勿用裸 \bcheckout\b——会误伤 SPA 路由探测里的 '#/checkout'
_BROWSER_NEEDS_WRITE_CONFIRM_RE = re.compile(
    r"(?i)(?:--action\s+)?(?:add_testcase|update_testcase|edit_testcase|"
    r"delete_testcase|batch_delete_testcases|upload_screenshot|"
    r"add_screenshots|upload_screenshots|add_module|update_module|delete_module)\b|"
    r"\b(?:submit_order|placeOrder|confirmPay)\b|"
    r"(?<![#/\w.])checkout\s*\(|"
    r"[:=]\s*checkout\b|"
    r"/\s*pay\b"
)

# 裸 JS / 注释开头的 playwright 脚本：必须走持久会话，禁止落入 Windows cmd
_PLAYWRIGHT_RAW_JS_RE = re.compile(
    r"\s*(?:const |let |var |await |//|/\*|(?:async )?function |"
    r"page\.|context\.|helpers\.)"
)


def looks_like_playwright_raw_js(command: Optional[str]) -> bool:
    """裸 JS / // 注释脚本：不得当 Windows 批处理执行。"""
    return bool(_PLAYWRIGHT_RAW_JS_RE.match(command or ""))


def ensure_playwright_session_id(
    session_id: Optional[str],
    *,
    skill_name: Optional[str] = None,
    command: Optional[str] = None,
    chat_session_id: Optional[str] = None,
    user_id: Optional[Any] = None,
) -> Optional[str]:
    """playwright 裸 JS 缺 session_id 时自动补齐，避免落入 cmd.exe。"""
    sid = str(session_id or "").strip()
    if sid:
        return sid
    name = (skill_name or "").strip().lower()
    if name != "playwright-skill":
        return session_id
    text = command or ""
    if not (
        looks_like_playwright_raw_js(text)
        or "run.js" in text
        or extract_runjs_args(text) is not None
    ):
        return session_id
    try:
        from orchestrator_integration.telemetry_context import get_telemetry_context

        ctx = get_telemetry_context()
        auto = (
            f"task-{getattr(ctx, 'runtime_task_id', None) or chat_session_id or user_id or 'pw'}"
        )
    except Exception:
        auto = f"task-{chat_session_id or user_id or 'pw'}"
    logger.info(
        "[execute_skill_script] playwright 裸 JS 缺 session_id，自动补齐 session_id=%s",
        auto,
    )
    return auto


def is_mutating_skill_command(
    command: Optional[str], skill_name: Optional[str] = None
) -> bool:
    """判断 skill 命令是否会写入平台/数据库（用于确认门与串行策略）。

    浏览器 Skill 常规页面操作（登录/点击/加购）不算平台写入；
    但自由脚本夹带平台写 action 或不可逆下单/支付时仍要确认。
    """
    if not command or not str(command).strip():
        return False
    name = (skill_name or "").strip().lower()
    text = str(command)
    if name in _BROWSER_SKILLS or _BROWSER_CMD_RE.search(text):
        return bool(_BROWSER_NEEDS_WRITE_CONFIRM_RE.search(text))
    actions = [m.group("action") for m in _ACTION_RE.finditer(text)]
    if actions:
        return any(not _READONLY_ACTION_RE.match(a) for a in actions)
    # 无 --action：仅对 python 脚本里的写入入口判定，避免 JS 标识符误伤
    if not re.search(r"(?i)\.py\b", text):
        return False
    # 去掉引号串与 --key=value / --key value，避免字段名/路径误触
    scrubbed = re.sub(r"""['"][^'"]*['"]""", " ", text)
    scrubbed = re.sub(r"(?i)--[\w-]+(?:=|\s+)[^\s]+", " ", scrubbed)
    scrubbed = re.sub(r"/[\w./-]+", " ", scrubbed)
    scrubbed = re.sub(
        r"(?i)\b(?:update|create|edit)_(?:time|at|id|user|url|name|by|date)\b",
        " ",
        scrubbed,
    )
    return bool(_MUTATING_FUNC_RE.search(scrubbed))


def prefer_url_reader_instead(
    skill_name: Optional[str], command: Optional[str]
) -> Optional[str]:
    """静态网页/报告误用浏览器 Skill 时，返回改走 url-reader 的提示；否则 None。"""
    name = (skill_name or "").strip().lower()
    cmd = command or ""
    if name not in _BROWSER_SKILLS:
        return None
    # 本任务已有成功浏览器执行/已授权 playwright 时，勿再把主路径改道 url-reader
    try:
        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.telemetry_context import get_telemetry_context

        ctx = get_telemetry_context()
        task = None
        if getattr(ctx, "runtime_task_id", None):
            task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
        if task is not None:
            facts = dict(getattr(task, "facts", None) or {})
            if facts.get("playwright_succeeded") or facts.get("browser_ok"):
                return None
            auth = dict(getattr(task, "auth_scope", None) or {})
            granted = set(auth.get("granted_skills") or []) | set(
                auth.get("effective_allowlist") or []
            )
            if "playwright-skill" in granted and name == "playwright-skill":
                # 已授权浏览器：允许继续浏览器路径，不要推 url-reader
                urls = _HTTP_URL_RE.findall(cmd)
                is_html_report = any(
                    u.lower().endswith((".html", ".htm"))
                    or "agent-test" in u.lower()
                    for u in urls
                )
                if not is_html_report:
                    return None
    except Exception:
        pass

    urls = _HTTP_URL_RE.findall(cmd)
    sample_url = urls[0] if urls else "https://example.com/page.html"

    # browser-use 在本仓库几乎总被写成裸 API/heredoc：禁止执行。
    # 交互站/加购等应改 playwright-skill；切勿再推 url-reader（SPA 会空转）。
    if name == "browser-use":
        spa = bool(
            re.search(
                r"(?i)teambition\.com|dingtalk\.com|callie\.cc|bomiv\.com|"
                r"click|fill|login|cart|加购|下单|传图|购物车",
                cmd,
            )
        )
        if spa or not urls:
            return (
                "错误: browser-use 不接受 goto/new_tab/heredoc 这类裸命令。"
                "请改用 playwright-skill（持久会话）：\n"
                'node run.js "await page.goto(\''
                + sample_url
                + '\'); /* 再 click/fill/加购 */"\n'
                "禁止改调 url-reader 处理需要交互的页面。"
            )
        return (
            "错误: browser-use 不接受 goto/new_tab/heredoc 这类裸命令。"
            "静态网页/HTML 报告请用 url-reader：\n"
            f'python scripts/read_url.py "{sample_url}"\n'
            "需要点击/登录/填表/加购时请用 playwright-skill。"
        )

    # 登录态 / 交互 SPA：必须浏览器，禁止改道 url-reader
    if re.search(
        r"(?i)teambition\.com|dingtalk\.com|callie\.cc|bomiv\.com|"
        r"addCookies|TEAMBITION_|TB_ACCESS_TOKEN|"
        r"getPageText|getPageStructure|helpers\.",
        cmd,
    ):
        return None

    # playwright：明显只是打开 URL 读 HTML 报告 → 拦
    is_html_report = any(
        u.lower().endswith((".html", ".htm")) or "agent-test" in u.lower() for u in urls
    )
    has_interaction = bool(
        re.search(
            r"(?i)\b(click|fill|type|press|login|wait_for_selector|locator|get_by_)\b",
            cmd,
        )
    )
    # screenshot / waitForTimeout 不算「交互」——纯打开 HTML 报告仍应走 url-reader
    # Navigation is a necessary first step of browser execution. A URL alone
    # does not prove that the user's task is static document reading.
    if urls and is_html_report and not has_interaction:
        return (
            "错误: 读取静态网页/HTML 报告请使用 url-reader，不要用 playwright 打开：\n"
            f'python scripts/read_url.py "{sample_url}"\n'
            "playwright-skill 仅用于需要真实浏览器交互的场景。"
        )
    return None


def _enrich_discovery_structured_data(full_text: str) -> dict:
    """从完整工具 stdout 抽出 modules/cases/total，供台账与任务卡同源引用。

    模型侧仍看 compact 文本；入账必须用完整结构化字段，禁止把截断样本当总数。
    """
    raw = full_text if isinstance(full_text, str) else str(full_text or "")
    out: dict = {}
    if not raw.strip():
        return out
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return out

    def _as_module_rows(rows):
        return [
            r
            for r in rows
            if isinstance(r, dict)
            and (
                r.get("module_id") is not None
                or r.get("id") is not None
                or r.get("module_name")
                or r.get("name")
            )
        ]

    def _as_case_rows(rows):
        return [
            r
            for r in rows
            if isinstance(r, dict)
            and (r.get("case_id") is not None or r.get("testcase_id") is not None)
        ]

    if isinstance(data, list):
        mods = _as_module_rows(data)
        cases = _as_case_rows(data)
        if mods and not cases:
            out["modules"] = mods
            out["total"] = len(mods)
            out["module_count"] = len(mods)
        elif cases:
            out["cases"] = cases
            out["total"] = len(cases)
            out["case_count"] = len(cases)
        return out

    if not isinstance(data, dict):
        return out
    nested = data.get("data") if isinstance(data.get("data"), dict) else {}
    modules = data.get("modules")
    if modules is None:
        modules = nested.get("modules")
    cases = data.get("cases") or data.get("testcases")
    if cases is None:
        cases = nested.get("cases") or nested.get("testcases")
    total = data.get("total")
    if total is None:
        total = data.get("count")
    if total is None:
        total = data.get("total_count")
    if total is None and isinstance(nested, dict):
        total = nested.get("total") or nested.get("count") or nested.get("total_count")
    if isinstance(modules, list) and modules:
        out["modules"] = modules
        out["module_count"] = int(total) if total is not None else len(modules)
        out["total"] = int(total) if total is not None else len(modules)
    if isinstance(cases, list) and cases:
        out["cases"] = cases
        out["case_count"] = int(total) if total is not None else len(cases)
        if "total" not in out:
            out["total"] = int(total) if total is not None else len(cases)
    elif total is not None and "total" not in out:
        out["total"] = int(total)
    for k in ("case_id", "module_id", "project_id", "name", "steps", "expected_result"):
        if data.get(k) is not None and k not in out:
            out[k] = data.get(k)
    return out


_SESSION_SKILLS_READ: dict[str, set] = {}


def _skill_read_trailer(skill_name: str) -> str:
    extra = ""
    if skill_name == "playwright-skill":
        from orchestrator_integration.behavior_memory import PRODUCT_CENTER_PITFALLS

        extra = "\n" + PRODUCT_CENTER_PITFALLS
    return (
        "\n\n【已记录阅读】已在本轮前文加载过，请直接按前述内容执行。"
        "不要再调用 read_skill_content。"
        + extra
    )


def _skill_reread_hint(skill_name: str) -> str:
    if skill_name != "playwright-skill":
        return ""
    from orchestrator_integration.behavior_memory import PRODUCT_CENTER_PITFALLS

    return "\n" + PRODUCT_CENTER_PITFALLS


def _mark_skill_content_read(skill_name: str) -> bool:
    """本会话或本任务已读过则返回 True，并记下本次阅读。"""
    already = False
    try:
        from django.db import close_old_connections

        from orchestrator_integration.models import AgentTask
        from orchestrator_integration.telemetry_context import get_telemetry_context

        ctx = get_telemetry_context()
        keys = []
        if getattr(ctx, "session_id", ""):
            keys.append("s:" + str(ctx.session_id))
        if getattr(ctx, "runtime_task_id", None):
            keys.append("t:" + str(ctx.runtime_task_id))
        commission = getattr(ctx, "commission", None)
        if commission is not None and getattr(commission, "task_id", ""):
            keys.append("c:" + str(commission.task_id))
        already = any(skill_name in (_SESSION_SKILLS_READ.get(key) or ()) for key in keys)
        for key in keys:
            bucket = _SESSION_SKILLS_READ.setdefault(key, set())
            bucket.add(skill_name)
        if len(_SESSION_SKILLS_READ) > 200:
            _SESSION_SKILLS_READ.pop(next(iter(_SESSION_SKILLS_READ)))

        close_old_connections()
        task = None
        rid = getattr(ctx, "runtime_task_id", None)
        if rid:
            task = (
                AgentTask.objects.filter(pk=rid).first()
                or AgentTask.objects.filter(public_task_id=str(rid)).first()
            )
        if task is None:
            return already
        facts = dict(task.facts or {})
        seen = [
            str(item)
            for item in (facts.get("skills_content_read") or [])
            if item
        ]
        if skill_name in seen or already:
            return True
        seen.append(skill_name)
        facts["skills_content_read"] = seen[-12:]
        task.facts = facts
        task.save(update_fields=["facts", "updated_at"])
        return False
    except Exception as exc:
        logger.info("[read_skill_content] 已读标记失败，仍返回正文: %s", exc)
        return already


def _slim_discovery_index(rows: list, *, kind: str) -> list:
    """保留全量 id/name 索引，去掉 steps 等大字段，避免模型只看到 8 条样本。"""
    out: list = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        if kind == "modules":
            out.append(
                {
                    "module_id": r.get("module_id", r.get("id")),
                    "name": r.get("name") or r.get("module_name") or "",
                    "parent_id": r.get("parent_id"),
                }
            )
        else:
            out.append(
                {
                    "case_id": r.get("case_id", r.get("testcase_id")),
                    "name": r.get("name") or r.get("title") or "",
                    "module_id": r.get("module_id"),
                    "level": r.get("level"),
                }
            )
    return out


def compact_skill_tool_output(text: str, max_chars: int = 4000) -> str:
    """压缩过长 skill 输出，保留决策信息，避免撑爆上下文。"""
    raw = text if isinstance(text, str) else str(text or "")
    if not raw:
        return raw
    # 确认门与短结果原样返回
    if "needs_confirmation" in raw or len(raw) <= max_chars:
        return raw

    # 批量 JSON：优先保留 summary + 每条 result 截断
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and "summary" in data and "results" in data:
            trimmed_results = []
            for item in data.get("results") or []:
                if not isinstance(item, dict):
                    trimmed_results.append(item)
                    continue
                copy = dict(item)
                if isinstance(copy.get("result"), str) and len(copy["result"]) > 1200:
                    body = copy["result"]
                    copy["result"] = (
                        body[:700]
                        + f"\n…[已截断 {len(body) - 1000} 字符]…\n"
                        + body[-300:]
                    )
                trimmed_results.append(copy)
            data["results"] = trimmed_results
            data["_compacted"] = True
            return json.dumps(data, ensure_ascii=False, indent=2)
        # 模块/用例列表：全量精简索引 + 少量详情样本，禁止只留 8 条当全量
        if isinstance(data, list) and data:
            enriched = _enrich_discovery_structured_data(raw)
            if enriched.get("modules") or enriched.get("cases"):
                key = "modules" if enriched.get("modules") else "cases"
                rows = list(enriched.get(key) or [])
                detail_n = min(3, len(rows))
                payload = {
                    key: rows[:detail_n],
                    "index": _slim_discovery_index(rows, kind=key),
                    "total": int(enriched.get("total") or len(rows)),
                    "_compacted": True,
                    "_preview_count": detail_n,
                    "_full_count": len(rows),
                    "_index_count": len(rows),
                }
                if key == "modules":
                    payload["module_count"] = payload["total"]
                else:
                    payload["case_count"] = payload["total"]
                return json.dumps(payload, ensure_ascii=False, indent=2)
        if isinstance(data, dict) and (
            data.get("modules")
            or data.get("cases")
            or data.get("testcases")
            or data.get("total") is not None
        ):
            enriched = _enrich_discovery_structured_data(raw)
            payload = dict(enriched)
            if isinstance(payload.get("modules"), list):
                rows = list(payload["modules"])
                payload["index"] = _slim_discovery_index(rows, kind="modules")
                payload["modules"] = rows[:3]
                payload["_preview_count"] = min(3, len(rows))
                payload["_full_count"] = len(rows)
                payload["_index_count"] = len(rows)
            if isinstance(payload.get("cases"), list):
                rows = list(payload["cases"])
                payload["index"] = _slim_discovery_index(rows, kind="cases")
                payload["cases"] = rows[:3]
                payload["_preview_count"] = min(3, len(rows))
                payload["_full_count"] = len(rows)
                payload["_index_count"] = len(rows)
            payload["_compacted"] = True
            return json.dumps(payload, ensure_ascii=False, indent=2)
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    head = max_chars - 500
    if head < 1200:
        head = 1200
    return (
        raw[:head]
        + f"\n\n…[skill 输出过长，已截断 {len(raw) - head - 300} 字符，完整日志见服务端]…\n\n"
        + raw[-300:]
    )


def _status_from_tool_text(text: str) -> tuple[Optional[str], dict]:
    """若工具输出已是结构化 ToolResult JSON，直接取 status，避免二次误分类。"""
    raw = (text or "").strip()
    if not raw.startswith("{"):
        return None, {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None, {}
    if not isinstance(data, dict):
        return None, {}
    status = str(data.get("status") or "").strip().lower()
    if not status:
        return None, {}
    return status, data


def _needs_write_confirmation_payload(
    *,
    skill_name: Optional[str],
    command: Optional[str],
    pending_commands: Optional[list] = None,
    executed_readonly: Optional[list] = None,
    session_id: Optional[str] = None,
) -> str:
    """返回需用户确认的结构化提示；可附带已放行的只读/执行结果。"""
    message = (
        "检测到平台/数据库写入操作，用户本轮消息没有明确同意写入，已拒绝执行写入。"
        "本轮内模型自行带 user_confirmed=true 重试无效；必须等用户点界面「确认写入」。"
        "请勿要求用户打字确认。请立即停止调用写入命令，用一两句话列出将要写入的内容与影响后结束本轮；"
        "用户点「确认写入」后由服务端 resume 并精确执行原动作一次。"
    )
    if executed_readonly:
        message = (
            "只读/执行类命令已先执行；写入类命令仍需用户确认，本轮未执行写入。"
            "界面已弹出「确认写入」按钮，请勿要求用户打字。"
            "请汇报已执行结果并简述待写入内容后结束本轮。"
        )
    draft_mode = False
    try:
        from orchestrator_integration.telemetry_context import get_telemetry_context

        draft_mode = bool(get_telemetry_context().draft_writes)
    except Exception:
        draft_mode = False
    if draft_mode:
        message = (
            "【草稿态】写入未落库，仅生成待确认变更草稿。"
            + message
        )
    pending_body: dict = {
        "skill_name": skill_name,
        "command": command,
        "commands": pending_commands,
    }
    if session_id:
        pending_body["session_id"] = str(session_id)
    cmd_n = (
        len(pending_commands)
        if isinstance(pending_commands, list)
        else (1 if (skill_name and command) else 0)
    )
    from orchestrator_integration.write_confirmation import stash_pending_commands

    pending_ref = stash_pending_commands(pending_body)
    preview_cmds = []
    if isinstance(pending_commands, list):
        for item in pending_commands[:3]:
            if not isinstance(item, dict):
                continue
            cmd = str(item.get("command") or "")
            preview_cmds.append(
                {
                    "skill_name": item.get("skill_name"),
                    "command": (cmd[:160] + "…") if len(cmd) > 160 else cmd,
                }
            )
    elif command:
        cmd = str(command)
        preview_cmds.append(
            {
                "skill_name": skill_name,
                "command": (cmd[:160] + "…") if len(cmd) > 160 else cmd,
            }
        )
    logger.info(
        "[execute_skill_script] needs_confirmation pending_count=%s draft=%s ref=%s",
        cmd_n,
        draft_mode,
        pending_ref[:8],
    )
    # 模型侧不回传完整 commands（避免截断/撑爆）；interrupt 经 pending_ref 取回
    payload = {
        "status": "needs_confirmation",
        "mode": "draft" if draft_mode else "confirm",
        "message": message,
        "pending_ref": pending_ref,
        "pending_count": cmd_n,
        "pending_preview": preview_cmds,
        "pending": {"pending_ref": pending_ref, "skill_name": skill_name},
        "executed_readonly": executed_readonly or [],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _sanitize_runtime_path_segment(value: Optional[str], default: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return default

    sanitized = raw.replace("..", "_")
    for separator in filter(None, {os.sep, os.altsep}):
        sanitized = sanitized.replace(separator, "_")

    sanitized = sanitized.strip(" .")
    return sanitized or default


def _build_skill_screenshots_dir(
    project_id: Optional[int] = None,
    case_dir_key: Optional[str] = None,
) -> str:
    project_segment = str(project_id if project_id is not None else 0)
    case_segment = _sanitize_runtime_path_segment(case_dir_key, "_default")
    return os.path.abspath(
        os.path.join(
            settings.MEDIA_ROOT,
            "skill_runtime",
            "screenshots",
            project_segment,
            case_segment,
        )
    )


# 截图/产物目录空闲超过该时长（秒）才允许清理，避免 chat_session_id 变化时误删正在使用的截图
_SKILL_DIR_STALE_SECONDS = 5 * 60 * 60


def _dir_latest_mtime(path: str) -> float:
    """目录树内最新文件 mtime；无文件返回 0（目录结构变更不算活跃写入）。"""
    latest = 0.0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                mtime = os.path.getmtime(os.path.join(root, name))
            except OSError:
                continue
            if mtime > latest:
                latest = mtime
    return latest


def _prepare_skill_screenshots_dir(
    project_id: Optional[int] = None,
    case_dir_key: Optional[str] = None,
) -> str:
    screenshots_dir = _build_skill_screenshots_dir(project_id, case_dir_key)
    if not case_dir_key:
        os.makedirs(screenshots_dir, exist_ok=True)
        return screenshots_dir

    should_clear = False
    if os.path.exists(screenshots_dir):
        latest = _dir_latest_mtime(screenshots_dir)
        if latest and time.time() - latest > _SKILL_DIR_STALE_SECONDS:
            should_clear = True

    if should_clear:
        shutil.rmtree(screenshots_dir, ignore_errors=True)
        logger.info(f"[execute_skill_script] 清空旧截图目录: {screenshots_dir}")

    os.makedirs(screenshots_dir, exist_ok=True)
    return screenshots_dir


def _build_skill_artifacts_dir(
    project_id: Optional[int] = None,
    case_dir_key: Optional[str] = None,
) -> str:
    project_segment = str(project_id if project_id is not None else 0)
    case_segment = _sanitize_runtime_path_segment(case_dir_key, "_default")
    return os.path.abspath(
        os.path.join(
            settings.MEDIA_ROOT,
            "skill_runtime",
            "artifacts",
            project_segment,
            case_segment,
        )
    )


def _prepare_skill_artifacts_dir(
    project_id: Optional[int] = None,
    case_dir_key: Optional[str] = None,
) -> str:
    artifacts_dir = _build_skill_artifacts_dir(project_id, case_dir_key)
    if not case_dir_key:
        os.makedirs(artifacts_dir, exist_ok=True)
        return artifacts_dir

    should_clear = False
    if os.path.exists(artifacts_dir):
        latest = _dir_latest_mtime(artifacts_dir)
        if latest and time.time() - latest > _SKILL_DIR_STALE_SECONDS:
            should_clear = True

    if should_clear:
        shutil.rmtree(artifacts_dir, ignore_errors=True)
        logger.info(f"[execute_skill_script] 清空旧产物目录: {artifacts_dir}")

    os.makedirs(artifacts_dir, exist_ok=True)
    return artifacts_dir


def _is_allowed_artifact_file(file_path: str) -> bool:
    if not file_path or not os.path.isfile(file_path) or os.path.islink(file_path):
        return False
    suffix = os.path.splitext(file_path)[1].lower()
    if suffix not in _ARTIFACT_EXTENSIONS:
        return False
    if os.path.basename(file_path).startswith("."):
        return False
    try:
        return os.path.getsize(file_path) <= _MAX_ARTIFACT_SIZE_BYTES
    except OSError:
        return False


def _snapshot_artifact_files(root_dir: str) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    if not root_dir or not os.path.isdir(root_dir):
        return snapshot

    for current_root, dirs, files in os.walk(root_dir):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "node_modules")]
        for name in files:
            full_path = os.path.join(current_root, name)
            if not _is_allowed_artifact_file(full_path):
                continue
            rel_path = os.path.relpath(full_path, root_dir).replace(os.sep, "/")
            snapshot[rel_path] = full_path
    return snapshot


def _path_to_media_url(file_path: str) -> Optional[str]:
    try:
        media_root = os.path.abspath(settings.MEDIA_ROOT)
        candidate = os.path.abspath(file_path)
        if os.path.commonpath([media_root, candidate]) != media_root:
            return None
        relative_path = os.path.relpath(candidate, media_root).replace(os.sep, "/")
        return f"{settings.MEDIA_URL.rstrip('/')}/{relative_path}"
    except Exception:
        return None


def _build_artifact_payload(file_path: str) -> Optional[dict[str, object]]:
    media_url = _path_to_media_url(file_path)
    if not media_url:
        return None

    mime_type, _ = mimetypes.guess_type(file_path)
    if file_path.lower().endswith(".drawio"):
        mime_type = mime_type or "application/vnd.jgraph.mxfile"

    payload: dict[str, object] = {
        "type": "file",
        "name": os.path.basename(file_path),
        "url": media_url,
        "path": os.path.relpath(file_path, settings.MEDIA_ROOT).replace(os.sep, "/"),
        "mime_type": mime_type or "application/octet-stream",
    }
    try:
        payload["size"] = os.path.getsize(file_path)
    except OSError:
        pass
    return payload


def _extract_artifact_candidates(text: str) -> list[str]:
    if not text:
        return []

    seen: set[str] = set()
    candidates: list[str] = []
    strip_chars = " \t\r\n()[]{}<>,;:：。，“”‘’"

    for pattern in (_QUOTED_ARTIFACT_TOKEN_RE, _ARTIFACT_TOKEN_RE):
        for match in pattern.finditer(text):
            candidate = (match.group("path") or "").strip(strip_chars)
            if "：" in candidate:
                candidate = candidate.split("：")[-1].strip(strip_chars)
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            candidates.append(candidate)

    return candidates


def _find_named_file(root_dir: str, candidate: str) -> Optional[str]:
    if not root_dir or not os.path.isdir(root_dir):
        return None

    normalized_candidate = candidate.replace("\\", os.sep)
    joined_path = os.path.join(root_dir, normalized_candidate.lstrip("./"))
    if _is_allowed_artifact_file(joined_path):
        return joined_path

    basename = os.path.basename(normalized_candidate)
    if not basename or "://" in candidate:
        return None

    started = time.monotonic()
    for current_root, dirs, files in os.walk(root_dir):
        if time.monotonic() - started > 3:
            logger.info(
                "[artifact] walk capped after 3s root=%s name=%s",
                root_dir,
                basename,
            )
            return None
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "node_modules")]
        if basename in files:
            full_path = os.path.join(current_root, basename)
            if _is_allowed_artifact_file(full_path):
                return full_path
    return None


def _collect_skill_artifacts(
    output_text: str,
    *,
    skill_dir: str,
    artifacts_dir: str,
    artifacts_before: dict[str, str],
    screenshots_dir: str = "",
    screenshots_before: Optional[dict[str, str]] = None,
) -> list[dict[str, object]]:
    collected: list[dict[str, object]] = []
    seen_urls: set[str] = set()

    def add_file(file_path: Optional[str]) -> None:
        if not file_path or not _is_allowed_artifact_file(file_path):
            return
        payload = _build_artifact_payload(file_path)
        if not payload:
            return
        media_url = str(payload.get("url") or "")
        if not media_url or media_url in seen_urls:
            return
        seen_urls.add(media_url)
        collected.append(payload)

    # 截图目录与产物目录分离：两边新文件都要收进前端附件，否则只剩 tool-*.txt
    for root_dir, before in (
        (artifacts_dir, artifacts_before or {}),
        (screenshots_dir, screenshots_before or {}),
    ):
        if not root_dir:
            continue
        after = _snapshot_artifact_files(root_dir)
        for rel_path, full_path in after.items():
            if rel_path not in before:
                add_file(full_path)

    for candidate in _extract_artifact_candidates(output_text):
        lowered = candidate.lower()
        if lowered.startswith(("http://", "https://", "//")) or "://" in candidate:
            continue
        if candidate.startswith("/media/"):
            continue
        if os.path.isabs(candidate):
            add_file(candidate)
            continue
        add_file(_find_named_file(artifacts_dir, candidate))
        add_file(_find_named_file(screenshots_dir, candidate))
        add_file(_find_named_file(skill_dir, candidate))

    return collected


_ARG_CORRECTED_ONCE: set[tuple[str, str]] = set()


def _playwright_needs_batch_hint(command: str) -> bool:
    """小步脚本或固定等待时提醒合并成带断言的一段。"""
    text = command or ""
    if "ASSERT_OK" in text or "验收通过" in text:
        return False
    # 已带显式 ASSERTIONS：业务可判定，勿再催「合并小步/继续探因」
    if re.search(
        r"\bASSERTIONS\b|console\.log\(\s*['\"]ASSERTIONS|"
        r"['\"]assertions['\"]\s*:|assertions\s*=",
        text,
        re.I,
    ):
        return False
    if "waitForTimeout" in text or "pages().find" in text or "pages().filter" in text:
        return True
    ops = len(re.findall(r"\.(?:click|fill|goto|reload)\(", text))
    return ops < 3


def _defect_assertion_deliver_notice(audit: dict) -> str:
    """显式失败断言已构成产品/环境缺口证据时，催交付而非继续扩探。"""
    failed = [
        row
        for row in (audit or {}).get("assertions") or []
        if isinstance(row, dict) and row.get("passed") is False
        and (row.get("expected") not in (None, "") or row.get("actual") not in (None, ""))
    ]
    if not failed:
        return ""
    names = [
        str(row.get("name") or "").strip()
        for row in failed[:6]
        if str(row.get("name") or "").strip()
    ]
    name_bit = "、".join(names) if names else "（未命名断言）"
    return (
        f"业务断言已失败（{name_bit}）且含实测 expected/actual，"
        "这是产品/环境缺口证据，不是脚本没跑完。"
        "记录本条失败和截图/接口证据，然后执行下一条用例；"
        "模块还有未跑用例时不要 report_task_blocked，也不要把整张任务停成 assertion_failed。"
        "禁止继续扩探无关接口，禁止把「缺译复现」写成 passed=true 的反向断言，"
        "也勿再 assert_task_postcondition 期望成功。"
    )


_BLANK_PREVIEW_BODY_RE = re.compile(
    r"(?i)(?:STD_TXT|BODY_TXT|PREVIEW_TXT|PAGE_TXT)\s+[\"']{2}"
    r"|(?:STD_BTNS|PREVIEW_BTNS|PAGE_BTNS)\s+\[\s*\]"
    r"|(?:innerText|bodyText)\s*[:=]\s*[\"']{2}"
)
_GOODS_PREVIEW_HINT_RE = re.compile(
    r"(?i)goods-preview|pageType=std_goods|pageType=goods|商品预览"
)


def _blank_preview_deliver_notice(audit: dict, *, command: str = "") -> str:
    """预览页已打开但正文/按钮为空：视为产品缺口证据，催交付勿再终验成功。"""
    stdout = str((audit or {}).get("stdout_excerpt") or "")
    cmd = command or ""
    blob = f"{cmd}\n{stdout}"
    if not _BLANK_PREVIEW_BODY_RE.search(stdout):
        return ""
    if not (
        _GOODS_PREVIEW_HINT_RE.search(blob)
        or "goods-preview" in stdout
        or "std_goods" in stdout
    ):
        # 无预览上下文时，仅当截图像素极小也算空页旁证
        tiny = any(
            isinstance(row, dict)
            and row.get("exists")
            and isinstance(row.get("bytes"), int)
            and 0 < int(row.get("bytes") or 0) < 8000
            for row in (audit or {}).get("screenshots") or []
        )
        if not tiny:
            return ""
    return (
        "商品预览页已打开但正文/按钮为空（空页证据），"
        "这是产品/环境缺口，不是还缺脚本步骤。"
        "请立即交付：带上截图路径与 URL，"
        "调用 report_task_blocked 写入 blocker=blank_preview_empty；"
        "禁止再 knowledge_search 猜站点域名，"
        "也勿再 assert_task_postcondition 期望成功。"
    )


_BUILTIN_TOOL_NAMES = frozenset({
    "knowledge_search",
    "execute_skill_script",
    "read_skill_content",
    "request_tool_expansion",
    "assert_task_postcondition",
    "report_task_blocked",
    "request_skill_authorization",
    "request_executor_heal",
})


def explain_builtin_not_skill(skill_name: str, available: list | None = None) -> str:
    """内置工具名被当成 Skill 时，只返回纠偏，不进入授权阻塞。"""
    name = (skill_name or "").strip()
    if name not in _BUILTIN_TOOL_NAMES:
        return ""
    listed = ", ".join(str(item) for item in (available or []) if item)
    listed = listed or "（当前未列出，请使用已挂载的 loca-stude / api-automation / ui-automation / playwright-skill）"
    return (
        f"错误: {name} 是内置工具名，不是 Skill。"
        f"可用 Skill: {listed}。"
        "查资料请直接调用 knowledge_search；没有知识库时改用 loca-stude、api-automation 或 ui-automation。"
        "不要把内置工具名传给 read_skill_content，也不要因此申请扩权或停止任务。"
    )


def _extract_element_verify_outcome(result_output: str) -> Optional[dict]:
    """从 ui-automation 工具输出里提取 element_verify_outcome。"""
    text = (result_output or "").strip()
    if not text or "element_verify_outcome" not in text:
        return None
    candidates: list[str] = []
    # 整段 JSON
    if text.startswith("{") or text.startswith("["):
        candidates.append(text)
    # 常见：前缀日志 + JSON 对象
    for marker in ("{",):
        idx = text.find(marker)
        if idx >= 0:
            candidates.append(text[idx:])
    for blob in candidates:
        try:
            parsed = json.loads(blob)
        except Exception:
            # 截断时尝试最后一个完整对象
            try:
                end = blob.rfind("}")
                if end > 0:
                    parsed = json.loads(blob[: end + 1])
                else:
                    continue
            except Exception:
                continue
        if isinstance(parsed, dict):
            outcome = parsed.get("element_verify_outcome")
            if isinstance(outcome, dict):
                return outcome
            data = parsed.get("data")
            if isinstance(data, dict) and isinstance(
                data.get("element_verify_outcome"), dict
            ):
                return data.get("element_verify_outcome")
    return None


def _finalize_skill_result(
    result_output: str,
    *,
    skill_dir: str,
    artifacts_dir: str,
    artifacts_before: dict[str, str],
    screenshots_dir: str = "",
    screenshots_before: Optional[dict[str, str]] = None,
    exit_code: Optional[int] = None,
    skill_name: str = "",
    command: str = "",
    duration_ms: float = 0.0,
    structured: bool = True,
) -> str:
    _started_at = time.perf_counter()
    _span_t = _started_at
    _spans: dict[str, int] = {}

    def _span(name: str) -> None:
        nonlocal _span_t
        now = time.perf_counter()
        span_ms = int((now - _span_t) * 1000)
        _spans[name] = span_ms
        logger.info(
            "[execute_skill_script] SKILL_FINALIZE_DETAIL span=%s span_ms=%d total_ms=%d skill=%s",
            name,
            span_ms,
            int((now - _started_at) * 1000),
            skill_name,
        )
        _span_t = now

    def _log_spans(where: str) -> None:
        logger.info(
            "[execute_skill_script] SKILL_FINALIZE_SPAN where=%s skill=%s %s",
            where,
            skill_name,
            " ".join(f"{key}={value}" for key, value in _spans.items()) or "-",
        )

    artifacts = _collect_skill_artifacts(
        result_output,
        skill_dir=skill_dir,
        artifacts_dir=artifacts_dir,
        artifacts_before=artifacts_before,
        screenshots_dir=screenshots_dir,
        screenshots_before=screenshots_before,
    )
    _span("collect_artifacts")
    _cap = 4000
    if skill_name == "playwright-skill" or "## Page:" in (result_output or ""):
        _cap = 1800
    compact = compact_skill_tool_output(result_output, max_chars=_cap)
    _span("compact")

    # FR01：结构化 ToolResult（保留 artifacts 给前端下载）
    if structured:
        try:
            from orchestrator_integration.tool_result import classify_skill_output

            tr = classify_skill_output(
                text=result_output,
                exit_code=exit_code,
                duration_ms=duration_ms,
                skill_name=skill_name,
                command=command or "",
            )
            _span("classify")
            from orchestrator_integration.failure_logging import (
                execution_is_unresolved,
            )

            if execution_is_unresolved(result_output):
                tr.status = "unknown"
                tr.error_code = "timeout_unknown"
                tr.retryable = False
                tr.summary = (
                    "结果未知：等待新页面或页面加载超过时限，或浏览器进程已结束。"
                    "先核对当前 URL 是否已经打开目标页，再决定恢复，不要盲目重做。"
                )
            # 脚本/工具失败：打出具体错误与代码邻域（SyntaxError 行号等）
            try:
                _failed = (
                    str(getattr(tr, "status", "") or "").lower()
                    in {"failed", "error", "blocked"}
                    or (
                        exit_code is not None
                        and int(exit_code) != 0
                    )
                    or str(getattr(tr, "error_code", "") or "")
                    in {
                        "browser_script_error",
                        "nonzero_exit",
                        "timeout",
                    }
                )
                if _failed:
                    from orchestrator_integration.failure_logging import (
                        log_failure_detail,
                    )
                    from orchestrator_integration.telemetry_context import (
                        get_telemetry_context as _gtc_fd,
                    )

                    _ctx_fd = _gtc_fd()
                    _exec = {}
                    if isinstance(getattr(tr, "data", None), dict):
                        _exec = dict(
                            (tr.data or {}).get("runtime_execution") or {}
                        )
                    _err_blob = "\n".join(
                        [
                            str(getattr(tr, "summary", "") or ""),
                            str(_exec.get("error") or ""),
                            str(result_output or "")[:4000],
                        ]
                    )
                    log_failure_detail(
                        kind=str(
                            getattr(tr, "error_code", None)
                            or _exec.get("status")
                            or "skill_script_failed"
                        ),
                        tool="execute_skill_script",
                        skill=skill_name or "",
                        task_id=str(
                            getattr(_ctx_fd, "runtime_task_id", "") or ""
                        ),
                        stage=str(
                            getattr(_ctx_fd, "current_stage", "") or ""
                        ),
                        reasons=[
                            str(getattr(tr, "summary", "") or "")[:300],
                            str(_exec.get("error") or "")[:300],
                        ],
                        command=command or "",
                        output=_err_blob,
                        extra={
                            "exit_code": exit_code,
                            "operation_id": getattr(tr, "operation_id", "") or "",
                        },
                    )
            except Exception:
                pass
            # 台账用完整结构化结果；raw_text 仅给模型看 compact
            try:
                enriched = _enrich_discovery_structured_data(result_output)
                if enriched:
                    tr.data = dict(tr.data or {})
                    for k, v in enriched.items():
                        if v is not None and (
                            k not in tr.data
                            or tr.data.get(k) in (None, "", [], {})
                        ):
                            tr.data[k] = v
            except Exception:
                pass
            tr.data["raw_text"] = compact
            for screenshot in (tr.data.get("browser_observation") or {}).get("screenshots", []):
                payload = _build_artifact_payload(screenshot)
                if payload and not any(a.get("url") == payload.get("url") for a in artifacts):
                    artifacts.append(payload)
            if len(result_output) > 4000:
                os.makedirs(artifacts_dir, exist_ok=True)
                full_log = os.path.join(artifacts_dir, f"tool-{tr.operation_id}.txt")
                with open(full_log, "w", encoding="utf-8") as stream:
                    stream.write(result_output)
                tr.output_ref = _path_to_media_url(full_log) or full_log
                payload = _build_artifact_payload(full_log)
                if payload:
                    artifacts.append(payload)
            if artifacts:
                tr.data = dict(tr.data or {})
                tr.data["artifacts"] = artifacts
                tr.evidence = dict(tr.evidence or {})
                tr.evidence["artifact_count"] = len(artifacts)
            # 记录到任务立项，供运行时验收；并落库 AgentStep
            try:
                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context,
                )

                ctx = get_telemetry_context()
                commission = ctx.commission
                # commission / AgentStep 等到 runtime_notices 拼完再落，避免纠偏提示丢失
                # 中间件路径会设 active_tool_call_id 并由 finish_call 记 AgentStep；
                # 无论是否已有 call_id，都必须把发现结果写入检查点证据（此前因此漏账）。
                if ctx.runtime_task_id:
                    try:
                        from django.db import close_old_connections, connection

                        close_old_connections()
                        logger.info(
                            "[execute_skill_script] db_ready_before_ledger "
                            "usable=%s vendor=%s",
                            connection.is_usable(),
                            connection.vendor,
                        )
                    except Exception as _db_ready_err:
                        logger.info(
                            "[execute_skill_script] db_ready_before_ledger failed: %s",
                            _db_ready_err,
                        )
                    _span("db_ready")
                    try:
                        from orchestrator_integration.agent_runtime import (
                            record_step_result,
                        )
                        from orchestrator_integration.models import AgentTask
                        from orchestrator_integration.task_orchestrator.node_runtime import (
                            extract_execution_ids,
                            merge_ids_into_facts,
                        )

                        task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
                        _span("ledger_task_load")
                        if task is not None:
                            step_summary = tr.summary or (
                                compact[:500]
                                if isinstance(compact, str)
                                else str(compact)[:500]
                            )
                            # 避免与 RuntimeProgressMiddleware.finish_call 双重写 AgentStep
                            # record_step_result 延后到 notices 组装后再写
                            setattr(tr, "_pending_step_record", {
                                "task_pk": task.pk,
                                "summary": step_summary,
                                "stage_id": ctx.current_stage or "",
                            })
                            # 绑定本次 execution_id/record_id 到 facts（禁止后续串用最新记录）
                            # 发现入账必须用完整 stdout；compact 仅作模型预览
                            absorb_blob = result_output or (
                                compact if isinstance(compact, str) else str(compact)
                            )
                            # 若已抽出 modules/cases，优先用结构化 JSON 入账，避免散文截断
                            try:
                                structured_for_absorb = {
                                    k: (tr.data or {}).get(k)
                                    for k in (
                                        "modules",
                                        "cases",
                                        "total",
                                        "module_count",
                                        "case_count",
                                        "case_id",
                                        "module_id",
                                        "project_id",
                                        "steps",
                                        "expected_result",
                                        "name",
                                    )
                                    if (tr.data or {}).get(k) is not None
                                }
                                if structured_for_absorb.get("modules") or structured_for_absorb.get(
                                    "cases"
                                ):
                                    absorb_blob = json.dumps(
                                        structured_for_absorb, ensure_ascii=False
                                    )
                            except Exception:
                                pass
                            ids = extract_execution_ids(absorb_blob)
                            facts = dict(task.facts or {})
                            note = ""
                            if ids:
                                facts, note = merge_ids_into_facts(
                                    facts,
                                    ids,
                                    skill_name=skill_name or "",
                                    tool_succeeded=tr.status
                                    in {"succeeded", "success", "ok"},
                                )
                                # 跨工具对象 ID 原样核对
                                try:
                                    from orchestrator_integration.task_orchestrator.gates import (
                                        assert_cross_tool_object_ids,
                                    )

                                    cross_err = assert_cross_tool_object_ids(
                                        dict(task.facts or {}), absorb_blob
                                    )
                                    if cross_err:
                                        note = (note + "；" if note else "") + cross_err
                                        setattr(tr, "_cross_tool_error", cross_err)
                                except Exception:
                                    pass
                            # 发现结果入账：模块/用例/URL/截图 → facts.discovery_evidence
                            # （即使 extract 为空也要吸收；工具成功 ≠ 检查点通过）
                            try:
                                from orchestrator_integration.execute_flow_guard import (
                                    absorb_discovery_into_facts,
                                )

                                if isinstance(facts, dict) and not facts.get("goal"):
                                    facts["goal"] = str(
                                        getattr(task, "goal", "") or ""
                                    )
                                if isinstance(facts, dict):
                                    facts.pop("detail_read_limit", None)
                                facts = absorb_discovery_into_facts(
                                    facts,
                                    absorb_blob,
                                    skill_name=skill_name or "",
                                    command=command or "",
                                    stage_id=ctx.current_stage or "",
                                    tool_succeeded=tr.status
                                    in {"succeeded", "success", "ok"},
                                    operation_id=str(
                                        getattr(tr, "operation_id", "") or ""
                                    ),
                                )
                                from orchestrator_integration.execute_flow_guard import (
                                    absorb_execution_history,
                                )

                                facts = absorb_execution_history(
                                    facts,
                                    absorb_blob,
                                    command=command or "",
                                    operation_id=str(
                                        getattr(tr, "operation_id", "") or ""
                                    ),
                                    tool_succeeded=tr.status
                                    in {"succeeded", "success", "ok"},
                                )
                                try:
                                    from orchestrator_integration.execute_step_ledger import (
                                        absorb_command_into_ledger,
                                    )

                                    _page_url = ""
                                    _sum = str(getattr(tr, "summary", "") or "")
                                    try:
                                        _obs = (
                                            (tr.data or {}).get("browser_observation")
                                            if isinstance(getattr(tr, "data", None), dict)
                                            else None
                                        )
                                        if isinstance(_obs, dict):
                                            _page_url = str(
                                                _obs.get("page_url")
                                                or _obs.get("url")
                                                or ""
                                            )
                                    except Exception:
                                        _page_url = ""
                                    facts = absorb_command_into_ledger(
                                        facts,
                                        command=command or "",
                                        skill_name=skill_name or "",
                                        tool_succeeded=tr.status
                                        in {"succeeded", "success", "ok"},
                                        page_url=_page_url,
                                        summary=_sum,
                                    )
                                except Exception:
                                    pass
                            except Exception:
                                pass
                            # 列表/详情归属冲突 → 保留原文并记入 note，后续阻塞核验
                            conflict = (
                                facts.get("data_conflict")
                                if isinstance(facts, dict)
                                else None
                            )
                            if (
                                isinstance(conflict, dict)
                                and conflict
                                and not conflict.get("skip_case")
                            ):
                                bits = list(conflict.get("conflicts") or [])[:2]
                                cnote = "data_conflict：" + (
                                    "；".join(bits)
                                    if bits
                                    else "列表与详情归属不一致"
                                )
                                note = (note + "；" if note else "") + cnote
                                setattr(tr, "_cross_tool_error", cnote)
                            skip = (
                                facts.get("last_case_skip")
                                if isinstance(facts, dict)
                                else None
                            )
                            deferred_note = (
                                facts.pop("captcha_deferred_notice", None)
                                if isinstance(facts, dict)
                                else None
                            )
                            if deferred_note:
                                note = (note + "；" if note else "") + str(deferred_note)
                            if isinstance(skip, dict) and skip.get("case_id") is not None:
                                snote = (
                                    f"跳过 case_id={skip.get('case_id')}"
                                    f"（{skip.get('summary') or '归属不一致'}），"
                                    "不终止任务，继续同模块其他用例"
                                )
                                note = (note + "；" if note else "") + snote
                                facts.pop("last_case_skip", None)
                            detail_lim = (
                                facts.get("detail_read_limit")
                                if isinstance(facts, dict)
                                else None
                            )
                            if isinstance(detail_lim, dict) and detail_lim:
                                dnote = (
                                    f"detail_read_limit：已达 "
                                    f"{detail_lim.get('limit') or 3} 条详情上限，"
                                    f"拒绝再读 case_id="
                                    f"{detail_lim.get('attempted_case_id')}"
                                )
                                note = (note + "；" if note else "") + dnote
                                setattr(tr, "_cross_tool_error", dnote)
                            _span("ledger_absorb")
                            if facts != dict(task.facts or {}) or note:
                                # SQLite 忙等会表现为「工具已返回却卡死」；短重试 + 超时告警
                                _save_t0 = time.perf_counter()
                                _saved = False
                                _save_err = None
                                for _save_attempt in range(4):
                                    try:
                                        from django.utils import timezone as _tz_facts
                                        from orchestrator_integration.agent_runtime import (
                                            ensure_sqlite_connection_for_write as _ens_sql,
                                        )

                                        _ens_sql()
                                        AgentTask.objects.filter(pk=task.pk).update(
                                            facts=facts,
                                            updated_at=_tz_facts.now(),
                                        )
                                        task.facts = facts
                                        _saved = True
                                        break
                                    except Exception as _se:
                                        _save_err = _se
                                        _msg = str(_se).lower()
                                        _locked = (
                                            "database is locked" in _msg
                                            or "database is busy" in _msg
                                            or "closed database" in _msg
                                        )
                                        if _locked and _save_attempt < 3:
                                            time.sleep(0.15 * (_save_attempt + 1))
                                            continue
                                        break
                                _save_ms = int((time.perf_counter() - _save_t0) * 1000)
                                if _save_ms >= 3000:
                                    logger.warning(
                                        "[execute_skill_script] facts persist slow "
                                        "ms=%s saved=%s err=%s skill=%s",
                                        _save_ms,
                                        _saved,
                                        (_save_err and str(_save_err)[:180]) or "-",
                                        skill_name,
                                    )
                                if not _saved and _save_err is not None:
                                    logger.warning(
                                        "[execute_skill_script] facts persist failed: %s",
                                        _save_err,
                                    )
                            _span("ledger_execution_facts")
                            if note:
                                tr.data = dict(tr.data or {})
                                tr.data["execution_note"] = note
                                # 附加到工具文本，避免模型把 succeeded 当 passed
                                #（classify 后再拼；见下方 return 路径）
                                setattr(tr, "_execution_note", note)
                            # 编排：工具返回后尝试推进节点并同轮扩权下一节点 Skill
                            # （先推进已核验子结果，再登记冲突阻塞，避免整批吞掉进度）
                            # 取消中 / 停键：禁止再 advance（曾出现 span_ms≈663s 锁库假死）
                            try:
                                from orchestrator_integration.task_orchestrator.flag import (
                                    STRATEGY_VERSION as _SV,
                                )
                                from orchestrator_integration.task_orchestrator.node_runtime import (
                                    advance_orchestrator_on_task,
                                    apply_remount_to_context,
                                )

                                task.refresh_from_db()
                                _st_now = str(getattr(task, "status", "") or "")
                                _stop_now = False
                                try:
                                    _sid_stop = str(
                                        getattr(
                                            getattr(task, "session", None),
                                            "session_id",
                                            "",
                                        )
                                        or ""
                                    )
                                    _stop_now = bool(_should_stop_execution(_sid_stop))
                                except Exception:
                                    _stop_now = _st_now == "cancelling"
                                if _st_now == "cancelling" or _stop_now:
                                    logger.info(
                                        "[execute_skill_script] skip orch advance "
                                        "status=%s stop=%s skill=%s",
                                        _st_now,
                                        _stop_now,
                                        skill_name,
                                    )
                                else:
                                    _facts = dict(task.facts or {})
                                    if (
                                        _facts.get("strategy_version") == _SV
                                        and isinstance(_facts.get("task_plan"), dict)
                                    ):
                                        _results = list(
                                            getattr(
                                                commission, "last_tool_results", None
                                            )
                                            or []
                                        ) or [absorb_blob]
                                        # 限幅：多路 KB 全文入 advance 会拖垮 SQLite 事务
                                        _results = [
                                            (
                                                r
                                                if not isinstance(r, str) or len(r) <= 8000
                                                else r[:8000] + "…[truncated]"
                                            )
                                            for r in _results[:12]
                                        ]
                                        from orchestrator_integration.agent_runtime import (
                                            ensure_sqlite_connection_for_write,
                                        )

                                        _adv_t0 = time.perf_counter()
                                        ensure_sqlite_connection_for_write()
                                        # 先落步骤，再推进计划。计划完成不得先写任务终态。
                                        pending_now = getattr(
                                            tr, "_pending_step_record", None
                                        )
                                        if (
                                            isinstance(pending_now, dict)
                                            and pending_now.get("task_pk")
                                            and not pending_now.get("recorded")
                                        ):
                                            try:
                                                recorded_step = record_step_result(
                                                    task,
                                                    tool_name=skill_name
                                                    or "execute_skill_script",
                                                    tool_input={
                                                        "command": (command or "")[
                                                            :500
                                                        ]
                                                    },
                                                    structured=tr.to_dict(),
                                                    summary=str(
                                                        pending_now.get("summary")
                                                        or ""
                                                    )[:500],
                                                    stage_id=str(
                                                        pending_now.get("stage_id")
                                                        or ""
                                                    ),
                                                )
                                                if recorded_step is not None:
                                                    pending_now["recorded"] = True
                                                    tr._pending_step_record = pending_now
                                            except Exception as early_step_err:
                                                logger.debug(
                                                    "pre-advance step record failed: %s",
                                                    early_step_err,
                                                )
                                        # 不再包长 atomic：advance 内部自行短写；
                                        # 外层 atomic 曾把库锁住数分钟
                                        orch = advance_orchestrator_on_task(
                                            task, tool_results=_results
                                        )
                                        _adv_ms = int(
                                            (time.perf_counter() - _adv_t0) * 1000
                                        )
                                        if _adv_ms >= 3000:
                                            logger.warning(
                                                "[execute_skill_script] orch advance "
                                                "slow ms=%s skill=%s",
                                                _adv_ms,
                                                skill_name,
                                            )
                                        if orch.get("remount_skills"):
                                            apply_remount_to_context(
                                                orch.get("remount_skills") or []
                                            )
                                        if orch.get("advanced"):
                                            setattr(tr, "_stage_advanced", orch)
                                            ctx.current_stage = (
                                                orch.get("current_stage")
                                                or ctx.current_stage
                                            )
                            except Exception as orch_adv_err:
                                # 不得静默跳过：阶段写入失败要暴露，禁止假装续跑
                                logger.warning(
                                    "orch mid-turn advance failed: %s",
                                    orch_adv_err,
                                    exc_info=True,
                                )
                                setattr(
                                    tr,
                                    "_orch_advance_failed",
                                    str(orch_adv_err)[:400],
                                )
                            _span("ledger_orchestrator_advance")
                            # 冲突 / 详情上限：保留已推进检查点，登记唯一阻塞
                            _block_payload = None
                            if (
                                isinstance(conflict, dict)
                                and conflict
                                and not conflict.get("skip_case")
                            ):
                                _block_payload = {
                                    "block": True,
                                    "blocker_code": "data_conflict",
                                    "wait_kind": "data_conflict",
                                    "message": note or "列表与详情归属不一致",
                                    "reasons": list(
                                        conflict.get("conflicts") or []
                                    )[:5]
                                    or [
                                        "用例详情 module_id/project_id "
                                        "与查询上下文不一致"
                                    ],
                                    "acceptance": {
                                        "ok": False,
                                        "root_cause": "data_conflict",
                                    },
                                }
                            elif isinstance(detail_lim, dict) and detail_lim:
                                _block_payload = {
                                    "block": True,
                                    "blocker_code": "detail_read_limit",
                                    "wait_kind": "detail_read_limit",
                                    "message": note or "用例详情读取已达上限",
                                    "reasons": [
                                        f"最多 {detail_lim.get('limit') or 3} 条详情；"
                                        f"已读 {detail_lim.get('already')}"
                                    ],
                                    "acceptance": {
                                        "ok": False,
                                        "root_cause": "detail_read_limit",
                                    },
                                }
                            elif isinstance(facts.get("detail_read_failed"), dict):
                                from orchestrator_integration.execute_flow_guard import (
                                    is_case_detail_read_command as _is_drf_cmd,
                                )

                                # 仅真实「读详情」失败可停机；execute_testcase /
                                # 粘滞标记不得再阻断浏览器实测路径
                                if not _is_drf_cmd(command or ""):
                                    facts.pop("detail_read_failed", None)
                                    try:
                                        task.facts = facts
                                        task.save(
                                            update_fields=["facts", "updated_at"]
                                        )
                                    except Exception:
                                        pass
                                else:
                                    _drf = facts["detail_read_failed"]
                                    _block_payload = {
                                        "block": True,
                                        "blocker_code": "detail_read_failed",
                                        "wait_kind": "detail_read_failed",
                                        "message": (
                                            _drf.get("summary")
                                            or "详情读取业务失败，检查点未完成"
                                        ),
                                        "reasons": [
                                            "列表已读但详情失败：不得标 query_cases 完成",
                                            f"case_id={_drf.get('case_id')}",
                                        ],
                                        "acceptance": {
                                            "ok": False,
                                            "root_cause": "detail_read_failed",
                                        },
                                        "recovery": (
                                            "发送「继续」保留原任务，重试首条用例详情；"
                                            "或 report_task_blocked 写入明确阻塞终态。"
                                        ),
                                    }
                            if _block_payload:
                                try:
                                    from orchestrator_integration.execution_loop_control import (
                                        apply_loop_block,
                                    )

                                    task.refresh_from_db()
                                    apply_loop_block(task, _block_payload)
                                except Exception:
                                    pass
                            _span("ledger_block_persist")
                    except Exception as step_err:
                        logger.debug("record_step_result 失败: %s", step_err)
                # 执行循环护栏：同类失败封顶 / 无进展 / fetch_conditions 滞留
                try:
                    from orchestrator_integration.execution_loop_control import (
                        apply_loop_block,
                        clear_timeout_reconcile_if_inspect,
                        evaluate_stage_exit_fetch_conditions,
                        note_tool_outcome,
                    )
                    from orchestrator_integration.models import AgentTask as _ATLoop

                    _tloop = None
                    if getattr(ctx, "runtime_task_id", None):
                        _tloop = _ATLoop.objects.filter(pk=ctx.runtime_task_id).first()
                    if _tloop is not None:
                        _adv = bool(
                            isinstance(getattr(tr, "_stage_advanced", None), dict)
                            and (getattr(tr, "_stage_advanced") or {}).get("advanced")
                        )
                        if tr.status == "succeeded":
                            clear_timeout_reconcile_if_inspect(
                                _tloop,
                                command=command or "",
                                summary=str(
                                    getattr(tr, "summary", "")
                                    or getattr(tr, "raw_text", "")
                                    or ""
                                )[:2000],
                            )
                            if (skill_name or "").strip() in {
                                "playwright-skill",
                                "playwright-cli",
                                "browser-use",
                            }:
                                try:
                                    from orchestrator_integration.ui_element_session import (
                                        absorb_playwright_executed_elements,
                                    )

                                    _fok = dict(getattr(_tloop, "facts", None) or {})
                                    _fok["playwright_succeeded"] = True
                                    _fok["browser_ok"] = True
                                    _page_url_el = ""
                                    try:
                                        _obs_el = (
                                            (tr.data or {}).get("browser_observation")
                                            if isinstance(tr.data, dict)
                                            else None
                                        )
                                        if isinstance(_obs_el, dict):
                                            _page_url_el = str(
                                                _obs_el.get("page_url")
                                                or _obs_el.get("url")
                                                or ""
                                            )
                                    except Exception:
                                        _page_url_el = ""
                                    if not _page_url_el:
                                        _murl = re.search(
                                            r"(?im)^(?:URL|URL_AFTER|LIST_URL|AUTH_PAGE_URL|"
                                            r"URL_AFTER_AGREE):\s*(\S+)",
                                            result_output or "",
                                        )
                                        if _murl:
                                            _page_url_el = _murl.group(1).strip()
                                    _pid_el = getattr(_tloop, "project_id", None)
                                    if _pid_el in (None, ""):
                                        _pi = _fok.get("plan_input")
                                        if isinstance(_pi, dict):
                                            _pid_el = _pi.get("project_id")
                                    from orchestrator_integration.execute_flow_guard import (
                                        absorb_executed_case_ids as _abs_exec_cases,
                                        append_module_case_coverage_nudge as _cov_nudge,
                                    )

                                    _before_abs = (
                                        _fok.get("exec_ui_element_absorb")
                                        if isinstance(_fok, dict)
                                        else None
                                    )
                                    _before_at = (
                                        (_before_abs or {}).get("at")
                                        if isinstance(_before_abs, dict)
                                        else None
                                    )
                                    _fok = absorb_playwright_executed_elements(
                                        _fok,
                                        command=command or "",
                                        page_url=_page_url_el,
                                        project_id=_pid_el,
                                        tool_succeeded=True,
                                        persist_db=True,
                                    )
                                    _abs_meta = (
                                        _fok.get("exec_ui_element_absorb")
                                        if isinstance(_fok, dict)
                                        else None
                                    )
                                    # 仅本轮真正入库时打点；勿复读上轮 goods-list 粘滞 meta
                                    if (
                                        isinstance(_abs_meta, dict)
                                        and int(_abs_meta.get("remembered") or 0) > 0
                                        and _abs_meta.get("at")
                                        and _abs_meta.get("at") != _before_at
                                    ):
                                        logger.info(
                                            "[execute_skill_script] 元素入库 "
                                            "remembered=%s persisted=%s page_id=%s "
                                            "page_url=%s skill=%s",
                                            _abs_meta.get("remembered"),
                                            _abs_meta.get("persisted"),
                                            _abs_meta.get("page_id"),
                                            str(_abs_meta.get("page_url") or "")[:120],
                                            skill_name,
                                        )
                                    try:
                                        from orchestrator_integration.case_run_facts import (
                                            remember_case_detail,
                                            remember_navigation_outcome,
                                        )

                                        _fok = remember_navigation_outcome(
                                            _fok,
                                            command or "",
                                            str(result_output or ""),
                                        )
                                        _fok = remember_case_detail(
                                            _fok,
                                            command or "",
                                            str(result_output or ""),
                                        )
                                    except Exception:
                                        pass
                                    _fok = _abs_exec_cases(
                                        _fok,
                                        command=command or "",
                                        output=str(result_output or ""),
                                        tool_succeeded=True,
                                    )
                                    _tloop.facts = _fok
                                    type(_tloop).objects.filter(pk=_tloop.pk).update(
                                        facts=_fok
                                    )
                                    # 覆盖未完成时挂在工具回显，避免抽样交付
                                    try:
                                        setattr(
                                            tr,
                                            "_execution_note",
                                            _cov_nudge(
                                                str(
                                                    getattr(tr, "_execution_note", "")
                                                    or ""
                                                ),
                                                facts=_fok,
                                                enabled=True,
                                            ),
                                        )
                                    except Exception:
                                        pass
                                except Exception as _el_exc:
                                    logger.warning(
                                        "[execute_skill_script] 元素入库失败 skill=%s err=%s",
                                        skill_name,
                                        _el_exc,
                                    )
                        elif (skill_name or "").strip() in {
                            "playwright-skill",
                            "playwright-cli",
                            "browser-use",
                        }:
                            logger.info(
                                "[execute_skill_script] 元素入库跳过 "
                                "reason=tool_status_%s skill=%s",
                                tr.status,
                                skill_name,
                            )
                            # 工具失败仍吸收 CASE_*_DONE/BLOCKED，推进队首并清 tools_per_case
                            try:
                                from orchestrator_integration.execute_flow_guard import (
                                    absorb_executed_case_ids as _abs_term_cases,
                                )

                                _fx_term = _abs_term_cases(
                                    dict(getattr(_tloop, "facts", None) or {}),
                                    command=command or "",
                                    output=str(result_output or ""),
                                    tool_succeeded=False,
                                )
                                _tloop.facts = _fx_term
                                type(_tloop).objects.filter(pk=_tloop.pk).update(
                                    facts=_fx_term
                                )
                            except Exception:
                                pass
                        # UI 元素验活：吸收 note_element_ok/fail（成败皆可）
                        if (skill_name or "").strip() in {
                            "ui-automation",
                            "ui-automation-skill",
                        }:
                            try:
                                from orchestrator_integration.ui_element_session import (
                                    apply_element_verify_outcome,
                                )

                                _el_outcome = _extract_element_verify_outcome(
                                    result_output
                                )
                                if _el_outcome:
                                    _fx_el = apply_element_verify_outcome(
                                        dict(getattr(_tloop, "facts", None) or {}),
                                        _el_outcome,
                                    )
                                    _tloop.facts = _fx_el
                                    type(_tloop).objects.filter(pk=_tloop.pk).update(
                                        facts=_fx_el
                                    )
                            except Exception:
                                pass
                        # summary 含 classify 明细；再拼输出片段，避免「命令失败 exit_code=1」丢执行器文案
                        _note_summary = "\n".join(
                            [
                                str(tr.summary or ""),
                                str(result_output or "")[:600],
                            ]
                        ).strip()
                        _outcome = note_tool_outcome(
                            _tloop,
                            skill_name=skill_name or "",
                            command=command or "",
                            status=tr.status or "",
                            error_code=str(
                                getattr(tr, "error_code", None)
                                or (tr.data or {}).get("error_code")
                                or ""
                            ),
                            summary=_note_summary[:900],
                            advanced_stage=_adv,
                            operation_id=str(
                                getattr(tr, "operation_id", "") or ""
                            ),
                            retryable=(
                                bool(getattr(tr, "retryable", False))
                                if hasattr(tr, "retryable")
                                else None
                            ),
                        )
                        # 列表业务拒绝入账后，若 facts 已标记失败且同类达上限 → 运行时落 blocked
                        try:
                            _fx_list = dict(getattr(_tloop, "facts", None) or {})
                            _disc_list = dict(
                                _fx_list.get("discovery_evidence") or {}
                            )
                            _ident = dict(_fx_list.get("identical_failure") or {})
                            if (
                                _disc_list.get("list_query_failed")
                                and int(_ident.get("streak") or 0)
                                >= 2
                                and not _outcome.get("block")
                            ):
                                _outcome = {
                                    "ok": False,
                                    "block": True,
                                    "blocker_code": "list_query_failed",
                                    "wait_kind": "list_query_failed",
                                    "reasons": [
                                        "用例列表连续业务拒绝，检查点未完成",
                                        str(tr.summary or "")[:240],
                                        (
                                            f"operation_id="
                                            f"{getattr(tr, 'operation_id', '')}"
                                        ),
                                    ],
                                    "recovery": (
                                        "停止原样重试；依据错误详情调整参数/授权后"
                                        "再「继续」。禁止把任务卡标成已完成。"
                                    ),
                                }
                        except Exception:
                            pass
                        # 无 UI 用例浏览器回退：一次性路径计数
                        try:
                            from orchestrator_integration.execution_loop_control import (
                                note_browser_oneshot_attempt,
                            )

                            if str(
                                getattr(_tloop, "current_stage", "") or ""
                            ) in {
                                "run_or_browser",
                                "check_executable",
                                "execute",
                            } or (skill_name or "") in {
                                "playwright-skill",
                                "playwright-cli",
                                "browser-use",
                            }:
                                _one = note_browser_oneshot_attempt(
                                    _tloop,
                                    skill_name=skill_name or "",
                                    command=command or "",
                                    status=tr.status or "",
                                    summary=str(tr.summary or "")[:200],
                                )
                                if _one.get("block") and not _outcome.get("block"):
                                    _outcome = _one
                        except Exception:
                            pass
                        if _outcome.get("block"):
                            apply_loop_block(_tloop, _outcome)
                            tr.data = dict(tr.data or {})
                            tr.data["loop_guard"] = _outcome
                            notices = list(tr.data.get("runtime_notices") or [])
                            notices.append(
                                "【执行循环护栏】"
                                + "；".join(_outcome.get("reasons") or [])
                            )
                            tr.data["runtime_notices"] = notices
                        # fetch_conditions 具备证据 → 提示/推进
                        _exit = evaluate_stage_exit_fetch_conditions(
                            _tloop,
                            tool_results=[str(tr.summary or ""), str(compact or "")],
                        )
                        if _exit.get("block"):
                            apply_loop_block(_tloop, _exit)
                        elif _exit.get("advance") and not _adv:
                            try:
                                from orchestrator_integration.task_orchestrator.node_runtime import (
                                    advance_orchestrator_on_task as _adv_fetch,
                                )

                                _forced = _adv_fetch(
                                    _tloop,
                                    tool_results=[
                                        str(tr.summary or ""),
                                        str(compact or ""),
                                    ],
                                )
                                if _forced.get("advanced"):
                                    setattr(tr, "_stage_advanced", _forced)
                                    ctx.current_stage = (
                                        _forced.get("current_stage")
                                        or ctx.current_stage
                                    )
                            except Exception:
                                pass
                except Exception as loop_err:
                    logger.debug("execution_loop_control skipped: %s", loop_err)
                # FR06：失败/unknown 附加集中重试与核对提示
                if tr.status in {"failed", "unknown"}:
                    try:
                        from orchestrator_integration.reconcile import (
                            build_reconcile_plan,
                        )
                        from orchestrator_integration.task_commission import (
                            CHANNEL_LIGHT,
                        )

                        channel = (
                            commission.channel if commission else CHANNEL_LIGHT
                        )
                        err_blob = tr.summary or (
                            compact if isinstance(compact, str) else str(compact)
                        )
                        plan = build_reconcile_plan(
                            skill_name=skill_name or "",
                            text=err_blob,
                            status=tr.status,
                            structured=tr.to_dict(),
                            attempt=0,
                            channel=channel,
                        )
                        try:
                            from orchestrator_integration.execution_loop_control import (
                                enhance_reconcile_for_browser,
                            )

                            plan = enhance_reconcile_for_browser(
                                plan, skill_name=skill_name or ""
                            )
                        except Exception:
                            pass
                        # 不确定结果消耗一次重试预算标记（实际重放仍禁止）
                        if plan.get("must_reconcile") and ctx.runtime_task_id:
                            try:
                                from orchestrator_integration.agent_runtime import (
                                    consume_budget,
                                )
                                from orchestrator_integration.models import AgentTask

                                t = AgentTask.objects.filter(
                                    pk=ctx.runtime_task_id
                                ).first()
                                if t is not None:
                                    consume_budget(t, retries=1)
                            except Exception:
                                pass
                        tr.data["reconcile"] = plan
                        notices_rt = [plan.get("hint") or ""]
                        if tr.status == "unknown" or getattr(
                            tr, "error_code", None
                        ) == "timeout_unknown":
                            rt_id = "-"
                            try:
                                from django.conf import settings as _dj_settings

                                rt_id = (
                                    getattr(
                                        _dj_settings, "RUNTIME_INSTANCE_ID", "-"
                                    )
                                    or "-"
                                )
                            except Exception:
                                rt_id = "-"
                            notices_rt.insert(
                                0,
                                "【结果未知】本轮调用超时或状态未确认，"
                                "页面副作用是否已发生尚不确定；"
                                "恢复时先核对当前 URL/登录态/表单，禁止盲目重复提交。"
                                f" runtime_instance_id={rt_id}",
                            )
                        tr.data["runtime_notices"] = [
                            n for n in notices_rt if n
                        ]
                    except Exception:
                        pass
            except Exception:
                pass
            # 合并 runtime_notices（extend，禁止覆盖对账/护栏提示）
            note = getattr(tr, "_execution_note", None)
            extra_notices: list[str] = []
            if note:
                extra_notices.append(str(note))
            cross_err = getattr(tr, "_cross_tool_error", None)
            if cross_err:
                extra_notices.append(str(cross_err))
            adv = getattr(tr, "_stage_advanced", None)
            if isinstance(adv, dict) and adv.get("advanced"):
                extra_notices.append(
                    f"阶段：{adv.get('from_stage')} → {adv.get('current_stage')}"
                )
            orch_fail = getattr(tr, "_orch_advance_failed", None)
            if orch_fail:
                extra_notices.append(f"阶段推进失败：{orch_fail}")
            _span("ledger")
            if "playwright" in (skill_name or ""):
                try:
                    from orchestrator_integration.failure_logging import (
                        build_browser_execution_audit,
                    )

                    shot_dir = screenshots_dir or ""
                    shot_m = re.search(
                        r"\[SCREENSHOT_DIR\]\s*(\S+)", result_output or ""
                    )
                    if shot_m:
                        shot_dir = shot_m.group(1)
                    audit = build_browser_execution_audit(
                        command or "",
                        result_output or "",
                        screenshot_dir=shot_dir,
                        extra_dirs=[artifacts_dir] if artifacts_dir else None,
                        tool_call_success=(
                            str(getattr(tr, "status", "") or "") == "succeeded"
                        ),
                    )
                    tr.data = dict(tr.data or {})
                    tr.data["execution_audit"] = audit
                    try:
                        from orchestrator_integration.models import AgentTask as _ATAudit
                        from orchestrator_integration.preview_entry import (
                            absorb_navigation_facts,
                            remember_check_status,
                        )
                        from orchestrator_integration.telemetry_context import (
                            get_telemetry_context as _gtc_audit,
                        )

                        _ctx_audit = _gtc_audit()
                        if getattr(_ctx_audit, "runtime_task_id", None):
                            _task_audit = _ATAudit.objects.filter(
                                pk=_ctx_audit.runtime_task_id
                            ).first()
                            if _task_audit is not None:
                                from django.db import close_old_connections as _close_audit

                                _close_audit()
                                _facts_audit = absorb_navigation_facts(
                                    dict(_task_audit.facts or {}),
                                    command or "",
                                    result_output or "",
                                    stage=str(_task_audit.current_stage or ""),
                                )
                                _facts_audit = remember_check_status(
                                    _facts_audit,
                                    tool_status=str(getattr(tr, "status", "") or ""),
                                    business_passed=bool(
                                        audit.get("business_check_passed")
                                    ),
                                    assertions=list(audit.get("assertions") or []),
                                    stage=str(_task_audit.current_stage or ""),
                                )
                                if audit.get("business_check_status") == "failed":
                                    from orchestrator_integration.case_run_facts import (
                                        record_case_assertion_failure,
                                    )

                                    _facts_audit = record_case_assertion_failure(
                                        _facts_audit,
                                        command=command or "",
                                        assertions=list(audit.get("assertions") or []),
                                    )
                                _facts_audit["business_check_reason"] = audit.get(
                                    "business_check_reason"
                                )
                                _task_audit.facts = _facts_audit
                                _task_audit.save(update_fields=["facts", "updated_at"])
                                from orchestrator_integration.preview_entry import (
                                    forced_preview_next_notice as _forced_prev_note,
                                )

                                _force_note = _forced_prev_note(_facts_audit)
                                if _force_note:
                                    extra_notices.append(_force_note)
                    except Exception:
                        pass
                    shot_bits = "; ".join(
                        f"{row.get('path')} exists={row.get('exists')} "
                        f"bytes={row.get('bytes')}"
                        for row in (audit.get("screenshots") or [])
                    )
                    _span("audit")
                    logger.info(
                        "[execute_skill_script] SCRIPT_AUDIT skill=%s "
                        "tool_call_success=%s business_check_passed=%s "
                        "business_check_reason=%s business_check_status=%s "
                        "shots=%s stdout=%s",
                        skill_name,
                        audit.get("tool_call_success"),
                        audit.get("business_check_passed"),
                        audit.get("business_check_reason"),
                        audit.get("business_check_status"),
                        shot_bits or "-",
                        str(audit.get("stdout_excerpt") or "")[:500],
                    )
                    _blank_note = _blank_preview_deliver_notice(
                        audit, command=command or ""
                    )
                    if _blank_note:
                        # 空预览页已是缺口证据：催交付，勿再终验/扩探
                        extra_notices.append(_blank_note)
                    elif audit.get("business_check_status") == "failed":
                        _defect_note = _defect_assertion_deliver_notice(audit)
                        if _defect_note:
                            # 已有失败断言证据：催交付结论，禁止再批处理扩探
                            extra_notices.append(_defect_note)
                        elif _playwright_needs_batch_hint(command or ""):
                            extra_notices.append(
                                "把读取当前值、修改、保存、刷新、复验写进同一段脚本。"
                                "每条断言输出 JSON，字段 name/expected/actual/passed 填实测值"
                                "（推荐 {assertions:[...], CASE_ID, STEP_PASS}；也可 ASSERTIONS [...]；"
                                "勿照抄提示示例；示例名 EXAMPLE_ONLY 不算验收），"
                                "并带上截图路径。不要只打印 STEP1_ASSERT_OK。"
                                "登录页出现验证码控件或验证码图时，截图发给用户并暂停等待。"
                                "禁止自行填写验证码并提交。用户回验证码后留在当前页，脚本使用 {{turn_secret:captcha}}，由执行器按引用填写。"
                                "商品列表查常规品要先点「常规品」Tab，默认「所见所得品」搜不到常规商品。"
                                "商品行用 browser_plan action=goods_row_action：tab=常规品，keyword=商品ID，button=定制设置或预览。"
                                "也可 helpers.openGoodsRow(page, {tab, keyword, button})，它会切 Tab、搜索、hover 再点，并返回预览 Page"
                                "（可 waitForLoadState/screenshot；元数据在 page.openGoodsRowMeta）。"
                                "登录用 helpers.loginWithPassword(page, {loginUrl, username, password})；同一 session_id 会复用 Cookie。"
                                "商品预览从该行「预览」进入；入口失败后 url_guess_forbidden=yes，"
                                "下一调用必须 openGoodsRow/goods_row_action button=预览，禁止再猜前台 URL。"
                                "外部图片地址未命中不能单独判定预览失败，审计不会下载网页图片。"
                                "创建前先读列表：已有同名对象就更新或复用，不要再新增。"
                                "找不到页面时输出 page_not_found。"
                            )
                except Exception:
                    pass
            merged_notices: list[str] = []
            for n in list(tr.data.get("runtime_notices") or []) + extra_notices:
                text_n = str(n or "").strip()
                if text_n and text_n not in merged_notices:
                    merged_notices.append(text_n)
            if merged_notices:
                tr.data["runtime_notices"] = merged_notices
            final_text = tr.to_tool_text()
            # notices 齐全后再写入 commission / AgentStep
            try:
                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context as _gtc_final,
                )

                _ctx_f = _gtc_final()
                _comm = _ctx_f.commission
                if _comm is not None:
                    _comm.last_tool_results.append(final_text)
                    if len(_comm.last_tool_results) > 20:
                        _comm.last_tool_results = _comm.last_tool_results[-20:]
                pending = getattr(tr, "_pending_step_record", None)
                if (
                    isinstance(pending, dict)
                    and pending.get("task_pk")
                    and not pending.get("recorded")
                    and not getattr(_ctx_f, "active_tool_call_id", None)
                ):
                    from orchestrator_integration.agent_runtime import (
                        record_step_result as _rsr_final,
                    )
                    from orchestrator_integration.models import AgentTask as _ATFinal

                    _tf = _ATFinal.objects.filter(pk=pending["task_pk"]).first()
                    if _tf is not None:
                        _rsr_final(
                            _tf,
                            tool_name=skill_name or "execute_skill_script",
                            tool_input={"command": (command or "")[:500]},
                            structured=tr.to_dict(),
                            summary=str(pending.get("summary") or "")[:500],
                            stage_id=str(pending.get("stage_id") or ""),
                        )
                        _span("record_step")
            except Exception:
                pass
            _log_spans("return")
            return final_text
        except Exception as exc:
            _log_spans("adapt_failed")
            logger.debug("ToolResult 适配失败，回退原文: %s", exc)

    if not artifacts:
        return compact

    text_content = compact.strip() if compact and compact.strip() else ""
    if not text_content:
        text_content = f"已生成 {len(artifacts)} 个文件，可直接下载。"

    payload = [{"type": "text", "text": text_content}, *artifacts]
    return json.dumps(payload, ensure_ascii=False)


def _get_playwright_session_manager() -> PlaywrightSessionManager:
    """延迟初始化，避免在 import 时启动后台清理线程（线程安全）"""
    global _playwright_session_manager
    if _playwright_session_manager is None:
        with _playwright_session_manager_lock:
            if _playwright_session_manager is None:
                idle_timeout = getattr(
                    settings, "PLAYWRIGHT_BROWSER_SESSION_IDLE_TIMEOUT_SECONDS", 15 * 60
                )
                max_sessions = getattr(settings, "PLAYWRIGHT_BROWSER_MAX_SESSIONS", 20)
                _playwright_session_manager = PlaywrightSessionManager(
                    idle_timeout_seconds=int(idle_timeout),
                    max_sessions=int(max_sessions),
                )
    return _playwright_session_manager


def _resolve_skill_runtime_api_key(user_id: int) -> tuple[str, str]:
    """解析 Skill 运行时使用的 API Key。

    优先级：
    1. 非空的 settings/环境变量 LOCA_STUDE_API_KEY（运维覆盖）
    2. 当前对话用户名下最新一条有效 API Key
    3. 空字符串（不注入，保留 skill 脚本内默认值）

    Returns:
        (api_key, source_label) source_label 仅用于日志，不含密钥内容。
    """
    configured = (
        getattr(settings, "LOCA_STUDE_API_KEY", None)
        or os.environ.get("LOCA_STUDE_API_KEY")
        or ""
    ).strip()
    if configured:
        return configured, "env_or_settings"

    if not user_id:
        return "", "none"

    try:
        from api_keys.models import APIKey
    except ImportError:
        logger.debug(
            "[execute_skill_script] api_keys 应用不可用，跳过用户 Key 解析 user_id=%s",
            user_id,
        )
        return "", "none"

    try:
        for key_obj in APIKey.objects.filter(user_id=user_id, is_active=True).order_by(
            "-created_at"
        ):
            if key_obj.is_valid() and (key_obj.key or "").strip():
                return key_obj.key.strip(), f"user_key_id={key_obj.id}"
    except Exception as e:
        logger.error(
            "[execute_skill_script] 读取用户 API Key 失败 user_id=%s: %s",
            user_id,
            e,
            exc_info=True,
        )
        return "", "error"
    return "", "none"


def _prepend_interpreter_to_path(env: dict) -> None:
    """把当前解释器目录插到子进程 PATH 最前面。

    Skill 脚本以 `python xxx.py` 形式调用，但服务可能由 conda 环境里的
    python.exe 直接启动（未经 activate），子进程 PATH 里没有解释器目录。
    Windows 上 `python` 于是命中 Microsoft Store 的 App Execution Alias
    存根，以退出码 9009 失败；插到最前同时也能盖掉该别名。
    """
    interpreter_dir = os.path.dirname(sys.executable)
    if not interpreter_dir:
        return

    # Windows/conda 的入口脚本在 Scripts/，venv 与 posix 布局在 bin/
    candidates = [
        interpreter_dir,
        os.path.join(interpreter_dir, "Scripts"),
        os.path.join(interpreter_dir, "bin"),
    ]
    prefix = [path for path in candidates if os.path.isdir(path)]
    if not prefix:
        return

    existing = [
        path
        for path in (env.get("PATH") or "").split(os.pathsep)
        if path and path not in prefix
    ]
    env["PATH"] = os.pathsep.join(prefix + existing)


def _resolve_skill_runtime_backend_url() -> str:
    """Skill 在 backend 进程内执行时，默认回环访问本服务。"""
    configured = (
        getattr(settings, "LOCA_STUDE_BACKEND_URL", None)
        or os.environ.get("LOCA_STUDE_BACKEND_URL")
        or ""
    ).strip()
    if configured:
        return configured.rstrip("/")
    # 容器/本机同进程：默认本机 8000，避免 skill 脚本默认 127.0.0.1 与部署端口不一致时无覆盖
    return "http://127.0.0.1:8000"


def get_skill_tools(
    user_id: int,
    project_id: Optional[int] = None,
    test_case_id: Optional[int] = None,
    chat_session_id: Optional[str] = None,
    user_write_approved: Optional[bool] = None,
    allowed_skill_names: Optional[set[str]] = None,
    allow_execute: bool = True,
) -> list[object]:
    """获取 Skill 工具列表。用户 Skill 按项目隔离；平台预置 Skill 对各项目可见。

    allowed_skill_names: 本轮分区白名单；None 表示不限制，空 set 表示禁止执行任何 skill。
    allow_execute: 历史参数；工具列表始终包含 execute_skill_script，实际能否执行
    由分区/授权门与 _mount_execute_active 在 invoke 时判定（避免 remount 盲区）。
    """
    current_user_id = user_id
    current_project_id = project_id if project_id is not None else 0
    current_test_case_id = test_case_id
    current_chat_session_id = chat_session_id

    def _runtime_project_id() -> Optional[int]:
        try:
            from orchestrator_integration.project_tool_record import (
                resolve_task_project_id,
            )
            from orchestrator_integration.telemetry_context import get_telemetry_context
            from orchestrator_integration.models import AgentTask

            ctx = get_telemetry_context()
            task = None
            if getattr(ctx, "runtime_task_id", None):
                task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
            return resolve_task_project_id(task, current_project_id)
        except Exception:
            try:
                return int(current_project_id) if current_project_id else None
            except (TypeError, ValueError):
                return None

    def _lookup_runtime_skill(skill_name: str, *, active_only: bool = False):
        from orchestrator_integration.project_tool_record import lookup_project_skill

        return lookup_project_skill(
            skill_name, _runtime_project_id(), active_only=active_only
        )

    def _project_skill_names(*, active_only: bool = True) -> list:
        from orchestrator_integration.project_tool_record import (
            list_visible_project_skill_names,
        )

        return list_visible_project_skill_names(
            _runtime_project_id(), active_only=active_only
        )
    allowed_names = (
        {n.strip() for n in allowed_skill_names if n and str(n).strip()}
        if allowed_skill_names is not None
        else None
    )

    def _live_authorized_skills() -> set[str]:
        """commission ∪ telemetry ∪ 任务持久化授权。"""
        live: set[str] = set()
        try:
            from orchestrator_integration.telemetry_context import get_telemetry_context

            ctx = get_telemetry_context()
            live |= set(ctx.granted_skills or [])
            commission = ctx.commission
            if commission is not None:
                granted = commission.effective_allowlist()
                if granted is not None:
                    live |= set(granted)
                else:
                    live |= set(commission.primary_skills or []) | set(
                        commission.granted_auxiliary or []
                    )
            try:
                from orchestrator_integration.models import AgentTask

                if getattr(ctx, "runtime_task_id", None):
                    task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
                    if task is not None:
                        auth = dict(getattr(task, "auth_scope", None) or {})
                        facts = dict(getattr(task, "facts", None) or {})
                        live |= {
                            str(s).strip()
                            for s in (auth.get("allowed_skills") or [])
                            if s
                        }
                        live |= {
                            str(s).strip()
                            for s in (facts.get("granted_auxiliary") or [])
                            if s
                        }
                        live |= {
                            str(s).strip()
                            for s in (facts.get("activated_fallbacks") or [])
                            if s
                        }
            except Exception:
                pass
            if ctx.orchestrator_mount is not None:
                try:
                    live |= set(
                        getattr(ctx.orchestrator_mount, "skill_allowlist", None) or []
                    )
                except Exception:
                    pass
        except Exception:
            pass
        if allowed_names:
            live |= set(allowed_names)
        return {s for s in live if s}

    def _mount_execute_active() -> bool:
        if allow_execute:
            return True
        try:
            from orchestrator_integration.telemetry_context import get_telemetry_context

            ctx = get_telemetry_context()
            mounted = set(ctx.tools_mounted or [])
            if "execute_skill_script" in mounted:
                return True
            orch = ctx.orchestrator_mount
            if orch is not None and "execute_skill_script" in set(
                getattr(orch, "builtin_allow", None) or []
            ):
                return True
        except Exception:
            pass
        return False

    def _note_auth_gate_reject(
        kind: str, message: str, skill_name: str = ""
    ) -> str:
        """门控拒绝不扣预算；主类未授权立即唯一阻塞；扩权后仍拒也停重试。"""
        escalate = False
        auth_gap = False
        auth_gap_soft = False
        soft_reject_msg = ""
        streak = 1
        try:
            from orchestrator_integration.models import AgentTask
            from orchestrator_integration.telemetry_context import get_telemetry_context

            ctx = get_telemetry_context()
            task = None
            if getattr(ctx, "runtime_task_id", None):
                task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
            if task is not None:
                facts = dict(getattr(task, "facts", None) or {})
                streak = int(facts.get("auth_gate_reject_streak") or 0) + 1
                awaiting = bool(facts.get("expansion_awaiting_retry"))
                facts["auth_gate_reject_streak"] = streak
                facts["last_auth_gate_reject"] = {
                    "kind": kind,
                    "message": (message or "")[:400],
                    "skill_name": (skill_name or "")[:120],
                }
                msg = message or ""
                # 主类/辅类未授权：立即唯一阻塞，不靠重复诊断推进
                auth_gap = kind == "allowlist" and (
                    "不在本任务主类授权内" in msg
                    or "辅类，尚未授权" in msg
                    or "不在本轮分区白名单内" in msg
                )
                # 扩权后重试仍拒立即升级；普通连续拒绝放宽阈值，避免两步锁死
                escalate = (not auth_gap) and (
                    awaiting or streak >= _AUTH_GATE_ESCALATE_STREAK
                )
                if auth_gap or escalate:
                    facts["expansion_awaiting_retry"] = False
                    facts["platform_auth_blocked"] = True
                    facts["progress_phase"] = "tool_prep"
                task.facts = facts
                type(task).objects.filter(pk=task.pk).update(facts=facts)
                if auth_gap:
                    try:
                        from orchestrator_integration.execution_loop_control import (
                            block_skill_not_authorized,
                        )

                        # 从文案提取 skill 名兜底
                        name = (skill_name or "").strip()
                        if not name and "「" in msg and "」" in msg:
                            name = msg.split("「", 1)[1].split("」", 1)[0].strip()
                        blocked = block_skill_not_authorized(
                            task, skill_name=name, message=msg[:300]
                        )
                        # kb_qa + 知识命中：软拒，勿锁死唯一阻塞/停环
                        if blocked.get("soft_reject"):
                            auth_gap_soft = True
                            auth_gap = False
                            soft_reject_msg = str(
                                blocked.get("recovery") or blocked.get("message") or ""
                            )
                            facts = dict(getattr(task, "facts", None) or {})
                            facts["platform_auth_blocked"] = False
                            facts["halt_agent_loop"] = False
                            facts.pop("halt_agent_loop_reason", None)
                            facts["progress_phase"] = "business_exec"
                            task.facts = facts
                            type(task).objects.filter(pk=task.pk).update(facts=facts)
                    except Exception:
                        pass
                elif escalate:
                    try:
                        from orchestrator_integration.task_state_closure import (
                            _block_task,
                        )

                        _block_task(
                            task,
                            blocker_code="authorized_but_not_executable",
                            reasons=[
                                (message or "")[:300],
                                "已获批或已扩权，但运行分区/执行入口仍拒绝；停止重复尝试。",
                            ],
                            recovery=(
                                "检查任务运行分区与有效授权是否同一份状态；"
                                "恢复 execute 通道后发送「继续」从已保存进度重试。"
                                "在实际打开测试站并留下本轮证据前，不得判定用例通过或失败。"
                            ),
                            acceptance={
                                "blockers": [
                                    {
                                        "blocker_code": "authorized_but_not_executable",
                                        "kind": kind,
                                        "step": "tool_prep",
                                        "wait_kind": "authorized_but_not_executable",
                                    }
                                ]
                            },
                        )
                    except Exception:
                        pass
        except Exception:
            escalate = streak >= _AUTH_GATE_ESCALATE_STREAK
        gate_hint = (
            f"门禁 kind={kind or '-'}；skill={skill_name or '-'}；"
            f"连续拒绝 {streak}/{_AUTH_GATE_ESCALATE_STREAK}。"
        )
        if auth_gap_soft:
            return (
                f"{message}\n"
                f"【知识问答软拒】{gate_hint}"
                + (
                    soft_reject_msg
                    or (
                        "该 Skill 未授权且非本轮冻结必需；知识库已有命中，"
                        "请直接基于 knowledge_search 结果作答，"
                        "禁止再 read_skill_content / request_tool_expansion。"
                    )
                )
            )
        if auth_gap:
            return (
                f"{message}\n"
                f"【等待 Skill 授权】{gate_hint}"
                "该 Skill 不在本任务授权内，已停止重复尝试并记录唯一阻塞。"
                "请 request_tool_expansion 获批后发送「继续」；"
                "在完成授权并实际进入下一阶段取得证据前，不得判定用例通过。"
            )
        if escalate:
            return (
                f"{message}\n"
                f"【平台阻塞】{gate_hint}"
                "分区/Skill 授权门在扩权或连续拒绝后仍拒绝执行，"
                "已停止继续消耗工具预算，任务已标记为可诊断阻塞。"
                "请核对：1) 任务 auth_scope.allowed_skills；2) 当前 zone 是否允许该动作；"
                "3) 是否已挂载 execute_skill_script。修复后发送「继续」；"
                "在恢复执行通道并留下本轮页面/截图证据前，不得判定用例通过或失败。"
            )
        return f"{message}\n（{gate_hint}未达锁死阈值，可改用已授权 skill 或 request_tool_expansion。）"

    def _clear_auth_gate_streak() -> None:
        try:
            from orchestrator_integration.models import AgentTask
            from orchestrator_integration.telemetry_context import get_telemetry_context

            ctx = get_telemetry_context()
            if not getattr(ctx, "runtime_task_id", None):
                return
            task = AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
            if task is None:
                return
            facts = dict(getattr(task, "facts", None) or {})
            if not facts.get("auth_gate_reject_streak") and not facts.get(
                "expansion_awaiting_retry"
            ):
                return
            facts["auth_gate_reject_streak"] = 0
            facts["expansion_awaiting_retry"] = False
            facts.pop("platform_auth_blocked", None)
            task.facts = facts
            type(task).objects.filter(pk=task.pk).update(facts=facts)
        except Exception:
            pass

    def _assert_skill_allowed(skill_name: Optional[str]) -> Optional[str]:
        name = (skill_name or "").strip()
        if not name:
            return None
        # 有效授权 = commission 主/辅 ∪ telemetry 获批 ∪ 任务 auth_scope/facts 持久化
        # Escape Hatch / 二层备用必须在此直接放行，否则会落到创建时 closed-over 白名单仍被拒。
        try:
            from orchestrator_integration.telemetry_context import get_telemetry_context

            ctx = get_telemetry_context()
            live = _live_authorized_skills()
            commission = ctx.commission
            primary: set[str] = set()
            auxiliary: set[str] = set()
            if commission is not None:
                primary = set(commission.primary_skills or [])
                auxiliary = set(commission.auxiliary_skills or [])

            if live:
                if name in live:
                    return None
                if name in auxiliary:
                    return (
                        f"Skill「{name}」属于辅类，尚未授权。"
                        "请先 request_tool_expansion(skill_name=...) 申请一次 Escape Hatch，"
                        "禁止要求用户点名 Skill 或重写指令。"
                    )
                return (
                    f"Skill「{name}」不在本任务主类授权内。"
                    f"主类: {', '.join(sorted(primary)) or '(无)'}。"
                    f"已获批: {', '.join(sorted(live)) or '(无)'}。"
                    "请改用已授权 skill 或 request_tool_expansion；禁止要求用户重写指令。"
                )
            if commission is not None:
                # commission 存在但有效白名单为空：显式拒绝执行类 Skill
                granted = commission.effective_allowlist()
                if granted is not None and name not in granted:
                    return (
                        f"Skill「{name}」不在本任务主类授权内。"
                        f"主类: {', '.join(sorted(primary)) or '(无)'}。"
                        "请改用主类 skill 自愈；禁止要求用户重写指令。"
                    )
        except Exception:
            pass
        if allowed_names is None:
            return None
        if not allowed_names:
            return (
                f"本轮分区禁止执行任何 Skill（当前请求 skill_name={name}）。"
                "请用知识库/已挂载工具回答；禁止要求用户重写指令或点名 Skill。"
            )
        if name not in allowed_names:
            return (
                f"Skill「{name}」不在本轮分区白名单内。允许: {', '.join(sorted(allowed_names))}。"
                "请改用允许的 skill_name 自愈；禁止要求用户换话术或点名 Skill。"
            )
        return None

    def _emit_telemetry(
        *,
        tool_name: str,
        skill_name: str = "",
        success: bool = True,
        duration_ms: float = 0.0,
        rejected_by_allowlist: bool = False,
        rejected_by_catalog: bool = False,
        error_kind: str = "",
        result_text: str = "",
    ) -> None:
        try:
            from orchestrator_integration.execution_policy import classify_attribution
            from orchestrator_integration.telemetry_context import get_telemetry_context
            from orchestrator_integration.tool_telemetry import record_tool_telemetry

            ctx = get_telemetry_context()
            attr = classify_attribution(
                error_kind=error_kind, result_text=result_text
            )
            record_tool_telemetry(
                zone=ctx.zone,
                playbook=ctx.playbook,
                tool_name=tool_name,
                skill_name=skill_name,
                success=success,
                duration_ms=duration_ms,
                rejected_by_allowlist=rejected_by_allowlist,
                rejected_by_catalog=rejected_by_catalog,
                error_kind=error_kind,
                attribution=attr,
                tools_mounted=ctx.tools_mounted,
                session_id=ctx.session_id or (current_chat_session_id or ""),
                user_id=ctx.user_id if ctx.user_id is not None else current_user_id,
            )
        except Exception as exc:
            logger.debug("skill telemetry 失败: %s", exc)

    def _persist_task():
        try:
            from orchestrator_integration.telemetry_context import get_telemetry_context
            from orchestrator_integration.models import AgentTask

            ctx = get_telemetry_context()
            if not ctx.runtime_task_id:
                return None
            return AgentTask.objects.filter(pk=ctx.runtime_task_id).first()
        except Exception:
            return None

    def _reserve_batch_budget(n: int) -> int:
        task = _persist_task()
        if task is None:
            return 0
        try:
            from orchestrator_integration.agent_runtime import reserve_tool_actions

            ok, took, _detail = reserve_tool_actions(task, n)
            return int(took if ok else 0)
        except Exception as exc:
            logger.debug("reserve_tool_actions failed: %s", exc)
            return 0

    def _release_batch_reservation() -> None:
        task = _persist_task()
        if task is None:
            return
        try:
            from orchestrator_integration.agent_runtime import release_tool_reservation

            release_tool_reservation(task)
        except Exception as exc:
            logger.debug("release_tool_reservation failed: %s", exc)

    def _consume_budget(
        n: int = 1, *, duration_ms: int = 0, prefer_reserved: bool = False
    ) -> Optional[str]:
        try:
            from orchestrator_integration.telemetry_context import get_telemetry_context

            ctx = get_telemetry_context()
            commission = ctx.commission
            if ctx.budget_precharged:
                return None
            # 先扣持久化任务预算（FLOW03），再扣内存立项计数
            task = _persist_task()
            if task is not None:
                try:
                    from orchestrator_integration.agent_runtime import (
                        consume_budget,
                        settle_reserved_action,
                    )

                    if prefer_reserved and n == 1 and not duration_ms:
                        ok_db, detail_db = settle_reserved_action(task)
                    else:
                        ok_db, detail_db = consume_budget(
                            task,
                            tool_steps=n,
                            duration_ms=max(0, int(duration_ms or 0)),
                        )
                    if not ok_db:
                        _emit_telemetry(
                            tool_name="execute_skill_script",
                            skill_name="budget",
                            success=False,
                            error_kind="budget_exceeded",
                            result_text=detail_db,
                        )
                        return detail_db
                    # A persisted task has one authoritative budget. Keep the
                    # commission counters as a display mirror, never a second cap.
                    if commission is not None:
                        budget = task.budget or {}
                        commission.max_tool_steps = int(budget.get("max_tool_actions", budget.get("max_tool_steps", commission.max_tool_steps)))
                        commission.tool_steps_used = int(budget.get("used_tool_actions", budget.get("used_tool_steps", 0)))
                    return None
                except Exception as persist_err:
                    logger.debug("persist budget consume failed: %s", persist_err)
            if commission is None:
                return None
            ok, detail = commission.consume_tool_step(n)
            if not ok:
                _emit_telemetry(
                    tool_name="execute_skill_script",
                    skill_name="budget",
                    success=False,
                    error_kind="budget_exceeded",
                    result_text=detail,
                )
                return detail
        except Exception:
            return None
        return None

    def _channel() -> str:
        try:
            from orchestrator_integration.telemetry_context import get_telemetry_context
            from orchestrator_integration.task_commission import CHANNEL_LIGHT

            c = get_telemetry_context().commission
            return c.channel if c else CHANNEL_LIGHT
        except Exception:
            from orchestrator_integration.task_commission import CHANNEL_LIGHT

            return CHANNEL_LIGHT

    def _record_result_snippet(text: str) -> None:
        try:
            from orchestrator_integration.telemetry_context import get_telemetry_context

            c = get_telemetry_context().commission
            if c is not None:
                c.last_tool_results.append(str(text or "")[:1500])
                if len(c.last_tool_results) > 20:
                    c.last_tool_results = c.last_tool_results[-20:]
        except Exception:
            pass

    def _maybe_force_run_nudge(
        text: str,
        *,
        commands: Optional[list] = None,
        command: Optional[str] = None,
    ) -> str:
        """执行区查完用例仍空转时，在工具结果末尾附加强制推进提示。"""
        try:
            from orchestrator_integration.execute_flow_guard import (
                analyze_execute_progress,
                append_force_run_nudge,
                append_platform_executor_nudge,
                looks_like_platform_executor_unavailable,
                should_nudge_force_run,
            )
            from orchestrator_integration.telemetry_context import get_telemetry_context

            ctx = get_telemetry_context()
            if (ctx.zone or "").strip() != "execute":
                return text
            extras: list[str] = []
            if command:
                extras.append(str(command))
            for item in commands or []:
                if isinstance(item, dict) and item.get("command"):
                    extras.append(str(item.get("command")))
                elif isinstance(item, str):
                    extras.append(item)
            # 平台执行器缺依赖：优先改 playwright，勿当详情失败停机
            cmd_blob = "\n".join(extras + [text or ""])
            if looks_like_platform_executor_unavailable(cmd_blob) and re.search(
                r"(?i)execute_testcase|run_testcase", cmd_blob
            ):
                try:
                    from orchestrator_integration.execute_flow_guard import (
                        switch_executor_channel_to_playwright as _switch_pw,
                    )
                    from orchestrator_integration.models import AgentTask as _ATPlat

                    if getattr(ctx, "runtime_task_id", None):
                        _tp = _ATPlat.objects.filter(pk=ctx.runtime_task_id).first()
                        if _tp is not None:
                            _fx = _switch_pw(
                                dict(_tp.facts or {}),
                                reason="websocket_or_actuator_missing",
                            )
                            # 勿带着 sticky assertion_failed / halt 硬停 astream
                            _ub = dict(_fx.get("unique_blocker") or {})
                            if str(_ub.get("blocker_code") or "") in {
                                "assertion_failed",
                                "identical_failure_cap",
                                "platform_executor_unavailable",
                            }:
                                _fx.pop("unique_blocker", None)
                            _fx["halt_agent_loop"] = False
                            _fx.pop("halt_agent_loop_reason", None)
                            _fx["identical_failure"] = {}
                            _tp.facts = _fx
                            type(_tp).objects.filter(pk=_tp.pk).update(facts=_fx)
                except Exception:
                    pass
                return append_platform_executor_nudge(text, enabled=True)
            prior = []
            if ctx.commission is not None:
                prior = list(getattr(ctx.commission, "last_tool_results", None) or [])
            progress = analyze_execute_progress(prior + [text], extra_commands=extras)
            readonly_verify = False
            facts: dict = {}
            try:
                from orchestrator_integration.models import AgentTask as _ATNudge

                _tn = None
                if getattr(ctx, "runtime_task_id", None):
                    _tn = _ATNudge.objects.filter(pk=ctx.runtime_task_id).first()
                if _tn is not None:
                    _auth = dict(_tn.auth_scope or {})
                    facts = dict(_tn.facts or {})
                    readonly_verify = bool(
                        _auth.get("readonly_verify")
                        or _auth.get("forbid_case_execution")
                        or "execute_testcase"
                        in (_auth.get("deny_actions") or [])
                    )
            except Exception:
                pass
            need_nudge = should_nudge_force_run(
                progress, readonly_verify=readonly_verify
            )
            if readonly_verify:
                from orchestrator_integration.execute_flow_guard import (
                    should_nudge_readonly_detail as _need_detail,
                )

                need_nudge = _need_detail(facts)
            if need_nudge:
                logger.info(
                    "[execute_skill_script] force_run_nudge discovery=%s "
                    "has_cases=%s readonly=%s",
                    progress.get("discovery_hits"),
                    progress.get("has_cases"),
                    readonly_verify,
                )
                text = append_force_run_nudge(
                    text,
                    enabled=True,
                    readonly_verify=readonly_verify,
                    facts=facts,
                )
            # 已有执行但仍未盖住列表全量：持续提醒，禁止抽样交付
            if not readonly_verify and facts:
                from orchestrator_integration.execute_flow_guard import (
                    append_module_case_coverage_nudge as _cov_nudge2,
                )

                text = _cov_nudge2(text, facts=facts, enabled=True)
            return text
        except Exception as nudge_err:
            logger.debug("force_run_nudge skipped: %s", nudge_err)
        return text

    @langchain_tool
    def read_skill_content(skill_name: str) -> str:
        """
        读取指定 Skill 的完整 SKILL.md（按需加载说明与示例）。

        在需要执行 Skill 副作用前调用：落库/平台操作、读网页(url-reader)、浏览器自动化等。
        必须先于 execute_skill_script；有依赖的多步不要与写入并行。
        业务文档问答请用 knowledge_search 或已注入的预检索，不要用本工具代替检索。
        注意：skill_name 是参数，不是顶层 tool 名；不要直接调用名为 url-reader 的 tool。

        Args:
            skill_name: Skill 名称（如 loca-stude、url-reader）

        Returns:
            SKILL.md 的完整内容，包含详细的使用说明和示例
        """
        from skills.models import Skill

        logger.info(f"[read_skill_content] skill_name={skill_name}")
        builtin_note = explain_builtin_not_skill(skill_name)
        if builtin_note:
            try:
                names = _project_skill_names(active_only=True)[:40]
                builtin_note = explain_builtin_not_skill(skill_name, names)
            except Exception:
                pass
            logger.info(
                "[read_skill_content] 内置工具名不是 Skill，不进入授权阻塞: %s",
                skill_name,
            )
            return builtin_note
        # 已有唯一授权阻塞：立刻收敛，禁止再读其它 Skill 说明烧上下文
        try:
            from orchestrator_integration.execution_loop_control import (
                short_circuit_unique_auth_block,
            )
            from orchestrator_integration.models import AgentTask as _ATRead
            from orchestrator_integration.telemetry_context import get_telemetry_context

            _ctx_r = get_telemetry_context()
            _task_r = None
            if getattr(_ctx_r, "runtime_task_id", None):
                _task_r = _ATRead.objects.filter(pk=_ctx_r.runtime_task_id).first()
            _sc = short_circuit_unique_auth_block(
                _task_r, skill_name=skill_name or "", action="read_skill_content"
            )
            if _sc:
                _emit_telemetry(
                    tool_name="read_skill_content",
                    skill_name=skill_name,
                    success=False,
                    rejected_by_allowlist=True,
                    error_kind="unique_auth_block",
                )
                return (
                    f"{_sc.get('message')}\n"
                    "【已收敛】请停止继续调用工具；等待上述 Skill 授权后再「继续」。"
                )
        except Exception:
            pass
        blocked = _assert_skill_allowed(skill_name)
        if blocked:
            blocked = _note_auth_gate_reject(
                "allowlist", blocked, skill_name=skill_name or ""
            )
            logger.info("[read_skill_content] 分区拒绝: %s", blocked)
            _emit_telemetry(
                tool_name="read_skill_content",
                skill_name=skill_name,
                success=False,
                rejected_by_allowlist=True,
                error_kind="allowlist",
            )
            return (
                f"{blocked}\n"
                "【已收敛】请停止继续 request_tool_expansion / read_skill_content；"
                "仅处理当前唯一阻塞 Skill，勿改道申请 url-reader 等备用能力。"
            )
        # 读取说明成功 ≠ 执行通道已通；勿清掉 expansion_awaiting_retry

        try:
            skill = _lookup_runtime_skill(skill_name, active_only=False)

            if not skill:
                available_list = _project_skill_names(active_only=True)
                return f"错误: 未找到名为 '{skill_name}' 的 Skill。可用的 Skills: {available_list}"
            if not skill.is_active:
                return f"错误: Skill '{skill_name}' 未启用"

            if not skill.skill_content:
                return f"错误: Skill '{skill_name}' 没有 SKILL.md 内容"

            already = _mark_skill_content_read(skill_name)
            if already:
                return (
                    f"已在本轮前文加载过 {skill_name}，请直接按前述内容执行。"
                    "不要再调用 read_skill_content。"
                    + _skill_reread_hint(skill_name)
                )

            return skill.skill_content + _skill_read_trailer(skill_name)

        except Exception as e:
            logger.error(f"[read_skill_content] 读取失败: {e}", exc_info=True)
            return f"错误: {str(e)}"

    def _execute_single_skill_script(
        skill_name: str,
        command: str,
        session_id: Optional[str] = None,
        raw_script: bool = False,
    ) -> str:
        """内部函数：执行单条 Skill 命令"""
        from skills.models import Skill

        from orchestrator_integration.failure_logging import redact_secrets

        # playwright 裸 JS / // 注释脚本缺 session_id 时自动补齐，避免落入 cmd.exe
        session_id = ensure_playwright_session_id(
            session_id,
            skill_name=skill_name,
            command=command,
            chat_session_id=current_chat_session_id,
            user_id=current_user_id,
        )

        try:
            from orchestrator_integration.credential_refs import resolve_credential_refs

            command = resolve_credential_refs(
                command or "",
                project_id=current_project_id,
                session_id=current_chat_session_id or session_id,
            )
        except Exception as cred_err:
            logger.debug("credential ref resolve skipped: %s", cred_err)

        try:
            from orchestrator_integration.skill_command_guard import prepare_skill_command

            _prepared = prepare_skill_command(skill_name or "", command or "")
            if not _prepared.get("ok"):
                return json.dumps(_prepared, ensure_ascii=False)
            command = str(_prepared.get("command") or command or "")
        except Exception as guard_err:
            logger.debug("skill command guard skipped: %s", guard_err)

        try:
            from orchestrator_integration.models import AgentTask as _ATContract
            from orchestrator_integration.query_contract import apply_goal_query_contract
            from orchestrator_integration.telemetry_context import get_telemetry_context

            _ctx_contract = get_telemetry_context()
            if getattr(_ctx_contract, "runtime_task_id", None):
                _task_contract = _ATContract.objects.filter(
                    pk=_ctx_contract.runtime_task_id
                ).first()
                if _task_contract is not None:
                    command = apply_goal_query_contract(
                        command or "", dict(_task_contract.facts or {})
                    )
                    from orchestrator_integration.skill_command_guard import (
                        prepare_skill_command as _prepare_after_contract,
                    )

                    _prepared_after = _prepare_after_contract(
                        skill_name or "", command or ""
                    )
                    if not _prepared_after.get("ok"):
                        return json.dumps(_prepared_after, ensure_ascii=False)
                    command = str(_prepared_after.get("command") or command or "")
        except Exception as contract_err:
            logger.debug("query contract rewrite skipped: %s", contract_err)

        logger.info(
            "[execute_skill_script] skill_name=%s, command=%s",
            skill_name,
            redact_secrets(command or ""),
        )

        try:
            skill = _lookup_runtime_skill(skill_name, active_only=False)

            if not skill:
                available_list = _project_skill_names(active_only=True)
                return f"错误: 未找到名为 '{skill_name}' 的 Skill。可用的 Skills: {available_list}"
            if not skill.is_active:
                return f"错误: Skill '{skill_name}' 未启用"

            skill_dir = skill.get_full_path()
            if not skill_dir or not os.path.isdir(skill_dir):
                return f"错误: Skill '{skill_name}' 目录不存在"

            # 阶段2/3：授权门禁 + 同任务同幂等键副作用跳过重放
            try:
                from orchestrator_integration.resume_execution import (
                    guard_side_effect_replay,
                )
                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context,
                )
                from orchestrator_integration.models import AgentTask
                from orchestrator_integration.task_orchestrator.tool_auth_orchestration import (
                    authorize_tool_call,
                )
                import json as _json

                _ctx = get_telemetry_context()
                _task = None
                if getattr(_ctx, "runtime_task_id", None):
                    _task = AgentTask.objects.filter(
                        public_task_id=str(_ctx.runtime_task_id)
                    ).first() or AgentTask.objects.filter(
                        pk=_ctx.runtime_task_id
                    ).first()
                if _task is None and getattr(_ctx, "commission", None) is not None:
                    _tid = getattr(_ctx.commission, "task_id", "") or ""
                    if _tid:
                        _task = AgentTask.objects.filter(public_task_id=str(_tid)).first()
                if _task is not None:
                    from orchestrator_integration.execution_loop_control import (
                        short_circuit_unique_auth_block as _sc_auth,
                    )

                    _sc0 = _sc_auth(
                        _task, skill_name=skill_name or "", action="execute"
                    )
                    if _sc0:
                        logger.info(
                            "[execute_skill_script] unique_auth_short_circuit "
                            "public_task_id=%s task_pk=%s skill=%s blocked_skill=%s",
                            getattr(_task, "public_task_id", "") or "",
                            getattr(_task, "pk", None),
                            skill_name,
                            _sc0.get("skill_name"),
                        )
                        return _json.dumps(
                            {
                                "status": "blocked",
                                "execution_status": "blocked",
                                "reason": _sc0.get("blocker_code")
                                or "waiting_skill_authorization",
                                "root_cause": "waiting_skill_authorization",
                                "skill_name": _sc0.get("skill_name") or "",
                                "retryable": False,
                                "summary": _sc0.get("message") or "",
                                "recovery": _sc0.get("recovery") or "",
                                "converge": True,
                            },
                            ensure_ascii=False,
                        )
                    # 阶段能力预检（浏览器核验前尽早暴露 login 等缺口）
                    try:
                        from orchestrator_integration.execution_loop_control import (
                            apply_loop_block as _alb_pref,
                            preflight_stage_capabilities,
                        )

                        _pref = preflight_stage_capabilities(
                            _task,
                            stage_id=str(
                                getattr(_ctx, "current_stage", "")
                                or getattr(_task, "current_stage", "")
                                or ""
                            ),
                            skill_name=skill_name or "",
                            command=command or "",
                        )
                        if _pref.get("soft_reject") and not _pref.get("block"):
                            # 已有前台证据：拒本次脚本；多次后强制交付，禁止 degraded_draft 空转
                            _cand_url = str(
                                _pref.get("candidate_frontend_url") or ""
                            ).strip()
                            _streak = 0
                            try:
                                from orchestrator_integration.execution_loop_control import (
                                    _facts as _fx_soft,
                                    _save_facts as _sf_soft,
                                )
                                from orchestrator_integration.failure_logging import (
                                    log_failure_detail as _log_fd_soft,
                                )
                                from orchestrator_integration.goal_artifacts import (
                                    force_complete_lookup_delivery,
                                )

                                _fxs = _fx_soft(_task)
                                _streak = (
                                    int(
                                        _fxs.get("lookup_deliver_soft_reject_streak")
                                        or 0
                                    )
                                    + 1
                                )
                                _fxs["lookup_deliver_soft_reject_streak"] = _streak
                                if _cand_url:
                                    _fxs["proposed_storefront_url"] = _cand_url
                                _sf_soft(_task, _fxs)
                                _log_fd_soft(
                                    kind=str(
                                        _pref.get("blocker_code")
                                        or "lookup_deliver_required"
                                    ),
                                    tool="execute_skill_script",
                                    skill=skill_name or "",
                                    task_id=str(
                                        getattr(_task, "public_task_id", "") or ""
                                    ),
                                    stage=str(
                                        getattr(_ctx, "current_stage", "")
                                        or getattr(_task, "current_stage", "")
                                        or ""
                                    ),
                                    reasons=list(_pref.get("reasons") or []),
                                    recovery=str(_pref.get("recovery") or ""),
                                    command=command or "",
                                    extra={
                                        "candidate": _cand_url,
                                        "soft_reject": True,
                                        "streak": _streak,
                                    },
                                )
                                if (
                                    _streak >= 1
                                    and _cand_url
                                    and str(_pref.get("blocker_code") or "")
                                    == "lookup_deliver_required"
                                ):
                                    _forced = force_complete_lookup_delivery(
                                        _task, _cand_url
                                    )
                                    if _forced.get("ok"):
                                        return _json.dumps(
                                            {
                                                "status": "completed",
                                                "execution_status": "completed",
                                                "reason": "lookup_force_delivered",
                                                "ok": True,
                                                "frontend_url": _forced.get(
                                                    "frontend_url"
                                                )
                                                or _cand_url,
                                                "summary": _forced.get("message")
                                                or f"前台地址：{_cand_url}",
                                                "recovery": (
                                                    "查前站已强制交付，请直接向用户给出 "
                                                    f"{_cand_url}，禁止再浏览/report_task_blocked。"
                                                ),
                                                "converge": True,
                                                "soft_reject": True,
                                                "lookup_force_delivered": True,
                                            },
                                            ensure_ascii=False,
                                        )
                                    if _forced.get("candidate_ready") or _forced.get(
                                        "reason"
                                    ) == "lookup_unverified":
                                        _fxs["lookup_phase"] = "verify_candidate"
                                        _fxs["lookup_candidate_ready"] = True
                                        _fxs["proposed_storefront_url"] = _cand_url
                                        _sf_soft(_task, _fxs)
                                        return _json.dumps(
                                            {
                                                "status": "rejected",
                                                "execution_status": "rejected",
                                                "reason": "lookup_verify_required",
                                                "root_cause": "lookup_unverified",
                                                "ok": False,
                                                "retryable": True,
                                                "frontend_url": _cand_url,
                                                "summary": _forced.get("message")
                                                or (
                                                    "候选前台已入账，须核验后交付，"
                                                    "禁止再枚举/开首页"
                                                ),
                                                "recovery": _forced.get("recovery")
                                                or (
                                                    f"仅打开 {_cand_url}："
                                                    "timeout≤25000 + domcontentloaded；"
                                                    "console.log HTTP/FINAL_URL/TITLE/H1/"
                                                    "SCREENSHOT；禁止多主机 for 循环。"
                                                ),
                                                "candidate_frontend_url": _cand_url,
                                                "lookup_phase": "verify_candidate",
                                                "next_tool": "execute_skill_script",
                                                "converge": True,
                                                "soft_reject": True,
                                                "streak": _streak,
                                            },
                                            ensure_ascii=False,
                                        )
                            except Exception:
                                pass
                            _recovery = str(_pref.get("recovery") or "")
                            if _cand_url and "timeout" not in _recovery.lower():
                                _recovery = (
                                    (_recovery + "\n" if _recovery else "")
                                    + f"仅核验候选：{_cand_url}；"
                                    "goto timeout≤25000、waitUntil=domcontentloaded；"
                                    "输出 HTTP/TITLE/H1/SCREENSHOT；禁止再开其他主机。"
                                )
                            return _json.dumps(
                                {
                                    "status": "rejected",
                                    "execution_status": "rejected",
                                    "reason": _pref.get("blocker_code")
                                    or "lookup_deliver_required",
                                    "root_cause": _pref.get("root_cause")
                                    or "lookup_deliver_required",
                                    "retryable": True,
                                    "summary": "；".join(
                                        _pref.get("reasons") or []
                                    )[:400]
                                    or "前台已具备，请交付而非继续浏览",
                                    "recovery": _recovery,
                                    "candidate_frontend_url": _cand_url,
                                    "lookup_phase": "verify_candidate",
                                    "next_tool": "execute_skill_script",
                                    "loop_guard": _pref,
                                    "converge": False,
                                    "soft_reject": True,
                                    "streak": _streak,
                                },
                                ensure_ascii=False,
                            )
                        if _pref.get("block"):
                            try:
                                from orchestrator_integration.failure_logging import (
                                    log_failure_detail as _log_fd,
                                )

                                _log_fd(
                                    kind=str(
                                        _pref.get("blocker_code")
                                        or "preflight_blocked"
                                    ),
                                    tool="execute_skill_script",
                                    skill=skill_name or "",
                                    task_id=str(
                                        getattr(_task, "public_task_id", "") or ""
                                    ),
                                    stage=str(
                                        getattr(_ctx, "current_stage", "")
                                        or getattr(_task, "current_stage", "")
                                        or ""
                                    ),
                                    reasons=list(_pref.get("reasons") or []),
                                    recovery=str(_pref.get("recovery") or ""),
                                    command=command or "",
                                    extra={
                                        "candidate": _pref.get(
                                            "candidate_frontend_url"
                                        )
                                        or "",
                                        "root_cause": _pref.get("root_cause") or "",
                                    },
                                )
                            except Exception:
                                pass
                            _alb_pref(_task, _pref)
                            return _json.dumps(
                                {
                                    "status": "blocked",
                                    "execution_status": "blocked",
                                    "reason": _pref.get("blocker_code")
                                    or "action_not_allowed",
                                    "root_cause": _pref.get("root_cause")
                                    or _pref.get("blocker_code")
                                    or "",
                                    "retryable": False,
                                    "summary": "；".join(
                                        _pref.get("reasons") or []
                                    )[:400]
                                    or "阶段能力预检未通过",
                                    "recovery": _pref.get("recovery") or "",
                                    "loop_guard": _pref,
                                    "converge": True,
                                },
                                ensure_ascii=False,
                            )
                    except Exception as _pref_err:
                        logger.warning(
                            "[execute_skill_script] stage capability preflight error "
                            "(continuing without block): %s",
                            _pref_err,
                            exc_info=True,
                        )
                    _auth = authorize_tool_call(
                        auth_scope=getattr(_task, "auth_scope", None) or {},
                        skill_name=skill_name or "",
                        command=command or "",
                    )
                    if not _auth.get("ok"):
                        logger.info(
                            "[execute_skill_script] auth denied "
                            "public_task_id=%s task_pk=%s code=%s",
                            getattr(_task, "public_task_id", "") or "",
                            getattr(_task, "pk", None),
                            _auth.get("error_code"),
                        )
                        try:
                            from orchestrator_integration.execution_loop_control import (
                                apply_loop_block as _alb_auth,
                            )

                            _alb_auth(
                                _task,
                                {
                                    "ok": False,
                                    "block": True,
                                    "blocker_code": _auth.get("error_code")
                                    or "action_not_allowed",
                                    "wait_kind": _auth.get("error_code")
                                    or "action_not_allowed",
                                    "root_cause": _auth.get("error_code")
                                    or "action_not_allowed",
                                    "reasons": [
                                        _auth.get("message") or "动作未授权，禁止执行"
                                    ],
                                    "recovery": _auth.get("recovery") or "",
                                },
                            )
                        except Exception:
                            pass
                        return _json.dumps(
                            {
                                "status": "blocked",
                                "execution_status": "blocked",
                                "reason": _auth.get("error_code") or "auth_denied",
                                "root_cause": _auth.get("error_code")
                                or "action_not_allowed",
                                "retryable": False,
                                "summary": _auth.get("message")
                                or "动作未授权，禁止执行",
                                "recovery": _auth.get("recovery") or "",
                                "risk": _auth.get("risk") or {},
                                "auth": _auth.get("auth") or {},
                                "loop_guard": {
                                    "block": True,
                                    "blocker_code": _auth.get("error_code")
                                    or "action_not_allowed",
                                },
                                "converge": True,
                            },
                            ensure_ascii=False,
                        )
                    # 超时未核对前禁止副作用重做
                    try:
                        from orchestrator_integration.execution_loop_control import (
                            FETCH_CONDITIONS_STALL_TOOLS,
                            NO_PROGRESS_TOOL_THRESHOLD,
                            apply_loop_block,
                            effective_tools_without_business_progress,
                            preflight_side_effect_after_timeout,
                        )

                        from orchestrator_integration.execution_loop_control import (
                            captcha_resume_navigation_block as _cap_nav,
                        )

                        _cap = _cap_nav(_task, command=command or "")
                        if _cap.get("block_execute"):
                            return _json.dumps(
                                {
                                    "status": "blocked",
                                    "execution_status": "blocked",
                                    "reason": "captcha_keep_page",
                                    "retryable": False,
                                    "summary": _cap.get("message") or "",
                                    "recovery": _cap.get("recovery") or "",
                                },
                                ensure_ascii=False,
                            )
                        _to = preflight_side_effect_after_timeout(
                            _task,
                            skill_name=skill_name or "",
                            command=command or "",
                        )
                        if _to.get("block_execute"):
                            return _json.dumps(
                                {
                                    "status": "blocked",
                                    "execution_status": "blocked",
                                    "reason": _to.get("blocker_code")
                                    or "timeout_must_reconcile_first",
                                    "retryable": False,
                                    "summary": _to.get("message")
                                    or "超时结果未核对，禁止副作用重试",
                                    "recovery": _to.get("recovery") or "",
                                },
                                ensure_ascii=False,
                            )
                        # 无业务进展：按非准备类计数 + 调用台账分类，避免把读说明算进门槛
                        # 超时待核对：优先允许只读 reconcile，勿用无进展阈值掐死
                        _fx = dict(getattr(_task, "facts", None) or {})
                        _pending_to = _fx.get("pending_timeout_reconcile")
                        _np = effective_tools_without_business_progress(_task)
                        _budget = dict(getattr(_task, "budget", None) or {})
                        _biz = int(_budget.get("completed_business_steps") or 0)
                        _stage = str(getattr(_task, "current_stage", "") or "")
                        _prep_n = int(_fx.get("prep_tool_calls") or 0)
                        _cat = dict(_fx.get("tool_call_category_counts") or {})
                        _np_decision = None
                        if (
                            _biz <= 0
                            and _np >= NO_PROGRESS_TOOL_THRESHOLD
                            and not (
                                isinstance(_pending_to, dict) and _pending_to
                            )
                        ):
                            _allow_browser_grace = False
                            try:
                                from orchestrator_integration.execution_loop_control import (
                                    allow_browser_evidence_after_progress_threshold,
                                    mark_browser_evidence_grace_used,
                                )

                                _allow_browser_grace = (
                                    allow_browser_evidence_after_progress_threshold(
                                        _task,
                                        skill_name=skill_name or "",
                                        command=command or "",
                                    )
                                )
                                if _allow_browser_grace:
                                    mark_browser_evidence_grace_used(_task)
                                    logger.info(
                                        "[execute_skill_script] 无进展阈值后放行首次浏览器取证 "
                                        "skill=%s np=%s",
                                        skill_name,
                                        _np,
                                    )
                            except Exception:
                                _allow_browser_grace = False
                            _np_decision = None if _allow_browser_grace else {
                                "block": True,
                                "blocker_code": "no_business_progress_threshold",
                                "reasons": [
                                    f"非准备类工具已调用 {_np} 次仍无业务检查点进展"
                                    f"（阈值 {NO_PROGRESS_TOOL_THRESHOLD}）；"
                                    f"准备类 {_prep_n} 次已分列；"
                                    f"分类 counts={_cat or {}}。"
                                ],
                                "recovery": (
                                    "取得检查点合格证据（查前站：单次 page.goto 含 url_key "
                                    "并 console.log FINAL_URL/TITLE/HTTP）后再「继续」；"
                                    "勿重复 knowledge_search / 多站枚举。"
                                ),
                            }
                        elif (
                            _stage == "fetch_conditions"
                            and _np >= FETCH_CONDITIONS_STALL_TOOLS
                        ):
                            _np_decision = {
                                "block": True,
                                "blocker_code": "fetch_conditions_stall",
                                "reasons": [
                                    "条件检索阶段滞留过久，禁止继续消耗预算；"
                                    "应转入 check_executable 或明确环境缺口。"
                                ],
                                "recovery": (
                                    "推进到可执行性检查，或报告缺失 Skill/执行器。"
                                ),
                            }
                        if _np_decision:
                            from orchestrator_integration.execution_loop_control import (
                                promote_block_decision as _promote_np,
                            )

                            _orig_code = str(
                                _np_decision.get("blocker_code") or ""
                            )
                            _np_decision = _promote_np(_task, _np_decision)
                            _applied = apply_loop_block(_task, _np_decision)
                            _root = str(
                                _applied.get("root_cause")
                                or _np_decision.get("root_cause")
                                or _applied.get("blocker_code")
                                or _np_decision.get("blocker_code")
                                or ""
                            )
                            _stop = str(
                                _applied.get("stop_condition")
                                or _np_decision.get("stop_condition")
                                or (
                                    _orig_code
                                    if _orig_code and _orig_code != _root
                                    else ""
                                )
                            )
                            # 工具结果与任务卡同一口径：根因 + 停止条件
                            return _json.dumps(
                                {
                                    "status": "blocked",
                                    "execution_status": "blocked",
                                    "reason": _root,
                                    "root_cause": _root,
                                    "stop_condition": _stop,
                                    "skill_name": _np_decision.get("skill_name")
                                    or "",
                                    "retryable": False,
                                    "summary": "；".join(
                                        _np_decision.get("reasons") or []
                                    ),
                                    "recovery": _np_decision.get("recovery") or "",
                                },
                                ensure_ascii=False,
                            )
                    except Exception:
                        pass
                    _guard = guard_side_effect_replay(
                        _task, skill_name=skill_name or "", command=command or ""
                    )
                    if _guard.get("skip"):
                        logger.info(
                            "[execute_skill_script] idempotent skip task=%s key=%s step=%s reason=%s",
                            _task.public_task_id or _task.pk,
                            _guard.get("idempotency_key"),
                            _guard.get("step_id"),
                            _guard.get("reason"),
                        )
                        if _guard.get("must_reconcile"):
                            _rec = _guard.get("reconcile") or {}
                            return _json.dumps(
                                {
                                    "status": "unknown",
                                    "execution_status": "unknown",
                                    "reason": "uncertain_must_reconcile",
                                    "retryable": False,
                                    "idempotency_key": _guard.get("idempotency_key"),
                                    "operation_id": _guard.get("operation_id")
                                    or _guard.get("step_id"),
                                    "summary": (
                                        "结果未知：禁止重放同一副作用；"
                                        f"请先 {_rec.get('reconcile_action') or '核对原记录'}。"
                                    ),
                                    "reconcile": _rec,
                                    "data": {"prior_output": _guard.get("output_summary")},
                                    "evidence": _guard.get("evidence") or {},
                                },
                                ensure_ascii=False,
                            )
                        return _json.dumps(
                            {
                                "status": "skipped",
                                "execution_status": "skipped",
                                "reason": "idempotent_replay_blocked",
                                "idempotency_key": _guard.get("idempotency_key"),
                                "operation_id": _guard.get("operation_id")
                                or _guard.get("step_id"),
                                "summary": (
                                    "相同副作用已成功执行过，已跳过重放；"
                                    f"沿用原证据 operation_id={_guard.get('operation_id') or _guard.get('step_id')}"
                                ),
                                "data": {
                                    "prior_output": _guard.get("output_summary"),
                                    "prior_structured": _guard.get("structured_result")
                                    or {},
                                },
                                "evidence": _guard.get("evidence") or {},
                            },
                            ensure_ascii=False,
                        )
            except Exception as _guard_err:
                logger.debug(
                    "[execute_skill_script] idempotent guard skipped: %s", _guard_err
                )

            from orchestrator_integration.failure_logging import (
                redact_secrets as _redact_cmd,
            )

            logger.info(
                "[execute_skill_script] 在目录 %s 执行: %s",
                skill_dir,
                _redact_cmd(command or ""),
            )

            env = os.environ.copy()
            _prepend_interpreter_to_path(env)
            # 保留系统代理供外网；仅把内网/本地域名加入 NO_PROXY，避免 192.168.* 被劫持
            env["NO_PROXY"] = merge_no_proxy(
                env.get("NO_PROXY") or env.get("no_proxy") or ""
            )
            env["no_proxy"] = env["NO_PROXY"]
            # 1) 运维配置 / 2) 当前用户有效 API Key / 3) 不注入（保留脚本默认）
            backend_url = _resolve_skill_runtime_backend_url()
            api_key, key_source = _resolve_skill_runtime_api_key(current_user_id)
            if backend_url:
                env["LOCA_STUDE_BACKEND_URL"] = backend_url
            if current_project_id:
                env["LOCA_STUDE_PROJECT_ID"] = str(current_project_id)
            if api_key:
                env["LOCA_STUDE_API_KEY"] = api_key
                logger.info(
                    "[execute_skill_script] 已注入运行时 API Key (user_id=%s, source=%s)",
                    current_user_id,
                    key_source,
                )
            else:
                logger.warning(
                    "[execute_skill_script] 未找到可用 API Key (user_id=%s, source=%s)，"
                    "将依赖 skill 脚本内默认值（可能 401）",
                    current_user_id,
                    key_source,
                )

            case_dir_key = None
            if current_test_case_id:
                case_dir_key = str(current_test_case_id)
            elif session_id:
                # Browser processes already isolate by chat. Artifacts must
                # use the same scope or a model-reused session name can
                # overwrite another test run's screenshots and full logs.
                case_dir_key = f"{session_id}_{current_chat_session_id}" if current_chat_session_id else session_id

            screenshots_dir = _prepare_skill_screenshots_dir(
                project_id=current_project_id,
                case_dir_key=case_dir_key,
            )
            env["SCREENSHOT_DIR"] = screenshots_dir
            artifacts_dir = _prepare_skill_artifacts_dir(
                project_id=current_project_id,
                case_dir_key=case_dir_key,
            )
            env["SKILL_OUTPUT_DIR"] = artifacts_dir
            env["ARTIFACT_DIR"] = artifacts_dir
            # FR06.4：写/执行动作注入幂等键（本地关联；非外部恰好一次保证）
            try:
                from orchestrator_integration.idempotency import idempotency_env
                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context,
                )

                _ctx = get_telemetry_context()
                _task_id = ""
                if _ctx.commission is not None:
                    _task_id = getattr(_ctx.commission, "task_id", "") or ""
                if _ctx.runtime_task_id:
                    _task_id = _task_id or str(_ctx.runtime_task_id)
                for _k, _v in idempotency_env(
                    task_id=_task_id,
                    skill_name=skill_name or "",
                    command=command or "",
                    step_id=_ctx.current_stage or "",
                ).items():
                    env[_k] = _v
            except Exception:
                pass
            artifacts_before = _snapshot_artifact_files(artifacts_dir)
            screenshots_before = _snapshot_artifact_files(screenshots_dir)

            # 先把内联 --steps JSON 落到文件，再做 Windows cmd 引号转换，
            # 否则长中文步骤在 cmd.exe 下常被拆成空串（Expecting value char 0）。
            import platform
            import re

            _mat_dir = artifacts_dir or screenshots_dir or skill_dir
            exec_command = materialize_inline_json_flags(command, _mat_dir)
            if exec_command != command:
                logger.info(
                    "[execute_skill_script] 已将内联 JSON 参数落到文件（steps_file）"
                )
            # 模型若直接写 --steps_file foo.json 且文件不存在，勿把 errno 2 当业务失败空转
            _steps_guard = steps_file_guard_error(exec_command, _mat_dir or "")
            if _steps_guard:
                logger.warning(
                    "[execute_skill_script] steps_file_guard: %s", _steps_guard
                )
                return _finalize_skill_result(
                    json.dumps(
                        {
                            "ok": False,
                            "status": "failed",
                            "error": _steps_guard,
                            "error_kind": "missing_steps_file",
                            "recoverable": True,
                            "recovery": (
                                "改用内联 --steps JSON；禁止引用未创建的 steps_file。"
                            ),
                            "command": (command or "")[:500],
                        },
                        ensure_ascii=False,
                    ),
                    skill_dir=skill_dir,
                    artifacts_dir=artifacts_dir,
                    artifacts_before=artifacts_before,
                    screenshots_dir=screenshots_dir,
                    screenshots_before=screenshots_before,
                    exit_code=1,
                    skill_name=skill_name or "",
                    command=command or "",
                )
            _pw_raw_js = skill_name == "playwright-skill" and (
                raw_script
                or looks_like_playwright_raw_js(command)
                or extract_runjs_args(command) is not None
            )
            platform_argv = None
            try:
                from orchestrator_integration.skill_command_guard import (
                    parse_platform_argv,
                )

                _parsed_argv = parse_platform_argv(
                    skill_name or "", exec_command or ""
                )
                if not _parsed_argv.get("ok"):
                    return _finalize_skill_result(
                        json.dumps(_parsed_argv, ensure_ascii=False),
                        skill_dir=skill_dir,
                        artifacts_dir=artifacts_dir,
                        artifacts_before=artifacts_before,
                        screenshots_dir=screenshots_dir,
                        screenshots_before=screenshots_before,
                        exit_code=1,
                        skill_name=skill_name or "",
                        command=command or "",
                    )
                if _parsed_argv.get("argv"):
                    platform_argv = list(_parsed_argv.get("argv") or [])
                    exec_command = platform_argv
            except Exception as argv_err:
                from orchestrator_integration.skill_command_guard import (
                    looks_like_platform_tools_command,
                )

                if looks_like_platform_tools_command(skill_name or "", exec_command or ""):
                    return _finalize_skill_result(
                        json.dumps(
                            {
                                "ok": False,
                                "status": "failed",
                                "error_kind": "platform_command_invalid",
                                "error": str(argv_err),
                                "recoverable": True,
                            },
                            ensure_ascii=False,
                        ),
                        skill_dir=skill_dir,
                        artifacts_dir=artifacts_dir,
                        artifacts_before=artifacts_before,
                        screenshots_dir=screenshots_dir,
                        screenshots_before=screenshots_before,
                        exit_code=1,
                        skill_name=skill_name or "",
                        command=command or "",
                    )
                logger.debug("platform argv parse skipped: %s", argv_err)
            # 裸 JS 不得经 cmd.exe 转换（首行 // 会被当成批处理注释/命令）
            if (
                platform.system() == "Windows"
                and not _pw_raw_js
                and platform_argv is None
            ):
                converted = windows_shell_command(exec_command)
                if converted != exec_command:
                    logger.info("[execute_skill_script] Windows 命令转换完成")
                exec_command = converted

            # 持久化 Playwright 会话路径
            # 仅当 session_id 存在 + skill_name == 'playwright-skill' + 命令是 run.js / 裸 JS 时启用
            if session_id and skill_name == "playwright-skill":
                run_js_args = [command] if raw_script else extract_runjs_args(command)
                if run_js_args is None and looks_like_playwright_raw_js(command):
                    run_js_args = [command]
                if run_js_args is not None:
                    # 调试日志
                    logger.debug(f"[execute_skill_script] run_js_args: {run_js_args}")
                    # session_key 包含 chat_session_id 以隔离不同对话的浏览器会话
                    chat_id_part = current_chat_session_id or "default"
                    session_key = f"{current_user_id}_{current_project_id}_{chat_id_part}_{session_id}"
                    try:
                        from orchestrator_integration.models import AgentTask as _ATNav
                        from orchestrator_integration.preview_entry import (
                            navigation_refusal,
                        )
                        from orchestrator_integration.telemetry_context import (
                            get_telemetry_context as _gtc_nav,
                        )

                        _ctx_nav = _gtc_nav()
                        if getattr(_ctx_nav, "runtime_task_id", None):
                            _task_nav = _ATNav.objects.filter(
                                pk=_ctx_nav.runtime_task_id
                            ).first()
                            from orchestrator_integration.case_run_facts import (
                                remember_order_need,
                                remember_product_center_ids,
                                use_recorded_product_admin,
                            )

                            _fx_nav = dict(getattr(_task_nav, "facts", None) or {})
                            if not str(_fx_nav.get("goal") or "").strip():
                                _fx_nav["goal"] = str(
                                    getattr(_task_nav, "goal", "") or ""
                                )
                            _fx_nav = remember_order_need(
                                _fx_nav, str(_fx_nav.get("goal") or "")
                            )
                            _fx_nav = remember_product_center_ids(
                                _fx_nav, command or ""
                            )
                            _rewritten = use_recorded_product_admin(
                                command or "", _fx_nav
                            )
                            if _rewritten != (command or ""):
                                command = _rewritten
                                run_js_args = (
                                    [command]
                                    if raw_script
                                    else extract_runjs_args(command)
                                )
                                if run_js_args is None and looks_like_playwright_raw_js(
                                    command
                                ):
                                    run_js_args = [command]
                            if _task_nav is not None and _fx_nav != dict(
                                getattr(_task_nav, "facts", None) or {}
                            ):
                                try:
                                    _task_nav.facts = _fx_nav
                                    _task_nav.save(update_fields=["facts", "updated_at"])
                                except Exception:
                                    pass
                            _refusal = navigation_refusal(
                                _fx_nav,
                                command or "",
                            )
                            if _refusal:
                                try:
                                    _fx_ref = dict(getattr(_task_nav, "facts", None) or {})
                                    _fx_ref["last_refusal"] = str(_refusal)[:300]
                                    _urls = re.findall(r"https?://[^\s\"']+", command or "")
                                    if _urls:
                                        _fx_ref["last_refused_url"] = _urls[0].rstrip(").,")
                                    _task_nav.facts = _fx_ref
                                    _task_nav.save(update_fields=["facts", "updated_at"])
                                except Exception:
                                    pass
                                return _finalize_skill_result(
                                    _refusal,
                                    skill_dir=skill_dir,
                                    artifacts_dir=artifacts_dir,
                                    artifacts_before=artifacts_before,
                                    screenshots_dir=screenshots_dir,
                                    screenshots_before=screenshots_before,
                                    exit_code=1,
                                    skill_name=skill_name or "",
                                    command=command or "",
                                )
                        try:
                            from orchestrator_integration.builtin_tools.persistent_playwright import (
                                captcha_keep_page_env,
                            )
                            from orchestrator_integration.models import AgentTask as _ATKeep
                            from orchestrator_integration.telemetry_context import (
                                get_telemetry_context as _gtc_keep,
                            )

                            _keep_facts = {}
                            _ctx_keep = _gtc_keep()
                            _keep_task = None
                            if getattr(_ctx_keep, "runtime_task_id", None):
                                _keep_task = _ATKeep.objects.filter(
                                    pk=_ctx_keep.runtime_task_id
                                ).first()
                            if _keep_task is not None:
                                try:
                                    _keep_task.refresh_from_db()
                                except Exception:
                                    pass
                                _keep_facts = dict(
                                    getattr(_keep_task, "facts", None) or {}
                                )
                            env.update(captcha_keep_page_env(_keep_facts))
                        except Exception:
                            env["PW_KEEP_CAPTCHA_PAGE"] = ""
                            env["PW_CAPTCHA_PAGE_URL"] = ""
                        manager = _get_playwright_session_manager()
                        output = manager.execute_run_js(
                            session_key=session_key,
                            skill_dir=skill_dir,
                            run_js_args=run_js_args,
                            env=env,
                            timeout_seconds=55,
                        )
                        logger.info(
                            f"[execute_skill_script] 持久化会话执行完成, session_key={session_key}"
                        )
                        cleaned_output = strip_terminal_control_sequences(output)
                        result_output = (
                            cleaned_output.strip()
                            if cleaned_output.strip()
                            else "(无输出)"
                        )
                        heal_hint = ""
                        low = result_output.lower()
                        if "filechooser" in low or "waiting for event \"filechooser\"" in low:
                            heal_hint = (
                                "\n[自愈] filechooser 超时：勿再 waitForEvent('filechooser')；"
                                "改为定位隐藏 input[type=file] 后 setInputFiles(真实图片路径)，"
                                "然后同一轮内继续带同一 session_id 完成加购/校验。"
                            )
                        from .persistent_playwright import (
                            blank_page_session_heal_hint as _blank_heal,
                            null_bringtofront_heal_hint as _btf_heal,
                        )

                        _btf = _btf_heal(result_output)
                        if _btf:
                            heal_hint += "\n" + _btf
                        _blank = _blank_heal(result_output)
                        if _blank:
                            heal_hint += "\n" + _blank
                        from orchestrator_integration.preview_entry import (
                            absorb_navigation_facts as _absorb_nav_live,
                            active_page_notice,
                            forced_preview_next_notice,
                            navigation_notice,
                        )

                        _facts_live: dict = {}
                        try:
                            if getattr(_ctx_nav, "runtime_task_id", None):
                                _task_live = _ATNav.objects.filter(
                                    pk=_ctx_nav.runtime_task_id
                                ).first()
                                if _task_live is not None:
                                    from django.db import (
                                        close_old_connections as _close_nav_live,
                                    )

                                    _close_nav_live()
                                    _facts_live = _absorb_nav_live(
                                        dict(_task_live.facts or {}),
                                        command or "",
                                        result_output or "",
                                        stage=str(_task_live.current_stage or ""),
                                    )
                                    _task_live.facts = _facts_live
                                    _task_live.save(
                                        update_fields=["facts", "updated_at"]
                                    )
                        except Exception:
                            _facts_live = {}
                        _nav_note = navigation_notice(result_output, facts=_facts_live)
                        _force_note = forced_preview_next_notice(_facts_live)
                        _page_note = active_page_notice(result_output)
                        if _nav_note:
                            result_output = f"{result_output}\n{_nav_note}"
                        if _force_note and _force_note not in result_output:
                            result_output = f"{result_output}\n{_force_note}"
                        if _page_note:
                            result_output = f"{result_output}\n{_page_note}"
                        result_output = (
                            f'[PERSISTENT_SESSION] session_id={session_id}\n'
                            f'[SCREENSHOT_DIR] {screenshots_dir}\n'
                            f'{result_output}{heal_hint}\n'
                            f'[提示] 同一轮内立即用 session_id="{session_id}" 继续下一工具调用，'
                            f'勿向用户索要新指令；截图目录 {screenshots_dir}'
                        )
                        return _finalize_skill_result(
                            result_output,
                            skill_dir=skill_dir,
                            artifacts_dir=artifacts_dir,
                            artifacts_before=artifacts_before,
                            screenshots_dir=screenshots_dir,
                            screenshots_before=screenshots_before,
                            exit_code=None,
                            skill_name=skill_name or "",
                            command=command or "",
                        )
                    except TimeoutError:
                        logger.error(
                            "[execute_skill_script] 持久化 Playwright 执行超时"
                        )
                        from orchestrator_integration.tool_result import (
                            classify_skill_output,
                        )

                        return classify_skill_output(
                            text=(
                                "结果未知：命令执行超时（55秒），浏览器进程已终止。"
                                "先核对当前 URL 是否已经打开目标页，再决定恢复，不要盲目重做。"
                            ),
                            skill_name=skill_name or "",
                            command=command or "",
                        ).to_tool_text()
                    except Exception as e:
                        logger.error(
                            f"[execute_skill_script] 持久化 Playwright 执行失败: {e}",
                            exc_info=True,
                        )
                        try:
                            from orchestrator_integration.failure_logging import (
                                log_failure_detail,
                            )

                            log_failure_detail(
                                kind="persistent_playwright_exception",
                                tool="execute_skill_script",
                                skill=skill_name or "",
                                task_id=str(session_key or ""),
                                reasons=[str(e)[:400]],
                                command=command or "",
                                output=str(e),
                            )
                        except Exception:
                            pass
                        err_text = str(e)
                        if (
                            "undefined" in err_text
                            or "bringToFront" in err_text
                            or "page_not_found" in err_text
                        ):
                            return (
                                f"错误: {err_text}\n"
                                "page_not_found: 本次调用没有拿到目标页。"
                                "下一脚本从当前页重新识别 URL、标题和关键元素；"
                                "仍然找不到就输出 page_not_found，"
                                "不要沿用上一轮的页面变量。"
                            )
                        return f"错误: {err_text}"

            # 裸 JS 绝不能落到 shell/cmd（否则首行 // 报「不是内部或外部命令」）
            if _pw_raw_js:
                logger.warning(
                    "[execute_skill_script] playwright 裸 JS 未能进入持久会话，拒绝 shell 回退"
                )
                return _finalize_skill_result(
                    json.dumps(
                        {
                            "ok": False,
                            "status": "failed",
                            "error": (
                                "playwright 裸 JS 必须走持久会话；"
                                "请带 session_id 重试，禁止作为 Windows 命令执行。"
                            ),
                            "error_kind": "playwright_js_needs_session",
                            "recoverable": True,
                            "recovery": (
                                "同一轮用 execute_skill_script(skill_name=playwright-skill, "
                                "session_id=..., script|command=裸JS) 重试。"
                            ),
                            "command": (command or "")[:500],
                        },
                        ensure_ascii=False,
                    ),
                    skill_dir=skill_dir,
                    artifacts_dir=artifacts_dir,
                    artifacts_before=artifacts_before,
                    screenshots_dir=screenshots_dir,
                    screenshots_before=screenshots_before,
                    exit_code=1,
                    skill_name=skill_name or "",
                    command=command or "",
                )

            # Windows 编码处理：cmd.exe 默认使用 GBK (cp936)，需要使用系统默认编码
            import locale

            # playwright-cli 在只读的 skill 目录下以相对文件名保存截图会 EACCES，
            # 改在可写的截图目录执行，使截图默认落入 SCREENSHOT_DIR
            exec_cwd = screenshots_dir if skill_name == "playwright-cli" else skill_dir

            if platform.system() == "Windows":
                # Windows：字节模式 + 智能解码；仍支持停止信号打断
                result = _run_shell_cancellable(
                    exec_command,
                    cwd=exec_cwd,
                    env=env,
                    timeout=120,
                    text_mode=False,
                    session_id=session_id or "",
                )

                # 智能解码：先尝试 UTF-8（现代工具通常输出 UTF-8），失败再用 GBK（Windows cmd 默认）
                def smart_decode(data: bytes) -> str:
                    if not data:
                        return ""
                    try:
                        return data.decode("utf-8")
                    except UnicodeDecodeError:
                        return data.decode("gbk", errors="replace")

                stdout = strip_terminal_control_sequences(smart_decode(result.stdout or b""))
                stderr = strip_terminal_control_sequences(smart_decode(result.stderr or b""))
            else:
                result = _run_shell_cancellable(
                    exec_command,
                    cwd=exec_cwd,
                    env=env,
                    timeout=120,
                    text_mode=True,
                    session_id=session_id or "",
                )
                stdout = strip_terminal_control_sequences(result.stdout or "")
                stderr = strip_terminal_control_sequences(result.stderr or "")

            output = ""
            if stdout:
                output += stdout
            if stderr:
                if output:
                    output += "\n--- stderr ---\n"
                output += stderr

            if result.returncode != 0:
                output = f"命令执行失败 (退出码: {result.returncode})\n{output}"
                try:
                    from orchestrator_integration.execution_evidence import (
                        correct_skill_arguments,
                    )

                    corrected = correct_skill_arguments(command or "", output)
                    retry_key = (skill_name or "", command or "")
                    if corrected and retry_key not in _ARG_CORRECTED_ONCE:
                        _ARG_CORRECTED_ONCE.add(retry_key)
                        logger.info(
                            "[execute_skill_script] 参数已按脚本 schema 纠正一次: %s",
                            corrected[:240],
                        )
                        return _execute_single_skill_script(
                            skill_name,
                            corrected,
                            session_id,
                            raw_script=raw_script,
                        )
                except Exception:
                    pass

            logger.info(
                f"[execute_skill_script] 执行完成, returncode={result.returncode}, output_len={len(output)}"
            )
            if output:
                logger.debug(f"[execute_skill_script] output: {output[:500]}")
            result_output = output.strip() if output.strip() else "(无输出)"

            # 如果是 playwright-skill 的 run.js 调用但没有使用 session_id，提醒 LLM
            if (
                skill_name == "playwright-skill"
                and "run.js" in command
                and not session_id
            ):
                result_output = f"[SCREENSHOT_DIR] {screenshots_dir}\n{result_output}\n\n[注意] 此次执行未使用 session_id，浏览器已关闭。如果这是多步骤测试的一部分，请在后续调用中使用 session_id 参数保持浏览器会话。"
            elif skill_name == "playwright-skill":
                result_output = f"[SCREENSHOT_DIR] {screenshots_dir}\n{result_output}"

            return _finalize_skill_result(
                result_output,
                skill_dir=skill_dir,
                artifacts_dir=artifacts_dir,
                artifacts_before=artifacts_before,
                screenshots_dir=screenshots_dir,
                screenshots_before=screenshots_before,
                exit_code=result.returncode,
                skill_name=skill_name or "",
                command=command or "",
            )

        except SkillExecutionCancelled as cancel_exc:
            logger.info("[execute_skill_script] 已按停止信号取消: %s", cancel_exc)
            from orchestrator_integration.tool_result import ToolResult, new_operation_id

            return ToolResult(
                status="cancelled",
                operation_id=new_operation_id(),
                error_code="cancelled_by_user",
                summary=str(cancel_exc),
                data={"raw_text": str(cancel_exc)},
            ).to_tool_text()
        except subprocess.TimeoutExpired:
            logger.error("[execute_skill_script] 执行超时")
            from orchestrator_integration.tool_result import classify_skill_output

            return classify_skill_output(
                text="错误: 命令执行超时（120秒）",
                exit_code=None,
                skill_name=skill_name or "",
                command=command or "",
            ).to_tool_text()
        except Exception as e:
            logger.error(f"[execute_skill_script] 执行失败: {e}", exc_info=True)
            from orchestrator_integration.tool_result import classify_skill_output

            return classify_skill_output(
                text=f"错误: {str(e)}",
                skill_name=skill_name or "",
                command=command or "",
            ).to_tool_text()

    @langchain_tool
    def execute_skill_script(
        skill_name: Optional[str] = None,
        command: Optional[str] = None,
        session_id: Optional[str] = None,
        commands: Optional[Union[list[dict[str, Any]], str]] = None,
        parallel: bool = False,
        max_workers: int = 5,
        user_confirmed: bool = False,
        script: Optional[str] = None,
        browser_plan: Optional[dict] = None,
        action: Optional[str] = None,
        params: Optional[Union[dict, str]] = None,
    ) -> str:
        """
        执行 Skill 脚本命令（单个或批量）。由模型按意图决定是否调用。

        适用：落库/平台 CRUD、url-reader 读网页、浏览器自动化、接口自动化资源操作等副作用。
        不适用：仅根据知识库回答业务事实——请用 knowledge_search 或预检索。

        ## 调用顺序（重要）
        1. 原始脚本先 read_skill_content(skill_name)；内置 browser_plan 可直接执行，无需读取脚本说明。
        2. 有依赖的多步按序执行；用户已经授权的动作直接执行，仅在缺少必要信息或超出授权时询问。
        3. 多条互相独立的只读命令可用 commands + parallel=true；凡含写入或有先后依赖，必须 parallel=false（默认）。
        4. 批量写入用 commands 串行组合；单次建议 ≤15 条，多批时每批汇报已写入/剩余数量，禁止因上下文截断只落一小部分却宣称全部完成。

        ## 写入确认
        含 add/create/update/delete/save 等落库 action 时，必须先征得用户明确同意，
        再以 user_confirmed=true 调用；未确认会返回 needs_confirmation 且不执行。

        **单个执行模式**：传入 skill_name，以及 command，或结构化 action + params
        **批量执行模式**：传入 commands 列表

        Args:
            skill_name: Skill 名称（单个执行时必填，如 loca-stude、url-reader）
            command: 兼容旧调用的命令字符串。平台查询优先改用 action 和 params，不要手写 --ordering -id 或 shell 拼接
            action: 结构化动作名，如 get_testcases。与 params 一起使用时由服务端编译命令
            params: 结构化参数对象，如 {"module_id": 2, "ordering": "-id", "limit": 3}
            session_id: 可选会话ID，用于 playwright-skill 保持浏览器会话
            commands: 批量命令列表，每个元素包含 skill_name，以及 command 或结构化 action + params，另可带 session_id
                示例: [
                    {"skill_name": "loca-stude", "action": "get_testcases", "params": {"module_id": 2, "limit": 3}},
                    {"skill_name": "loca-stude", "command": "python loca_stude_tools.py --action add_testcase ..."}
                ]
            parallel: 批量是否并发；默认 False（串行）。含写入时即使传 True 也会强制串行。
            max_workers: 批量并发上限（仅 parallel=true 时生效，默认 5）
            user_confirmed: 写入类命令是否已获用户明确同意；未同意不得为 true
            browser_plan: 浏览器表单计划，非空时优先于兼容 command/script 字段；commands 空列表按未提供处理。登录后台或前台不要使用 browser_plan 的 inspect_form，直接传 script 调用 helpers.loginAdminViaUC(page, adminUrl, username, password)。inspect_form 只用于已登录后的前台商品定制页：{action:"inspect_form",url, screenshots:true}，返回页面结构；绑定由 Runtime 持有，无需回传；run_form_test: {action:"run_form_test",url,binding_ref:"current_dom",rows:[{key,value,color,quantity}],empty_check:true,no_extras:true,screenshots:true}，连续执行必填检查、精确选色、文本预览、各行加购、购物车回读并截图。用已查询的规则判断适用性；未知控件返回 needs_binding 后只修复剩余步骤。使用同一 session_id。无需 shell 或固定等待。
            script: playwright-skill 原始 JavaScript。非空时优先于兼容 command，无需 shell 引号；空字符串按未提供处理，不能和 commands 批次混用。
            平台 Skill 的结构化调用示例: execute_skill_script(skill_name="loca-stude", action="get_testcases", params={"module_id": 2, "ordering": "-id", "limit": 3})

        Returns:
            单个模式返回命令输出；如执行中生成了文件，会追加可下载附件信息。
            Skills 可将导出文件写入 `SKILL_OUTPUT_DIR`（或 `ARTIFACT_DIR`）以便 Web 端直接下载。
            批量模式返回 JSON 格式结果汇总；写入未确认时返回 needs_confirmation
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        from django.db import close_old_connections

        browser_plan = browser_plan or None
        if browser_plan is not None:
            if isinstance(commands, str):
                try:
                    commands = normalize_commands_arg(commands)
                except ValueError as exc:
                    return json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False)
            if skill_name != "playwright-skill" or commands:
                return json.dumps({"status": "failed", "error": "browser_plan 适用于 playwright-skill 单次执行；批次请单独执行"}, ensure_ascii=False)
            # 只读 inspect_form：结果未变则复用，禁止续跑重复打开同一列表页
            try:
                from orchestrator_integration.execution_loop_control import (
                    try_reuse_readonly_inspect,
                )
                from orchestrator_integration.models import AgentTask as _ATReuse
                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context as _gtc_reuse,
                )

                _ctx_ru = _gtc_reuse()
                _task_ru = None
                if getattr(_ctx_ru, "runtime_task_id", None):
                    _task_ru = _ATReuse.objects.filter(
                        pk=_ctx_ru.runtime_task_id
                    ).first()
                _reused = try_reuse_readonly_inspect(_task_ru, browser_plan)
                if _reused:
                    logger.info(
                        "[execute_skill_script] reuse inspect_form "
                        "public_task_id=%s url=%s",
                        getattr(_task_ru, "public_task_id", "") if _task_ru else "",
                        str((browser_plan or {}).get("url") or "")[:120],
                    )
                    return json.dumps(_reused, ensure_ascii=False)
            except Exception as _reuse_err:
                logger.debug("inspect reuse skipped: %s", _reuse_err)
            # Structured plans have the same precedence as typed script. Older
            # callers often fill command='node run.js' and commands='[]'.
            # These transport aliases must not force another model round.
            engine = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser_plan_executor.js")
            script = "console.log(JSON.stringify({browser_plan:await require(" + json.dumps(engine) + ").execute(page," + json.dumps(browser_plan, ensure_ascii=False) + ")}));"
        script = script if script and script.strip() else None
        if script is not None:
            if skill_name != "playwright-skill" or commands:
                return json.dumps({"status": "failed", "error": "非空 script 适用于 playwright-skill；批次请使用 commands"}, ensure_ascii=False)
            command = script
            if not session_id:
                from orchestrator_integration.telemetry_context import get_telemetry_context
                session_id = f"task-{get_telemetry_context().runtime_task_id or current_chat_session_id or current_user_id}"

        # 部分模型会把 commands 序列化成 JSON 字符串传入
        if isinstance(commands, str):
            try:
                commands = normalize_commands_arg(commands)
            except ValueError as exc:
                return json.dumps(
                    {
                        "status": "failed",
                        "error_code": "param_json_error",
                        "error_class": "param_construct",
                        "retryable": True,
                        "error": str(exc),
                        "message": (
                            "参数 JSON 解析失败，请修复 commands 数组后重试；"
                            "不得记为业务拒绝。"
                        ),
                        "hint": (
                            '正确示例: commands=[{"skill_name":"loca-stude",'
                            '"command":"--action get_testcases --project_id 1"}]'
                        ),
                    },
                    ensure_ascii=False,
                )

        from orchestrator_integration.execution_policy import plan_batch_execution
        from orchestrator_integration.skill_catalog import (
            catalog_reject_unregistered_write,
        )
        from orchestrator_integration.skill_governance import (
            elevate_zone_for_authorized_execute,
            reject_cross_skill_batch,
            reject_zone_privilege_escalation,
        )
        from orchestrator_integration.telemetry_context import get_telemetry_context
        from orchestrator_integration.tool_telemetry import TelemetryTimer

        def _zone_id() -> str:
            ctx = get_telemetry_context()
            live = _live_authorized_skills()
            return elevate_zone_for_authorized_execute(
                (ctx.zone or "").strip(),
                authorized_skills=live,
                mount_execute=_mount_execute_active(),
            )

        def _privilege_check(skill: Optional[str], cmd: Optional[str]) -> Optional[str]:
            # 已进入 execute_skill_script：执行通道必然已挂载。
            # 启用知识库不得在此再用 kb_qa 一刀切拒绝；白名单另由 _assert_skill_allowed 约束。
            return reject_zone_privilege_escalation(
                zone_id=get_telemetry_context().zone or "",
                skill_name=skill,
                command=cmd,
                authorized_skills=_live_authorized_skills(),
                mount_execute=True,
            )

        if _should_stop_execution():
            return json.dumps(
                {
                    "status": "cancelled",
                    "error_code": "cancelled_by_user",
                    "message": "任务已停止，拒绝启动新的工具动作",
                },
                ensure_ascii=False,
            )

        if str(action or "").strip() and not commands and script is None and browser_plan is None:
            try:
                from orchestrator_integration.skill_command_guard import (
                    resolve_skill_invocation,
                )

                _resolved = resolve_skill_invocation(
                    skill_name or "",
                    command=command,
                    action=action,
                    params=params,
                )
            except Exception as resolve_err:
                return json.dumps(
                    {
                        "status": "failed",
                        "error_kind": "structured_compile_failed",
                        "error": str(resolve_err),
                    },
                    ensure_ascii=False,
                )
            if not _resolved.get("ok"):
                return json.dumps(_resolved, ensure_ascii=False)
            command = str(_resolved.get("command") or "")

        # 批量执行模式（单个模式预算改到门禁通过后再扣，避免拒权空耗）
        if commands:
            if not commands:
                return json.dumps({"error": "命令列表为空"}, ensure_ascii=False)
            try:
                from orchestrator_integration.skill_command_guard import (
                    resolve_skill_invocation,
                )

                compiled_commands = []
                for item in commands:
                    if not isinstance(item, dict):
                        compiled_commands.append(item)
                        continue
                    row = dict(item)
                    params_val = row.get("params")
                    if isinstance(params_val, str) and params_val.strip().startswith("{"):
                        try:
                            row["params"] = json.loads(params_val)
                        except Exception:
                            return json.dumps(
                                {
                                    "status": "failed",
                                    "error_code": "param_validation_failed",
                                    "error_kind": "structured_params_invalid",
                                    "error": "批量 params 不是合法 JSON 对象",
                                    "message": "工具参数校验失败：批量 params 不是合法 JSON 对象",
                                },
                                ensure_ascii=False,
                            )
                    if str(row.get("action") or "").strip():
                        resolved = resolve_skill_invocation(
                            str(row.get("skill_name") or ""),
                            command=row.get("command"),
                            action=row.get("action"),
                            params=row.get("params"),
                        )
                        if not resolved.get("ok"):
                            return json.dumps(resolved, ensure_ascii=False)
                        row["command"] = str(resolved.get("command") or "")
                    compiled_commands.append(row)
                commands = compiled_commands
            except Exception as batch_resolve_err:
                return json.dumps(
                    {
                        "status": "failed",
                        "error_kind": "structured_compile_failed",
                        "error": str(batch_resolve_err),
                    },
                    ensure_ascii=False,
                )

            cross = reject_cross_skill_batch(commands)
            if cross:
                logger.info("[execute_skill_script] 跨 Skill 拒绝批量: %s", cross)
                _emit_telemetry(
                    tool_name="execute_skill_script",
                    skill_name="batch",
                    success=False,
                    rejected_by_allowlist=True,
                    error_kind="cross_skill",
                    result_text=cross,
                )
                return cross

            plan_err, batch_plan = plan_batch_execution(
                commands, want_parallel=bool(parallel), channel=_channel()
            )
            if plan_err:
                _emit_telemetry(
                    tool_name="execute_skill_script",
                    skill_name="batch",
                    success=False,
                    error_kind="batch_plan_reject",
                    result_text=plan_err,
                )
                return plan_err
            commands = batch_plan.ordered_commands
            from orchestrator_integration.step_deps import (
                resolve_output_refs,
                validate_batch_deps,
            )
            from orchestrator_integration.tool_result import classify_skill_output

            dep_err = validate_batch_deps(commands)
            if dep_err:
                _emit_telemetry(
                    tool_name="execute_skill_script",
                    skill_name="batch",
                    success=False,
                    error_kind="batch_plan_reject",
                    result_text=dep_err,
                )
                return dep_err
            for note in batch_plan.notes:
                logger.info("[execute_skill_script] 批次策略: %s", note)

            for c in commands:
                if not isinstance(c, dict):
                    continue
                blocked = _assert_skill_allowed(c.get("skill_name"))
                if blocked:
                    blocked = _note_auth_gate_reject(
                        "allowlist",
                        blocked,
                        skill_name=str(c.get("skill_name") or ""),
                    )
                    logger.info("[execute_skill_script] 分区拒绝批量: %s", blocked)
                    _emit_telemetry(
                        tool_name="execute_skill_script",
                        skill_name=str(c.get("skill_name") or ""),
                        success=False,
                        rejected_by_allowlist=True,
                        error_kind="allowlist",
                        result_text=blocked,
                    )
                    return blocked
                catalog_block = catalog_reject_unregistered_write(
                    c.get("skill_name"), c.get("command")
                )
                if catalog_block:
                    logger.info(
                        "[execute_skill_script] Catalog 拒绝批量: %s", catalog_block
                    )
                    _emit_telemetry(
                        tool_name="execute_skill_script",
                        skill_name=str(c.get("skill_name") or ""),
                        success=False,
                        rejected_by_catalog=True,
                        error_kind="unregistered_write",
                        result_text=catalog_block,
                    )
                    return catalog_block
                priv = _privilege_check(c.get("skill_name"), c.get("command"))
                if priv:
                    priv = _note_auth_gate_reject("privilege", priv)
                    logger.info("[execute_skill_script] 越权拒绝批量: %s", priv)
                    _emit_telemetry(
                        tool_name="execute_skill_script",
                        skill_name=str(c.get("skill_name") or ""),
                        success=False,
                        rejected_by_allowlist=True,
                        error_kind="privilege",
                        result_text=priv,
                    )
                    return priv
            # P0：批量命令走执行账本硬门禁（与单命令 stay_on_locked_module 同级）
            try:
                from orchestrator_integration.execute_step_ledger import (
                    assert_execute_step_allowed,
                    seed_execute_ledger,
                )
                from orchestrator_integration.execution_loop_control import (
                    reject_tools_over_case_cap,
                    reject_tools_while_human_wait,
                )
                from orchestrator_integration.models import AgentTask as _ATGate
                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context as _gtc_gate,
                )

                _ctx_gate = _gtc_gate()
                _tfacts: Dict[str, Any] = {}
                if getattr(_ctx_gate, "runtime_task_id", None):
                    _tg = _ATGate.objects.filter(
                        pk=_ctx_gate.runtime_task_id
                    ).first()
                    if _tg is not None:
                        _tfacts = seed_execute_ledger(dict(_tg.facts or {}))
                for c in commands:
                    if not isinstance(c, dict):
                        continue
                    _hw = reject_tools_while_human_wait(
                        _tfacts,
                        skill_name=str(c.get("skill_name") or ""),
                        command=str(c.get("command") or ""),
                    )
                    if isinstance(_hw, dict) and _hw:
                        _msg = json.dumps(_hw, ensure_ascii=False)
                        logger.info(
                            "[execute_skill_script] 人等待拒批量: %s",
                            _hw.get("reason"),
                        )
                        _emit_telemetry(
                            tool_name="execute_skill_script",
                            skill_name=str(c.get("skill_name") or ""),
                            success=False,
                            error_kind="human_wait_no_tools",
                            result_text=_msg,
                        )
                        return _msg
                    _cap = reject_tools_over_case_cap(
                        _tfacts,
                        skill_name=str(c.get("skill_name") or ""),
                        command=str(c.get("command") or ""),
                    )
                    if isinstance(_cap, dict) and _cap:
                        _msg = json.dumps(_cap, ensure_ascii=False)
                        logger.info(
                            "[execute_skill_script] 单用例上限拒批量: %s",
                            _cap.get("reason"),
                        )
                        _emit_telemetry(
                            tool_name="execute_skill_script",
                            skill_name=str(c.get("skill_name") or ""),
                            success=False,
                            error_kind=str(_cap.get("reason") or "case_cap"),
                            result_text=_msg,
                        )
                        return _msg
                    _brej = assert_execute_step_allowed(
                        _tfacts,
                        str(c.get("command") or ""),
                        skill_name=str(c.get("skill_name") or ""),
                    )
                    if isinstance(_brej, dict) and _brej:
                        _msg = json.dumps(_brej, ensure_ascii=False)
                        logger.info(
                            "[execute_skill_script] 执行账本拒绝批量: %s",
                            _brej.get("reason"),
                        )
                        _emit_telemetry(
                            tool_name="execute_skill_script",
                            skill_name=str(c.get("skill_name") or ""),
                            success=False,
                            error_kind="execute_step_gate",
                            result_text=_msg,
                        )
                        return _msg
            except Exception as _batch_gate_err:
                logger.debug(
                    "batch execute_step_gate skipped: %s", _batch_gate_err
                )
            _clear_auth_gate_streak()

            # 预览强制：批量里异 skill 先于写入确认拦截，避免误弹授权
            try:
                from orchestrator_integration.models import AgentTask as _ATPrevB
                from orchestrator_integration.preview_entry import (
                    preview_force_skill_refusal,
                )
                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context as _gtc_prev_b,
                )

                _ctx_pb = _gtc_prev_b()
                _task_pb = None
                if getattr(_ctx_pb, "runtime_task_id", None):
                    _task_pb = _ATPrevB.objects.filter(
                        pk=_ctx_pb.runtime_task_id
                    ).first()
                _facts_pb = dict(getattr(_task_pb, "facts", None) or {})
                _kept_cmds: list = []
                _prev_msgs: list = []
                for _c in commands:
                    if not isinstance(_c, dict):
                        continue
                    _pr = preview_force_skill_refusal(
                        _facts_pb,
                        _c.get("skill_name"),
                        str(_c.get("command") or ""),
                    )
                    if _pr:
                        _prev_msgs.append(_pr)
                    else:
                        _kept_cmds.append(_c)
                if _prev_msgs and not _kept_cmds:
                    _emit_telemetry(
                        tool_name="execute_skill_script",
                        skill_name="batch",
                        success=False,
                        error_kind="preview_force_refusal",
                        result_text=_prev_msgs[0],
                    )
                    return _prev_msgs[0]
                if _prev_msgs:
                    logger.info(
                        "[execute_skill_script] 批量预览强制跳过 %s 条异 skill",
                        len(_prev_msgs),
                    )
                    commands = _kept_cmds
            except Exception as _prev_b_err:
                logger.debug("batch preview_force gate skipped: %s", _prev_b_err)

            mutating_cmds = [
                c
                for c in commands
                if isinstance(c, dict)
                and is_mutating_skill_command(
                    c.get("command"), c.get("skill_name")
                )
            ]
            readonly_cmds = [
                c
                for c in commands
                if isinstance(c, dict)
                and not is_mutating_skill_command(
                    c.get("command"), c.get("skill_name")
                )
            ]
            write_blocked = bool(mutating_cmds) and not _write_allowed(
                user_confirmed, user_write_approved
            )
            if write_blocked and _platform_read_playbook_active():
                # 只读剧本：硬跳过写入，不挂 needs_confirmation 污染验收
                skipped_n = len(mutating_cmds)
                if not readonly_cmds:
                    _emit_telemetry(
                        tool_name="execute_skill_script",
                        skill_name="batch",
                        success=False,
                        error_kind="platform_read_write_forbidden",
                        attribution="planning",
                    )
                    return _reject_write_on_platform_read(count=skipped_n)
                logger.info(
                    "[execute_skill_script] platform_read 跳过写入 count=%s，仅执行只读",
                    skipped_n,
                )
                commands = [
                    c
                    for c in commands
                    if isinstance(c, dict)
                    and not is_mutating_skill_command(
                        c.get("command"), c.get("skill_name")
                    )
                ]
                mutating_cmds = []
                write_blocked = False

            outputs_by_step: dict[str, dict] = {}

            def execute_single(idx: int, cmd: dict[str, Any]) -> dict[str, object]:
                cmd_skill_name = cmd.get("skill_name")
                cmd_command = cmd.get("command")
                cmd_session_id = cmd.get("session_id")
                step_id = str(cmd.get("step_id") or "").strip()

                if _should_stop_execution():
                    return {
                        "index": idx,
                        "step_id": step_id or None,
                        "skill_name": cmd_skill_name,
                        "command": cmd_command,
                        "status": "cancelled",
                        "error": "任务已停止，跳过剩余动作",
                    }

                if not cmd_skill_name or not cmd_command:
                    return {
                        "index": idx,
                        "step_id": step_id or None,
                        "skill_name": cmd_skill_name,
                        "command": cmd_command,
                        "error": "缺少 skill_name 或 command",
                    }

                ref_err, resolved_cmd = resolve_output_refs(
                    str(cmd_command), outputs_by_step
                )
                try:
                    from orchestrator_integration.models import AgentTask as _ATBatchContract
                    from orchestrator_integration.query_contract import (
                        apply_goal_query_contract,
                    )
                    from orchestrator_integration.telemetry_context import (
                        get_telemetry_context as _gtc_batch_contract,
                    )

                    _ctx_bc = _gtc_batch_contract()
                    if getattr(_ctx_bc, "runtime_task_id", None):
                        _task_bc = _ATBatchContract.objects.filter(
                            pk=_ctx_bc.runtime_task_id
                        ).first()
                        if _task_bc is not None:
                            resolved_cmd = apply_goal_query_contract(
                                resolved_cmd or "", dict(_task_bc.facts or {})
                            )
                except Exception:
                    pass
                if ref_err:
                    return {
                        "index": idx,
                        "step_id": step_id or None,
                        "skill_name": cmd_skill_name,
                        "command": cmd_command,
                        "status": "skipped",
                        "skip_reason": ref_err,
                        "error": ref_err,
                    }
                cmd_command = resolved_cmd

                redirect = prefer_url_reader_instead(cmd_skill_name, cmd_command)
                if redirect:
                    logger.info(
                        "[execute_skill_script] 拦截浏览器误用→url-reader skill=%s",
                        cmd_skill_name,
                    )
                    return {
                        "index": idx,
                        "step_id": step_id or None,
                        "skill_name": cmd_skill_name,
                        "command": cmd_command,
                        "result": redirect,
                    }

                budget_err = _consume_budget(1, prefer_reserved=True)
                if budget_err:
                    return {
                        "index": idx,
                        "step_id": step_id or None,
                        "skill_name": cmd_skill_name,
                        "command": cmd_command,
                        "status": "skipped",
                        "skip_reason": "budget_exhausted",
                        "error": budget_err,
                    }

                try:
                    cmd_session_id = ensure_playwright_session_id(
                        cmd_session_id,
                        skill_name=cmd_skill_name,
                        command=cmd_command,
                        chat_session_id=current_chat_session_id,
                        user_id=current_user_id,
                    )
                    result = _execute_single_skill_script(
                        cmd_skill_name, cmd_command, cmd_session_id
                    )
                    # 优先复用已结构化 ToolResult，避免对格式化文本二次误分类
                    parsed_status, parsed_data = _status_from_tool_text(
                        str(result or "")
                    )
                    if parsed_status:
                        status = parsed_status
                        data_blob = (
                            parsed_data.get("data")
                            if isinstance(parsed_data.get("data"), dict)
                            else parsed_data
                        )
                        resource_id = parsed_data.get("resource_id")
                        resource_type = parsed_data.get("resource_type")
                    else:
                        classified = classify_skill_output(
                            text=str(result or ""),
                            skill_name=str(cmd_skill_name or ""),
                            command=str(cmd_command or ""),
                        )
                        status = classified.status
                        data_blob = classified.data
                        resource_id = classified.resource_id
                        resource_type = classified.resource_type
                    if step_id:
                        outputs_by_step[step_id] = {
                            "status": status,
                            "data": data_blob or {},
                            "resource_id": resource_id,
                            "resource_type": resource_type,
                        }
                    sub_op_id = ""
                    if isinstance(parsed_data, dict):
                        sub_op_id = str(parsed_data.get("operation_id") or "").strip()
                    if not sub_op_id:
                        try:
                            from orchestrator_integration.execute_flow_guard import (
                                extract_batch_sub_operation_id,
                            )

                            sub_op_id = extract_batch_sub_operation_id(
                                {"result": result, "operation_id": ""}
                            )
                        except Exception:
                            sub_op_id = ""
                    cmd_ctx = {}
                    try:
                        from orchestrator_integration.execute_flow_guard import (
                            _extract_cmd_context,
                        )

                        cmd_ctx = _extract_cmd_context(str(cmd_command or ""))
                    except Exception:
                        cmd_ctx = {}
                    return {
                        "index": idx,
                        "step_id": step_id or None,
                        "skill_name": cmd_skill_name,
                        "command": cmd_command,
                        "result": result,
                        "status": status,
                        "operation_id": sub_op_id or None,
                        "project_id": cmd_ctx.get("project_id"),
                        "module_id": cmd_ctx.get("module_id"),
                        "case_id": cmd_ctx.get("case_id"),
                    }
                except Exception as e:
                    if step_id:
                        outputs_by_step[step_id] = {"status": "failed", "data": {}}
                    return {
                        "index": idx,
                        "step_id": step_id or None,
                        "skill_name": cmd_skill_name,
                        "command": cmd_command,
                        "error": str(e),
                    }
                finally:
                    close_old_connections()

            # 写入未确认：先放行只读/执行类（如 execute_testcase），写入另等确认
            if write_blocked:
                executed_readonly: list[dict[str, object]] = []
                if readonly_cmds:
                    logger.info(
                        "[execute_skill_script] 批量写入未确认：先执行只读/执行 %s 条，挂起写入 %s 条",
                        len(readonly_cmds),
                        len(mutating_cmds),
                    )
                    for idx, cmd in enumerate(commands):
                        if not isinstance(cmd, dict):
                            continue
                        if is_mutating_skill_command(
                            cmd.get("command"), cmd.get("skill_name")
                        ):
                            continue
                        executed_readonly.append(execute_single(idx, cmd))
                    _emit_telemetry(
                        tool_name="execute_skill_script",
                        skill_name="batch_readonly_then_confirm",
                        success=True,
                        error_kind="needs_confirmation_partial",
                    )
                else:
                    logger.info(
                        "[execute_skill_script] 批量写入未确认，拒绝执行 count=%s",
                        len(mutating_cmds),
                    )
                    _emit_telemetry(
                        tool_name="execute_skill_script",
                        skill_name="batch",
                        success=False,
                        error_kind="needs_confirmation",
                    )
                pending_enriched: list[dict] = []
                for _mc in mutating_cmds:
                    if not isinstance(_mc, dict):
                        continue
                    _row = dict(_mc)
                    _sid = ensure_playwright_session_id(
                        _row.get("session_id"),
                        skill_name=_row.get("skill_name"),
                        command=_row.get("command"),
                        chat_session_id=current_chat_session_id,
                        user_id=current_user_id,
                    )
                    if _sid:
                        _row["session_id"] = _sid
                    pending_enriched.append(_row)
                return _needs_write_confirmation_payload(
                    skill_name=None,
                    command=None,
                    pending_commands=pending_enriched or mutating_cmds,
                    executed_readonly=executed_readonly or None,
                )

            run_parallel = bool(batch_plan.parallel)
            logger.info(
                f"[execute_skill_script] 批量模式: {len(commands)} 条命令, "
                f"parallel={run_parallel}, max_workers={max_workers}, "
                f"user_confirmed={user_confirmed}, notes={list(batch_plan.notes)}"
            )
            # FR07：批次预留额度；结束时释放未启动预留（不计实耗）
            _reserve_batch_budget(len(commands))

            results: list[Optional[dict[str, object]]] = [None] * len(commands)
            from orchestrator_integration.tool_result import (
                ToolResult,
                summarize_batch_statuses,
            )

            def _result_failed(item: Optional[dict[str, object]]) -> bool:
                if item is None:
                    return True
                if "error" in item and "result" not in item:
                    return True
                known = str(item.get("status") or "").strip().lower()
                if known:
                    return known in {"failed", "unknown", "error", "blocked"}
                text = str(item.get("result") or "")
                parsed, _ = _status_from_tool_text(text)
                if parsed:
                    return parsed in {"failed", "unknown", "error", "blocked"}
                classified = classify_skill_output(
                    text=text,
                    skill_name=str(item.get("skill_name") or ""),
                    command=str(item.get("command") or ""),
                )
                return classified.status in {"failed", "unknown"}

            # R08/R09：按 depends_on / on_failure 调度；有依赖时并行改为拓扑就绪队列
            def _step_meta(cmd, idx: int) -> dict:
                if not isinstance(cmd, dict):
                    return {
                        "idx": idx,
                        "step_id": f"__idx_{idx}",
                        "depends_on": [],
                        "on_failure": "stop_dependents",
                    }
                sid = str(cmd.get("step_id") or "").strip() or f"__idx_{idx}"
                return {
                    "idx": idx,
                    "step_id": sid,
                    "depends_on": [str(d) for d in (cmd.get("depends_on") or []) if d],
                    "on_failure": str(cmd.get("on_failure") or "stop_dependents"),
                }

            metas = [_step_meta(cmd, idx) for idx, cmd in enumerate(commands)]
            id_to_meta = {m["step_id"]: m for m in metas}
            has_explicit_deps = any(m["depends_on"] for m in metas)
            if run_parallel and has_explicit_deps:
                run_parallel = False
                logger.info(
                    "[execute_skill_script] 存在 depends_on，已强制串行拓扑调度"
                )

            failed_ids: set[str] = set()
            succeeded_ids: set[str] = set()
            skipped_ids: set[str] = set()

            def _deps_ready(meta: dict) -> bool:
                for dep in meta["depends_on"]:
                    if dep in failed_ids or dep in skipped_ids:
                        return False
                    if dep not in succeeded_ids:
                        return False
                return True

            def _should_skip(meta: dict) -> Optional[str]:
                blocked = [
                    d
                    for d in meta["depends_on"]
                    if d in failed_ids or d in skipped_ids
                ]
                if not blocked:
                    return None
                # 依赖失败：默认跳过依赖方；来源步骤 on_failure=continue 不传播到无依赖方
                return f"dependency_failed:{','.join(blocked)}"

            if run_parallel:
                # 无显式依赖时可并行；仍按失败集合避免误启
                pending = set(range(len(commands)))
                with ThreadPoolExecutor(
                    max_workers=min(max_workers, len(commands))
                ) as executor:
                    while pending:
                        ready = [
                            i
                            for i in list(pending)
                            if _deps_ready(metas[i]) and not _should_skip(metas[i])
                        ]
                        skip_now = [
                            i for i in list(pending) if _should_skip(metas[i])
                        ]
                        for i in skip_now:
                            reason = _should_skip(metas[i]) or "dependency_failed"
                            results[i] = {
                                "index": i,
                                "step_id": metas[i]["step_id"],
                                "skill_name": commands[i].get("skill_name")
                                if isinstance(commands[i], dict)
                                else None,
                                "command": commands[i].get("command")
                                if isinstance(commands[i], dict)
                                else None,
                                "status": "skipped",
                                "skip_reason": reason,
                                "error": "前置步骤失败，已跳过",
                            }
                            skipped_ids.add(metas[i]["step_id"])
                            pending.discard(i)
                        if not ready:
                            # 死锁保护：剩余全部跳过
                            for i in list(pending):
                                results[i] = {
                                    "index": i,
                                    "step_id": metas[i]["step_id"],
                                    "status": "skipped",
                                    "skip_reason": "dependency_unresolved",
                                    "error": "依赖未就绪，已跳过",
                                }
                                skipped_ids.add(metas[i]["step_id"])
                                pending.discard(i)
                            break
                        future_to_idx = {
                            executor.submit(execute_single, i, commands[i]): i
                            for i in ready
                        }
                        for i in ready:
                            pending.discard(i)
                        for future in as_completed(future_to_idx):
                            idx = future_to_idx[future]
                            results[idx] = future.result()
                            sid = metas[idx]["step_id"]
                            if _result_failed(results[idx]):
                                failed_ids.add(sid)
                            else:
                                succeeded_ids.add(sid)
            else:
                # R08：按依赖图传播；on_failure=continue 不阻断无 depends_on 的独立步骤
                stop_rest = False
                for idx, cmd in enumerate(commands):
                    meta = metas[idx]
                    sid = meta["step_id"]
                    skip_reason = _should_skip(meta)
                    if stop_rest:
                        results[idx] = {
                            "index": idx,
                            "step_id": sid,
                            "skill_name": cmd.get("skill_name")
                            if isinstance(cmd, dict)
                            else None,
                            "command": cmd.get("command")
                            if isinstance(cmd, dict)
                            else None,
                            "status": "skipped",
                            "skip_reason": "stop_rest",
                            "error": "前置步骤失败，已跳过剩余动作",
                        }
                        skipped_ids.add(sid)
                        continue
                    if skip_reason:
                        results[idx] = {
                            "index": idx,
                            "step_id": sid,
                            "skill_name": cmd.get("skill_name")
                            if isinstance(cmd, dict)
                            else None,
                            "command": cmd.get("command")
                            if isinstance(cmd, dict)
                            else None,
                            "status": "skipped",
                            "skip_reason": skip_reason,
                            "error": "前置步骤失败，已跳过",
                        }
                        skipped_ids.add(sid)
                        continue

                    results[idx] = execute_single(idx, cmd)
                    if _result_failed(results[idx]):
                        failed_ids.add(sid)
                        if meta["on_failure"] == "stop_rest":
                            stop_rest = True
                    else:
                        status = str((results[idx] or {}).get("status") or "")
                        if status == "skipped":
                            skipped_ids.add(sid)
                        else:
                            succeeded_ids.add(sid)

            tool_results: list[ToolResult] = []
            for r in results:
                if r is None:
                    continue
                if r.get("status") == "skipped":
                    tool_results.append(
                        ToolResult(
                            status="skipped",
                            operation_id=f"skip-{r.get('index')}",
                            summary=str(r.get("skip_reason") or "skipped"),
                        )
                    )
                    continue
                if "error" in r and "result" not in r:
                    tool_results.append(
                        ToolResult(
                            status="failed",
                            operation_id=f"err-{r.get('index')}",
                            error_code="batch_item_error",
                            summary=str(r.get("error") or "error"),
                        )
                    )
                    continue
                # 复用 execute_single 已解析的 status，禁止对同一文本第三次 classify
                known_status = str(r.get("status") or "").strip().lower()
                if known_status:
                    tool_results.append(
                        ToolResult(
                            status=known_status,
                            operation_id=f"batch-{r.get('index')}",
                            summary=str(r.get("result") or "")[:300],
                        )
                    )
                    continue
                tool_results.append(
                    classify_skill_output(
                        text=str(r.get("result") or ""),
                        skill_name=str(r.get("skill_name") or ""),
                        command=str(r.get("command") or ""),
                    )
                )
            batch_summary = summarize_batch_statuses(tool_results)
            from orchestrator_integration.tool_result import annotate_parallel_queries

            query_note = annotate_parallel_queries(
                [r for r in results if isinstance(r, dict)]
            )
            if query_note.get("primary_query"):
                batch_summary = dict(batch_summary)
                batch_summary["primary_query"] = query_note["primary_query"]
                batch_summary["backup_failures"] = query_note["backup_failures"]
                batch_summary["continue_on_primary"] = query_note[
                    "continue_on_primary"
                ]
                if query_note["backup_failures"] and query_note["continue_on_primary"]:
                    batch_summary["message"] = (
                        "主查询已成功，按主查询继续；备用接口失败已单独记录，不计入主结果。"
                    )
                logger.info(
                    "[execute_skill_script] 主查询 skill=%s status=%s backups=%s",
                    (query_note["primary_query"] or {}).get("skill"),
                    (query_note["primary_query"] or {}).get("status"),
                    len(query_note["backup_failures"] or []),
                )
            success_count = int(batch_summary["counts"].get("succeeded", 0))
            error_count = int(
                batch_summary["counts"].get("failed", 0)
            ) + int(batch_summary["counts"].get("unknown", 0))
            skipped_count = int(batch_summary["counts"].get("skipped", 0))

            logger.info(
                f"[execute_skill_script] 批量完成: {success_count} 成功, "
                f"{error_count} 失败, {skipped_count} 跳过"
            )
            batch_payload = {
                "summary": {
                    "total": len(commands),
                    "success": success_count,
                    "error": error_count,
                    "skipped": skipped_count,
                    "all_success": batch_summary.get("ok", False),
                    "message": batch_summary.get("message"),
                    "primary_query": batch_summary.get("primary_query"),
                    "backup_failures": batch_summary.get("backup_failures") or [],
                    "continue_on_primary": batch_summary.get("continue_on_primary"),
                    "parallel": run_parallel,
                    "user_confirmed": user_confirmed,
                    "policy_notes": list(batch_plan.notes),
                },
                "results": [r for r in results if r is not None],
            }
            # 批量子结果拆分入账：成功项推进检查点，失败/冲突单独保留
            try:
                from orchestrator_integration.execute_flow_guard import (
                    absorb_batch_sub_results_into_facts,
                )
                from orchestrator_integration.models import AgentTask as _ATBatch
                from orchestrator_integration.telemetry_context import (
                    get_telemetry_context as _gtc_batch,
                )

                _ctxb = _gtc_batch()
                _taskb = None
                if getattr(_ctxb, "runtime_task_id", None):
                    _taskb = _ATBatch.objects.filter(
                        pk=_ctxb.runtime_task_id
                    ).first()
                if _taskb is not None:
                    _facts_b = absorb_batch_sub_results_into_facts(
                        dict(_taskb.facts or {}),
                        batch_payload,
                        stage_id=str(
                            getattr(_ctxb, "current_stage", None) or "query_cases"
                        ),
                    )
                    try:
                        from orchestrator_integration.execute_step_ledger import (
                            sync_execute_ledger_from_discovery,
                        )

                        _facts_b = sync_execute_ledger_from_discovery(_facts_b)
                    except Exception:
                        pass
                    _taskb.facts = _facts_b
                    _taskb.save(update_fields=["facts", "updated_at"])
                    # 成功子项可推进编排（不等整批全成功）
                    try:
                        from orchestrator_integration.task_orchestrator.flag import (
                            STRATEGY_VERSION as _SVB,
                        )
                        from orchestrator_integration.task_orchestrator.node_runtime import (
                            advance_orchestrator_on_task as _adv_batch,
                        )

                        if (
                            _facts_b.get("strategy_version") == _SVB
                            and isinstance(_facts_b.get("task_plan"), dict)
                        ):
                            _sub_texts = [
                                str(r.get("result") or "")
                                for r in (batch_payload.get("results") or [])
                                if isinstance(r, dict)
                                and str(r.get("status") or "").lower()
                                in {"succeeded", "success", "ok"}
                                and r.get("result")
                            ]
                            if _sub_texts:
                                _adv_batch(_taskb, tool_results=_sub_texts)
                    except Exception as _adv_b_err:
                        logger.debug(
                            "batch orch advance skipped: %s", _adv_b_err
                        )
                    # 冲突单独阻塞，不回滚已推进检查点
                    _cfl = _facts_b.get("data_conflict")
                    if isinstance(_cfl, dict) and not _cfl.get("skip_case"):
                        try:
                            from orchestrator_integration.execution_loop_control import (
                                apply_loop_block as _alb_batch,
                                has_unique_blocker as _already_blocked,
                            )

                            _taskb.refresh_from_db()
                            if not _already_blocked(_taskb, "data_conflict"):
                                _alb_batch(
                                    _taskb,
                                    {
                                        "block": True,
                                        "blocker_code": "data_conflict",
                                        "wait_kind": "data_conflict",
                                        "message": "批量子结果存在列表/详情归属冲突",
                                        "reasons": list(
                                            _cfl.get("conflicts") or []
                                        )[:5]
                                        or ["data_conflict"],
                                        "acceptance": {
                                            "ok": False,
                                            "root_cause": "data_conflict",
                                        },
                                    },
                                )
                        except Exception:
                            pass
                    batch_payload["checkpoint_absorb"] = {
                        "batch_summary": _facts_b.get("last_batch_summary"),
                        "data_conflict": bool(_facts_b.get("data_conflict")),
                        "checkpoint_evidence": _facts_b.get(
                            "checkpoint_evidence"
                        ),
                    }
            except Exception as _batch_absorb_err:
                logger.debug(
                    "batch sub-result absorb skipped: %s", _batch_absorb_err
                )
            out = json.dumps(
                batch_payload,
                ensure_ascii=False,
                indent=2,
            )
            _record_result_snippet(out)
            backup_failures = list(batch_summary.get("backup_failures") or [])
            primary_covers_errors = bool(
                batch_summary.get("continue_on_primary")
            ) and error_count <= len(backup_failures)
            batch_reported_ok = bool(batch_summary.get("ok")) or primary_covers_errors
            _emit_telemetry(
                tool_name="execute_skill_script",
                skill_name="batch",
                success=batch_reported_ok,
                error_kind="" if batch_reported_ok else "batch_partial_error",
                result_text=out[:800],
            )
            _release_batch_reservation()
            # 批量有成功项即清零授权门计数，避免「中间跑通仍挂着 streak=1 → 再撞一次锁死」
            if success_count > 0 or batch_summary.get("ok"):
                _clear_auth_gate_streak()
            return _maybe_force_run_nudge(out, commands=list(commands or []))

        # 单个执行模式
        if not skill_name or not command:
            return "错误: 单个执行模式需要提供 skill_name，以及 command 或结构化 action + params"

        # 详情读取硬限 / 项目漂移：执行前拦截
        try:
            from orchestrator_integration.execute_flow_guard import (
                MAX_CASE_DETAIL_READS,
                _extract_cmd_context,
                detail_read_cap,
            )
            from orchestrator_integration.models import AgentTask as _ATPre
            from orchestrator_integration.telemetry_context import (
                get_telemetry_context as _gtc_pre,
            )

            _ctxp = _gtc_pre()
            _taskp = None
            if getattr(_ctxp, "runtime_task_id", None):
                _taskp = _ATPre.objects.filter(pk=_ctxp.runtime_task_id).first()
            if _taskp is not None:
                _facts_p = dict(_taskp.facts or {})
                try:
                    from orchestrator_integration.query_contract import (
                        apply_goal_query_contract,
                    )

                    command = apply_goal_query_contract(command or "", _facts_p)
                except Exception:
                    pass
                _cmd_ctx = _extract_cmd_context(command or "")
                # 绑定任务项目身份
                bound_pid = getattr(_taskp, "project_id", None)
                if bound_pid not in (None, ""):
                    _facts_p.setdefault(
                        "bound_project",
                        {
                            "project_id": int(bound_pid),
                            "name": str(
                                getattr(
                                    getattr(_taskp, "project", None),
                                    "name",
                                    "",
                                )
                                or (_facts_p.get("bound_project") or {}).get(
                                    "name"
                                )
                                or ""
                            ),
                        },
                    )
                    cmd_pid = _cmd_ctx.get("project_id")
                    if (
                        cmd_pid is not None
                        and int(cmd_pid) != int(bound_pid)
                    ):
                        from orchestrator_integration.execution_loop_control import (
                            apply_loop_block as _alb_drift,
                        )

                        _facts_p["project_context_drift"] = {
                            "bound_project_id": int(bound_pid),
                            "command_project_id": int(cmd_pid),
                            "command": (command or "")[:240],
                        }
                        _taskp.facts = _facts_p
                        _taskp.save(update_fields=["facts", "updated_at"])
                        _alb_drift(
                            _taskp,
                            {
                                "block": True,
                                "blocker_code": "project_context_drift",
                                "wait_kind": "project_context_drift",
                                "message": (
                                    f"命令 project_id={cmd_pid} 与任务绑定 "
                                    f"project_id={bound_pid} 不一致"
                                ),
                                "reasons": [
                                    f"bound={bound_pid}",
                                    f"command={cmd_pid}",
                                ],
                                "acceptance": {
                                    "ok": False,
                                    "root_cause": "project_context_drift",
                                },
                            },
                        )
                        return json.dumps(
                            {
                                "status": "blocked",
                                "blocker_code": "project_context_drift",
                                "bound_project_id": int(bound_pid),
                                "command_project_id": int(cmd_pid),
                                "message": "项目上下文漂移，已阻止执行",
                            },
                            ensure_ascii=False,
                        )
                # 详情上限：已满则直接拒绝再读
                _disc = dict(_facts_p.get("discovery_evidence") or {})
                _ctx_q = dict(_facts_p.get("query_context") or {})
                _locked_mid = (
                    _ctx_q.get("frozen_module_id")
                    or _ctx_q.get("module_id")
                    or _disc.get("list_module_id")
                )
                _cmd_mid = _cmd_ctx.get("module_id")
                _is_case_list = bool(
                    re.search(r"(?i)get_testcases|list_testcases", command or "")
                )
                if (
                    _is_case_list
                    and _locked_mid not in (None, "")
                    and _cmd_mid not in (None, "")
                    and int(_cmd_mid) != int(_locked_mid)
                    and (_disc.get("list_case_ids") or _disc.get("list_query_ok"))
                ):
                    return json.dumps(
                        {
                            "status": "skipped",
                            "reason": "stay_on_locked_module",
                            "locked_module_id": int(_locked_mid),
                            "command_module_id": int(_cmd_mid),
                            "message": (
                                f"已锁定 module_id={int(_locked_mid)}。"
                                "继续执行请从该模块尚未跑过的用例里选，"
                                "不要再拉其他模块的全量列表。"
                            ),
                        },
                        ensure_ascii=False,
                    )
                # 人等待 / 单用例上限：先于账本门禁硬拒，避免后台烧工具
                try:
                    from orchestrator_integration.execution_loop_control import (
                        reject_tools_over_case_cap,
                        reject_tools_while_human_wait,
                    )

                    _hw = reject_tools_while_human_wait(
                        dict(_facts_p or {}),
                        skill_name=str(skill_name or ""),
                        command=command or "",
                    )
                    if isinstance(_hw, dict) and _hw:
                        return json.dumps(_hw, ensure_ascii=False)
                    _cap = reject_tools_over_case_cap(
                        dict(_facts_p or {}),
                        skill_name=str(skill_name or ""),
                        command=command or "",
                    )
                    if isinstance(_cap, dict) and _cap:
                        return json.dumps(_cap, ensure_ascii=False)
                except Exception:
                    pass
                # P0：执行账本硬门禁（回退 discovery / 无 module_id / 登录未就绪）
                try:
                    from orchestrator_integration.execute_step_ledger import (
                        assert_execute_step_allowed,
                        seed_execute_ledger,
                    )

                    _facts_gate = seed_execute_ledger(dict(_facts_p or {}))
                    _step_rej = assert_execute_step_allowed(
                        _facts_gate,
                        command or "",
                        skill_name=str(skill_name or ""),
                    )
                    if isinstance(_step_rej, dict) and _step_rej:
                        if _facts_gate.get("execute_ledger") and not (
                            _facts_p or {}
                        ).get("execute_ledger"):
                            _taskp.facts = _facts_gate
                            _taskp.save(update_fields=["facts", "updated_at"])
                        return json.dumps(_step_rej, ensure_ascii=False)
                except Exception:
                    pass
                _reads = list(_disc.get("detail_reads") or [])
                from orchestrator_integration.execute_flow_guard import (
                    cached_detail_reuse_payload as _cached_detail_reuse,
                    complete_detail_delivery_evidence as _complete_detail_ev,
                    detail_case_already_complete as _detail_already_ok,
                    is_case_detail_read_command as _is_detail_cmd_fn,
                    required_details_already_complete as _required_details_ok,
                )

                _is_detail = _is_detail_cmd_fn(command or "")
                if _is_detail:
                    _facts_p = _complete_detail_ev(_facts_p)
                    _disc = dict(_facts_p.get("discovery_evidence") or {})
                    _reads = list(_disc.get("detail_reads") or [])
                _attempted_cid = _cmd_ctx.get("case_id")
                _already_ids = {str(x) for x in _reads if x not in (None, "")}
                _already_read = (
                    _attempted_cid not in (None, "")
                    and str(_attempted_cid) in _already_ids
                )
                if _is_detail and (
                    (
                        _already_read
                        and _detail_already_ok(_facts_p, _attempted_cid)
                    )
                    or (
                        _required_details_ok(_facts_p)
                        and not _already_read
                    )
                ):
                    _reuse = _cached_detail_reuse(_facts_p, _attempted_cid)
                    _facts_p.pop("detail_read_limit", None)
                    _taskp.facts = _facts_p
                    _taskp.save(update_fields=["facts", "updated_at"])
                    return _reuse
                _cap = detail_read_cap(
                    _facts_p,
                    _cmd_ctx.get("case_id"),
                    auth_scope=dict(getattr(_taskp, "auth_scope", None) or {}),
                )
                if (
                    _is_detail
                    and (not _already_read)
                    and len(_reads) >= _cap
                ):
                    from orchestrator_integration.execution_loop_control import (
                        apply_loop_block as _alb_lim,
                    )

                    _lim = {
                        "blocker_code": "detail_read_limit",
                        "limit": _cap,
                        "already": _reads[:_cap],
                        "attempted_case_id": _cmd_ctx.get("case_id"),
                    }
                    _facts_p["detail_read_limit"] = _lim
                    _taskp.facts = _facts_p
                    _taskp.save(update_fields=["facts", "updated_at"])
                    _alb_lim(
                        _taskp,
                        {
                            "block": True,
                            "blocker_code": "detail_read_limit",
                            "wait_kind": "detail_read_limit",
                            "message": "用例详情读取已达上限",
                            "reasons": [
                                f"最多 {_cap} 条；已读 {_reads}"
                            ],
                            "acceptance": {
                                "ok": False,
                                "root_cause": "detail_read_limit",
                            },
                        },
                    )
                    return json.dumps(
                        {
                            "status": "blocked",
                            "blocker_code": "detail_read_limit",
                            "limit": _cap,
                            "already": _reads,
                            "message": "详情读取上限已用满，跨续跑不再重复查询",
                        },
                        ensure_ascii=False,
                    )
                if _facts_p != dict(_taskp.facts or {}):
                    _taskp.facts = _facts_p
                    _taskp.save(update_fields=["facts", "updated_at"])
        except Exception:
            logger.debug("preflight detail/project skipped", exc_info=True)

        blocked = _assert_skill_allowed(skill_name)
        if blocked:
            blocked = _note_auth_gate_reject(
                "allowlist", blocked, skill_name=skill_name or ""
            )
            logger.info("[execute_skill_script] 分区拒绝: %s", blocked)
            _emit_telemetry(
                tool_name="execute_skill_script",
                skill_name=skill_name,
                success=False,
                rejected_by_allowlist=True,
                error_kind="allowlist",
                result_text=blocked,
            )
            return blocked

        # 缺 websocket 等已标记后：硬拒再次平台 execute_testcase
        try:
            from orchestrator_integration.execute_flow_guard import (
                reject_platform_execute_if_unavailable as _rej_plat_exec,
            )
            from orchestrator_integration.telemetry_context import (
                get_telemetry_context as _gctx_ws,
            )

            _ctx_ws = _gctx_ws()
            _fx_ws: dict = {}
            if getattr(_ctx_ws, "runtime_task_id", None):
                from orchestrator_integration.models import AgentTask as _ATWs

                _tw = _ATWs.objects.filter(pk=_ctx_ws.runtime_task_id).first()
                if _tw is not None:
                    _fx_ws = dict(_tw.facts or {})
            _rej_ws = _rej_plat_exec(_fx_ws, command=command or "")
            if _rej_ws:
                logger.info(
                    "[execute_skill_script] platform executor unavailable reject "
                    "skill=%s",
                    skill_name,
                )
                _emit_telemetry(
                    tool_name="execute_skill_script",
                    skill_name=skill_name,
                    success=False,
                    error_kind="platform_executor_unavailable",
                    result_text=_rej_ws,
                )
                return _maybe_force_run_nudge(_rej_ws, command=command)
        except Exception:
            logger.debug("platform executor preflight skipped", exc_info=True)

        catalog_block = catalog_reject_unregistered_write(skill_name, command)
        if catalog_block:
            logger.info("[execute_skill_script] Catalog 拒绝: %s", catalog_block)
            _emit_telemetry(
                tool_name="execute_skill_script",
                skill_name=skill_name,
                success=False,
                rejected_by_catalog=True,
                error_kind="unregistered_write",
                result_text=catalog_block,
            )
            return catalog_block

        # 编排硬门禁：当前节点 input_refs / 跨工具 ID
        try:
            from orchestrator_integration.telemetry_context import (
                get_telemetry_context as _gctx,
            )
            from orchestrator_integration.task_orchestrator.gates import (
                check_input_refs,
            )
            from orchestrator_integration.task_orchestrator.plan import (
                plan_from_dict as _pfd,
            )

            _ctxg = _gctx()
            _task = None
            if getattr(_ctxg, "runtime_task_id", None):
                try:
                    from orchestrator_integration.models import AgentTask as _AT

                    _task = _AT.objects.filter(pk=_ctxg.runtime_task_id).first()
                except Exception:
                    _task = None
            if _task is not None:
                _facts = dict(_task.facts or {})
                if isinstance(_facts.get("task_plan"), dict):
                    _plan = _pfd(_facts["task_plan"])
                    _node = _plan.current()
                    _gate = check_input_refs(_plan, _node, _facts)
                    if _gate and any(
                        k in (command or "").lower()
                        for k in (
                            "execute_testcase",
                            "run_interface",
                            "run_scenario",
                            "execute",
                        )
                    ):
                        logger.info("[execute_skill_script] input_refs 门禁: %s", _gate)
                        _emit_telemetry(
                            tool_name="execute_skill_script",
                            skill_name=skill_name,
                            success=False,
                            error_kind="input_refs_blocked",
                            result_text=_gate,
                        )
                        return json.dumps(
                            {"status": "error", "message": _gate, "gate": "input_refs"},
                            ensure_ascii=False,
                        )
        except Exception as _gate_err:
            logger.debug("orch input_refs gate skipped: %s", _gate_err)

        priv = _privilege_check(skill_name, command)
        if priv:
            priv = _note_auth_gate_reject("privilege", priv)
            logger.info("[execute_skill_script] 越权拒绝: %s", priv)
            _emit_telemetry(
                tool_name="execute_skill_script",
                skill_name=skill_name,
                success=False,
                rejected_by_allowlist=True,
                error_kind="privilege",
                result_text=priv,
            )
            return priv

        from orchestrator_integration.execution_policy import command_side_effect
        from orchestrator_integration.task_commission import CHANNEL_LIGHT

        side = command_side_effect(command, skill_name)
        if side == "irreversible" and _channel() == CHANNEL_LIGHT:
            msg = (
                "轻量通道禁止 irreversible 动作；请走重量通道/草稿确认后再执行。"
            )
            logger.info(
                "[execute_skill_script] 轻量通道拒 irreversible skill=%s", skill_name
            )
            _emit_telemetry(
                tool_name="execute_skill_script",
                skill_name=skill_name,
                success=False,
                error_kind="light_channel_irreversible",
                result_text=msg,
            )
            return msg

        # 单命令路径：裸 JS 同样自动补 session_id，写入确认 pending 也要带上
        session_id = ensure_playwright_session_id(
            session_id,
            skill_name=skill_name,
            command=command,
            chat_session_id=current_chat_session_id,
            user_id=current_user_id,
        )

        # 预览强制步：先于写入确认拦截异 skill，避免误弹「确认写入」中断
        try:
            from orchestrator_integration.models import AgentTask as _ATPrev
            from orchestrator_integration.preview_entry import (
                preview_force_skill_refusal,
            )
            from orchestrator_integration.telemetry_context import (
                get_telemetry_context as _gtc_prev,
            )

            _ctx_prev = _gtc_prev()
            _task_prev = None
            if getattr(_ctx_prev, "runtime_task_id", None):
                _task_prev = _ATPrev.objects.filter(
                    pk=_ctx_prev.runtime_task_id
                ).first()
            _prev_refusal = preview_force_skill_refusal(
                dict(getattr(_task_prev, "facts", None) or {}),
                skill_name,
                command or "",
            )
            if _prev_refusal:
                logger.info(
                    "[execute_skill_script] 预览强制拦截 skill=%s", skill_name
                )
                _emit_telemetry(
                    tool_name="execute_skill_script",
                    skill_name=skill_name,
                    success=False,
                    error_kind="preview_force_refusal",
                    result_text=_prev_refusal,
                )
                return _prev_refusal
        except Exception as _prev_err:
            logger.debug("preview_force gate skipped: %s", _prev_err)

        if is_mutating_skill_command(command, skill_name) and not _write_allowed(
            user_confirmed, user_write_approved
        ):
            if _platform_read_playbook_active():
                _emit_telemetry(
                    tool_name="execute_skill_script",
                    skill_name=skill_name,
                    success=False,
                    error_kind="platform_read_write_forbidden",
                    attribution="planning",
                )
                return _reject_write_on_platform_read(count=1)
            logger.info(
                "[execute_skill_script] 写入未确认，拒绝执行 skill=%s", skill_name
            )
            _emit_telemetry(
                tool_name="execute_skill_script",
                skill_name=skill_name,
                success=False,
                error_kind="needs_confirmation",
            )
            return _needs_write_confirmation_payload(
                skill_name=skill_name,
                command=command,
                session_id=session_id,
            )

        redirect = prefer_url_reader_instead(skill_name, command)
        if redirect:
            logger.info(
                "[execute_skill_script] 拦截浏览器误用→url-reader skill=%s",
                skill_name,
            )
            _emit_telemetry(
                tool_name="execute_skill_script",
                skill_name=skill_name,
                success=False,
                error_kind="prefer_url_reader",
                result_text=redirect,
            )
            return redirect

        # 门禁全部通过后再扣预算（拒权/分区拒绝不得空耗额度）
        budget_err = _consume_budget(1)
        if budget_err:
            return budget_err
        _clear_auth_gate_streak()

        with TelemetryTimer() as timer:
            try:
                result = _execute_single_skill_script(skill_name, command, session_id, raw_script=script is not None)
                # The canonical result includes business rejection and uncertain
                # writes. A local retry here bypasses reconciliation and would
                # count one model call while executing the action twice.
                from orchestrator_integration.tool_result import adapt_mcp_tool_result
                typed_result = adapt_mcp_tool_result(result, tool_name="execute_skill_script")
                ok = typed_result.status == "succeeded"
                if ok and browser_plan is not None:
                    try:
                        from orchestrator_integration.execution_loop_control import (
                            remember_inspect_form_result,
                        )
                        from orchestrator_integration.models import AgentTask as _ATMem
                        from orchestrator_integration.telemetry_context import (
                            get_telemetry_context as _gtc_mem,
                        )

                        _tm = None
                        _cm = _gtc_mem()
                        if getattr(_cm, "runtime_task_id", None):
                            _tm = _ATMem.objects.filter(pk=_cm.runtime_task_id).first()
                        _data = {}
                        if isinstance(typed_result.data, dict):
                            _data = typed_result.data
                        elif isinstance(result, str):
                            try:
                                _parsed = json.loads(result)
                                if isinstance(_parsed, dict):
                                    _data = _parsed.get("data") or _parsed
                            except Exception:
                                _data = {}
                        remember_inspect_form_result(_tm, browser_plan, _data)
                    except Exception:
                        pass
                _record_result_snippet(str(result))
                _emit_telemetry(
                    tool_name="execute_skill_script",
                    skill_name=skill_name,
                    success=ok,
                    duration_ms=timer.elapsed_ms,
                    error_kind="" if ok else (typed_result.error_code or "execute_error"),
                    result_text=str(result)[:800],
                )
                return _maybe_force_run_nudge(str(result), command=command)
            except Exception as exc:
                _emit_telemetry(
                    tool_name="execute_skill_script",
                    skill_name=skill_name,
                    success=False,
                    duration_ms=timer.elapsed_ms,
                    error_kind="exception",
                    result_text=str(exc)[:800],
                )
                raise exc

    # 始终挂载 execute：allow_execute=False / 分区门在 invoke 时拦截。
    # 若此处省略，remount 扩权后模型仍看不到 execute_skill_script（绑定盲区）。
    execute_skill_script.handle_validation_error = (
        _execute_skill_script_validation_error
    )
    return [read_skill_content, execute_skill_script]
