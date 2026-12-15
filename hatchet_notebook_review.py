"""Inspect and register the dedicated local Hatchet review schedule."""

import argparse
import json
from pathlib import Path
from uuid import UUID


PROFILE = Path("C:/example/hermes/profile")
WORKFLOW = "zettel-2-notebook-review"
WORKER = "zettel-2-review-windows"
CRON_NAME = "zettel-2-review-every-30-minutes"
CRON = "*/30 * * * *"
JOB_ID = "d51b49a6f5f5"
METADATA = {"purpose": "notebook-review", "profile": "zettel-2"}


def client():
    from hatchet_sdk import ClientConfig, Hatchet
    from hatchet_sdk.config import ClientTLSConfig

    credential = Path("C:/example/config/hatchet-worker.json")
    config = json.loads(credential.read_text(encoding="utf-8-sig"))
    if (config["server_url"].rstrip("/") != "http://127.0.0.1:18888"
            or config["host_port"] != "127.0.0.1:17077"):
        raise RuntimeError("Expected the installed local Hatchet endpoints")
    return Hatchet(config=ClientConfig(
        token=config["token"],
        server_url=config["server_url"],
        host_port=config["host_port"],
        tls_config=ClientTLSConfig(strategy="none"),
    ))


def confirm_native_paused():
    jobs = json.loads((PROFILE / "cron/jobs.json").read_text(encoding="utf-8-sig"))["jobs"]
    target = [j for j in jobs if j["name"] == "zettel-note-review"]
    if (len(target) != 1 or target[0]["id"] != JOB_ID or target[0].get("enabled") is not False
            or target[0].get("next_run_at") is not None):
        raise RuntimeError("The existing Hermes review must be paused before Hatchet can own recurrence")


def cron_summary(row):
    return dict(id=str(row.id), name=row.name, workflow=row.workflow_name,
                enabled=row.enabled, expression=row.expression)


def install_cron(hatchet):
    confirm_native_paused()
    workers = [w for w in hatchet.workers.list() if w.name == WORKER and str(w.status).endswith(".ACTIVE")]
    if len(workers) != 1:
        raise RuntimeError("Exactly one active notebook review worker is required")
    existing = hatchet.crons.list(workflow_name=WORKFLOW)
    if not existing:
        hatchet.crons.create(WORKFLOW, CRON_NAME, CRON, input={}, additional_metadata=METADATA, priority="LOW")
    found = hatchet.crons.list(workflow_name=WORKFLOW)
    confirm_native_paused()
    if (len(found) != 1 or found[0].expression != CRON or found[0].enabled is not True
            or found[0].name != CRON_NAME):
        raise RuntimeError("The service does not have exactly one expected active notebook review schedule")
    return cron_summary(found[0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "install-cron", "run-status"))
    parser.add_argument("run_id", nargs="?")
    arguments = parser.parse_args()
    action = arguments.action
    hatchet = client()
    if action == "status":
        return dict(crons=[cron_summary(c) for c in hatchet.crons.list()],
                    workers=[dict(name=w.name, status=str(w.status)) for w in hatchet.workers.list() if w.name == WORKER])
    if action == "install-cron":
        return install_cron(hatchet)
    run_id = str(UUID(arguments.run_id))
    return {"hatchet_run_id": run_id, "hatchet_status": str(hatchet.runs.get_status(run_id))}


if __name__ == "__main__":
    output = main()
    if output is not None:
        print(json.dumps(output, ensure_ascii=True))
