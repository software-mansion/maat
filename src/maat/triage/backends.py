"""
Run the triage prompt through a locally installed, already logged-in agent CLI: Claude Code
(`claude`) or Codex (`codex`).

The CLIs are agents, so every tool they have is turned off and they run in an empty temporary
directory: the prompt contains untrusted third-party logs, and the model must answer from the
prompt alone. The answer is constrained by the Triage JSON schema.
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from maat.triage.model import LlmMeta, Triage

type Backend = Literal["claude", "codex"]
BACKENDS: tuple[Backend, ...] = ("claude", "codex")

TIMEOUT_SECONDS = 30 * 60

# Codex tool features that are on by default; each is switched off for the triage run.
_CODEX_DISABLED_FEATURES = [
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "browser_use",
    "browser_use_external",
    "in_app_browser",
    "multi_agent",
]

# Codex has no `max` reasoning effort.
_CODEX_EFFORT = {"max": "xhigh"}


def call_claude_code(
    system_prompt: str, prompt: str, model: str, effort: str
) -> tuple[Triage | None, LlmMeta]:
    meta = LlmMeta(model=model, backend="claude")
    exe = shutil.which("claude")
    if exe is None:
        meta.error = "`claude` CLI not found on PATH"
        return None, meta

    cmd = [
        exe,
        "--print",
        "--output-format=json",
        f"--json-schema={json.dumps(triage_schema())}",
        f"--model={model}",
        f"--effort={effort}",
        f"--system-prompt={system_prompt}",
        # No tools, MCP servers, hooks, CLAUDE.md or session files.
        "--tools=",
        "--strict-mcp-config",
        "--setting-sources=",
        "--no-session-persistence",
    ]
    with tempfile.TemporaryDirectory(prefix="maat-triage-") as cwd:
        out, error = _run(cmd, prompt, cwd)
    if error:
        meta.error = error
        return None, meta

    try:
        result = json.loads(out)
    except json.JSONDecodeError as e:
        meta.error = f"cannot parse `claude` output: {e}"
        return None, meta

    used_models = list(result.get("modelUsage") or {})
    if used_models:
        meta.model = used_models[0]
    usage = result.get("usage") or {}
    meta.input_tokens = (
        (usage.get("input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0)
        + (usage.get("cache_read_input_tokens") or 0)
    ) or None
    meta.output_tokens = usage.get("output_tokens")
    meta.stop_reason = result.get("terminal_reason") or result.get("stop_reason")
    meta.session_id = result.get("session_id")

    if result.get("is_error") or result.get("subtype") != "success":
        meta.error = f"`claude` failed ({result.get('subtype')}): {str(result.get('result'))[:500]}"
        return None, meta
    data = result.get("structured_output")
    if data is None:
        meta.error = "`claude` returned no structured output"
        return None, meta
    return _validate(data, meta)


def call_codex(
    system_prompt: str, prompt: str, model: str | None, effort: str
) -> tuple[Triage | None, LlmMeta]:
    meta = LlmMeta(model=model or "codex default", backend="codex")
    exe = shutil.which("codex")
    if exe is None:
        meta.error = "`codex` CLI not found on PATH"
        return None, meta

    with tempfile.TemporaryDirectory(prefix="maat-triage-") as tmp:
        schema_path = Path(tmp) / "schema.json"
        schema_path.write_text(json.dumps(triage_schema()), encoding="utf-8")
        workdir = Path(tmp) / "work"
        workdir.mkdir()
        cmd = [
            exe,
            "exec",
            "--json",
            f"--output-schema={schema_path}",
            "--ephemeral",
            "--skip-git-repo-check",
            # Don't load the user's MCP servers, profiles or instructions; auth still works.
            "--ignore-user-config",
            "--sandbox=read-only",
            f"--cd={workdir}",
            "-c",
            f"model_reasoning_effort={_CODEX_EFFORT.get(effort, effort)}",
            "-c",
            "web_search=disabled",
        ]
        for feature in _CODEX_DISABLED_FEATURES:
            cmd += ["-c", f"features.{feature}=false"]
        if model:
            cmd += [f"--model={model}"]
        cmd.append("-")  # Read the prompt from stdin.

        # Codex has no system prompt option; the instructions lead the user message instead.
        full_prompt = f"<instructions>\n{system_prompt}</instructions>\n\n{prompt}"
        out, error = _run(cmd, full_prompt, tmp)

    last_message: str | None = None
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        match event.get("type"):
            case "item.completed" if (
                event.get("item", {}).get("type") == "agent_message"
            ):
                last_message = event["item"].get("text")
            case "turn.completed":
                usage = event.get("usage") or {}
                meta.input_tokens = usage.get("input_tokens")
                meta.output_tokens = (usage.get("output_tokens") or 0) + (
                    usage.get("reasoning_output_tokens") or 0
                )
                meta.stop_reason = "completed"
            case "turn.failed" | "error":
                error = error or f"`codex` failed: {json.dumps(event)[:500]}"
            case "thread.started":
                meta.session_id = event.get("thread_id")
    if error:
        meta.error = error
        return None, meta
    if last_message is None:
        meta.error = "`codex` returned no answer"
        return None, meta
    try:
        data = json.loads(last_message)
    except json.JSONDecodeError as e:
        meta.error = f"`codex` answer is not JSON: {e}"
        return None, meta
    return _validate(data, meta)


def triage_schema() -> dict[str, Any]:
    """
    The Triage JSON schema in the strict form structured outputs need: every object closed and
    every property required (Codex rejects anything else).
    """

    def strict(node: Any) -> Any:
        if isinstance(node, dict):
            node = {k: strict(v) for k, v in node.items() if k != "default"}
            if node.get("type") == "object" and "properties" in node:
                node["required"] = list(node["properties"])
                node["additionalProperties"] = False
            return node
        if isinstance(node, list):
            return [strict(v) for v in node]
        return node

    return strict(Triage.model_json_schema())


def _run(cmd: list[str], stdin: str, cwd: str) -> tuple[str, str | None]:
    name = Path(cmd[0]).name
    try:
        proc = subprocess.run(
            cmd,
            input=stdin,
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return "", f"`{name}` timed out after {TIMEOUT_SECONDS}s"
    except OSError as e:
        return "", f"cannot run `{name}`: {e}"
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip())[-1000:]
        return proc.stdout, f"`{name}` exited with {proc.returncode}: {detail}"
    return proc.stdout, None


def _validate(data: Any, meta: LlmMeta) -> tuple[Triage | None, LlmMeta]:
    try:
        return Triage.model_validate(data), meta
    except ValidationError as e:
        meta.error = f"invalid structured output: {e}"
        return None, meta
