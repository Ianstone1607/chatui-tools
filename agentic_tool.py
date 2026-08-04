"""
title: Agentic Reprompt
author: chatui
version: 0.1.0
description: Lets the assistant register its own wake-up conditions for the current chat.
"""

import json
import os
import secrets
import time

RULES_DIR = "/app/backend/data/agentic_rules"


class Tools:
    """Agentic self-reprompt tool.

    Exposes a single function, set_reprompt, that the assistant can call
    mid-conversation to record a condition under which it would like to be
    woken back up later. Each call writes a JSON rule file under
    /app/backend/data/agentic_rules/ keyed by a short rule_id and tagged with
    the current chat_id, so an external watcher (built separately) can later
    inject the wake_prompt back into this same chat thread.
    """

    async def set_reprompt(
        self,
        condition: str,
        wake_prompt: str,
        __chat_id__: str = None,
    ) -> str:
        """Register a wake-up condition for the current conversation.

        Call this whenever you, the assistant, decide that this chat should be
        re-engaged later when something specific happens. A separate watcher
        (not part of this tool) evaluates the conditions and, when one is met,
        injects the wake_prompt as a new user turn into THIS chat so you keep
        your full context. No RAG/memory is involved -- it is the same
        continuous chat thread.

        :param condition: A short, unambiguous, machine-checkable description of
            the trigger that should wake this conversation back up. Today this
            is recorded as free text and evaluated by an external watcher later
            (e.g. "A new file named Q4-plan.docx appears in the shared Google
            Drive folder" or "The user sends a message containing the word
            READY"). Keep it concrete and singular.
        :param wake_prompt: The exact message to inject into this chat when the
            condition is met. This becomes a new user turn that you will
            respond to, so phrase it as an instruction or question to yourself,
            including any context the future you will need (you will not have
            access to this call's arguments except what you write here).
        """
        if not __chat_id__:
            return (
                "set_reprompt failed: the current chat_id was not provided, so "
                "the rule cannot be tied to this conversation."
            )

        os.makedirs(RULES_DIR, exist_ok=True)

        rule_id = secrets.token_hex(4)
        path = os.path.join(RULES_DIR, f"{rule_id}.json")
        while os.path.exists(path):
            rule_id = secrets.token_hex(4)
            path = os.path.join(RULES_DIR, f"{rule_id}.json")

        record = {
            "rule_id": rule_id,
            "condition": condition,
            "wake_prompt": wake_prompt,
            "chat_id": __chat_id__,
            "created_at": int(time.time()),
        }

        with open(path, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2)

        return (
            f"Reprompt rule '{rule_id}' registered for chat {__chat_id__} at "
            f"{path}. Condition: {condition}"
        )
