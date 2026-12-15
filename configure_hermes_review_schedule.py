"""Maintainer helper for the native Hermes review schedule; never a user workflow.

Run inside the installed Hermes dependency environment. No raw cron-store edits,
gateway launch/restart, direct model requests, or external delivery are performed.
The default action only reports sanitized job metadata. Creation is always paused.
"""
from __future__ import annotations

import argparse
from contextlib import asynccontextmanager, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[2]
HERMES_SOURCE = Path("C:/example/hermes/agent")
PROFILE = Path("C:/example/hermes/profile")
PROMPT = ROOT / "08-System/Config/review-prompt.txt"
NAME = "zettel-note-review"
TOOLSET = "mcp-notebook-review"


class Refusal(ValueError):
    """A deliberate refusal whose message contains no secret configuration."""


def load_settings():
    from ruamel.yaml import YAML

    cfg = YAML(typ="safe").load((PROFILE / "config.yaml").read_text(encoding="utf-8")) or {}
    model = cfg.get("model") or {}
    if not isinstance(model, dict):
        raise Refusal("The zettel profile needs an explicit local model route.")
    pin = {key: str(model.get(key) or "").strip()
           for key in ("default", "provider", "base_url")}
    url = urlsplit(pin["base_url"])
    if ("qwen" not in pin["default"].lower() or pin["provider"] != "custom"
            or url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"}
            or url.username or url.password):
        raise Refusal("Refusing any route other than the configured local custom Qwen endpoint.")
    cron_provider = str((cfg.get("cron") or {}).get("provider") or "").strip()
    if cron_provider not in {"", "builtin", "in-process", "inprocess"}:
        raise Refusal("Only the native local scheduler is authorized.")
    return cfg, pin


def desired_job(pin):
    prompt = PROMPT.read_text(encoding="utf-8-sig").strip()
    if not prompt:
        raise Refusal("The review prompt is empty.")
    return dict(name=NAME, prompt=prompt, schedule="every 30m", repeat=None,
                deliver="local", failure_deliver="local", origin=None,
                enabled_toolsets=[TOOLSET], workdir=str(ROOT), no_agent=False,
                attach_to_session=False, catch_up=False,
                model=pin["default"], provider=pin["provider"],
                base_url=pin["base_url"].rstrip("/"))


def select_job(jobs):
    matches = [job for job in jobs if job.get("name") == NAME]
    if len(matches) > 1:
        raise Refusal("Duplicate review schedules exist; refusing to create or choose one.")
    return matches[0] if matches else None


def check_contract(job, desired):
    if job.get("enabled_toolsets") != [TOOLSET]:
        raise Refusal("Existing review job has a different tool allowlist.")
    schedule = job.get("schedule") or {}
    if schedule.get("kind") != "interval" or schedule.get("minutes") != 30:
        raise Refusal("Existing review job is not a recurring 30-minute interval.")
    if not isinstance(job.get("repeat"), dict) or job["repeat"].get("times") is not None:
        raise Refusal("Existing review job must repeat indefinitely.")
    for key, value in desired.items():
        if key not in {"schedule", "origin", "repeat"} and job.get(key) != value:
            raise Refusal("Existing review job differs from the prepared definition: " + key)
    if job.get("origin"):
        raise Refusal("The review job must have no originating chat delivery.")


def public_job(job):
    if job is None:
        return None
    fields = ("id", "name", "enabled", "state", "schedule", "next_run_at",
              "last_run_at", "last_status", "deliver", "failure_deliver",
              "enabled_toolsets", "workdir", "model", "provider", "base_url")
    result = {key: job.get(key) for key in fields}
    result["prompt_sha256"] = hashlib.sha256(str(job.get("prompt") or "").encode()).hexdigest()
    result["error_present"] = bool(job.get("last_error") or job.get("last_fire_error"))
    return result


@contextmanager
def profile_scope():
    # Bind before imports: Hermes has profile-aware module globals as well as ContextVars.
    os.environ["HERMES_HOME"] = str(PROFILE)
    sys.path.insert(0, str(HERMES_SOURCE))
    from agent.secret_scope import build_profile_secret_scope, reset_secret_scope, set_secret_scope
    from cron.jobs import use_cron_store
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home_token = set_hermes_home_override(str(PROFILE))
    secret_token = set_secret_scope(build_profile_secret_scope(PROFILE), profile_home=str(PROFILE))
    try:
        with use_cron_store(PROFILE):
            yield
    finally:
        reset_secret_scope(secret_token)
        reset_hermes_home_override(home_token)


@contextmanager
def attach_existing_gateway_only():
    """Use the official endpoint argument; never let default connect start a daemon."""
    from hermes_cli import gateway_client
    from hermes_cli.gateway_runtime import discover_gateway_endpoint

    discovery = discover_gateway_endpoint(PROFILE)
    if discovery.state != "ready" or discovery.endpoint is None:
        raise Refusal("An existing ready zettel gateway is required; nothing was started.")
    if urlsplit(discovery.endpoint.api_origin).hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise Refusal("The existing gateway endpoint must be local.")
    original = gateway_client.connect_gateway

    @asynccontextmanager
    async def connect_existing(endpoint=None, subject=None, **kwargs):
        async with original(endpoint=discovery.endpoint, subject=subject, **kwargs) as client:
            yield client

    gateway_client.connect_gateway = connect_existing
    try:
        yield
    finally:
        gateway_client.connect_gateway = original


def execute(action, cfg, pin):
    from cron import jobs

    existing = select_job(jobs.list_jobs(include_disabled=True))
    if action == "status":
        return dict(profile="zettel", action=action, job=public_job(existing))
    if action == "pause":
        if existing is None:
            raise Refusal("No review schedule exists.")
        jobs.pause_job(existing["id"], reason="Paused by the notebook schedule helper")
    else:
        server = (cfg.get("mcp_servers") or {}).get("notebook-review")
        if not isinstance(server, dict) or server.get("enabled", True) is False or server.get("url"):
            raise Refusal("The enabled local notebook-review MCP server is not configured yet.")
        desired = desired_job(pin)
        if existing is None:
            if action != "create-paused":
                raise Refusal("Create the paused review schedule first.")
            from cron.scheduler import create_job_with_scheduler_registration
            existing = create_job_with_scheduler_registration(
                **desired, paused=True, paused_reason="Awaiting native scheduler verification")
        check_contract(existing, desired)
        if action == "create-paused":
            if existing.get("enabled"):
                raise Refusal("The existing job is enabled; creation does not modify it.")
        elif action == "verify-run":
            if existing.get("enabled"):
                raise Refusal("Verification requires the job to be paused first.")
            from cron.scheduler_provider import resolve_cron_scheduler
            with attach_existing_gateway_only():
                provider = resolve_cron_scheduler()
                if provider.name != "builtin":
                    raise Refusal("Refusing a non-local scheduler provider.")
                try:
                    claimed = provider.fire_due(existing["id"], force=True, manual=True)
                    if not claimed:
                        raise Refusal("The verification fire was not claimed; do not blindly retry.")
                finally:
                    jobs.pause_job(existing["id"], reason="Verification finished; awaiting enablement")
            refreshed = jobs.get_job(existing["id"])
            if refreshed.get("last_status") != "ok":
                raise Refusal("The native run did not finish successfully; inspect Hermes run history.")
        elif action == "enable":
            if existing.get("last_status") != "ok" or not existing.get("last_run_at"):
                raise Refusal("A successful native verification run is required before enablement.")
            jobs.resume_job(existing["id"])
    result = jobs.get_job(existing["id"])
    return dict(profile="zettel", action=action, job=public_job(result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", default="status",
                        choices=("status", "create-paused", "verify-run", "enable", "pause"))
    args = parser.parse_args()
    try:
        cfg, pin = load_settings()
        with profile_scope():
            result = execute(args.action, cfg, pin)
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    except Refusal as exc:
        print(json.dumps({"ok": False, "reason": str(exc)}))
    except Exception as exc:
        # Configuration/import/provider errors can contain credentials; retain their type only.
        print(json.dumps({"ok": False, "error_type": type(exc).__name__,
                          "missing_module": exc.name if isinstance(exc, ModuleNotFoundError) else None,
                          "reason": "No completion claim; inspect the local Hermes logs."}))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
