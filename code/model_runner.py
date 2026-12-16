#!/usr/bin/env python3
"""Unified multi-model runner for Claude, Codex, and Gemini.

Provides async wrappers around each provider's CLI, returning response text
and feeding token usage into the pipeline's TokenTracker.

All three providers are invoked via their respective CLIs (subprocess),
wrapped in ``asyncio`` executors so the main event loop stays non-blocking.
"""

import asyncio
import json
import os
import subprocess
import tempfile
from datetime import datetime


class ModelRunnerError(Exception):
    """Raised when a model runner encounters a fatal error.

    Attributes:
        provider: The model provider (claude, codex, gemini).
        error_type: Category of error (subprocess_error, non_zero_exit, json_parse_error, empty_response).
        message: Human-readable error message.
        exit_code: Process exit code (if applicable).
        stderr: Stderr output from the CLI (if any).
        stdout: Raw stdout (for debugging).
    """

    def __init__(
        self,
        provider: str,
        error_type: str,
        message: str,
        exit_code: int | None = None,
        stderr: str = "",
        stdout: str = "",
    ):
        self.provider = provider
        self.error_type = error_type
        self.exit_code = exit_code
        self.stderr = stderr
        self.stdout = stdout
        super().__init__(message)

    def __str__(self):
        parts = [f"[{self.provider}] {self.error_type}: {self.args[0]}"]
        if self.exit_code is not None:
            parts.append(f"exit_code={self.exit_code}")
        if self.stderr:
            # Truncate stderr for display
            stderr_preview = self.stderr[:500] + ("..." if len(self.stderr) > 500 else "")
            parts.append(f"stderr={stderr_preview!r}")
        return " | ".join(parts)

    def full_details(self) -> str:
        """Return full error details for logging to file."""
        lines = [
            f"# Model Runner Error",
            f"",
            f"**Provider:** {self.provider}",
            f"**Error Type:** {self.error_type}",
            f"**Message:** {self.args[0]}",
        ]
        if self.exit_code is not None:
            lines.append(f"**Exit Code:** {self.exit_code}")
        if self.stderr:
            lines.extend(["", "## Stderr", "```", self.stderr, "```"])
        if self.stdout:
            lines.extend(["", "## Stdout (first 2000 chars)", "```", self.stdout[:2000], "```"])
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Claude wrapper
# ---------------------------------------------------------------------------

CLAUDE_MODEL = "claude-fable-5-2"


def make_claude_options(claude_cfg: dict, working_dir: str | None = None) -> dict:
    """Select a model and credentials for the configured Claude provider."""
    provider = claude_cfg.get("provider", "subscription")
    if provider not in ("subscription", "api_key", "bedrock"):
        raise ValueError(f"Unknown Claude provider {provider!r}. Use 'subscription', 'api_key', or 'bedrock'.")
    settings = claude_cfg.get(provider, {})
    default_model = CLAUDE_MODEL
    env = {}
    if provider == "api_key":
        env["ANTHROPIC_API_KEY"] = settings.get("key") or os.environ.get("ANTHROPIC_API_KEY", "")
    elif provider == "bedrock":
        default_model = f"global.anthropic.{CLAUDE_MODEL}"
        env["CLAUDE_CODE_USE_BEDROCK"] = "1"
        env["AWS_PROFILE"] = settings.get("aws_profile", "default")

    options = {
        "cli_path": claude_cfg.get("cli_path", "claude"),
        "permission_mode": claude_cfg.get("permission_mode", "bypassPermissions"),
        "reasoning_effort": claude_cfg.get("reasoning_effort"),
        "model": settings.get("model", default_model),
        "env": env,
    }
    if working_dir is not None:
        options["cwd"] = working_dir
    return options


def claude_environment(options: dict) -> dict:
    """Isolate the selected Claude provider before invoking the CLI."""
    extra_env = options.get("env", {})
    if "ANTHROPIC_API_KEY" in extra_env and not extra_env["ANTHROPIC_API_KEY"].strip():
        raise ValueError("Claude API access requires ANTHROPIC_API_KEY or claude.api_key.key.")
    provider_vars = {
        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
        "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "AWS_PROFILE", "ANTHROPIC_MODEL",
    }
    env = {k: v for k, v in os.environ.items() if k not in provider_vars}
    env.update(extra_env)
    if options.get("reasoning_effort"):
        env["CLAUDE_CODE_EFFORT_LEVEL"] = options["reasoning_effort"]
    return env


def claude_result_text(data: object) -> str:
    """Return the assistant text from a successful Claude CLI result."""
    if not isinstance(data, dict) or data.get("type", "result") != "result":
        raise ValueError("Claude returned an invalid result object")
    if data.get("is_error") or data.get("subtype", "success") != "success":
        detail = data.get("result") or data.get("errors") or data.get("subtype", "")
        raise ValueError(f"Claude reported an error: {str(detail)[:500]}")
    response = data.get("result")
    if not isinstance(response, str) or not response.strip():
        raise ValueError("Claude returned no assistant text")
    return response


async def run_claude_agent(
    prompt: str,
    working_dir: str,
    claude_opts: dict,
    logger=None,
    tracker=None,
    call_name: str = "",
    instructions: str | None = None,
) -> str:
    """Run the Claude CLI as a proof-search agent. Returns response text.

    Args:
        prompt: The full prompt string to send.
        working_dir: Directory the agent operates in (cwd for subprocess).
        claude_opts: Dict with keys: cli_path, model, env.
        logger: Optional PipelineLogger for streaming output.
        tracker: Optional TokenTracker for recording token usage.
        call_name: Human-readable label for this call.
        instructions: Optional system prompt to append.
    """
    cli_path = claude_opts.get("cli_path", "claude")
    model = claude_opts.get("model", CLAUDE_MODEL)
    env = claude_environment(claude_opts)

    cmd = [
        cli_path,
        "-p",
        "--output-format", "json",
        "--permission-mode", claude_opts.get("permission_mode", "bypassPermissions"),
        "--model", model,
    ]
    if instructions:
        cmd += ["--append-system-prompt", instructions]
    cmd.append(prompt)

    def _call():
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=working_dir,
            env=env,
        )

    MAX_RETRIES = 3
    RETRY_BACKOFF = [30, 60, 120]  # seconds between retries

    start = datetime.now()
    if logger:
        logger.log(f"[Claude] Starting {call_name} (model={model})")

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        attempt_start = datetime.now()

        try:
            result = await asyncio.get_event_loop().run_in_executor(None, _call)
        except Exception as exc:
            elapsed = (datetime.now() - attempt_start).total_seconds()
            if logger:
                logger.log(f"[Claude] EXCEPTION (attempt {attempt}/{MAX_RETRIES}): "
                           f"{type(exc).__name__}: {exc}")
            last_error = ModelRunnerError(
                provider="claude",
                error_type="subprocess_error",
                message=f"Failed to execute Claude CLI: {type(exc).__name__}: {exc}",
            )
            if attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF[attempt - 1]
                if logger:
                    logger.log(f"[Claude] Retrying in {wait}s...")
                await asyncio.sleep(wait)
                continue
            if tracker:
                tracker.record(call_name or "claude", 0, 0,
                               (datetime.now() - start).total_seconds(),
                               provider="claude", model=model)
            raise last_error

        elapsed = (datetime.now() - attempt_start).total_seconds()

        # Log stderr if present (contains error messages from CLI)
        if result.stderr and result.stderr.strip() and logger:
            logger.log(f"[Claude] stderr:\n{result.stderr.strip()}")

        # --- Parse JSON output ---
        response = ""
        input_tokens = 0
        output_tokens = 0
        response_error = None

        try:
            data = json.loads(result.stdout)
            usage = data.get("modelUsage") if isinstance(data, dict) else None
            if isinstance(usage, dict):
                for stats in usage.values():
                    if isinstance(stats, dict):
                        input_tokens += stats.get("inputTokens", 0)
                        output_tokens += stats.get("outputTokens", 0)
            response = claude_result_text(data)
        except ValueError as exc:
            response_error = str(exc)
            error_type = "json_parse_error" if isinstance(exc, json.JSONDecodeError) else "invalid_response"

        if result.returncode != 0:
            error_type = "non_zero_exit"
            response_error = f"Claude CLI exited with code {result.returncode}"

        if response_error:
            if logger:
                logger.log(f"[Claude] {response_error} "
                           f"(attempt {attempt}/{MAX_RETRIES})")
            last_error = ModelRunnerError(
                provider="claude",
                error_type=error_type,
                message=response_error,
                exit_code=result.returncode,
                stderr=result.stderr,
                stdout=result.stdout,
            )
            if attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF[attempt - 1]
                if logger:
                    logger.log(f"[Claude] Retrying in {wait}s...")
                await asyncio.sleep(wait)
                continue
            if tracker:
                tracker.record(call_name or "claude", input_tokens, output_tokens,
                               (datetime.now() - start).total_seconds(),
                               provider="claude", model=model)
            raise last_error

        # Success — break out of retry loop
        if attempt > 1 and logger:
            logger.log(f"[Claude] Succeeded on attempt {attempt}")
        break

    total_elapsed = (datetime.now() - start).total_seconds()
    if logger:
        logger.log(f"[Claude] Completed {call_name} in {total_elapsed:.0f}s "
                    f"({input_tokens} in / {output_tokens} out)")

    if tracker:
        tracker.record(call_name or "claude", input_tokens, output_tokens,
                       total_elapsed, provider="claude", model=model)

    return response


# ---------------------------------------------------------------------------
# Codex wrapper
# ---------------------------------------------------------------------------

DEFAULT_CODEX_MODEL = "gpt-6.3-astra"
# QED selects up to ultra for known Codex models (2026-12-15 CLI catalog).
CODEX_MODEL_MAX_EFFORT = {
    DEFAULT_CODEX_MODEL: "ultra",
    "gpt-6.2-astra": "ultra", "gpt-6.2-sol": "ultra",
    "gpt-6.1-terra": "ultra", "gpt-6.1-sol": "ultra",
    "gpt-6-astra": "ultra", "gpt-6-sol": "ultra", "gpt-6-luna": "max",
    "gpt-5.6-sol": "ultra", "gpt-5.6-terra": "ultra", "gpt-5.6-luna": "max",
    "gpt-5.5": "xhigh",
}


def codex_reasoning_effort(config: dict) -> str:
    model = config.get("model", DEFAULT_CODEX_MODEL)
    requested = config.get("reasoning_effort")
    if requested and requested != "ultra":
        return requested
    return CODEX_MODEL_MAX_EFFORT.get(model, requested or "max")


def run_codex_cli(prompt: str, config: dict, working_dir: str, timeout=None):
    cmd = [
        config.get("cli_path", "codex"), "--search", "-m", config.get("model", DEFAULT_CODEX_MODEL),
        "-c", f'model_reasoning_effort="{codex_reasoning_effort(config)}"',
        "exec", "--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
        "-C", working_dir, prompt,
    ]
    return subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          cwd=working_dir, timeout=timeout)


def parse_codex_result(result, tracker=None, call_name="", model="", elapsed=0.0) -> str:
    """Read the assistant response and reject a failed turn, even after a progress message."""
    details = dict(exit_code=result.returncode, stderr=result.stderr, stdout=result.stdout)
    response = ""
    input_tokens = output_tokens = 0
    try:
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("Expected a Codex event object.")
            kind = event.get("type")
            if kind == "turn.failed":
                error = event.get("error")
                message = error.get("message") if isinstance(error, dict) else error
                raise ModelRunnerError("codex", "turn_failed", message or "Codex turn failed.", **details)
            if kind in ("error", "turn.started"):
                response = ""
            elif kind == "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "agent_message" and item.get("phase") != "commentary":
                    response = item.get("text", "")
            elif kind == "turn.completed":
                usage = event.get("usage") or {}
                input_tokens += usage.get("input_tokens", 0)
                output_tokens += usage.get("output_tokens", 0)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ModelRunnerError("codex", "json_parse_error", f"Invalid Codex output: {exc}", **details) from exc
    finally:
        if tracker:
            tracker.record(call_name or "codex", input_tokens, output_tokens, elapsed,
                           provider="codex", model=model)

    # Some CLI versions exit nonzero after returning an assistant message.
    if not isinstance(response, str) or not response.strip():
        if result.returncode:
            raise ModelRunnerError("codex", "non_zero_exit", f"Codex exited with code {result.returncode}.", **details)
        raise ModelRunnerError("codex", "empty_response", "Codex returned no response text.", **details)
    return response


async def run_codex_agent(
    prompt: str,
    working_dir: str,
    codex_config: dict,
    logger=None,
    tracker=None,
    call_name: str = "",
) -> str:
    model = codex_config.get("model", DEFAULT_CODEX_MODEL)
    start = datetime.now()
    if logger:
        logger.log(f"[Codex] Starting {call_name} (model={model})")
    try:
        result = await asyncio.to_thread(run_codex_cli, prompt, codex_config, working_dir)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        elapsed = (datetime.now() - start).total_seconds()
        if tracker:
            tracker.record(call_name or "codex", 0, 0, elapsed, provider="codex", model=model)
        raise ModelRunnerError("codex", "subprocess_error", str(exc)) from exc

    elapsed = (datetime.now() - start).total_seconds()
    if logger and result.stderr.strip():
        logger.log(f"[Codex] stderr:\n{result.stderr.strip()}")
    response = parse_codex_result(result, tracker, call_name, model, elapsed)
    if logger:
        logger.log(f"[Codex] Completed {call_name} in {elapsed:.0f}s (exit code {result.returncode})")
    return response


# ---------------------------------------------------------------------------
# Gemini wrapper
# ---------------------------------------------------------------------------

def is_antigravity_cli(cli_path: str) -> bool:
    return os.path.basename(cli_path).lower() in ("agy", "agy.exe")


def gemini_model(config: dict) -> str:
    # Older configurations can omit cli_path and use the original Gemini CLI.
    if is_antigravity_cli(config.get("cli_path", "gemini")):
        return config.get("model", "gemini-4-carbon")
    return config.get("model", "gemini-3.1-pro-preview")


def run_gemini_cli(prompt: str, config: dict, working_dir=None, timeout=None):
    """Run the selected Gemini client. Both clients return a JSON envelope."""
    cli_path = config.get("cli_path", "gemini")
    model = gemini_model(config)
    approval = config.get("approval_mode", "yolo")
    level = config.get("thinking_level")
    budget = config.get("thinking_budget")
    env = os.environ.copy()
    if config.get("api_key"):
        env["GEMINI_API_KEY"] = config["api_key"]
    options = dict(capture_output=True, text=True, cwd=working_dir, timeout=timeout, env=env)

    if is_antigravity_cli(cli_path):
        if budget is not None:
            raise ValueError("Antigravity CLI cannot use thinking_budget. Set thinking_level or omit both settings.")
        cmd = [cli_path, "--model", model, "--output-format", "json", "-p", prompt]
        if level:
            cmd.extend(["--effort", level.lower()])
        if approval == "yolo":
            cmd.append("--dangerously-skip-permissions")
        else:
            mode = "accept-edits" if approval == "auto_edit" else approval
            cmd.extend(["--mode", mode])
        return subprocess.run(cmd, **options)

    cmd = [cli_path, "-m", model, "--approval-mode", approval, "-o", "json", "-p", prompt]
    if not level and budget is None:
        return subprocess.run(cmd, **options)
    if level and budget is not None:
        raise ValueError("Select one Gemini thinking setting. Use thinking_level or thinking_budget.")

    thinking_config = {"thinkingLevel": level} if level else {"thinkingBudget": budget}
    settings = {"modelConfigs": {"overrides": [{
        "match": {"model": model},
        "modelConfig": {"generateContentConfig": {"thinkingConfig": thinking_config}},
    }]}}
    with tempfile.TemporaryDirectory(prefix="qed-gemini-home-") as gemini_home:
        settings_dir = os.path.join(gemini_home, ".gemini")
        os.makedirs(settings_dir)
        with open(os.path.join(settings_dir, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(settings, f)
        env["GEMINI_CLI_HOME"] = gemini_home
        return subprocess.run(cmd, **options)


def parse_gemini_result(result, tracker=None, call_name="", model="", elapsed=0.0) -> str:
    """Return assistant text. Reject failed calls and invalid JSON envelopes."""
    details = dict(exit_code=result.returncode, stderr=result.stderr, stdout=result.stdout)
    try:
        data = json.loads(result.stdout)
    except ValueError:
        data = None

    input_tokens = output_tokens = 0
    if tracker and isinstance(data, dict):
        if "usage" in data:  # Antigravity includes thinking tokens in output_tokens.
            usage = data.get("usage") or {}
            input_tokens = usage.get("input_tokens", 0)
            output_tokens = usage.get("output_tokens", 0)
        else:
            for stats in data.get("stats", {}).get("models", {}).values():
                tokens = stats.get("tokens", {})
                input_tokens += tokens.get("input", 0)
                output_tokens += tokens.get("candidates", 0) + tokens.get("thoughts", 0)
    if tracker:
        tracker.record(call_name or "gemini", input_tokens, output_tokens, elapsed,
                       provider="gemini", model=model)
    if result.returncode:
        message = data.get("error") if isinstance(data, dict) else None
        raise ModelRunnerError("gemini", "non_zero_exit", str(message) if message else
                               f"Gemini CLI exited with code {result.returncode}.", **details)
    if not isinstance(data, dict):
        raise ModelRunnerError("gemini", "json_parse_error", "Expected a JSON object from Gemini.", **details)
    if data.get("error") or data.get("status", "SUCCESS") != "SUCCESS":
        message = data.get("error") or data.get("status")
        raise ModelRunnerError("gemini", "cli_error", str(message), **details)
    response = data.get("response")
    if not isinstance(response, str) or not response.strip():
        raise ModelRunnerError("gemini", "empty_response", "Gemini returned no response text.", **details)
    return response


async def run_gemini_agent(
    prompt: str,
    working_dir: str,
    gemini_config: dict,
    logger=None,
    tracker=None,
    call_name: str = "",
) -> str:
    """Run Gemini and record token usage on the pipeline thread."""
    model = gemini_model(gemini_config)
    start = datetime.now()
    if logger:
        logger.log(f"[Gemini] Starting {call_name} (model={model})")
    try:
        result = await asyncio.to_thread(run_gemini_cli, prompt, gemini_config, working_dir)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        elapsed = (datetime.now() - start).total_seconds()
        if tracker:
            tracker.record(call_name or "gemini", 0, 0, elapsed, provider="gemini", model=model)
        raise ModelRunnerError("gemini", "subprocess_error", str(exc)) from exc

    elapsed = (datetime.now() - start).total_seconds()
    if result.stderr and logger:
        logger.log(f"[Gemini] stderr:\n{result.stderr.strip()}")
    response = parse_gemini_result(result, tracker, call_name, model, elapsed)
    if logger:
        logger.log(f"[Gemini] Completed {call_name} in {elapsed:.0f}s")
    return response


# ---------------------------------------------------------------------------
# Provider configuration
# ---------------------------------------------------------------------------

def redact_config(config: dict) -> dict:
    """Return a copy with API keys redacted, including keys in per-agent overrides."""
    snapshot = {}
    for name, value in config.items():
        if isinstance(value, dict):
            snapshot[name] = redact_config(value)
        elif name in ("key", "api_key") and value:
            snapshot[name] = "[redacted]"
        else:
            snapshot[name] = value
    return snapshot


def resolve_agent_provider_config(
    full_config: dict,
    agent_role_cfg: dict,
) -> tuple[str, dict]:
    """Resolve a per-agent role config against the global provider section.

    Each agent role in config.yaml is a dict of the form::

        { provider: "codex", reasoning_effort: "high" }

    The provider name picks the global section (``codex:`` / ``gemini:`` /
    ``claude:``). Any other keys override the corresponding fields from the
    global section. Knobs not set on the agent fall back to global.

    For ``claude``, the global section contains nested
    ``subscription:`` / ``api_key:`` / ``bedrock:`` blocks; the per-agent
    ``model`` override (if any) overrides whichever block ``claude.provider``
    selects (the global ``claude.provider`` value still controls auth).

    Returns ``(provider, merged_provider_cfg)`` — ``merged_provider_cfg`` is
    a shallow copy of the global section with per-agent fields overlaid.
    """
    if not isinstance(agent_role_cfg, dict):
        raise ValueError("Use a mapping for each agent role, such as {provider: 'codex'}.")
    provider = agent_role_cfg.get("provider")
    if not provider:
        raise ValueError("Set the provider field for the agent role.")
    provider = provider.lower().strip()
    if provider not in ("claude", "codex", "gemini"):
        raise ValueError(
            f"Unknown provider {provider!r}; expected 'claude', 'codex', or 'gemini'."
        )

    overrides = {k: v for k, v in agent_role_cfg.items() if k != "provider"}
    global_section = full_config.get(provider, {})

    if provider == "claude":
        merged = {k: v for k, v in global_section.items()}
        auth_mode = merged.get("provider", "subscription")
        # Apply the per-agent model override into the active auth block
        if "model" in overrides:
            sub = dict(merged.get(auth_mode, {}))
            sub["model"] = overrides["model"]
            merged[auth_mode] = sub
        # Other claude-level overrides (cli_path, permission_mode) overlay directly
        for k, v in overrides.items():
            if k == "model":
                continue
            merged[k] = v
        return provider, merged

    # codex / gemini: flat dict merge
    merged = {**global_section, **overrides}
    if provider == "gemini":
        if overrides.get("thinking_budget") is not None and "thinking_level" not in overrides:
            merged.pop("thinking_level", None)
        if overrides.get("thinking_level") and "thinking_budget" not in overrides:
            merged.pop("thinking_budget", None)
    return provider, merged


# ---------------------------------------------------------------------------
# Unified dispatcher
# ---------------------------------------------------------------------------

async def run_model(
    provider: str,
    prompt: str,
    working_dir: str,
    config: dict,
    *,
    claude_opts: dict | None = None,
    logger=None,
    tracker=None,
    call_name: str = "",
    instructions: str | None = None,
) -> str:
    """Dispatch a prompt to the specified model provider.

    Args:
        provider: One of "claude", "codex", "gemini".
        prompt: The full prompt string.
        working_dir: Agent's working directory.
        config: Full pipeline config dict (with claude/codex/gemini sections).
        claude_opts: Claude CLI options dict (required when provider="claude").
        logger: Optional PipelineLogger.
        tracker: Optional TokenTracker.
        call_name: Human-readable label.
        instructions: Shared guidance, appended to Claude's system prompt or
            prepended to the task prompt for Codex and Gemini.

    Returns:
        The agent's response text.
    """
    if instructions and provider in ("codex", "gemini"):
        prompt = (
            "# Shared guidance\n\n"
            "Apply this guidance within your assigned role. The assigned task "
            "below governs scope, required actions, and output format.\n\n"
            f"{instructions}\n\n# Assigned task\n\n{prompt}"
        )

    if provider == "claude":
        return await run_claude_agent(
            prompt, working_dir, claude_opts or make_claude_options(config.get("claude", {})),
            logger=logger, tracker=tracker, call_name=call_name,
            instructions=instructions,
        )
    elif provider == "codex":
        return await run_codex_agent(
            prompt, working_dir, config.get("codex", {}),
            logger=logger, tracker=tracker, call_name=call_name,
        )
    elif provider == "gemini":
        return await run_gemini_agent(
            prompt, working_dir, config.get("gemini", {}),
            logger=logger, tracker=tracker, call_name=call_name,
        )
    else:
        raise ValueError(f"Unknown model provider: {provider!r}. "
                         f"Expected 'claude', 'codex', or 'gemini'.")


async def run_model_for_agent(
    agent_role_cfg: dict,
    prompt: str,
    working_dir: str,
    config: dict,
    *,
    claude_opts: dict | None = None,
    logger=None,
    tracker=None,
    call_name: str = "",
    instructions: str | None = None,
) -> str:
    """Dispatch using a per-agent role config (the dict-with-provider format).

    Resolves ``agent_role_cfg`` against the global provider section, then
    invokes :func:`run_model` with an effective config in which the chosen
    provider's section has been overlaid with the per-agent overrides.

    Role settings take precedence over prebuilt Claude options.
    """
    provider, merged_provider_cfg = resolve_agent_provider_config(
        config, agent_role_cfg
    )
    effective_config = dict(config)
    effective_config[provider] = merged_provider_cfg

    if provider == "claude" and claude_opts:
        effective_claude_opts = dict(claude_opts)
        auth_mode = merged_provider_cfg.get("provider", "subscription")
        if auth_mode in agent_role_cfg:
            effective_claude_opts.update(make_claude_options(merged_provider_cfg))
        for key in ("cli_path", "model", "permission_mode", "reasoning_effort"):
            if key in agent_role_cfg:
                effective_claude_opts[key] = agent_role_cfg[key]
    else:
        effective_claude_opts = claude_opts

    return await run_model(
        provider,
        prompt,
        working_dir,
        effective_config,
        claude_opts=effective_claude_opts,
        logger=logger,
        tracker=tracker,
        call_name=call_name,
        instructions=instructions,
    )
