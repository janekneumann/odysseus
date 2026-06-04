"""Tests for src/claude_agent_backend.py — the subscription-backed (Claude Code)
agent backend. Focuses on the pure, I/O-free logic: endpoint detection, prompt
construction, stream-json -> SSE translation, metrics, and tool gating.

The backend keeps all its heavy imports lazy (inside functions), so it imports
with only stdlib present; we stub `src.settings` / `src.tool_security` for the
gating test.
"""

import json
import sys
import types

import src.claude_agent_backend as backend


# ---------------------------------------------------------------------------
# Endpoint detection
# ---------------------------------------------------------------------------

def test_is_claude_agent_endpoint():
    assert backend.is_claude_agent_endpoint("claude-code://subscription")
    assert backend.is_claude_agent_endpoint("claude-agent://local")
    assert backend.is_claude_agent_endpoint("CLAUDE-CODE://Subscription")  # case-insensitive
    assert not backend.is_claude_agent_endpoint("https://api.anthropic.com")
    assert not backend.is_claude_agent_endpoint("http://localhost:8000/v1")
    assert not backend.is_claude_agent_endpoint("")
    assert not backend.is_claude_agent_endpoint(None)


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------

def test_messages_to_prompt_single_user():
    sys_p, prompt = backend.messages_to_prompt([
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "Hello there"},
    ])
    assert sys_p == "You are helpful."
    assert prompt == "Hello there"


def test_messages_to_prompt_multiturn_transcript():
    sys_p, prompt = backend.messages_to_prompt([
        {"role": "system", "content": "Persona"},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "follow up"},
    ])
    assert sys_p == "Persona"
    # Prior turns flattened into a transcript, latest user isolated.
    assert "first question" in prompt
    assert "first answer" in prompt
    assert "follow up" in prompt
    assert prompt.rstrip().endswith("follow up")


def test_messages_to_prompt_list_content_coerced():
    sys_p, prompt = backend.messages_to_prompt([
        {"role": "user", "content": [
            {"type": "text", "text": "part one"},
            {"type": "image_url", "image_url": {"url": "x"}},  # dropped
            {"type": "text", "text": "part two"},
        ]},
    ])
    assert sys_p == ""
    assert prompt == "part one\npart two"


# ---------------------------------------------------------------------------
# Tool command display
# ---------------------------------------------------------------------------

def test_tool_command_display():
    assert backend._tool_command_display("Bash", {"command": "ls -la"}) == "ls -la"
    assert backend._tool_command_display("Read", {"file_path": "/a/b.py"}) == "/a/b.py"
    assert backend._tool_command_display("WebSearch", {"query": "weather"}) == "weather"
    assert backend._tool_command_display("WebFetch", {"url": "http://x"}) == "http://x"
    assert backend._tool_command_display("Grep", {"pattern": "foo", "path": "src"}) == "foo src"


# ---------------------------------------------------------------------------
# CLI args
# ---------------------------------------------------------------------------

def test_build_cli_args():
    args = backend.build_cli_args(
        prompt="do thing", system_prompt="be nice",
        model="claude-opus-4-8", allowed_tools=["Read", "Bash"],
    )
    assert args[:2] == ["-p", "do thing"]
    assert "--output-format" in args and "stream-json" in args
    assert "--include-partial-messages" in args
    # allowlist is the permission grant (no bypass flag)
    assert "--dangerously-skip-permissions" not in args
    ai = args.index("--allowedTools")
    assert args[ai + 1:ai + 3] == ["Read", "Bash"]
    assert "--append-system-prompt" in args
    assert "--model" in args and "claude-opus-4-8" in args


def test_build_cli_args_omits_model_for_sentinel():
    args = backend.build_cli_args(prompt="x", system_prompt="",
                                  model="claude-code://subscription",
                                  allowed_tools=["Read"])
    assert "--model" not in args
    assert "--append-system-prompt" not in args  # empty system prompt omitted


# ---------------------------------------------------------------------------
# stream-json -> SSE translation
# ---------------------------------------------------------------------------

def _parse_sse(chunks):
    """Decode a list of 'data: {json}\\n\\n' strings into payload dicts."""
    out = []
    for c in chunks:
        assert c.startswith("data: ") and c.endswith("\n\n")
        body = c[len("data: "):].strip()
        if body == "[DONE]":
            out.append({"__done__": True})
        else:
            out.append(json.loads(body))
    return out


def test_translate_full_tool_turn():
    """A realistic init -> text -> tool_use -> tool_result -> text -> result run."""
    state = {"round": 1, "tools": {}, "started_at": 0.0}
    transcript = [
        {"type": "system", "subtype": "init", "session_id": "sid-1", "model": "claude-sonnet-4-6"},
        {"type": "stream_event", "event": {"type": "content_block_delta",
            "delta": {"type": "text_delta", "text": "Let me check. "}}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "echo hi"}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "content": "hi"},
        ]}},
        {"type": "stream_event", "event": {"type": "content_block_delta",
            "delta": {"type": "text_delta", "text": "Done."}}},
        {"type": "result", "subtype": "success", "is_error": False,
            "duration_ms": 2500, "total_cost_usd": 0.01,
            "usage": {"input_tokens": 100, "output_tokens": 20}},
    ]
    all_chunks = []
    for ev in transcript:
        all_chunks.extend(backend.translate_event(ev, state))
    payloads = _parse_sse(all_chunks)

    # Ordered event types we expect to have produced.
    deltas = [p["delta"] for p in payloads if "delta" in p]
    assert deltas == ["Let me check. ", "Done."]

    tool_starts = [p for p in payloads if p.get("type") == "tool_start"]
    assert len(tool_starts) == 1
    assert tool_starts[0]["tool"] == "Bash"
    assert tool_starts[0]["command"] == "echo hi"

    tool_outputs = [p for p in payloads if p.get("type") == "tool_output"]
    assert len(tool_outputs) == 1
    assert tool_outputs[0]["tool"] == "Bash"
    assert tool_outputs[0]["output"] == "hi"
    assert tool_outputs[0]["exit_code"] == 0

    steps = [p for p in payloads if p.get("type") == "agent_step"]
    assert steps and steps[0]["round"] == 2

    # State captured result metadata + session id.
    assert state["claude_session_id"] == "sid-1"
    assert state["result_seen"] is True
    assert state["usage"]["input_tokens"] == 100
    assert state["cost"] == 0.01


def test_translate_thinking_delta_flagged():
    state = {"round": 1, "tools": {}}
    chunks = backend.translate_event({"type": "stream_event", "event": {
        "type": "content_block_delta",
        "delta": {"type": "thinking_delta", "thinking": "hmm"}}}, state)
    payloads = _parse_sse(chunks)
    assert payloads == [{"delta": "hmm", "thinking": True}]


def test_translate_error_result():
    state = {"round": 1, "tools": {}}
    chunks = backend.translate_event({"type": "result", "subtype": "error_max_turns",
                                      "is_error": True, "result": "too many turns"}, state)
    payloads = _parse_sse(chunks)
    assert any("too many turns" in p.get("delta", "") for p in payloads)


def test_tool_result_error_exit_code():
    state = {"round": 1, "tools": {"tu_x": ("Bash", "boom")}}
    chunks = backend.translate_event({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "tu_x", "content": "boom failed", "is_error": True},
    ]}}, state)
    payloads = _parse_sse(chunks)
    out = [p for p in payloads if p.get("type") == "tool_output"][0]
    assert out["exit_code"] == 1
    assert out["output"] == "boom failed"


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def test_build_metrics_includes_cache_tokens():
    state = {
        "usage": {"input_tokens": 3, "output_tokens": 5,
                  "cache_read_input_tokens": 10, "cache_creation_input_tokens": 7},
        "cost": 0.05, "duration_ms": 4000,
    }
    m = backend.build_metrics(state, model="claude-opus-4-8", total_duration=99, context_length=200000)
    assert m["input_tokens"] == 3 + 10 + 7
    assert m["output_tokens"] == 5
    assert m["total_tokens"] == 25
    assert m["response_time"] == 4.0  # from duration_ms, not total_duration
    assert m["cost_usd"] == 0.05
    assert m["backend"] == "claude-code"
    assert m["usage_source"] == "real"
    assert m["context_percent"] == round((20 / 200000) * 100, 1)


# ---------------------------------------------------------------------------
# Tool gating (with stubbed settings / security)
# ---------------------------------------------------------------------------

def _install_stubs(allowed_setting="", blocked=()):
    settings_stub = types.ModuleType("src.settings")
    settings_stub.get_setting = lambda key, default=None: (
        allowed_setting if key == "claude_agent_allowed_tools" else default)
    sec_stub = types.ModuleType("src.tool_security")
    sec_stub.blocked_tools_for_owner = lambda owner: list(blocked)
    sys.modules["src.settings"] = settings_stub
    sys.modules["src.tool_security"] = sec_stub


def test_resolve_allowed_tools_admin_full(monkeypatch):
    _install_stubs(allowed_setting="", blocked=())
    tools = backend.resolve_allowed_tools(owner="admin", disabled_tools=set())
    assert "Bash" in tools and "Write" in tools and "Read" in tools


def test_resolve_allowed_tools_restricted_owner_readonly(monkeypatch):
    _install_stubs(allowed_setting="", blocked=("shell", "write_file"))
    tools = backend.resolve_allowed_tools(owner="public", disabled_tools=set())
    assert "Bash" not in tools and "Write" not in tools and "Edit" not in tools
    assert "Read" in tools and "WebSearch" in tools


def test_resolve_allowed_tools_shell_disabled(monkeypatch):
    _install_stubs(allowed_setting="", blocked=())
    tools = backend.resolve_allowed_tools(owner="admin", disabled_tools={"bash"})
    assert "Bash" not in tools
    assert "Read" in tools
