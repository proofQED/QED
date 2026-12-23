#!/usr/bin/env python3
"""Standalone proof verifier — difficulty-adaptive verification pipeline.

Two modes:
  - Problem + Proof: classifies difficulty, then routes through a 1-agent
    (Easy) or 3-agent (Hard) verification pipeline.
  - Problem only: reviews the problem statement for well-definedness and
    defects (no proof needed).

Usage:
    python verify/verify.py problem.txt proof.txt
    python verify/verify.py problem.txt --problem-only         # problem-only mode
    python verify/verify.py problem.txt proof.txt -o report.md
    python verify/verify.py problem.txt proof.txt --provider gemini
    python verify/verify.py problem.txt proof.txt --provider claude --model claude-opus-5-6
    python verify/verify.py problem.txt proof.txt --config /path/to/config.yaml
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

import yaml


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
DEFAULT_CONFIG = os.path.join(REPO_ROOT, "config.yaml")

sys.path.insert(0, os.path.join(REPO_ROOT, "code"))
from model_runner import (CLAUDE_MODEL, claude_environment, claude_result_text,
                          make_claude_options, parse_codex_result, parse_gemini_result,
                          resolve_agent_provider_config, run_codex_cli, run_gemini_cli)

PROMPT_JUDGE = os.path.join(SCRIPT_DIR, "prompt_judge.md")
PROMPT_STRUCTURAL = os.path.join(SCRIPT_DIR, "prompt_verify_structural.md")
PROMPT_DETAILED = os.path.join(SCRIPT_DIR, "prompt_verify_detailed.md")
PROMPT_CHECK_PROBLEM = os.path.join(SCRIPT_DIR, "prompt_check_problem.md")


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def resolve_agent_role_cfg(config: dict, agent_name: str,
                           cli_provider: str | None,
                           cli_model: str | None) -> dict:
    """Return the per-agent role config dict for *agent_name*, with CLI overrides.

    The standalone_verifier section of config.yaml stores each agent as a dict
    of the form ``{provider: 'codex', model?: '...', ...knobs...}``. CLI flags
    ``--provider`` and ``--model`` override the corresponding fields.

    Returns ``{provider, model?, ...other knobs}``.
    """
    sv_cfg = config.get("standalone_verifier", {})
    raw = sv_cfg.get(agent_name)
    if not isinstance(raw, dict) or "provider" not in raw:
        raise ValueError(
            f"standalone_verifier.{agent_name} must be a dict with a 'provider' key "
            "(e.g. {provider: 'codex'})."
        )
    role_cfg = dict(raw)
    if cli_provider and cli_provider != role_cfg["provider"].strip().lower():
        role_cfg = {"provider": cli_provider}
    if cli_model:
        role_cfg["model"] = cli_model
    return role_cfg


def merge_provider_section(config: dict, role_cfg: dict) -> tuple[str, dict]:
    """Resolve a role_cfg against the global codex/gemini/claude section.

    Returns ``(provider, merged_provider_cfg)``. The merged dict has every
    knob from the global section, overlaid with per-agent overrides.

    For ``claude``, the per-agent ``model`` override slots into whichever
    auth block (subscription/api_key/bedrock) ``claude.provider`` selects.
    """
    return resolve_agent_provider_config(config, role_cfg)


# ---------------------------------------------------------------------------
# Prompt loading
# ---------------------------------------------------------------------------

def load_prompt(path: str, **kwargs) -> str:
    with open(path) as f:
        template = f.read()
    return template.format(**kwargs)


# ---------------------------------------------------------------------------
# Model invocation (mirrors model_runner.py, synchronous for simplicity)
# ---------------------------------------------------------------------------

def run_claude(prompt: str, claude_opts: dict, model_override: str | None = None) -> str:
    """Invoke Claude CLI and return response text."""
    cli_path = claude_opts.get("cli_path", "claude")
    model = model_override or claude_opts.get("model", CLAUDE_MODEL)

    cmd = [
        cli_path,
        "-p",
        "--output-format", "json",
        "--permission-mode", claude_opts.get("permission_mode", "bypassPermissions"),
        "--model", model,
        prompt,
    ]

    env = claude_environment(claude_opts)

    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=env)

    if result.returncode != 0:
        raise RuntimeError(f"Claude CLI exited with code {result.returncode}. {result.stderr.strip()[:500]}")

    try:
        return claude_result_text(json.loads(result.stdout))
    except ValueError as exc:
        raise RuntimeError(f"Invalid Claude CLI response: {exc}") from exc


def run_codex(prompt: str, codex_cfg: dict, model_override: str | None = None) -> str:
    """Invoke Codex CLI and return response text."""
    if model_override:
        codex_cfg = {**codex_cfg, "model": model_override}
    result = run_codex_cli(prompt, codex_cfg, os.getcwd())
    if result.returncode:
        print(f"[Codex] Exit code {result.returncode}: {result.stderr.strip()[:500]}", file=sys.stderr)
    return parse_codex_result(result)


def run_gemini(prompt: str, gemini_cfg: dict, model_override: str | None = None) -> str:
    """Invoke the configured Gemini client and return its validated response."""
    if model_override:
        gemini_cfg = {**gemini_cfg, "model": model_override}
    result = run_gemini_cli(prompt, gemini_cfg)
    if result.stderr.strip():
        print(f"[Gemini] stderr: {result.stderr.strip()[:500]}", file=sys.stderr)
    return parse_gemini_result(result)


def run_model_for_role(role_cfg: dict, prompt: str, config: dict) -> str:
    """Dispatch a prompt using a per-agent role config dict.

    Merges the role's overrides into the global codex/gemini/claude section,
    then runs the chosen provider's CLI.
    """
    provider, merged_section = merge_provider_section(config, role_cfg)
    model_override = role_cfg.get("model")
    if provider == "claude":
        # Build claude_opts from the merged section (so api_key/bedrock auth
        # comes from the global section, and the model override from role_cfg).
        claude_opts = make_claude_options(merged_section)
        return run_claude(prompt, claude_opts)
    elif provider == "codex":
        return run_codex(prompt, merged_section, model_override)
    elif provider == "gemini":
        return run_gemini(prompt, merged_section, model_override)
    else:
        raise ValueError(f"Unknown provider: {provider!r}. "
                         f"Expected 'claude', 'codex', or 'gemini'.")


# ---------------------------------------------------------------------------
# Output parsing
# ---------------------------------------------------------------------------

def parse_difficulty(judge_output: str) -> str:
    """Extract 'Easy' or 'Hard' from the judge output."""
    match = re.search(r'\*\*Difficulty:\*\*\s*(Easy|Hard)', judge_output, re.IGNORECASE)
    if match:
        return match.group(1).capitalize()
    # Fallback: look for the word in the first few lines
    for line in judge_output.split("\n")[:20]:
        if "easy" in line.lower() and "difficult" in line.lower():
            continue
        if re.search(r'\bEasy\b', line):
            return "Easy"
        if re.search(r'\bHard\b', line):
            return "Hard"
    # Default to Hard (safer — triggers full pipeline)
    return "Hard"


def parse_structural_verdict(structural_output: str) -> str:
    """Extract PASS/FAIL from structural verification output."""
    match = re.search(r'Overall Structural Verdict:\s*(PASS|FAIL)',
                      structural_output, re.IGNORECASE)
    if match:
        return match.group(1).upper()
    # Fallback: look for any Overall Verdict
    match = re.search(r'Overall\s+Verdict:\s*(PASS|FAIL)',
                      structural_output, re.IGNORECASE)
    if match:
        return match.group(1).upper()
    # Default to FAIL (safer)
    return "FAIL"


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------

def assemble_report(difficulty: str, judge_output: str,
                    structural_output: str | None = None,
                    structural_verdict: str | None = None,
                    detailed_output: str | None = None) -> str:
    """Combine agent outputs into a single final report."""
    sections = []

    if difficulty == "Easy":
        # Judge output already contains the full report
        sections.append(judge_output)
    else:
        # Hard path: combine all available outputs
        sections.append("# Standalone Proof Verification Report")
        sections.append("")
        sections.append("**Difficulty:** Hard")
        sections.append("**Pipeline:** Judge -> Structural -> Detailed")
        sections.append("")

        # Extract judge rationale
        rationale_match = re.search(
            r'\*\*Rationale:\*\*\s*(.+)', judge_output)
        if rationale_match:
            sections.append(f"**Rationale:** {rationale_match.group(1).strip()}")
            sections.append("")

        sections.append("---")
        sections.append("")

        if structural_output:
            sections.append("# Structural Verification")
            sections.append("")
            sections.append(structural_output)
            sections.append("")

        if structural_verdict == "FAIL":
            sections.append("---")
            sections.append("")
            sections.append("*Detailed verification skipped — "
                            "structural verification FAILED.*")
        elif detailed_output:
            sections.append("---")
            sections.append("")
            sections.append("# Detailed Verification")
            sections.append("")
            sections.append(detailed_output)

    return "\n".join(sections)


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def write_report(report: str, output_path: str | None):
    """Write report to file or stdout."""
    if output_path:
        with open(output_path, "w") as f:
            f.write(report)
        print(f"Report written to {output_path}", file=sys.stderr)
    else:
        print(report)


def run_problem_only(args):
    """Problem-only mode: review the problem statement for defects."""
    if not os.path.isfile(args.problem):
        print(f"Error: problem file not found: {args.problem}", file=sys.stderr)
        sys.exit(1)

    with open(args.problem) as f:
        problem_text = f.read()

    config = load_config(args.config)

    role_cfg = resolve_agent_role_cfg(
        config, "problem_reviewer", args.provider, args.model)

    print(f"[Problem Review] Checking problem statement ({role_cfg['provider']})",
          file=sys.stderr)
    prompt = load_prompt(PROMPT_CHECK_PROBLEM, problem=problem_text)
    report = run_model_for_role(role_cfg, prompt, config)

    print(f"[Problem Review] Done", file=sys.stderr)
    write_report(report, args.output)


def output_dir_from_args(args) -> str | None:
    """Derive the output directory from -o path. Returns None if no -o."""
    if args.output is None:
        return None
    return os.path.dirname(args.output) or "."


def run_verification(args):
    """Full verification mode: problem + proof."""
    with open(args.problem) as f:
        problem_text = f.read()
    with open(args.proof) as f:
        proof_text = f.read()

    config = load_config(args.config)
    out_dir = output_dir_from_args(args)

    # --- Agent 1: Difficulty Judge ---
    judge_role = resolve_agent_role_cfg(
        config, "judge", args.provider, args.model)

    print(f"[Agent 1] Difficulty Judge ({judge_role['provider']})", file=sys.stderr)
    judge_prompt = load_prompt(PROMPT_JUDGE,
                               problem=problem_text, proof=proof_text)
    judge_output = run_model_for_role(judge_role, judge_prompt, config)

    difficulty = parse_difficulty(judge_output)
    print(f"[Agent 1] Difficulty: {difficulty}", file=sys.stderr)

    # --- Easy path: done ---
    if difficulty == "Easy":
        report = assemble_report("Easy", judge_output)
        write_report(report, args.output)
        return

    # --- Hard path: Agent 2 (structural) ---
    struct_role = resolve_agent_role_cfg(
        config, "structural_verifier", args.provider, args.model)

    print(f"[Agent 2] Structural Verifier ({struct_role['provider']})", file=sys.stderr)
    struct_prompt = load_prompt(PROMPT_STRUCTURAL,
                                problem=problem_text, proof=proof_text)
    structural_output = run_model_for_role(struct_role, struct_prompt, config)

    # Write structural report to its own file
    if out_dir:
        write_report(structural_output,
                     os.path.join(out_dir, "structural_report.md"))

    structural_verdict = parse_structural_verdict(structural_output)
    print(f"[Agent 2] Structural Verdict: {structural_verdict}", file=sys.stderr)

    # --- Gate: if structural FAIL, skip detailed ---
    if structural_verdict == "FAIL":
        report = assemble_report("Hard", judge_output,
                                 structural_output, structural_verdict)
        write_report(report, args.output)
        return

    # --- Hard path: Agent 3 (detailed) ---
    detail_role = resolve_agent_role_cfg(
        config, "detailed_verifier", args.provider, args.model)

    print(f"[Agent 3] Detailed Verifier ({detail_role['provider']})", file=sys.stderr)
    detail_prompt = load_prompt(PROMPT_DETAILED,
                                problem=problem_text, proof=proof_text,
                                structural_report=structural_output)
    detailed_output = run_model_for_role(detail_role, detail_prompt, config)

    print(f"[Agent 3] Done", file=sys.stderr)

    # Write detailed report to its own file
    if out_dir:
        write_report(detailed_output,
                     os.path.join(out_dir, "detailed_report.md"))

    # --- Assemble combined report ---
    report = assemble_report("Hard", judge_output,
                             structural_output, structural_verdict,
                             detailed_output)
    write_report(report, args.output)


def main():
    parser = argparse.ArgumentParser(
        description="Standalone proof verifier — "
                    "difficulty-adaptive verification pipeline.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("problem", help="Path to problem statement file")
    parser.add_argument("proof", nargs="?", default=None,
                        help="Path to proof file")
    parser.add_argument("--problem-only", action="store_true",
                        help="Review problem statement only (no proof needed)")
    parser.add_argument("-o", "--output", default=None,
                        help="Write report to file (default: stdout)")
    parser.add_argument("--provider", default=None,
                        choices=["claude", "codex", "gemini"],
                        help="Override all agents to one provider")
    parser.add_argument("-m", "--model", default=None,
                        help="Override model name for all agents")
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG,
                        help="Path to config.yaml "
                             f"(default: {DEFAULT_CONFIG})")

    args = parser.parse_args()

    # --- Validate common inputs ---
    if not os.path.isfile(args.problem):
        print(f"Error: problem file not found: {args.problem}", file=sys.stderr)
        sys.exit(1)
    if not os.path.isfile(args.config):
        print(f"Error: config file not found: {args.config}", file=sys.stderr)
        sys.exit(1)

    # --- Route to the appropriate mode ---
    if args.problem_only:
        run_problem_only(args)
    else:
        if args.proof is None:
            print("Error: proof file is required (or use --problem-only)",
                  file=sys.stderr)
            sys.exit(1)
        if not os.path.isfile(args.proof):
            print(f"Error: proof file not found: {args.proof}", file=sys.stderr)
            sys.exit(1)
        run_verification(args)


if __name__ == "__main__":
    main()
