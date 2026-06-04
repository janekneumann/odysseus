# Claude Code Agent Backend — Quick Start

Run Odysseus **Agent mode** on your Claude **Pro/Max subscription** (no API key, no per-token billing).

The agent is handled by the locally installed `claude` CLI. It streams back into the normal chat UI with full tool-call display (Bash output, file reads, web fetches).

---

## 1. Prerequisites

| Requirement | How to get it |
|---|---|
| Claude Code CLI | [code.claude.com](https://code.claude.com/docs) |
| Logged-in session | `claude login` (browser) **or** `CLAUDE_CODE_OAUTH_TOKEN` env var (headless) |
| Odysseus on this branch | `git pull` → `python setup.py` → restart |

Verify the CLI is reachable from the server:

```bash
claude -p "ping" --output-format json
```

You should get a JSON response with `"subtype": "success"`. If you see an auth error, run `claude login` first.

**Headless / Docker installs** (no browser on the server): run `claude setup-token` on any machine where you're already logged in. Copy the printed token, then on the server:

```bash
export CLAUDE_CODE_OAUTH_TOKEN=claude_oauth_token_1_...
```

Add that line to your `.env` to persist it across restarts.

---

## 2. Register the provider

1. Open Odysseus → **Settings → Models → Add provider**.
2. Set **Base URL** to:
   ```
   claude-code://subscription
   ```
3. Leave **API key** empty.
4. Set **Name** to something memorable, e.g. `Claude (subscription)`.
5. Click **Save**. The provider registers instantly — no probe is attempted (there's no HTTP server).

You'll see `opus`, `sonnet`, and `haiku` as selectable models. These are shorthand aliases passed straight to the `--model` flag. You can also type a full model ID (e.g. `claude-opus-4-8`).

---

## 3. Test it

1. In chat, switch to **Agent** mode (the toggle in the input bar).
2. Select the `Claude (subscription)` provider and pick a model.
3. Send a message that exercises a tool, for example:

   > What files are in the current directory? List them with sizes.

4. You should see in the chat:
   - A **tool_start** card showing the Bash or Glob command.
   - A **tool_output** card with the result (exit code 0 = success).
   - The assistant's final reply.

The agent runs in a sandboxed workspace at `data/agent_workspaces/<user>/<session>/`.

---

## 4. What tools the agent has

| Tool | What it does |
|---|---|
| `Bash` | Run shell commands in the session workspace |
| `Read` | Read files (in the workspace) |
| `Write` | Write/create files |
| `Edit` | Patch files |
| `Glob` | Find files by pattern |
| `Grep` | Search file contents |
| `WebSearch` | Search the web |
| `WebFetch` | Fetch a URL |

**Not available (Phase 1):** Odysseus-native tools — documents panel, memory, notes, email, calendar. Those require an MCP bridge that is not yet built.

**Non-admin users** get a read-only subset: Bash/Write/Edit are removed. Admins get all tools listed above.

---

## 5. Troubleshooting

**"Claude Code is not installed"**
The `claude` binary is not on `PATH`. Either install it or set `CLAUDE_CLI_PATH=/path/to/claude` in your `.env`.

**Auth error / "not authenticated"**
`claude login` has not been run (or the stored session expired). Re-run `claude login`, or set `CLAUDE_CODE_OAUTH_TOKEN` for headless use.

**Empty response / no tool calls**
Check `docker compose logs odysseus | grep "claude agent"` (or your server log). The most common cause is a model alias that the CLI doesn't recognise — try `sonnet` or `opus` instead of a custom string.

**"exit code 1" in tool_output**
The command the agent tried to run failed inside the sandbox. This is normal for bad commands and is shown in the UI so you can see what happened. The agent will usually retry or explain the error.

**ANTHROPIC_API_KEY is set in my env**
Odysseus scrubs it per call so the subscription is used. You can confirm this is working by checking the `cost_usd` field in the metrics card at the end of a response — it will reflect subscription usage, not API pricing.

---

## 6. Configuration knobs

Set these in **Settings → Admin** (or directly in `data/settings.json`):

| Key | Default | Description |
|---|---|---|
| `claude_agent_allowed_tools` | *(all eight)* | Space-separated Claude Code tool names to allow. Overrides the default set for all owners. |

Set these in `.env`:

| Variable | Description |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | Long-lived subscription token for headless/Docker use (`claude setup-token`) |
| `CLAUDE_CLI_PATH` | Absolute path to the `claude` binary if it's not on `PATH` |

---

## 7. Known limits and caveats

- **Billing:** This draws on your Pro/Max plan. As of 2026-06-15, headless Agent-SDK usage on Pro/Max comes from a **separate monthly credit** ($20 Pro / $100–$200 Max) that you activate once at [claude.ai/settings](https://claude.ai/settings).
- **Concurrency:** Each agent session spawns one `claude` subprocess. High concurrency uses proportionally more RAM (~50–150 MB per active session).
- **Session context:** Each turn currently starts a fresh CLI session. Multi-turn conversation history is flattened into a transcript and included in the prompt, so the agent has context — but prior tool results live only in the text, not in a resumed session. Resume-by-session-id is a planned follow-up.
- **Streaming:** Text is streamed token-by-token as deltas. Tool outputs appear only after execution completes (same as the built-in tool loop).
