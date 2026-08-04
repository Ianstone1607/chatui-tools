#!/usr/bin/env python3
"""Agentic rule watcher.

Polls a directory of *.json "agentic rule" files, evaluates each rule's
condition, and when a condition is met fires it by injecting the rule's
wake_prompt as a new user turn into the referenced Open WebUI chat, letting
Claude reply, persisting the two new message nodes back into that chat, and
finally moving the rule file into a processed/ subdirectory so it never
fires again.

Configurable via environment variables (all optional):
    AGENTIC_RULES_DIR     - dir to poll for *.json rule files
    AGENTIC_API_KEY_PATH  - file containing the admin API key (Bearer token)
    AGENTIC_LOG_FILE      - path to the running log file
    AGENTIC_BASE_URL      - Open WebUI base URL
    AGENTIC_POLL_INTERVAL - seconds between polls (default 15)

Run as a long-running loop:
    python3 agentic_watcher.py

Run a single pass (for testing):
    python3 agentic_watcher.py --once
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import requests

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
SCRIPT_DIR = Path(__file__).resolve().parent

RULES_DIR = Path(
    os.environ.get(
        "AGENTIC_RULES_DIR",
        "/var/lib/docker/volumes/open-webui-data/_data/agentic_rules",
    )
)
API_KEY_PATH = Path(
    os.environ.get(
        "AGENTIC_API_KEY_PATH",
        "/var/lib/docker/volumes/open-webui-data/_data/agentic_api_key.txt",
    )
)
LOG_FILE = Path(
    os.environ.get("AGENTIC_LOG_FILE", str(SCRIPT_DIR / "agentic_watcher.log"))
)
BASE_URL = os.environ.get("AGENTIC_BASE_URL", "http://localhost:8080").rstrip("/")
POLL_INTERVAL = int(os.environ.get("AGENTIC_POLL_INTERVAL", "15"))

MODEL = "anthropic/claude-haiku-4.5"

# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

logger = logging.getLogger("agentic_watcher")
logger.setLevel(logging.INFO)
logger.propagate = False

_file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
_file_handler.setFormatter(
    logging.Formatter("%(asctime)s %(levelname)s %(message)s")
)
logger.addHandler(_file_handler)

_stream_handler = logging.StreamHandler(sys.stdout)
_stream_handler.setFormatter(
    logging.Formatter("%(asctime)s %(levelname)s %(message)s")
)
logger.addHandler(_stream_handler)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def load_api_key() -> str:
    return API_KEY_PATH.read_text(encoding="utf-8").strip()


def auth_headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}"}


def evaluate_condition(condition: str) -> tuple[str, int | None]:
    """Return (kind, seconds_or_None).

    kind == "now"         -> fire immediately (seconds == 0)
    kind == "delay"       -> fire once `seconds` have elapsed since created_at
    kind == "unsupported" -> condition type not yet handled (skip, keep polling)
    """
    cond = (condition or "").strip()
    low = cond.lower()

    if "immediate" in low:
        return "now", 0

    m = re.search(r"(\d+)\s*(minutes|minute|min)\b", low)
    if m:
        return "delay", int(m.group(1)) * 60

    return "unsupported", None


def flatten_history(history: dict) -> list[dict]:
    """Flatten the open-webui message tree from root to currentId in order,
    returning a list of {"role":..., "content":...} dicts."""
    messages: dict = history.get("messages") or {}
    current_id = history.get("currentId")

    chain: list[dict] = []
    cur = current_id
    seen: set[str] = set()
    while cur and cur in messages and cur not in seen:
        node = messages[cur]
        chain.append(node)
        seen.add(cur)
        cur = node.get("parentId")

    chain.reverse()
    out: list[dict] = []
    for node in chain:
        role = node.get("role")
        content = node.get("content")
        if role is None or content is None:
            continue
        if isinstance(content, list):
            # Some backends store content as a list of parts; join text bits.
            parts = []
            for part in content:
                if isinstance(part, dict):
                    parts.append(part.get("text") or part.get("content") or "")
                else:
                    parts.append(str(part))
            content = "".join(parts)
        out.append({"role": role, "content": content})
    return out


def extract_reply(data: Any) -> str:
    """Extract the assistant reply text from a non-streamed /api/chat/completions
    response. Open WebUI returns an OpenAI-style payload; we tolerate a few
    shapes so a provider quirk doesn't silently break us."""
    if data is None:
        return ""

    if isinstance(data, dict):
        choices = data.get("choices")
        if isinstance(choices, list) and choices:
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, dict):
                        parts.append(part.get("text") or part.get("content") or "")
                    else:
                        parts.append(str(part))
                return "".join(parts)
            if isinstance(content, str) and content:
                return content

        # OR-compliant backends may return an `output` list of message items.
        output = data.get("output")
        if isinstance(output, list) and output:
            for item in output:
                if isinstance(item, dict) and item.get("type") in (None, "message"):
                    content = item.get("content")
                    if isinstance(content, list):
                        parts = []
                        for part in content:
                            if isinstance(part, dict):
                                parts.append(part.get("text") or "")
                            else:
                                parts.append(str(part))
                        text = "".join(parts)
                        if text:
                            return text
                    elif isinstance(content, str) and content:
                        return content

        # Last resort: top-level content / message.
        if isinstance(data.get("content"), str):
            return data["content"]

    return ""


# --------------------------------------------------------------------------- #
# Open WebUI API calls
# --------------------------------------------------------------------------- #
def fetch_chat(api_key: str, chat_id: str) -> dict:
    url = f"{BASE_URL}/api/v1/chats/{chat_id}"
    resp = requests.get(url, headers=auth_headers(api_key), timeout=60)
    resp.raise_for_status()
    return resp.json()


def send_completion(api_key: str, messages: list[dict], chat_id: str) -> str:
    """Call /api/chat/completions and return the assistant reply text.

    We pass metadata.chat_id so the request is associated with the chat for
    logging/rate-limit purposes, but we deliberately do NOT pass the
    chat-management fields (id / message_ids / user_message / parent_id) that
    would make Open WebUI auto-persist the turn into the chat history. We
    persist the new nodes ourselves afterwards via /api/v1/chats/{chat_id}.
    """
    url = f"{BASE_URL}/api/chat/completions"
    body = {
        "model": MODEL,
        "messages": messages,
        "stream": False,
        "metadata": {"chat_id": chat_id},
    }
    resp = requests.post(url, headers=auth_headers(api_key), json=body, timeout=300)
    resp.raise_for_status()
    data = resp.json()
    reply = extract_reply(data)
    if not reply:
        raise RuntimeError(
            f"completion response had no extractable reply text: {json.dumps(data)[:500]}"
        )
    return reply


def persist_chat(api_key: str, chat_id: str, history: dict, title: str) -> None:
    url = f"{BASE_URL}/api/v1/chats/{chat_id}"
    body = {
        "chat": {
            "history": history,
            "title": title,
            "models": [MODEL],
        }
    }
    resp = requests.post(url, headers=auth_headers(api_key), json=body, timeout=60)
    resp.raise_for_status()


# --------------------------------------------------------------------------- #
# Rule processing
# --------------------------------------------------------------------------- #
def fire_rule(api_key: str, rule: dict) -> str:
    """Fire one rule end-to-end. Returns a short human-readable outcome."""
    chat_id = rule["chat_id"]
    wake_prompt = rule.get("wake_prompt", "")

    # 1. Fetch the existing chat.
    chat_obj = fetch_chat(api_key, chat_id)
    chat_blob = chat_obj.get("chat") or {}
    history = chat_blob.get("history") or {}
    title = chat_obj.get("title") or chat_blob.get("title") or "New Chat"

    messages_map: dict = history.setdefault("messages", {}) or {}
    old_current_id = history.get("currentId")

    # 2. Build the new user message node.
    now = int(time.time())
    user_id = uuid.uuid4().hex
    user_node = {
        "id": user_id,
        "role": "user",
        "content": wake_prompt,
        "parentId": old_current_id,
        "childrenIds": [],
        "timestamp": now,
        "models": [MODEL],
    }

    # 3. Flatten prior conversation (root -> old currentId) and add the new
    #    user turn, then ask Claude to reply.
    prior = flatten_history(history)
    completion_messages = prior + [{"role": "user", "content": wake_prompt}]
    reply_text = send_completion(api_key, completion_messages, chat_id)

    # 4. Build the assistant message node.
    assistant_id = uuid.uuid4().hex
    assistant_node = {
        "id": assistant_id,
        "role": "assistant",
        "content": reply_text,
        "parentId": user_id,
        "childrenIds": [],
        "timestamp": int(time.time()),
        "model": MODEL,
        "models": [MODEL],
        "done": True,
    }

    # 5. Splice both nodes into the history.
    messages_map[user_id] = user_node
    messages_map[assistant_id] = assistant_node

    if old_current_id and old_current_id in messages_map:
        leaf = messages_map[old_current_id]
        child_ids = list(leaf.get("childrenIds") or [])
        if user_id not in child_ids:
            child_ids.append(user_id)
        leaf["childrenIds"] = child_ids

    history["messages"] = messages_map
    history["currentId"] = assistant_id

    # 6. Persist the updated chat.
    persist_chat(api_key, chat_id, history, title)

    return (
        f"reply={len(reply_text)} chars; user_node={user_id[:8]} "
        f"assistant_node={assistant_id[:8]}"
    )


def process_rule_file(rule_path: Path, api_key: str) -> None:
    """Load, evaluate, and (if ready) fire a single rule file. Swallows nothing
    itself beyond condition-skip; callers wrap this in try/except too."""
    with rule_path.open("r", encoding="utf-8") as f:
        rule = json.load(f)

    rule_id = rule.get("rule_id", rule_path.stem)
    chat_id = rule.get("chat_id", "?")
    condition = rule.get("condition", "")

    kind, seconds = evaluate_condition(condition)

    if kind == "unsupported":
        logger.info(
            "rule %s: condition '%s' not yet supported -- skipping (kept pending)",
            rule_id, condition,
        )
        return

    if kind == "delay" and seconds is not None:
        created_at = int(rule.get("created_at") or 0)
        elapsed = time.time() - created_at
        if elapsed < seconds:
            logger.info(
                "rule %s: waiting (%.0fs of %ds elapsed) -- kept pending",
                rule_id, elapsed, seconds,
            )
            return

    # kind == "now", or delay elapsed -> fire.
    logger.info("rule %s: firing (chat %s, condition '%s')", rule_id, chat_id, condition)
    outcome = fire_rule(api_key, rule)

    # Move to processed/ so it doesn't fire again.
    processed_dir = RULES_DIR / "processed"
    processed_dir.mkdir(parents=True, exist_ok=True)
    dest = processed_dir / rule_path.name
    shutil.move(str(rule_path), str(dest))

    logger.info(
        "rule %s: FIRED ok (chat %s) -> %s ; moved to processed/%s",
        rule_id, chat_id, outcome, rule_path.name,
    )


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #
def run_once() -> None:
    api_key = load_api_key()
    rule_files = sorted(RULES_DIR.glob("*.json"))
    logger.info("pass start: %d rule file(s) in %s", len(rule_files), RULES_DIR)
    for rule_path in rule_files:
        try:
            process_rule_file(rule_path, api_key)
        except Exception as exc:  # noqa: BLE001 - one bad rule must not kill the loop
            logger.exception("rule %s: FAILED -- %s", rule_path.name, exc)
    logger.info("pass complete")


def run_loop() -> None:
    logger.info(
        "agentic_watcher started: rules_dir=%s base_url=%s poll=%ds log=%s",
        RULES_DIR, BASE_URL, POLL_INTERVAL, LOG_FILE,
    )
    while True:
        try:
            run_once()
        except Exception as exc:  # noqa: BLE001
            logger.exception("top-level loop error: %s", exc)
        time.sleep(POLL_INTERVAL)


def main() -> None:
    if "--once" in sys.argv[1:] or os.environ.get("AGENTIC_ONCE") == "1":
        run_once()
    else:
        run_loop()


if __name__ == "__main__":
    main()
