#!/usr/bin/env python3
"""
Smoke test: validates prompt loading and agent connectivity
without running the full proof loop (which is expensive).
"""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pipeline import load_prompt
from model_runner import (DEFAULT_CODEX_MODEL, claude_environment, claude_result_text,
                          codex_reasoning_effort, gemini_model, is_antigravity_cli,
                          make_claude_options, parse_codex_result, parse_gemini_result,
                          resolve_agent_provider_config, run_codex_cli, run_gemini_cli)
from decomposition_prover import DEFAULT_MODELS, load_prompt as decomp_load_prompt


def check_claude_settings(provider: str) -> None:
    """Reject user settings that would change the configured Claude provider."""
    path = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    try:
        with open(path) as f:
            settings_env = json.load(f).get("env", {})
    except (OSError, ValueError, AttributeError):
        return
    if not isinstance(settings_env, dict):
        return
    bedrock = str(settings_env.get("CLAUDE_CODE_USE_BEDROCK", "")).lower() in ("1", "true")
    if provider in ("subscription", "api_key") and bedrock:
        raise ValueError(f"Claude provider {provider!r} conflicts with CLAUDE_CODE_USE_BEDROCK in {path}.")
    if provider == "subscription" and settings_env.get("ANTHROPIC_API_KEY"):
        raise ValueError(f"Claude subscription access conflicts with ANTHROPIC_API_KEY in {path}.")


async def run_smoke_test(config: dict, config_path: str | None = None) -> bool:
    """Run all smoke tests. Returns True if all passed, False if any failed.

    Can be called from pipeline.py at startup, or standalone via main().

    Args:
        config: Parsed config dict (from yaml.safe_load).
        config_path: Optional path to the configuration under test.
    """
    project_base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    prompts_dir = os.path.join(project_base, "prompts")
    skill_dir = os.path.join(project_base, "skill")

    passed = 0
    failed = 0

    def check(name: str, condition: bool, detail: str = ""):
        nonlocal passed, failed
        if condition:
            print(f"  PASS: {name}")
            passed += 1
        else:
            print(f"  FAIL: {name} -- {detail}")
            failed += 1

    # -------------------------------------------------------
    # Test 1: Prompt files exist
    # -------------------------------------------------------
    print("\n=== Test 1: Prompt files ===")
    prompt_files = [
        "literature_survey.md",
        "proof_effort_summary.md",
    ]
    for pf in prompt_files:
        exists = os.path.exists(os.path.join(prompts_dir, pf))
        check(f"Prompt {pf} exists", exists)

    # Decomposition mode prompts
    decomposition_prompt_files = [
        "decomposition-prover/decomposition.md",
        "decomposition-prover/single_prover.md",
        "decomposition-prover/regulator.md",
        "decomposition-prover/proof_verify_structural.md",
        "decomposition-prover/proof_verify_detailed.md",
        "decomposition-prover/verdict_proof.md",
    ]
    for pf in decomposition_prompt_files:
        exists = os.path.exists(os.path.join(prompts_dir, pf))
        check(f"Prompt {pf} exists", exists)

    # -------------------------------------------------------
    # Test 2: Skill files exist
    # -------------------------------------------------------
    print("\n=== Test 2: Skill files ===")
    skill_files = ["super_math_skill.md"]
    for sf in skill_files:
        exists = os.path.exists(os.path.join(skill_dir, sf))
        check(f"Skill {sf} exists", exists)

    # -------------------------------------------------------
    # Test 3: Prompt loading with variable substitution
    # -------------------------------------------------------
    print("\n=== Test 3: Prompt loading ===")
    try:
        prompt = load_prompt(
            prompts_dir, "literature_survey.md",
            problem_file="/tmp/test_problem.tex",
            related_info_dir="/tmp/test_output/related_info",
            output_dir="/tmp/test_output",
            proof_file="/tmp/test_output/proof.md",
            error_file="/tmp/test_output/error_literature_survey.md",
        )
        check("literature_survey.md renders OK", "test_problem.tex" in prompt)
    except Exception as e:
        check("literature_survey.md renders OK", False, str(e))

    try:
        prompt = load_prompt(
            prompts_dir, "proof_effort_summary.md",
            output_dir="/tmp/test_output",
            outcome="PASS",
            total_attempts=2,
            total_proofs=3,
            max_attempts=2,
            summary_file="/tmp/test_output/proof_effort_summary.md",
            error_file="/tmp/test_output/error_proof_effort_summary.md",
        )
        check("proof_effort_summary.md renders OK", "test_output" in prompt)
    except Exception as e:
        check("proof_effort_summary.md renders OK", False, str(e))

    # -------------------------------------------------------
    # Test 3b: Decomposition mode prompt loading
    # -------------------------------------------------------
    print("\n=== Test 3b: Decomposition prompt loading ===")

    try:
        prompt = load_prompt(
            prompts_dir, "decomposition-prover/decomposition.md",
            mode="CREATE",
            problem_file="/tmp/test_problem.tex",
            related_work_file="/tmp/test_related_work.md",
            problem_id="test_problem",
            attempt_number=1,
            revision_number=1,
            timestamp="2024-01-01T00:00:00",
            output_file="/tmp/test_decomposition.yaml",
            current_decomposition_file="",
            verification_feedback="",
            regulator_guidance="",
            previous_proof_file="",
            human_help_file="/tmp/test_human_help.md",
            plan_history_file="/tmp/test_plan_history.md",
        )
        check("decomposition.md renders OK", "test_problem.tex" in prompt)
        check("decomposition.md has mode", "CREATE" in prompt)
        check("decomposition.md references plan history",
              "plan_history" in prompt or "Plan History" in prompt)
        check("decomposition.md no longer references difficulty",
              "difficulty_file" not in prompt and "Difficulty Evaluation" not in prompt)
        check("decomposition.md no longer references revision_context",
              "{revision_context}" not in prompt)
    except Exception as e:
        check("decomposition.md renders OK", False, str(e))

    try:
        prompt = load_prompt(
            prompts_dir, "decomposition-prover/single_prover.md",
            problem_file="/tmp/test_problem.tex",
            related_work_file="/tmp/test_related_work.md",
            decomposition_file="/tmp/test_decomposition.yaml",
            human_help_file="/tmp/test_human_help.md",
            previous_proof_file="",
            previous_verification_file="",
            output_file="/tmp/test_proof.md",
            output_dir="/tmp/test_output",
            scratchpad_file="/tmp/test_output/scratchpad.md",
        )
        check("single_prover.md renders OK", "test_problem.tex" in prompt)
        check("single_prover.md has decomposition file", "test_decomposition.yaml" in prompt)
    except Exception as e:
        check("single_prover.md renders OK", False, str(e))

    try:
        prompt = load_prompt(
            prompts_dir, "decomposition-prover/regulator.md",
            mode="DECIDE",
            state_file="attempt: 1\nrevision: 1\nproof: 1",
            decomposition_file="/tmp/test_decomposition.yaml",
            proof_file="/tmp/test_proof.md",
            verification_report="Test verification report",
            attempt_history="First attempt",
            max_proof_attempts=3,
            max_revisions=2,
            max_decompositions=2,
            output_file="/tmp/test_regulator_decision.md",
            plan_history_file="/tmp/test_plan_history.md",
            verification_phase="structural",
        )
        check("regulator.md renders OK", "DECIDE" in prompt)
        check("regulator.md references plan history append",
              "Plan History Append" in prompt)
        check("regulator.md surfaces verification_phase",
              "structural" in prompt and "Verification Phase" in prompt)
    except Exception as e:
        check("regulator.md renders OK", False, str(e))

    try:
        prompt = load_prompt(
            prompts_dir, "decomposition-prover/verdict_proof.md",
            mode="STRUCTURAL",
            structural_verification_file="/tmp/test_structural.md",
            detailed_verification_file="",
        )
        check("verdict_proof.md (decomp) renders OK", "STRUCTURAL" in prompt)
    except Exception as e:
        check("verdict_proof.md (decomp) renders OK", False, str(e))

    # decomposition_prover.load_prompt MUST render the same output as
    # pipeline.load_prompt for the templates that the prover uses (these
    # templates rely on {{...}} escapes intended for str.format).
    try:
        a = load_prompt(
            prompts_dir, "decomposition-prover/regulator.md",
            mode="DECIDE", state_file="x", decomposition_file="x",
            proof_file="x", verification_report="", attempt_history="",
            max_decompositions=4, max_revisions=4, max_proof_attempts=4,
            output_file="x", plan_history_file="x",
            verification_phase="structural",
        )
        b = decomp_load_prompt(
            prompts_dir, "decomposition-prover/regulator.md",
            mode="DECIDE", state_file="x", decomposition_file="x",
            proof_file="x", verification_report="", attempt_history="",
            max_decompositions=4, max_revisions=4, max_proof_attempts=4,
            output_file="x", plan_history_file="x",
            verification_phase="structural",
        )
        check("decomposition_prover.load_prompt matches pipeline.load_prompt",
              a == b, "Renderer divergence — escapes will not resolve at runtime")
        check("regulator.md {{N}} escape resolves to {N}",
              "{N}" in b and "{{N}}" not in b,
              "Literal '{{N}}' would be sent to the model")
    except Exception as e:
        check("decomposition_prover.load_prompt matches pipeline.load_prompt",
              False, str(e))

    # -------------------------------------------------------
    # Test 4: Skill loading
    # -------------------------------------------------------
    print("\n=== Test 4: Skill loading ===")
    math_skill_path = os.path.join(skill_dir, "super_math_skill.md")
    try:
        with open(math_skill_path) as f:
            math_skill = f.read()
        check("Math skill loads", len(math_skill) > 100)
    except Exception as e:
        check("Skill loading", False, str(e))

    # -------------------------------------------------------
    # Test 5: Config validation
    # -------------------------------------------------------
    print("\n=== Test 5: Config validation ===")
    pipeline_cfg = config.get("pipeline", {})

    prover_cfg = config.get("prover", {})
    prover_mode = prover_cfg.get("mode", "decomposition")
    check("prover.mode is 'decomposition'", prover_mode == "decomposition",
          f"Only 'decomposition' is supported; got: {prover_mode}")

    print("\n=== Test 5b: Decomposition config validation ===")
    decomp_cfg = config.get("decomposition", {})
    check("decomposition config present", bool(decomp_cfg),
          "Missing decomposition config")

    valid_providers = {"claude", "codex", "gemini"}

    active_configs: list[tuple[str, dict]] = []

    def _validate_role(label: str, role_cfg, *, active: bool) -> None:
        if not isinstance(role_cfg, dict):
            check(f"{label} is a dict", False,
                  "Specify a mapping with a provider field.")
            return
        check(f"{label} is a dict", True)
        provider = role_cfg.get("provider")
        ok = isinstance(provider, str) and provider.strip().lower() in valid_providers
        check(f"{label}.provider valid ({provider})",
              ok, f"Invalid or missing provider for {label}")
        if ok and active:
            try:
                name, section = resolve_agent_provider_config(config, role_cfg)
                if name == "codex":
                    section["reasoning_effort"] = codex_reasoning_effort(section)
                effective = (name, section)
            except (AttributeError, TypeError, ValueError) as exc:
                check(f"{label} model settings", False, str(exc))
                return
            if effective not in active_configs:
                active_configs.append(effective)

    # Validate decomposition model assignments
    decomp_models = decomp_cfg.get("models", {})
    for agent, default_role in DEFAULT_MODELS.items():
        _validate_role(f"decomposition.models.{agent}", decomp_models.get(agent, default_role), active=True)

    # Validate limits
    max_proof = decomp_cfg.get("max_proof_attempts", 3)
    max_rev = decomp_cfg.get("max_revisions", 2)
    max_decomp = decomp_cfg.get("max_decompositions", 2)
    check("max_proof_attempts > 0", max_proof > 0, f"Invalid: {max_proof}")
    check("max_revisions > 0", max_rev > 0, f"Invalid: {max_rev}")
    check("max_decompositions > 0", max_decomp > 0, f"Invalid: {max_decomp}")

    # -------------------------------------------------------
    # Test 6: Auxiliary agent providers config validation
    # -------------------------------------------------------
    print("\n=== Test 6: Auxiliary agent providers ===")
    for agent_key in ("literature_survey", "proof_summary"):
        _validate_role(f"pipeline.{agent_key}", pipeline_cfg.get(agent_key), active=True)

    # -------------------------------------------------------
    # Test 6b: Standalone verifier agents (if present)
    # -------------------------------------------------------
    sv_cfg = config.get("standalone_verifier", {})
    if sv_cfg:
        print("\n=== Test 6b: Standalone verifier agents ===")
        for agent_key in ("judge", "structural_verifier", "detailed_verifier", "problem_reviewer"):
            _validate_role(f"standalone_verifier.{agent_key}", sv_cfg.get(agent_key), active=False)

    # -------------------------------------------------------
    # Test 7: Connectivity for each effective pipeline configuration
    # -------------------------------------------------------
    print("\n=== Test 7: Pipeline model connectivity ===")
    prompt = "Reply with exactly: SMOKE_TEST_OK"
    for provider, section in active_configs:
        cli = section.get("cli_path", provider)
        label = f"{provider} ({cli})"
        try:
            if provider == "claude":
                opts = make_claude_options(section)
                model = opts["model"]
                effort = opts["reasoning_effort"] or os.getenv("CLAUDE_CODE_EFFORT_LEVEL")
                setting = f"effort={effort or 'CLI default'}"
            elif provider == "codex":
                model = section.get("model", DEFAULT_CODEX_MODEL)
                setting = f"effort={codex_reasoning_effort(section)}"
            else:
                model = gemini_model(section)
                level = section.get("thinking_level")
                if section.get("thinking_budget") is not None:
                    setting = f"thinking_budget={section['thinking_budget']}"
                elif is_antigravity_cli(cli):
                    setting = f"effort={level.lower() if level else 'CLI default'}"
                else:
                    setting = f"thinking_level={level or 'CLI default'}"
            label = f"{label}, model={model}, {setting}"
            if provider == "claude":
                env = claude_environment(opts)
            if shutil.which(cli) is None:
                raise ValueError(f"Cannot find executable {cli!r}.")
            with tempfile.TemporaryDirectory(prefix=f"qed-{provider}-smoke-") as work_dir:
                if provider == "claude":
                    check_claude_settings(section.get("provider", "subscription"))
                    result = subprocess.run(
                        [cli, "-p", "--output-format", "json", "--model", model, prompt],
                        capture_output=True, text=True, cwd=work_dir, env=env,
                        timeout=60,
                    )
                    if result.returncode:
                        raise RuntimeError(f"Claude exited with code {result.returncode}. {result.stderr[:200]}")
                    response = claude_result_text(json.loads(result.stdout))
                elif provider == "codex":
                    response = parse_codex_result(run_codex_cli(prompt, section, work_dir, timeout=120))
                else:
                    response = parse_gemini_result(run_gemini_cli(prompt, section, work_dir, timeout=120))
            check(label, response.strip() == "SMOKE_TEST_OK", f"Got: {response[:100]}")
        except subprocess.TimeoutExpired as exc:
            check(label, False, f"Timed out after {exc.timeout}s")
        except Exception as exc:
            check(label, False, str(exc))

    # -------------------------------------------------------
    # Summary
    # -------------------------------------------------------
    print(f"\n{'=' * 60}")
    print(f"SMOKE TEST RESULTS: {passed} passed, {failed} failed")
    print(f"{'=' * 60}")

    return failed == 0


async def main():
    parser = argparse.ArgumentParser(description="Smoke test for the proof agent pipeline")
    parser.add_argument("--config", help="Path to config.yaml", default=None)
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_base = os.path.dirname(script_dir)
    config_path = args.config or os.path.join(project_base, "config.yaml")

    with open(config_path) as f:
        config = yaml.safe_load(f)

    ok = await run_smoke_test(config, config_path)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
