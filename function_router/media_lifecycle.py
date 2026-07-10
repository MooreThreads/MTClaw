"""Media tool lifecycle state tracking.

The module is deliberately pure: no server state, HTTP, filesystem, or subprocess
dependencies.  It observes OpenAI-style chat messages and keeps a per-session
closed/basic vs open/full mode for one configured media tool.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

BASIC_SYSTEM_SUFFIX = (
    "The media player is currently closed. Only call {tool} with action=play "
    "when the user gives an explicit playable target. Do not call playback "
    "control actions while the player is closed."
)
FULL_SYSTEM_SUFFIX = (
    "The media player is currently open. Playback controls should call {tool}: "
    "pause=pause, continue/resume=resume, close/exit=close, status=status, "
    "seek=seek, forward/backward=forward/backward, volume=volume, speed=speed, "
    "fullscreen=fullscreen, danmaku=danmaku, mute=mute, quality=quality, "
    "video enhancement=video_enhance. Requests to play new content or search "
    "for another item should be handled by normal conversation unless an "
    "explicit playable target is provided."
)

_DEFAULT_MEDIA_TOOL = "media_player"
_MEDIA_TOOL = _DEFAULT_MEDIA_TOOL

_EXEC_WRAPPER_TOOLS = {
    "exec",
    "bash",
    "sh",
    "shell",
    "run_command",
    "execute_command",
    "local_shell",
}
_MEDIA_EXTENSIONS = (
    "mkv",
    "mp4",
    "avi",
    "mp3",
    "flac",
    "mov",
    "webm",
    "m4a",
    "wav",
    "ts",
    "rmvb",
)
FORCED_CONTROL_ACTIONS: dict[str, str] = {
    "暂停": "pause",
    "暂停一下": "pause",
    "停一下": "pause",
    "先停一下": "pause",
    "暂停播放": "pause",
    "继续": "resume",
    "继续播放": "resume",
    "接着放": "resume",
    "接着播": "resume",
    "恢复播放": "resume",
    "关闭": "close",
    "关闭播放器": "close",
    "退出播放": "close",
    "关掉": "close",
    "别放了": "close",
    "不看了": "close",
    "关闭浏览器": "close",
    "关掉浏览器": "close",
    "退出浏览器": "close",
    "把浏览器关了": "close",
    "把浏览器关掉": "close",
    "关闭网页": "close",
    "关掉网页": "close",
    "播放状态": "status",
    "现在放到哪了": "status",
    "放到哪了": "status",
    "静音": "mute",
    "取消静音": "mute",
    "全屏": "fullscreen",
    "退出全屏": "fullscreen",
    "取消全屏": "fullscreen",
    "开弹幕": "danmaku",
    "关弹幕": "danmaku",
    "打开弹幕": "danmaku",
    "关闭弹幕": "danmaku",
}
FORCED_CONTROL_NEGATION_WORDS = ("先不", "不要", "不用", "不", "别")
_FORCED_CONTROL_STRIP_CHARS = " \t\r\n，。！？!?.~、；;：:,.\"'“”‘’（）()【】[]{}<>《》"
_MEDIA_TOKEN_RE = re.compile(
    r"(?<!\S)(\S+?\.(?:%s))(?=$|\s)" % "|".join(_MEDIA_EXTENSIONS),
    re.IGNORECASE,
)
_EXEC_COMPLETED_RE = re.compile(r"[Ee]xec completed \(([^,)]+), code (-?\d+)\)")
_EXEC_JOB_TEXT_RE = re.compile(r"(?i)\bexec\b[^\n()]{0,80}\(([a-z0-9][\w-]{2,})\)")


@dataclass
class MediaState:
    mode: str = "basic"
    seen_tool_call_ids: set[str] = field(default_factory=set)
    tracked_jobs: dict[str, str] = field(default_factory=dict)


@dataclass
class Transition:
    mode_changed: bool = False
    new_mode: str | None = None
    close_observed: bool = False


@dataclass(frozen=True)
class _RegisteredCall:
    marker: str
    tool: str
    action: str | None = None
    command: str | None = None


_STATES: dict[str, MediaState] = {}
_EVENT_SINK: Callable[..., None] | None = None


def configure(*, tool: str | None = None) -> None:
    """Configure the media tool name observed by the lifecycle state machine."""

    global _MEDIA_TOOL
    new_tool = (tool or _DEFAULT_MEDIA_TOOL).strip()
    if not new_tool:
        new_tool = _DEFAULT_MEDIA_TOOL
    if _normalize_tool_name(new_tool) != _normalize_tool_name(_MEDIA_TOOL):
        _STATES.clear()
    _MEDIA_TOOL = new_tool


def media_tool_name() -> str:
    return _MEDIA_TOOL


def basic_system_suffix(tool: str | None = None) -> str:
    return BASIC_SYSTEM_SUFFIX.format(tool=tool or _MEDIA_TOOL)


def full_system_suffix(tool: str | None = None) -> str:
    return FULL_SYSTEM_SUFFIX.format(tool=tool or _MEDIA_TOOL)


def forced_control_action(user_text: str | None) -> str | None:
    """Return a conservative media control action for exact control utterances."""

    if not isinstance(user_text, str):
        return None
    normalized = user_text.strip().strip(_FORCED_CONTROL_STRIP_CHARS)
    if not normalized:
        return None
    action = FORCED_CONTROL_ACTIONS.get(normalized)
    if action:
        return action
    if any(word in normalized for word in FORCED_CONTROL_NEGATION_WORDS):
        return None
    return None


def set_event_sink(sink: Callable[..., None] | None) -> None:
    global _EVENT_SINK
    _EVENT_SINK = sink


def _emit(event: str, **fields: Any) -> None:
    if _EVENT_SINK is None:
        return
    try:
        _EVENT_SINK(event, **fields)
    except Exception:
        pass


def _get_state(session_key: str) -> MediaState:
    state = _STATES.get(session_key)
    if state is None:
        state = MediaState()
        _STATES[session_key] = state
    return state


def reset_session(session_key: str) -> None:
    _STATES.pop(session_key, None)


def reset_all() -> None:
    _STATES.clear()


def current_mode(session_key: str) -> str:
    state = _STATES.get(session_key)
    return state.mode if state else "basic"


def _normalize_tool_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name:
        return None
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = name.replace("-", "_")
    if name.endswith(".py") or name.endswith(".sh"):
        name = name.rsplit(".", 1)[0]
    return name.lower()


def _media_tool_normalized() -> str:
    return _normalize_tool_name(_MEDIA_TOOL) or _DEFAULT_MEDIA_TOOL


def _is_media_tool_name(value: Any) -> bool:
    return _normalize_tool_name(value) == _media_tool_normalized()


def _open_player(state: MediaState, transition: Transition, *, session_key: str, source: str) -> None:
    if state.mode != "full":
        state.mode = "full"
        transition.mode_changed = True
        transition.new_mode = "full"
        _emit("media_tools_basic_to_full", session_key=session_key, new_mode="full", source=source)


def _close_player(state: MediaState, transition: Transition, *, session_key: str, source: str) -> None:
    state.tracked_jobs.clear()
    if state.mode != "basic":
        state.mode = "basic"
        transition.mode_changed = True
        transition.new_mode = "basic"
        _emit("media_tools_full_to_basic", session_key=session_key, new_mode="basic", source=source)
    transition.close_observed = True


def _parse_tool_payload(content: Any) -> dict | None:
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        try:
            obj = json.loads(content)
        except (json.JSONDecodeError, ValueError):
            return None
        return obj if isinstance(obj, dict) else None
    return None


def _unwrap_tool_result_payload(payload: dict[str, Any]) -> dict[str, Any]:
    stdout = payload.get("stdout")
    if isinstance(stdout, str):
        parsed = _parse_tool_payload(stdout.strip())
        if isinstance(parsed, dict):
            return parsed
    result = payload.get("result")
    if isinstance(result, dict):
        return result
    return payload


def _message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                value = item.get("text") or item.get("content")
                if isinstance(value, str):
                    parts.append(value)
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    if content is None:
        return ""
    try:
        return json.dumps(content, ensure_ascii=False)
    except TypeError:
        return str(content)


def _stable_marker(*parts: Any) -> str:
    raw = "\x1f".join(str(part) for part in parts)
    return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _seen(state: MediaState, kind: str, marker: str) -> bool:
    return f"{kind}:{marker}" in state.seen_tool_call_ids


def _mark_seen(state: MediaState, kind: str, marker: str) -> None:
    state.seen_tool_call_ids.add(f"{kind}:{marker}")
    state.seen_tool_call_ids.add(marker)


def _parse_arguments(arguments: Any) -> tuple[dict[str, Any] | None, str]:
    if isinstance(arguments, dict):
        return arguments, json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    if isinstance(arguments, str):
        text = arguments
        try:
            parsed = json.loads(arguments)
        except (json.JSONDecodeError, ValueError):
            return None, text
        return (parsed if isinstance(parsed, dict) else None), text
    if arguments is None:
        return None, ""
    try:
        return None, json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    except TypeError:
        return None, str(arguments)


def _clean_action(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    action = value.strip().strip("\"'").lower()
    return action or None


def _extract_action_from_text(text: str) -> str | None:
    for pattern in (
        r"--action(?:=|\s+)[\"']?([^\s\"']+)[\"']?",
        r'"action"\s*:\s*"([^"]+)"',
        r"'action'\s*:\s*'([^']+)'",
    ):
        match = re.search(pattern, text)
        if match:
            return _clean_action(match.group(1))
    return None


def _action_from_arguments(arguments: Any) -> str | None:
    parsed, text = _parse_arguments(arguments)
    if isinstance(parsed, dict):
        action = _clean_action(parsed.get("action"))
        if action:
            return action
    return _extract_action_from_text(text)


def _command_from_arguments(name: str | None, parsed: dict[str, Any] | None, text: str) -> str | None:
    if isinstance(parsed, dict):
        for key in ("command", "cmd"):
            command = parsed.get(key)
            if isinstance(command, str) and command.strip():
                return command
    if name in _EXEC_WRAPPER_TOOLS and text.strip() and parsed is None:
        return text
    return None


def _registration_from_command(marker: str, command: str) -> _RegisteredCall:
    normalized_command = command.lower().replace("-", "_")
    if _media_tool_normalized() in normalized_command:
        return _RegisteredCall(
            marker=marker,
            tool="media",
            action=_extract_action_from_text(command),
            command=command,
        )
    if _MEDIA_TOKEN_RE.search(command):
        return _RegisteredCall(marker=marker, tool="generic_exec", command=command)
    return _RegisteredCall(marker=marker, tool="generic_exec", command=command)


def _registration_from_invocation(name: Any, arguments: Any, marker: str) -> _RegisteredCall | None:
    normalized = _normalize_tool_name(name)
    parsed, text = _parse_arguments(arguments)
    if _is_media_tool_name(normalized):
        return _RegisteredCall(marker=marker, tool="media", action=_action_from_arguments(arguments))
    command = _command_from_arguments(normalized, parsed, text)
    if command is not None or normalized in _EXEC_WRAPPER_TOOLS:
        return _registration_from_command(marker, command or "")
    return None


def _structured_registrations(msg: dict[str, Any], idx: int) -> list[_RegisteredCall]:
    if msg.get("role") != "assistant":
        return []
    registrations: list[_RegisteredCall] = []
    for call_idx, call in enumerate(msg.get("tool_calls") or []):
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        marker = call.get("id")
        if not isinstance(marker, str) or not marker:
            marker = "__call_" + _stable_marker(idx, call_idx, function.get("name"), function.get("arguments"))
        reg = _registration_from_invocation(function.get("name"), function.get("arguments"), marker)
        if reg:
            registrations.append(reg)
    return registrations


_INLINE_TOOL_BLOCK_RE = re.compile(
    r"<(?:minimax:)?tool_call\b[^>]*>(.*?)</(?:minimax:)?tool_call>",
    re.DOTALL | re.IGNORECASE,
)
_INLINE_INVOKE_RE = re.compile(
    r"<invoke\b[^>]*\bname\s*=\s*([\"'])(.*?)\1[^>]*>(.*?)</invoke>",
    re.DOTALL | re.IGNORECASE,
)
_INLINE_PARAM_RE = re.compile(
    r"<parameter\b[^>]*\bname\s*=\s*([\"'])(.*?)\1[^>]*>(.*?)</parameter>",
    re.DOTALL | re.IGNORECASE,
)


def _inline_registrations(msg: dict[str, Any], idx: int) -> list[_RegisteredCall]:
    if msg.get("role") != "assistant":
        return []
    content = msg.get("content")
    if not isinstance(content, str):
        return []
    registrations: list[_RegisteredCall] = []
    for block_idx, block in enumerate(_INLINE_TOOL_BLOCK_RE.finditer(content)):
        body = block.group(1)
        for invoke_idx, invoke in enumerate(_INLINE_INVOKE_RE.finditer(body)):
            params: dict[str, str] = {}
            for param in _INLINE_PARAM_RE.finditer(invoke.group(3)):
                key = html.unescape(param.group(2)).strip()
                value = html.unescape(param.group(3)).strip()
                if key:
                    params[key] = value
            marker = "__inline_" + _stable_marker(idx, block_idx, invoke_idx, invoke.group(0))
            reg = _registration_from_invocation(html.unescape(invoke.group(2)), params, marker)
            if reg:
                registrations.append(reg)
    return registrations


def _result_payload(msg: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    text = _message_text(msg)
    payload = _parse_tool_payload(msg.get("content"))
    if payload is None:
        return None, None, text
    return payload, _unwrap_tool_result_payload(payload), text


def _returncode_from_payload(payload: dict[str, Any]) -> int | None:
    candidates: list[Any] = [payload.get("returncode")]
    for key in ("data", "result"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            candidates.append(nested.get("returncode"))
    for value in candidates:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError:
                continue
    return None


def _status_from_payload(payload: dict[str, Any]) -> str | None:
    status = payload.get("status")
    if isinstance(status, str):
        return status.strip().lower()
    result = payload.get("result")
    if isinstance(result, str):
        return result.strip().lower()
    return None


def _result_success_signal(payload: dict[str, Any] | None, unwrapped: dict[str, Any] | None, text: str) -> bool | None:
    for candidate in (unwrapped, payload):
        if not isinstance(candidate, dict):
            continue
        returncode = _returncode_from_payload(candidate)
        if returncode is not None:
            return returncode == 0
        status = _status_from_payload(candidate)
        if status in {"ok", "success", "succeeded"}:
            return True
        if status in {"failed", "failure", "fail", "error"}:
            return False
        if candidate.get("error") and "result" not in candidate:
            return False
    saw_zero = False
    for match in re.finditer(r"\b(?:returncode|code)\b\D{0,8}(-?\d+)", text, re.IGNORECASE):
        try:
            code = int(match.group(1))
        except ValueError:
            continue
        if code != 0:
            return False
        saw_zero = True
    return True if saw_zero else None


def _find_job_id(value: Any, depth: int = 0) -> str | None:
    if depth > 3:
        return None
    if isinstance(value, dict):
        for key in ("jobId", "job_id", "id"):
            candidate = value.get(key)
            if isinstance(candidate, str) and re.fullmatch(r"[a-z0-9][\w-]{2,}", candidate):
                return candidate
        for key in ("data", "result", "job"):
            found = _find_job_id(value.get(key), depth + 1)
            if found:
                return found
    return None


def _extract_exec_job_id(payload: dict[str, Any] | None, unwrapped: dict[str, Any] | None, text: str) -> str | None:
    for candidate in (unwrapped, payload):
        found = _find_job_id(candidate)
        if found:
            return found
    match = _EXEC_JOB_TEXT_RE.search(text)
    return match.group(1) if match else None


def _register_play(
    reg: _RegisteredCall,
    result_msg: dict[str, Any] | None,
    state: MediaState,
    transition: Transition,
    *,
    session_key: str,
) -> None:
    payload = unwrapped = None
    text = ""
    if result_msg is not None:
        payload, unwrapped, text = _result_payload(result_msg)
    signal = _result_success_signal(payload, unwrapped, text)
    if signal is False:
        return
    _open_player(state, transition, session_key=session_key, source="incoming")
    state.seen_tool_call_ids.add(f"play_opened:{reg.marker}")
    job_id = _extract_exec_job_id(payload, unwrapped, text)
    if job_id:
        state.tracked_jobs[job_id] = "play"


def _apply_call_registration(
    reg: _RegisteredCall,
    result_msg: dict[str, Any] | None,
    state: MediaState,
    transition: Transition,
    *,
    session_key: str,
) -> None:
    if reg.tool != "media":
        return
    if reg.action == "close":
        _close_player(state, transition, session_key=session_key, source="incoming")
    elif reg.action == "play":
        _register_play(reg, result_msg, state, transition, session_key=session_key)


def _process_tool_result(
    reg: _RegisteredCall,
    msg: dict[str, Any],
    state: MediaState,
    transition: Transition,
    *,
    session_key: str,
) -> None:
    if reg.tool != "media" or reg.action != "play":
        return
    payload, unwrapped, text = _result_payload(msg)
    signal = _result_success_signal(payload, unwrapped, text)
    job_id = _extract_exec_job_id(payload, unwrapped, text)
    if job_id and f"play_opened:{reg.marker}" in state.seen_tool_call_ids:
        state.tracked_jobs[job_id] = "play"
    if signal is False and f"play_opened:{reg.marker}" in state.seen_tool_call_ids:
        _close_player(state, transition, session_key=session_key, source="incoming")


def _observe_async_exec_notice(
    text: str,
    state: MediaState,
    transition: Transition,
    *,
    session_key: str,
) -> None:
    lowered = text.lower()
    if "system (untrusted)" not in lowered or "exec completed" not in lowered:
        return
    match = _EXEC_COMPLETED_RE.search(text)
    if not match:
        return
    job_id, code_text = match.group(1), match.group(2)
    action = state.tracked_jobs.get(job_id)
    if action != "play":
        return
    marker = f"async:{job_id}:{code_text}:{_stable_marker(text)}"
    if marker in state.seen_tool_call_ids:
        return
    state.seen_tool_call_ids.add(marker)
    state.tracked_jobs.pop(job_id, None)
    try:
        code = int(code_text)
    except ValueError:
        return
    if code != 0:
        _close_player(state, transition, session_key=session_key, source="incoming")


def observe_incoming(
    session_key: str,
    messages: list[dict[str, Any]],
    *,
    max_memory_rounds: int | None = None,
) -> Transition:
    """Observe OpenClaw/upstream replayed messages and update lifecycle state."""

    del max_memory_rounds
    state = _get_state(session_key)
    transition = Transition()
    if not isinstance(messages, list):
        return transition
    result_by_id = {
        msg.get("tool_call_id"): msg
        for msg in messages
        if isinstance(msg, dict) and msg.get("role") == "tool" and isinstance(msg.get("tool_call_id"), str)
    }
    registered_calls: dict[str, _RegisteredCall] = {}
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        for reg in [*_structured_registrations(msg, idx), *_inline_registrations(msg, idx)]:
            registered_calls[reg.marker] = reg
            if not _seen(state, "call", reg.marker):
                _apply_call_registration(
                    reg,
                    result_by_id.get(reg.marker),
                    state,
                    transition,
                    session_key=session_key,
                )
                _mark_seen(state, "call", reg.marker)
        if msg.get("role") != "tool":
            _observe_async_exec_notice(_message_text(msg), state, transition, session_key=session_key)
            continue
        marker = msg.get("tool_call_id") or f"__idx_{idx}"
        if not isinstance(marker, str):
            continue
        reg = registered_calls.get(marker)
        if reg is None or _seen(state, "result", marker):
            continue
        _process_tool_result(reg, msg, state, transition, session_key=session_key)
        _mark_seen(state, "result", marker)
    return transition


def _extract_emitted_media_action(tool_context: list[dict[str, Any]] | None) -> str | None:
    if not isinstance(tool_context, list):
        return None
    for msg in reversed(tool_context):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for call in msg.get("tool_calls") or []:
            fn = call.get("function") or {}
            if not _is_media_tool_name(fn.get("name")):
                continue
            return _action_from_arguments(fn.get("arguments"))
    return None


def observe_fr_result(session_key: str, result: Any) -> Transition:
    """Observe Function Router's own tool-loop result."""

    tool_context = getattr(result, "tool_context", None)
    if isinstance(tool_context, list):
        return observe_incoming(session_key, tool_context)

    state = _get_state(session_key)
    transition = Transition()
    if not _is_media_tool_name(getattr(result, "last_function_name", None)):
        return transition
    action = _extract_emitted_media_action(tool_context)
    if action == "play":
        _open_player(state, transition, session_key=session_key, source="fr_result")
    elif action == "close":
        _close_player(state, transition, session_key=session_key, source="fr_result")
    return transition
