"""Fixed Windows-side Hatchet -> native Hermes review adapter.

Only correlation/receipt metadata is persisted here. The existing native owner
receives all review work; no model, callback listener, or general command API is
implemented by this adapter.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid5

ROOT = Path(r"C:/example/notebook")
PROFILE = Path(r"C:/example/hermes/profile")
HERMES = Path(r"C:/example/hermes/agent")
JOB_ID = "d51b49a6f5f5"
JOB_NAME = "zettel-note-review"
MODEL = "clr-prod-agents"
PROVIDER = "hatchet-background"  # T36: prod Hatchet front, defined in the profile config
BASE_URL = "https://hatchet.example.ts.net/openai/background/v1"
RECEIPTS = ROOT / "08-System/Review/hatchet-runs"
WORKSPACE_PYTHON = ROOT / "08-System/Code/.venv/Scripts/python.exe"
NAMESPACE = UUID("dc6cbaf0-e9bb-49ea-bcd0-0c53b72d7a68")
DEADLINE_SECONDS = 20 * 60
POLL_SECONDS = 2
TERMINAL = {"published", "no_changes", "settling", "failed", "native_busy"}
SKIP_STATUSES = {"no_changes", "settling", "native_busy", "dispatch_busy"}


def stamp():
    return datetime.now(timezone.utc).isoformat()


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def identity(run_id: str) -> tuple[str, str]:
    canonical = str(UUID(run_id))
    return canonical, uuid5(NAMESPACE, JOB_ID + ":" + canonical).hex


def write_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=True, sort_keys=True, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


class Busy(Exception):
    wait_result = 258 if os.name == "nt" else None


class LockFailure(RuntimeError):
    def __init__(self, code):
        super().__init__("windows_lock_failed")
        self.winerror = int(code)


class LockLease:
    def __init__(self, abandoned=False):
        self.abandoned = abandoned


@contextmanager
def windows_mutex(directory):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.ReleaseMutex.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    name = "Global\\HermesZettelReview." + JOB_ID
    if directory.resolve() != RECEIPTS.resolve():  # isolated fixtures never use the production mutex.
        name += ".fixture." + sha(str(directory.resolve()).encode())[:24]
    handle = kernel.CreateMutexW(None, False, name)  # unchanged default DACL, same interactive owner
    if not handle:
        raise LockFailure(ctypes.get_last_error())
    acquired = False
    try:
        outcome = kernel.WaitForSingleObject(handle, 0)
        if outcome == 258:  # WAIT_TIMEOUT alone means another process owns it.
            raise Busy
        if outcome not in (0, 128):  # WAIT_OBJECT_0, WAIT_ABANDONED
            raise LockFailure(ctypes.get_last_error())
        acquired = True
        yield LockLease(abandoned=outcome == 128)
    finally:
        try:
            if acquired and not kernel.ReleaseMutex(handle):
                raise LockFailure(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(handle)


@contextmanager
def process_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        with windows_mutex(directory) as lease:
            yield lease
        return
    path = directory / "dispatch.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "r+b", buffering=0) as stream:
        import fcntl
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy from exc
        try:
            yield LockLease()
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def changed_gate(root: Path = ROOT) -> dict:
    """Use the review backend's exact read-only eligibility rules, without prepare."""
    if root == ROOT:
        sys.path.insert(0, str(root / "08-System/Code/src"))
    from zk import review_tools as review

    result = review.probe(root)
    ready = result.get("should_run") is True
    status = "changed" if ready else "failed" if result.get("reason") == "blocked" else "settling" if result.get("reason") == "settling" else "no_changes"
    return {**result, "ready": ready, "status": status, "model_requests": 0}


def workspace_result(action) -> dict:
    result = subprocess.run([str(WORKSPACE_PYTHON), "-B", str(Path(__file__).resolve()), action],
                            capture_output=True, encoding="utf-8", errors="strict", timeout=90,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)
    if result.returncode != 0:
        raise RuntimeError("change_gate_failed")
    value = json.loads(result.stdout)
    if not isinstance(value, dict) or value.get("status") == "failed":
        raise RuntimeError("workspace_inspection_failed")
    return value


def gate_subprocess() -> dict:
    value = workspace_result("gate")
    if type(value.get("ready")) is not bool:
        raise RuntimeError("change_gate_invalid")
    return value


def snapshot(root: Path = ROOT) -> dict:
    if root == ROOT:
        sys.path.insert(0, str(root / "08-System/Code/src"))
    from zk.storage import safe_path
    state = json.loads((root / "08-System/Review/state.json").read_text(encoding="utf-8"))
    review = state.get("review") or {}
    relative = review.get("path", "")
    path = safe_path(root, relative).resolve()
    managed = safe_path(root, "05-MOCs/Generated").resolve()
    if not relative or not path.is_relative_to(managed) or not path.is_file():
        raise RuntimeError("existing_managed_review_missing")
    return dict(review_path=relative, review_id=review.get("id"), review_sha256=sha(path.read_bytes()),
                pending_sha256=sha(state["pending"].encode()) if state.get("pending") else None,
                published_hashes=[sha(token.encode()) for token in state.get("published", {})],
                published_batches=len(state.get("published", {})),
                reviewed_versions=sum(len(items) for items in state.get("completed", {}).values()))


def decode_tool_result(value):
    for _ in range(8):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                try:
                    value = json.JSONDecoder().raw_decode(value[value.index("{"):])[0]
                except (ValueError, TypeError):
                    return {}
        elif isinstance(value, dict) and "result" in value and set(value) <= {"result", "_meta", "structuredContent"}:
            value = value["result"]
        else:
            return value if isinstance(value, dict) else {}
    return {}


class Native:
    def __init__(self):
        sys.path.insert(0, str(HERMES))
        from hermes_constants import set_hermes_home_override
        self._home_token = set_hermes_home_override(PROFILE)
        import hermes_bootstrap  # noqa: F401 - native committed dependency environment

    def close(self):
        from hermes_constants import reset_hermes_home_override
        reset_hermes_home_override(self._home_token)

    def job(self, *, require_paused=True):
        data = json.loads((PROFILE / "cron/jobs.json").read_text(encoding="utf-8-sig"))
        found = [item for item in data["jobs"] if item.get("id") == JOB_ID]
        if len(found) != 1:
            raise RuntimeError("fixed_review_job_missing_or_ambiguous")
        job = found[0]
        expected = dict(name=JOB_NAME, model=MODEL, provider=PROVIDER, base_url=BASE_URL,
                        enabled_toolsets=["mcp-notebook-review"], deliver="local", failure_deliver="local")
        if any(job.get(key) != value for key, value in expected.items()):
            raise RuntimeError("native_job_policy_mismatch")
        if Path(job.get("workdir", "")).resolve() != ROOT.resolve():
            raise RuntimeError("native_job_workdir_mismatch")
        if job.get("prompt") != (ROOT / "08-System/Config/review-prompt.txt").read_text(encoding="utf-8").strip():
            raise RuntimeError("native_job_prompt_mismatch")
        if job.get("schedule", {}).get("kind") != "interval" or job["schedule"].get("minutes") != 30:
            raise RuntimeError("native_job_schedule_mismatch")
        if require_paused and (job.get("enabled") is not False or job.get("state") != "paused" or job.get("next_run_at") is not None):
            raise RuntimeError("native_recurrence_must_be_paused")
        return job

    def busy(self):
        job = self.job(require_paused=False)
        if job.get("fire_claim"):
            return True
        path = PROFILE / "cron/executions.db"
        if not path.is_file():
            return False
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as connection:
            return bool(connection.execute("SELECT 1 FROM executions WHERE job_id=? AND status IN ('claimed','running') LIMIT 1", (JOB_ID,)).fetchone())

    def client(self):
        from hermes_cli.gateway_runtime import discover_gateway_endpoint, attachable
        from hermes_cli.gateway_client import connect_gateway
        found = discover_gateway_endpoint(PROFILE)
        if not attachable(found) or found.endpoint is None:
            raise RuntimeError("existing_gateway_unavailable")
        url = urlsplit(found.endpoint.api_origin)
        if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"} or url.username or url.password:
            raise RuntimeError("gateway_must_be_local")
        return connect_gateway(endpoint=found.endpoint)

    def snapshot(self):
        return workspace_result("snapshot")

    def publication(self, receipt, before):
        from hermes_state import SessionDB
        after = self.snapshot()
        if (before["review_path"], before["review_id"]) != (after["review_path"], after["review_id"]):
            raise RuntimeError("review_identity_changed")
        db = SessionDB(PROFILE / "state.db", read_only=True)
        try:
            messages = db.get_messages(receipt["session_id"], include_ancestors=True, include_compacted=True)
        finally:
            db.close()
        saved = {}
        for message in messages:
            if message.get("role") != "tool" or message.get("tool_name") != "mcp__notebook_review__notebook_review_publish":
                continue
            result = decode_tool_result(message.get("content"))
            token = result.get("batch_token")
            if result.get("saved") is not True or not isinstance(token, str) or result.get("path") != before["review_path"]:
                continue
            token_hash = sha(token.encode())
            if token_hash in before["published_hashes"] or token_hash not in after["published_hashes"]:
                continue
            count = result.get("suggestions")
            if type(count) is int and 0 <= count <= 10:
                saved[token_hash] = count
        if not saved or (before.get("pending_sha256") and before["pending_sha256"] not in saved):
            raise RuntimeError("no_matching_publication_verified")
        return dict(suggestions=sum(saved.values()), batches=len(saved), review_path=after["review_path"],
                    published_batch_hashes=sorted(saved), reviewed_versions=after["reviewed_versions"],
                    review_note_changed=before["review_sha256"] != after["review_sha256"])


def load_record(path: Path, run_id: str, request_id: str):
    record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    if record and (record.get("run_id") != run_id or record.get("request_id") != request_id or record.get("job_id") != JOB_ID):
        raise RuntimeError("receipt_identity_mismatch")
    return record


def record_files(directory):
    for path in directory.glob("*.json"):
        try:
            if str(UUID(path.stem)) == path.stem:
                yield path
        except ValueError:
            continue


def public(status, run_id, request_id, **extra):
    return dict(status=status, run_id=run_id, request_id=request_id, job_id=JOB_ID,
                profile="zettel-2", checked_at=stamp(), **extra)


def safe_error(exc, fallback):
    value = str(exc)
    return value if isinstance(exc, RuntimeError) and len(value) < 100 and value.replace("_", "").isalnum() else fallback


async def _dispatch(run_id: str, *, initial=False, native, gate, directory=RECEIPTS,
                    deadline=DEADLINE_SECONDS, clock=time.monotonic, sleep=asyncio.sleep, abandoned=False):
    run_id, request_id = identity(run_id)
    path = directory / (run_id + ".json")
    params = dict(job_id=JOB_ID, request_id=request_id, extra_prompt=None)
    record = load_record(path, run_id, request_id)
    if record and record.get("state") in TERMINAL:
        return {**record["result"], "reused_receipt": True}
    native.job()
    if native.busy():
        return public("native_busy", run_id, request_id, reason="active_native_review_or_claim")
    changed = gate() if record is None else None
    if changed is not None and not changed.get("ready"):
        status = changed.get("status")
        if status not in {"no_changes", "settling", "native_busy", "failed"}:
            raise RuntimeError("change_gate_invalid")
        result = public(status, run_id, request_id, gate=changed, model_requests=0)
        write_json(path, dict(run_id=run_id, request_id=request_id, job_id=JOB_ID,
                              state=status, result=result, initial=initial))
        return result
    async with native.client() as client:
        recovered_prior = False
        # Only this adapter's fixed-job receipts are inspected; never other chats.
        for other in record_files(directory):
            if other == path:
                continue
            item = json.loads(other.read_text(encoding="utf-8"))
            if item.get("state") in TERMINAL:
                continue
            other_id, other_request = identity(item.get("run_id", ""))
            if item.get("job_id") != JOB_ID or item.get("request_id") != other_request:
                raise RuntimeError("receipt_identity_mismatch")
            state = await client.rpc("cron.recover", job_id=JOB_ID, request_id=other_request, extra_prompt=None)
            if state.get("status") != "terminal":
                return public("recovery_pending", run_id, request_id, reason="prior_run_unsettled", prior_run_id=other_id)
            # A prior terminal needs its own publication verification before it is released.
            prior_result = await _finish(item, state, native)
            item.update(state=prior_result["status"], result=prior_result, finished_at=stamp())
            write_json(other, item)
            recovered_prior = True
        if record is None:
            changed = gate() if recovered_prior else changed
            if not changed.get("ready"):
                status = changed.get("status")
                if status not in {"no_changes", "settling", "native_busy", "failed"}:
                    raise RuntimeError("change_gate_invalid")
                result = public(status, run_id, request_id, gate=changed, model_requests=0)
                write_json(path, dict(run_id=run_id, request_id=request_id, job_id=JOB_ID,
                                      state=status, result=result, initial=initial))
                return result
            record = dict(run_id=run_id, request_id=request_id, job_id=JOB_ID, state="prepared",
                          before=native.snapshot(), gate=changed, initial=initial, prepared_at=stamp())
            write_json(path, record)
        limit = clock() + deadline
        try:
            state = await client.rpc("cron.recover", **params)
            if state.get("status") == "missing":
                if abandoned or record.get("requires_reconciliation"):
                    result = public("recovery_pending", run_id, request_id, reason="abandoned_owner_admission_not_confirmed")
                    record.update(state="recovery_pending", requires_reconciliation=True, result=result)
                    write_json(path, record)
                    return result
                native.job()  # Re-check the permanent paused policy immediately before admission.
                record.update(state="submitting", submitted_at=stamp())
                write_json(path, record)
                receipt = await client.rpc("cron.submit", **params)
                state = dict(status="queued", **receipt)
            receipt = {key: state[key] for key in ("session_id", "admission_id")}
            if not all(isinstance(value, str) and 0 < len(value) <= 256 for value in receipt.values()):
                raise RuntimeError("native_receipt_invalid")
            record.update(state="admitted", receipt=receipt)
            write_json(path, record)
            while state.get("status") != "terminal":
                if clock() >= limit:
                    result = public("recovery_pending", run_id, request_id, reason="observation_deadline", receipt=receipt)
                    record.update(state="recovery_pending", result=result)
                    write_json(path, record)
                    return result
                await sleep(POLL_SECONDS)
                state = await client.rpc("cron.status", **receipt)
                if state.get("status") not in {"queued", "started", "terminal"}:
                    raise RuntimeError("native_admission_unknown")
            result = await _finish(record, state, native)
            record.update(state=result["status"], result=result, finished_at=stamp())
            write_json(path, record)
            return result
        except Exception:
            result = public("recovery_pending", run_id, request_id, reason="native_transport_or_observation_uncertain",
                            receipt=record.get("receipt"))
            record.update(state="recovery_pending", result=result)
            write_json(path, record)
            return result


async def _finish(record, state, native):
    result = state.get("result")
    receipt = record.get("receipt") or {key: state[key] for key in ("session_id", "admission_id")}
    base = dict(receipt=receipt)
    if not isinstance(result, (list, tuple)) or len(result) != 4 or result[0] is not True:
        return public("failed", record["run_id"], record["request_id"], reason="native_review_failed", **base)
    try:
        native.job()
        outcome = native.publication(receipt, record["before"])
    except Exception:
        return public("failed", record["run_id"], record["request_id"], reason="publication_or_paused_policy_not_verified", **base)
    return public("published", record["run_id"], record["request_id"], **base, **outcome)


def dispatch(run_id: str, *, initial=False) -> dict:
    native = None
    try:
        canonical, request = identity(run_id)
        # Native bootstrap may synchronously relaunch this script under its
        # committed interpreter on Windows. It must happen before any lease.
        native = Native()
        with process_lock(RECEIPTS) as lease:
            return asyncio.run(_dispatch(canonical, initial=initial, native=native, gate=gate_subprocess, abandoned=lease.abandoned))
    except Busy:
        return public("dispatch_busy", canonical, request, reason="another_dispatcher_owns_fixed_review_lock", mutex_wait=258 if os.name == "nt" else None)
    except LockFailure as exc:
        return dict(status="failed", reason="windows_lock_failed", lock_winerror=exc.winerror, job_id=JOB_ID)
    except Exception as exc:
        return dict(status="failed", reason=safe_error(exc, "dispatch_precondition_or_configuration_failed"), job_id=JOB_ID)
    finally:
        if native is not None:
            native.close()


def pause_native() -> dict:
    """Explicit cutover action; not called by dispatch or the Hatchet task."""
    native = Native()
    try:
        return _pause_native(native)
    finally:
        native.close()


def preflight_native():
    native = Native()
    try:
        job = native.job(require_paused=False)
        async def attach_only():
            async with native.client():
                return True
        attached = asyncio.run(attach_only())
        return dict(status="native_ready", job_id=JOB_ID, enabled=job.get("enabled"),
                    state=job.get("state"), next_run_at=job.get("next_run_at"), busy=native.busy(),
                    existing_gateway_attached=attached,
                    prompt_sha256=sha(job["prompt"].encode()), model=job["model"], provider=job["provider"],
                    base_url=job["base_url"], toolsets=job["enabled_toolsets"], review=native.snapshot())
    finally:
        native.close()


def lock_probe():
    """Exercise native bootstrap then lease, with no gateway/RPC/model work."""
    native = None
    try:
        native = Native()
        with process_lock(RECEIPTS) as lease:
            pass
        return dict(status="lock_acquired", probe_only=True, model_requests=0,
                    lock_backend="GlobalNamedMutex" if os.name == "nt" else "flock", pid=os.getpid(),
                    abandoned_owner=lease.abandoned, bootstrapped=True, python_executable=sys.executable)
    except Busy:
        return dict(status="dispatch_busy", probe_only=True, model_requests=0, mutex_wait=258 if os.name == "nt" else None)
    except LockFailure as exc:
        return dict(status="failed", probe_only=True, reason="windows_lock_failed", lock_winerror=exc.winerror)
    finally:
        if native is not None:
            native.close()


def _pause_native(native) -> dict:
    from cron import jobs
    with process_lock(RECEIPTS), jobs.use_cron_store(PROFILE), jobs._jobs_lock():
        before = native.job(require_paused=False)
        if native.busy():
            raise RuntimeError("native_review_active_do_not_cut_over")
        for path in record_files(RECEIPTS):
            if json.loads(path.read_text(encoding="utf-8")).get("state") not in TERMINAL:
                raise RuntimeError("adapter_admission_unsettled_do_not_cut_over")
        after = jobs.pause_job(JOB_ID, "Hatchet owns the 30-minute trigger; native definition is admission-only.")
        after = jobs.update_job(JOB_ID, {"next_run_at": None})
        native.job()
        assert after["enabled"] is False and after["next_run_at"] is None
        outcome = dict(status="native_paused", job_id=JOB_ID, paused_at=stamp(), before_enabled=before.get("enabled"),
                       before_next_run_at=before.get("next_run_at"), enabled=False, next_run_at=None,
                       review=native.snapshot(), prompt_sha256=sha(after["prompt"].encode()), model=after["model"],
                       provider=after["provider"], base_url=after["base_url"], toolsets=after["enabled_toolsets"])
        write_json(RECEIPTS / "cutover-baseline.json", outcome)
        return outcome


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["gate", "snapshot", "dispatch", "lock-probe", "preflight-native", "pause-native"])
    parser.add_argument("run_id", nargs="?")
    parser.add_argument("--initial", action="store_true")
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    try:
        if args.action == "gate":
            result = changed_gate()
        elif args.action == "snapshot":
            result = snapshot()
        elif args.action == "lock-probe":
            result = lock_probe()
        elif args.action == "preflight-native":
            result = preflight_native()
        elif args.action == "pause-native":
            result = pause_native()
        else:
            if args.run_id is None:
                parser.error("dispatch requires a Hatchet run UUID")
            result = dispatch(args.run_id, initial=args.initial)
    except LockFailure as exc:
        result = dict(status="failed", reason="windows_lock_failed", lock_winerror=exc.winerror, job_id=JOB_ID)
    except Exception as exc:
        result = dict(status="failed", reason=safe_error(exc, "adapter_precondition_failed"), job_id=JOB_ID)
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))


if __name__ == "__main__":
    main()
