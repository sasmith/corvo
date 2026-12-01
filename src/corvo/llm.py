"""Structured LLM calls through either the Anthropic API or Claude Code.

Generation needs one operation: given a system prompt, a JSON schema, and a short
conversation, return an object matching the schema. Two backends provide it:

- `api`: the Anthropic Messages API with a forced tool call (ANTHROPIC_API_KEY).
- `claude-code`: the unmodified `claude` CLI in print mode with `--json-schema`,
  signed in however Claude Code is signed in (for example a Claude subscription).
  Tools, CLAUDE.md, hooks, plugins, and MCP servers are turned off, so the call is a
  plain prompt-in, JSON-out request.

A conversation is a list of turns. A "user" turn is text. An "assistant" turn is an
object the model returned earlier; the user turn after it is feedback on that object.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Literal, Protocol

from .config import LLMConfig

Turn = tuple[Literal["user"], str] | tuple[Literal["assistant"], dict[str, Any]]


class LLMError(RuntimeError):
    pass


class Backend(Protocol):
    # One entry per call: {"model", "input_tokens", "output_tokens", ...} as reported.
    usage: list[dict[str, Any]]

    def call(
        self,
        *,
        model: str,
        system: str,
        name: str,
        schema: dict[str, Any],
        turns: list[Turn],
        max_tokens: int,
    ) -> dict[str, Any]: ...


class APIBackend:
    """Anthropic Messages API; the schema is a tool the model is told to call."""

    def __init__(self, client: Any | None = None) -> None:
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self.client = client
        self.usage: list[dict[str, Any]] = []
        # Extra request fields, e.g. {"thinking": {"type": "between_tools"},
        # "output_config": {"effort": "low"}} (the reader sets them, reader.model_options).
        self.extra: dict[str, Any] = {}
        # Answer through `output_config.format` (JSON text) instead of a tool (_structured).
        self.structured = False

    def call(
        self,
        *,
        model: str,
        system: str,
        name: str,
        schema: dict[str, Any],
        turns: list[Turn],
        max_tokens: int,
    ) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        for i, (role, content) in enumerate(turns):
            if role == "assistant":
                block = {"type": "tool_use", "id": f"toolu_{i}", "name": name, "input": content}
                messages.append({"role": "assistant", "content": [block]})
            elif messages and messages[-1]["role"] == "assistant":
                result = {
                    "type": "tool_result",
                    "tool_use_id": f"toolu_{i - 1}",
                    "is_error": True,
                    "content": content,
                }
                messages.append({"role": "user", "content": [result]})
            else:
                messages.append({"role": "user", "content": content})
        if self.structured and all(role == "user" for role, _ in turns):
            blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
            return self._structured(model, blocks, schema, messages, max_tokens, name)
        # Current models reject forced tool use (tool_choice "tool"/"any" is a 400), so the
        # tool is offered with tool_choice "auto" and the prompt says to answer through it.
        # If the model replies in text anyway, ask once more.
        system = f"{system}\n\nRespond only by calling the `{name}` tool; never answer in text."
        tools = [{"name": name, "description": "Submit the result.", "input_schema": schema}]
        # The cache breakpoint on the system block caches tools + system (the API's prefix
        # order). Callers send the same system prompt and tool on every call of a task
        # (each intake reply, each lesson attempt), so calls after the first within 5
        # minutes read that prefix at a twentieth of the input price; the first pays 1.25x
        # for the write. Prefixes under the model's minimum (512 tokens on Opus 5.5) are
        # sent uncached without error.
        system_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        for attempt in range(2):
            response = self.client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system_blocks,
                tools=tools,
                tool_choice={"type": "auto"},
                messages=messages,
                **({"extra_body": self.extra} if self.extra else {}),
            )
            self.usage.append(_usage(model, getattr(response, "usage", None)))
            for block in response.content:
                if getattr(block, "type", None) == "tool_use" and block.name == name:
                    return dict(block.input)
            if attempt == 0:
                text = [b.model_dump() if hasattr(b, "model_dump") else b for b in response.content]
                messages = messages + [
                    {"role": "assistant", "content": text or [{"type": "text", "text": "(empty)"}]},
                    {
                        "role": "user",
                        "content": f"Submit your answer by calling the `{name}` tool.",
                    },
                ]
        raise LLMError(f"Model did not call {name}")

    def _structured(
        self,
        model: str,
        system_blocks: list[dict[str, Any]],
        schema: dict[str, Any],
        messages: list[dict[str, Any]],
        max_tokens: int,
        name: str,
    ) -> dict[str, Any]:
        """The answer as JSON text constrained to the schema (`output_config.format`): no
        tool, so nothing is written before it (with a tool, Sonnet 5.5 at
        `between_tools` writes its plan as text first, half a call's output tokens)."""
        extra = dict(self.extra)
        fmt = {"type": "json_schema", "schema": {**schema, "additionalProperties": False}}
        extra["output_config"] = {**(extra.get("output_config") or {}), "format": fmt}
        response = self.client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system_blocks,
            messages=messages,
            extra_body=extra,
        )
        self.usage.append(_usage(model, getattr(response, "usage", None)))
        text = "".join(
            getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text"
        )
        try:
            out = json.loads(text)
        except ValueError as e:
            raise LLMError(f"{name}: not JSON ({e}): {text[:200]}") from e
        if not isinstance(out, dict):
            raise LLMError(f"{name}: not an object: {text[:200]}")
        return out


class ClaudeCodeBackend:
    """`claude -p --json-schema`, using Claude Code's own sign-in."""

    def __init__(self, binary: str = "claude") -> None:
        found = shutil.which(binary)
        if not found:
            raise LLMError(
                f"{binary!r} not found. Install Claude Code and sign in once by running `claude`."
            )
        self.binary = found
        self.usage: list[dict[str, Any]] = []
        self.extra: dict[str, Any] = {}  # as APIBackend's; only the effort applies here

    def call(
        self,
        *,
        model: str,
        system: str,
        name: str,
        schema: dict[str, Any],
        turns: list[Turn],
        max_tokens: int,
    ) -> dict[str, Any]:
        parts = []
        for role, content in turns:
            if role == "assistant":
                parts.append(f"Your previous answer:\n{json.dumps(content, ensure_ascii=False)}")
            else:
                parts.append(content)
        effort = (self.extra.get("output_config") or {}).get("effort")
        with tempfile.TemporaryDirectory() as tmp:
            system_file = Path(tmp) / "system.txt"
            system_file.write_text(system, encoding="utf-8")
            result = subprocess.run(
                [
                    self.binary, "-p",
                    "--output-format", "json",
                    "--json-schema", json.dumps(schema),
                    "--system-prompt-file", str(system_file),
                    "--model", model,
                    "--tools", "",
                    "--disallowedTools", "mcp__*",
                    "--strict-mcp-config",
                    "--safe-mode",
                    "--no-session-persistence",
                    *(["--effort", effort] if effort else []),
                ],
                input="\n\n".join(parts),
                capture_output=True,
                text=True,
                cwd=tmp,  # an empty directory: nothing project-specific to discover
                check=False,
            )  # fmt: skip
        if not result.stdout.strip():
            raise LLMError(f"claude exited {result.returncode}: {result.stderr.strip()[:500]}")
        out = json.loads(result.stdout)
        call = _usage(model, out.get("usage"))
        if isinstance(out.get("total_cost_usd"), int | float):
            call["cost_usd"] = out["total_cost_usd"]  # API-equivalent; a subscription isn't billed
        self.usage.append(call)
        if out.get("is_error") or result.returncode != 0 or "structured_output" not in out:
            raise LLMError(f"claude failed ({out.get('subtype')}): {str(out.get('result'))[:500]}")
        return dict(out["structured_output"])


USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def _usage(model: str, usage: Any) -> dict[str, Any]:
    """Token counts from an API response's `usage` (object or dict); absent ones skipped."""
    call: dict[str, Any] = {"model": model}
    for f in USAGE_FIELDS:
        value = usage.get(f) if isinstance(usage, dict) else getattr(usage, f, None)
        if isinstance(value, int):
            call[f] = value
    return call


def make_backend(cfg: LLMConfig) -> Backend:
    if cfg.backend == "claude-code":
        return ClaudeCodeBackend(cfg.claude_binary)
    return APIBackend()
