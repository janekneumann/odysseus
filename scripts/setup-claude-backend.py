#!/usr/bin/env python3
"""setup-claude-backend.py — one-command setup for the Claude Code agent backend.

Checks that the `claude` CLI is installed and authenticated, then registers the
`claude-code://subscription` provider in Odysseus so Agent mode runs on your
Claude Pro/Max subscription. Safe to re-run (won't create duplicates).

Usage:
    python scripts/setup-claude-backend.py

Run it from the Odysseus repo root, using the same Python/venv the app uses.
"""

import json
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SENTINEL_URL = "claude-code://subscription"


def main() -> int:
    from src.claude_agent_backend import check_readiness
    from core.database import SessionLocal, ModelEndpoint

    print("Claude Code agent backend — setup\n" + "-" * 34)

    # 1. Is the CLI installed and authenticated?
    status = check_readiness()
    if not status["available"]:
        print(f"✗ {status['reason']}")
        print("\n  Install Claude Code:  https://code.claude.com/docs")
        return 1
    print("✓ claude CLI found")

    if not status["authed"]:
        print(f"✗ {status['reason']}")
        print("\n  Log in:               claude login")
        print("  ...or headless:       export CLAUDE_CODE_OAUTH_TOKEN=$(claude setup-token)")
        return 1
    print("✓ subscription credentials present")
    if status["reason"]:
        print(f"  note: {status['reason']}")

    # 2. Register the provider (dedupe on base_url).
    db = SessionLocal()
    try:
        existing = (
            db.query(ModelEndpoint)
            .filter(ModelEndpoint.base_url == SENTINEL_URL)
            .first()
        )
        if existing:
            print(f"\n✓ provider already registered (id: {existing.id}) — nothing to do")
        else:
            ep = ModelEndpoint(
                id=str(uuid.uuid4())[:8],
                name="Claude (subscription)",
                base_url=SENTINEL_URL,
                api_key=None,
                is_enabled=True,
                model_type="llm",
                endpoint_kind="auto",
                pinned_models=json.dumps(["opus", "sonnet", "haiku"]),
                supports_tools=None,
                owner=None,  # shared: visible to all users
            )
            db.add(ep)
            db.commit()
            print(f"\n✓ registered provider 'Claude (subscription)' (id: {ep.id})")
    finally:
        db.close()

    print("\nDone. Next:")
    print("  1. Restart Odysseus (or refresh if it's already running).")
    print("  2. Open chat, switch to Agent mode.")
    print("  3. Pick 'Claude (subscription)' and a model (opus / sonnet / haiku).")
    print("  4. Ask something tool-shaped, e.g. \"list the files here with sizes\".")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
