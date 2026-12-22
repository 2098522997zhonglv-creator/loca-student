"""凭据按引用进入模型上下文，由执行器解析真实值。"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

PROJECT_CRED_RE = re.compile(
    r"\{\{\s*project_credential:(\d+):(password|username)\s*\}\}"
)
TURN_SECRET_RE = re.compile(r"\{\{\s*turn_secret:([a-zA-Z0-9_]+)\s*\}\}")
_PASSWORD_LABELED_RE = re.compile(
    r"(?i)((?:密码|password|passwd|pwd)\s*[:：=]\s*)(\S+)"
)
_API_KEY_LABELED_RE = re.compile(
    r"(?i)((?:api[_-]?key|secret|token)\s*[:：=]\s*)(\S+)"
)
_CAPTCHA_LABELED_RE = re.compile(
    r"(?i)^(?:验证码|captcha)\s*[:：]?\s*([A-Za-z0-9]{3,8})$"
)
_CAPTCHA_BARE_RE = re.compile(r"^[A-Za-z0-9]{3,8}$")

_TURN_SECRETS: Dict[str, Dict[str, str]] = {}


def project_credential_ref(credential_id, field: str = "password") -> str:
    return "{{project_credential:%s:%s}}" % (int(credential_id), field)


def turn_secret_ref(name: str) -> str:
    return "{{turn_secret:%s}}" % name


def _session_key(session_id: Optional[str]) -> str:
    return str(session_id or "").strip() or "_default"


def store_turn_secret(session_id: Optional[str], name: str, value: str) -> None:
    if not name or value in (None, ""):
        return
    key = _session_key(session_id)
    bucket = dict(_TURN_SECRETS.get(key) or {})
    bucket[str(name)] = str(value)
    _TURN_SECRETS[key] = bucket
    try:
        from django.core.cache import cache

        cache.set(f"turn_secret:{key}:{name}", str(value), timeout=3600)
    except Exception:
        pass


def read_turn_secret(session_id: Optional[str], name: str) -> str:
    key = _session_key(session_id)
    value = (_TURN_SECRETS.get(key) or {}).get(str(name)) or ""
    if value:
        return value
    try:
        from django.core.cache import cache

        cached = cache.get(f"turn_secret:{key}:{name}")
        return str(cached or "")
    except Exception:
        return ""


def clear_turn_secrets(session_id: Optional[str] = None) -> None:
    if session_id is None:
        _TURN_SECRETS.clear()
        return
    _TURN_SECRETS.pop(_session_key(session_id), None)


def format_project_credentials_for_prompt(project) -> str:
    """提示词只给角色、地址和引用，不给密码。"""
    if project is None:
        return "当前项目未配置登录信息。\n"
    try:
        from projects.models import ProjectCredential

        credentials = list(ProjectCredential.objects.filter(project=project))
    except Exception as exc:
        logger.debug("format_project_credentials_for_prompt skipped: %s", exc)
        return ""
    if not credentials:
        return "当前项目未配置登录信息。\n"
    lines = [
        "**当前项目已配置以下登录信息（密码由执行器按引用读取，不要索要或复述密码）**：",
    ]
    for cred in credentials:
        role = cred.user_role or "未指定角色"
        url = cred.system_url or "未指定URL"
        username = cred.username or "未指定用户名"
        lines.append(
            f"- **{role}**：系统地址: {url} / 用户名: {username} / "
            f"密码引用: {project_credential_ref(cred.id, 'password')}"
        )
    lines.append(
        "登录脚本使用上述密码引用；执行器会在调用前替换为真实凭据。"
    )
    lines.append("")
    return "\n".join(lines)


def _project_secret_values(project) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    if project is None:
        return values
    try:
        from projects.models import ProjectCredential

        for cred in ProjectCredential.objects.filter(project=project):
            if cred.password:
                values.append(
                    (str(cred.password), project_credential_ref(cred.id, "password"))
                )
    except Exception:
        return values
    values.sort(key=lambda item: len(item[0]), reverse=True)
    return values


def redact_secrets_for_model(
    text: str,
    *,
    project=None,
    session_id: Optional[str] = None,
    capture_turn_secrets: bool = False,
) -> str:
    """把密码、验证码、密钥换成引用后再交给模型。"""
    raw = text or ""
    if not raw:
        return ""

    stripped = raw.strip().strip("。.")
    captcha_value = ""
    labeled = _CAPTCHA_LABELED_RE.fullmatch(stripped)
    if labeled:
        captcha_value = labeled.group(1)
    elif _CAPTCHA_BARE_RE.fullmatch(stripped):
        captcha_value = stripped
    if captcha_value:
        if capture_turn_secrets:
            store_turn_secret(session_id, "captcha", captcha_value)
        return (
            "用户已提交验证码。请让执行器按引用 "
            f"{turn_secret_ref('captcha')} 在当前登录页填写，不要索要或复述验证码原文。"
        )

    out = raw
    for secret, ref in _project_secret_values(project):
        if secret and secret in out:
            out = out.replace(secret, ref)

    def _keep_label(match: re.Match) -> str:
        value = match.group(2)
        if capture_turn_secrets and match.re is _PASSWORD_LABELED_RE:
            store_turn_secret(session_id, "password", value)
            return match.group(1) + turn_secret_ref("password")
        if capture_turn_secrets and match.re is _API_KEY_LABELED_RE:
            store_turn_secret(session_id, "api_key", value)
            return match.group(1) + turn_secret_ref("api_key")
        return match.group(1) + "[credential_ref]"

    out = _PASSWORD_LABELED_RE.sub(_keep_label, out)
    out = _API_KEY_LABELED_RE.sub(_keep_label, out)
    return out


def resolve_credential_refs(
    text: str,
    *,
    project_id=None,
    session_id: Optional[str] = None,
) -> str:
    """执行器按引用读取凭据。解析失败时保留原引用。"""
    raw = text or ""
    if not raw:
        return raw

    def _project_repl(match: re.Match) -> str:
        cred_id = match.group(1)
        field = match.group(2)
        try:
            from projects.models import ProjectCredential

            qs = ProjectCredential.objects.filter(pk=int(cred_id))
            if project_id not in (None, "", 0, "0"):
                qs = qs.filter(project_id=int(project_id))
            cred = qs.first()
            if cred is None:
                return match.group(0)
            value = getattr(cred, field, "") or ""
            return str(value) if value else match.group(0)
        except Exception as exc:
            logger.debug("resolve project credential skipped: %s", exc)
            return match.group(0)

    def _turn_repl(match: re.Match) -> str:
        name = match.group(1)
        value = read_turn_secret(session_id, name)
        return value if value else match.group(0)

    resolved = PROJECT_CRED_RE.sub(_project_repl, raw)
    return TURN_SECRET_RE.sub(_turn_repl, resolved)


def model_context_contains_secret(text: str, secret: str) -> bool:
    if not secret:
        return False
    return secret in (text or "")
