"""Subscription-backed agent backend (Claude Code).

Phase-1 "hybrid" path: Odysseus keeps its own backend (sessions, email,
calendar, memory, research, etc.) but, when the active endpoint is the
Claude-Code backend, an *agent* turn is delegated wholesale to the locally
installed ``claude`` CLI. The CLI runs with Claude Code's own built-in tools
(Bash/Read/Write/Edit/WebSearch/WebFetch/Glob/Grep), scoped to a per-session
workspace directory, and authenticates with the user's Claude Pro/Max
**subscription** rather than a pay-per-token Anthropic API key.

The CLI emits a newline-delimited ``stream-json`` event stream; we translate
those events into the exact SSE event shapes ``stream_agent_loop`` already
emits (``delta`` / ``tool_start`` / ``tool_output`` / ``agent_step`` /
``metrics`` / ``[DONE]``), so the existing front-end renders a delegated turn
with no changes.

Auth note: we deliberately scrub ``ANTHROPIC_API_KEY`` / ``ANTHROPIC_AUTH_TOKEN``
from the subprocess environment so the CLI falls back to the stored OAuth
subscription credentials (``~/.claude``). For headless servers, set
``CLAUDE_CODE_OAUTH_TOKEN`` (from ``claude setup-token``) in the server env.

Tool gating: Claude Code's tools are not Odysseus's in-process tools, so we
can only express coarse gating here. Non-privileged owners (per
``blocked_tools_for_owner``) and sessions that disable the shell get a
read-only allowlist (no Bash/Write/Edit). Bridging Odysseus-native tools
(documents/memory/notes/email) into the delegated agent via MCP is a Phase-2
follow-up.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from typing import AsyncGenerator, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# Endpoint sentinels — a ModelEndpoint whose base_url starts with one of these
# routes the agent turn through the Claude Code CLI instead of an HTTP model.
_SENTINEL_PREFIXES = ("claude-code://", "claude-agent://", "claude-sub://")

# Default built-in tools the delegated agent may use. Listed by Claude Code
# tool name (not Odysseus tool name).
_DEFAULT_ALLOWED_TOOLS = ["Read", "Write", "Edit", "Bash", "WebSearch", "WebFetch", "Glob", "Grep"]
# Tools that mutate the filesystem or run shell — dropped for non-privileged owners.
_PRIVILEGED_TOOLS = {"Bash", "Write", "Edit", "NotebookEdit"}


def is_claude_agent_endpoint(url: Optional[str]) -> bool:
    """True if ``url`` is the Claude-Code subscription agent sentinel."""
    if not url:
        return False
    return str(url).strip().lower().startswith(_SENTINEL_PREFIXES)


def claude_cli_path() -> Optional[str]:
    """Locate the ``claude`` CLI. Honors ``CLAUDE_CLI_PATH`` override."""
    override = os.environ.get("CLAUDE_CLI_PATH")
    if override and os.path.exists(override):
        return override
    return shutil.which("claude")


def _subprocess_env() -> Dict[str, str]:
    """Subprocess env with API-key vars removed so subscription auth is used.

    If ``ANTHROPIC_API_KEY`` (or ``ANTHROPIC_AUTH_TOKEN``) is present the CLI
    would bill per-token via the API instead of drawing on the Pro/Max
    subscription, defeating the whole point of this backend.
    """
    env = dict(os.environ)
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(key, None)
    return env


def check_readiness() -> Dict[str, object]:
    """Lightweight readiness probe for the Claude Code backend.

    Returns ``{available, authed, version, reason}``. ``authed`` is best-effort:
    we can confirm the CLI exists and that no API key is shadowing the
    subscription, but a definitive auth check would require spending a token.
    """
    path = claude_cli_path()
    if not path:
        return {
            "available": False,
            "authed": False,
            "version": None,
            "reason": "claude CLI not found on PATH (install Claude Code, or set CLAUDE_CLI_PATH)",
        }
    creds = os.path.expanduser("~/.claude/.credentials.json")
    has_oauth_token = bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"))
    authed = has_oauth_token or os.path.exists(creds)
    reason = ""
    if not authed:
        reason = "no subscription credentials found — run `claude login` or set CLAUDE_CODE_OAUTH_TOKEN"
    elif os.environ.get("ANTHROPIC_API_KEY"):
        reason = "ANTHROPIC_API_KEY is set; it is scrubbed per-call so subscription auth is used"
    return {"available": True, "authed": authed, "version": None, "reason": reason}


# ---------------------------------------------------------------------------
# Message / argument construction
# ---------------------------------------------------------------------------

def _content_to_text(content) -> str:
    """Coerce an OpenAI-style message ``content`` (str | list parts) to text.

    Images and other non-text parts are dropped (the headless ``-p`` path is
    text-only in Phase 1).
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") == "text" and p.get("text"):
                    parts.append(p["text"])
                elif "text" in p and isinstance(p["text"], str):
                    parts.append(p["text"])
            elif isinstance(p, str):
                parts.append(p)
        return "\n".join(parts)
    return str(content)


def messages_to_prompt(messages: List[Dict]) -> Tuple[str, str]:
    """Split Odysseus messages into ``(system_prompt, user_prompt)``.

    System messages are concatenated for ``--append-system-prompt``. The
    remaining turns become the prompt: a single trailing user turn is sent
    verbatim; a multi-turn history is flattened into a readable transcript so
    context is preserved without relying on CLI session resume (Phase 2).
    """
    system_parts: List[str] = []
    convo: List[Tuple[str, str]] = []
    for m in messages or []:
        role = m.get("role", "user")
        text = _content_to_text(m.get("content"))
        if role == "system":
            if text.strip():
                system_parts.append(text)
        else:
            convo.append((role, text))

    system_prompt = "\n\n".join(system_parts).strip()

    if not convo:
        return system_prompt, ""

    # Just one user turn (the common case): send it verbatim.
    non_empty = [c for c in convo if c[1].strip()]
    if len(non_empty) <= 1:
        return system_prompt, (non_empty[0][1] if non_empty else "")

    # Multi-turn: flatten into a transcript, isolating the latest user turn.
    last_role, last_text = convo[-1]
    history = convo[:-1] if last_role == "user" else convo
    lines = ["Conversation so far:"]
    for role, text in history:
        if not text.strip():
            continue
        label = "User" if role == "user" else "Assistant"
        lines.append(f"\n{label}: {text}")
    if last_role == "user":
        lines.append(f"\n\nThe user's latest message:\n{last_text}")
    return system_prompt, "\n".join(lines)


def resolve_allowed_tools(owner: Optional[str], disabled_tools: Optional[Set[str]]) -> List[str]:
    """Map Odysseus owner/tool gating onto a Claude Code allowlist."""
    from src.settings import get_setting

    configured = str(get_setting("claude_agent_allowed_tools", "") or "").strip()
    allowed = configured.split() if configured else list(_DEFAULT_ALLOWED_TOOLS)

    disabled = {str(t).lower() for t in (disabled_tools or set())}
    shell_off = bool(disabled & {"bash", "shell", "python", "run_code"})

    # blocked_tools_for_owner is non-empty for non-admin / public owners.
    try:
        from src.tool_security import blocked_tools_for_owner
        restricted = bool(blocked_tools_for_owner(owner))
    except Exception:
        restricted = False

    if restricted or shell_off:
        allowed = [t for t in allowed if t not in _PRIVILEGED_TOOLS]
    return allowed


def _model_arg(model: Optional[str]) -> Optional[str]:
    """Pick the ``--model`` value, or None to use Claude Code's default."""
    if not model:
        return None
    m = model.strip()
    if not m or is_claude_agent_endpoint(m):
        return None
    return m


def build_cli_args(
    *,
    prompt: str,
    system_prompt: str,
    model: Optional[str],
    allowed_tools: List[str],
) -> List[str]:
    """Assemble ``claude -p`` argv for a streaming, headless agent turn."""
    args = [
        "-p", prompt,
        "--output-format", "stream-json",
        "--verbose",                    # required for stream-json under --print
        "--include-partial-messages",   # live text deltas
        "--permission-mode", "default",  # allowlist below is the permission grant
    ]
    if allowed_tools:
        args += ["--allowedTools", *allowed_tools]
    if system_prompt:
        args += ["--append-system-prompt", system_prompt]
    marg = _model_arg(model)
    if marg:
        args += ["--model", marg]
    return args


# ---------------------------------------------------------------------------
# stream-json -> Odysseus SSE translation
# ---------------------------------------------------------------------------

def _tool_command_display(name: str, tool_input: Dict) -> str:
    """Human-readable one-liner describing a tool call, for the UI."""
    if not isinstance(tool_input, dict):
        return ""
    if name == "Bash":
        return tool_input.get("command", "")
    if name in ("Read", "Write", "Edit", "NotebookEdit"):
        return tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    if name in ("Glob", "Grep"):
        pat = tool_input.get("pattern", "")
        path = tool_input.get("path", "")
        return f"{pat} {path}".strip()
    if name == "WebSearch":
        return tool_input.get("query", "")
    if name == "WebFetch":
        return tool_input.get("url", "")
    try:
        return json.dumps(tool_input)[:200]
    except Exception:
        return ""


def _tool_result_text(content) -> str:
    """Normalize a tool_result ``content`` field to plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    parts.append(b.get("text", ""))
                elif "text" in b:
                    parts.append(str(b.get("text", "")))
            else:
                parts.append(str(b))
        return "\n".join(parts)
    return str(content)


def _sse(payload: Dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def translate_event(event: Dict, state: Dict) -> List[str]:
    """Translate one parsed stream-json event into zero+ Odysseus SSE strings.

    Pure function (no I/O) so it can be unit-tested against canned transcripts.
    ``state`` is a mutable dict carrying cross-event context:
      - ``round``: current agent round (1-based)
      - ``tools``: {tool_use_id: (name, command_display)}
      - ``first_token_at`` / ``started``: timing + dedupe
      - ``usage`` / ``cost`` / ``result``: captured from the final result event
    """
    out: List[str] = []
    etype = event.get("type")

    if etype == "system":
        if event.get("subtype") == "init":
            state["claude_session_id"] = event.get("session_id")
            state.setdefault("model", event.get("model"))
        return out

    if etype == "stream_event":
        ev = event.get("event", {}) or {}
        ev_type = ev.get("type")
        if ev_type == "content_block_delta":
            delta = ev.get("delta", {}) or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                text = delta.get("text", "")
                if text:
                    if not state.get("first_token_at"):
                        state["first_token_at"] = time.time()
                    out.append(_sse({"delta": text}))
            elif dtype == "thinking_delta":
                think = delta.get("thinking", "")
                if think:
                    out.append(_sse({"delta": think, "thinking": True}))
        return out

    if etype == "assistant":
        # Emit tool_start for each tool_use block. Text already streamed via
        # stream_event deltas, so it is intentionally ignored here.
        for block in (event.get("message", {}) or {}).get("content", []) or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name", "tool")
                tid = block.get("id")
                cmd = _tool_command_display(name, block.get("input", {}) or {})
                if tid:
                    state.setdefault("tools", {})[tid] = (name, cmd)
                out.append(_sse({
                    "type": "tool_start",
                    "tool": name,
                    "command": cmd,
                    "round": state.get("round", 1),
                }))
        return out

    if etype == "user":
        # tool_result(s) from the previous tool calls.
        emitted_result = False
        content = (event.get("message", {}) or {}).get("content", [])
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    tid = block.get("tool_use_id")
                    name, cmd = state.get("tools", {}).get(tid, ("tool", ""))
                    out.append(_sse({
                        "type": "tool_output",
                        "tool": name,
                        "command": cmd,
                        "output": _tool_result_text(block.get("content")),
                        "exit_code": 1 if block.get("is_error") else 0,
                    }))
                    emitted_result = True
        if emitted_result:
            state["round"] = state.get("round", 1) + 1
            out.append(_sse({"type": "agent_step", "round": state["round"]}))
        return out

    if etype == "result":
        state["result_seen"] = True
        usage = event.get("usage", {}) or {}
        state["usage"] = usage
        state["cost"] = event.get("total_cost_usd")
        state["duration_ms"] = event.get("duration_ms")
        if event.get("is_error") or event.get("subtype") not in (None, "success"):
            msg = event.get("result") or event.get("subtype") or "agent error"
            out.append(_sse({"delta": f"\n\n*[Claude Code: {msg}]*"}))
        return out

    return out


def build_metrics(state: Dict, *, model: str, total_duration: float, context_length: int) -> Dict:
    """Assemble the final ``metrics`` payload from captured result state."""
    usage = state.get("usage", {}) or {}
    in_tok = int(usage.get("input_tokens", 0) or 0)
    # Include cache tokens in the input figure when present.
    in_tok += int(usage.get("cache_read_input_tokens", 0) or 0)
    in_tok += int(usage.get("cache_creation_input_tokens", 0) or 0)
    out_tok = int(usage.get("output_tokens", 0) or 0)
    dur = state.get("duration_ms")
    response_time = round((dur / 1000.0) if dur else total_duration, 2)
    ttft = 0.0
    if state.get("first_token_at") and state.get("started_at"):
        ttft = round(state["first_token_at"] - state["started_at"], 2)
    tps = round(out_tok / response_time, 2) if response_time else 0
    ctx_pct = round((in_tok / context_length) * 100, 1) if context_length else 0
    return {
        "response_time": response_time,
        "time_to_first_token": ttft,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
        "tokens_per_second": tps,
        "tps_source": "backend",
        "context_length": context_length,
        "context_percent": ctx_pct,
        "usage_source": "real",
        "model": model,
        "cost_usd": state.get("cost"),
        "backend": "claude-code",
    }


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------

_SAFE_SEG = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_segment(value: Optional[str], default: str) -> str:
    seg = _SAFE_SEG.sub("_", str(value or default)).strip("_")
    return seg or default


def workspace_dir(owner: Optional[str], session_id: Optional[str]) -> str:
    """Per-session sandbox dir used as the CLI cwd for file/shell tools."""
    base = os.path.join("data", "agent_workspaces",
                        _safe_segment(owner, "default"),
                        _safe_segment(session_id, "session"))
    os.makedirs(base, exist_ok=True)
    return os.path.abspath(base)


# ---------------------------------------------------------------------------
# Main streaming entry point
# ---------------------------------------------------------------------------

async def stream_claude_agent(
    *,
    model: str,
    messages: List[Dict],
    owner: Optional[str] = None,
    session_id: Optional[str] = None,
    disabled_tools: Optional[Set[str]] = None,
    context_length: int = 0,
    **_ignored,
) -> AsyncGenerator[str, None]:
    """Delegate an agent turn to the Claude Code CLI, yielding Odysseus SSE."""
    cli = claude_cli_path()
    if not cli:
        yield _sse({"delta": "\n\n*[Claude Code is not installed. Install it and run `claude login`, "
                             "or set CLAUDE_CLI_PATH.]*"})
        yield "data: [DONE]\n\n"
        return

    system_prompt, prompt = messages_to_prompt(messages)
    if not prompt.strip():
        yield _sse({"delta": "*[No user message to send to Claude Code.]*"})
        yield "data: [DONE]\n\n"
        return

    allowed_tools = resolve_allowed_tools(owner, disabled_tools)
    args = build_cli_args(prompt=prompt, system_prompt=system_prompt,
                          model=model, allowed_tools=allowed_tools)
    cwd = workspace_dir(owner, session_id)
    env = _subprocess_env()

    state: Dict = {"round": 1, "tools": {}, "started_at": time.time()}
    total_start = time.time()

    yield _sse({"type": "agent_prep", "data": {"backend": "claude-code", "tools": len(allowed_tools)}})

    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            cli, *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
        )
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            for chunk in translate_event(event, state):
                yield chunk

        await proc.wait()

        if proc.returncode and not state.get("result_seen"):
            err = b""
            if proc.stderr is not None:
                try:
                    err = await proc.stderr.read()
                except Exception:
                    err = b""
            detail = err.decode("utf-8", "replace").strip() or f"exit code {proc.returncode}"
            lowered = detail.lower()
            if any(k in lowered for k in ("login", "auth", "credential", "unauthorized", "oauth")):
                detail = ("not authenticated — run `claude login` or set CLAUDE_CODE_OAUTH_TOKEN. (" + detail[:200] + ")")
            logger.warning("claude agent backend failed: %s", detail)
            yield _sse({"delta": f"\n\n*[Claude Code error: {detail[:400]}]*"})

    except (asyncio.CancelledError, GeneratorExit):
        if proc and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        raise
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("claude agent backend crashed: %s", e, exc_info=True)
        yield _sse({"delta": f"\n\n*[Claude Code backend error: {e}]*"})
    finally:
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    metrics = build_metrics(state, model=model or "claude-code",
                            total_duration=time.time() - total_start,
                            context_length=context_length)
    yield _sse({"type": "metrics", "data": metrics})
    yield "data: [DONE]\n\n"
