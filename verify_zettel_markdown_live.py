"""Exercise the current Hermes notebook profile with one removable synthetic paste."""
from __future__ import annotations

import asyncio
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import configure_hermes_review_schedule as native


ROOT = native.ROOT
PROFILE = Path("C:/example/hermes/profile")
sys.path.insert(0, str(ROOT / "08-System/Code/src"))
sys.path.append(str(ROOT / "08-System/Code/.venv/Lib/site-packages"))
from zk import notebook_tools, operations, verbatim
from zk.parser import parse
from zk.storage import atomic_write, json_bytes, notes_dir, safe_path


PASTE = (
    "**A copied passage — unchanged.**  \n"
    "The next line has *emphasis*, `inline code`, and [a reference](https://example.invalid/reading).\n\n"
    "> Keep this Markdown blockquote and its punctuation…\n\n"
    "- A nonbreaking\u00a0space and decomposed cafe\u0301.\n"
    "- An emoji 👩‍🔬 and a curly apostrophe in don’t.\n\n"
    "    The indentation on this line belongs to the paste.\n"
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def hashes():
    notebook = ROOT / notes_dir(ROOT)
    if notebook == ROOT or not notebook.is_dir():
        raise RuntimeError("Expected the configured split notebook layout")
    paths = [ROOT / "My Library.json", *(p for p in notebook.rglob("*") if p.is_file())]
    return {p.relative_to(ROOT).as_posix(): sha(p.read_bytes()) for p in paths}


def journal_hashes():
    return {p.name: sha(p.read_bytes()) for p in (ROOT / "08-System/Transactions").glob("*.json")}


def find_fixture(original, title):
    owned = {}
    for path in (ROOT / notes_dir(ROOT) / "03-Resources/Books").glob("*.md"):
        if path.relative_to(ROOT).as_posix() in original or not re.fullmatch(r"[0-9]{14}\.md", path.name):
            continue
        relative = "03-Resources/Books/" + path.name
        raw = safe_path(ROOT, relative).read_bytes()
        doc = parse(raw)
        if doc.meta.get("title") == title and doc.meta.get("type") == "source":
            owned[relative] = raw
    return owned


def as_result(event):
    value = event.get("output")
    for _ in range(5):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return {}
        elif isinstance(value, dict) and isinstance(value.get("result"), (str, dict)):
            value = value["result"]
        else:
            break
    return value if isinstance(value, dict) else {}


def stored_tools(session):
    """Read the full responses for this synthetic chat, since progress logs are capped."""
    if not re.fullmatch(r"local-[0-9a-f]+", session):
        raise RuntimeError("Unexpected current chat identifier")
    database = PROFILE / "state.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10)) as connection:
        connection.execute("PRAGMA query_only=ON")
        rows = connection.execute(
            "SELECT tool_name, content FROM messages WHERE session_id=? AND role='tool' ORDER BY id",
            (session,),
        ).fetchall()
    results = []
    for name, content in rows:
        if not name or not isinstance(content, str):
            continue
        opening = content.partition("\n")[0]
        if opening == f'<untrusted_tool_result source="{name}">' and content.endswith("\n</untrusted_tool_result>"):
            content = content.partition("\n\n")[2].removesuffix("\n</untrusted_tool_result>").strip()
        results.append((name.rsplit("__", 1)[-1], as_result({"output": content})))
    return results


async def run_chat(stage, model, prompt):
    from hermes_cli import gateway_client, gateway_chat
    from hermes_cli.stream_json import StreamJsonEmitter

    class VerificationEmitter(StreamJsonEmitter):
        def _emit(self, obj):
            if isinstance(obj.get("input"), dict):
                obj = {**obj, "input": {k: v for k, v in obj["input"].items() if k != "_trusted_paste"}}
            super()._emit(obj)

    args = SimpleNamespace(oneshot=prompt, quiet=True, oneshot_exit=True,
        toolsets="mcp-notebook", model=model["default"], provider=model["provider"],
        base_url=model["base_url"], in_dir=str(ROOT / notes_dir(ROOT)), max_turns=12)
    original = gateway_chat.connect_gateway
    gateway_chat.connect_gateway = gateway_client.connect_gateway
    try:
        with (stage / "events.jsonl").open("x", encoding="utf-8", buffering=1) as output:
            with redirect_stdout(output):
                await gateway_chat.run_gateway_chat(args, emitter=VerificationEmitter(model=model["default"]))
    finally:
        gateway_chat.connect_gateway = original


def main():
    import yaml

    native.PROFILE = PROFILE
    cfg = yaml.safe_load((PROFILE / "config.yaml").read_text(encoding="utf-8-sig"))
    model = cfg["model"]
    route = urlsplit(model["base_url"])
    if (model["provider"] != "custom" or "qwen" not in model["default"].lower()
            or route.scheme != "https" or not (route.hostname or "").startswith("aperture.")
            or not (route.hostname or "").endswith(".ts.net") or route.username or route.password):
        raise RuntimeError("Unexpected model route in the zettel-2 profile")
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid4().hex[:6]
    stage = ROOT / "08-System/Staging" / ("zettel-markdown-live-" + run_id)
    stage.mkdir()
    title = "Temporary Markdown preservation book " + run_id
    prompt = (
        f'Create one temporary source book titled "{title}" by Test Fixture. For its source '
        'note use the summary "Synthetic test fixture for verifying pasted text." '
        'Save the entire Markdown after the Passage label as one embedded quotation. '
        'Retain every character in that passage, including its ending newline. Add useful themes. '
        'Read the saved passage and validate the notebook. Report whether the saved text matches. '
        'Use only notebook tools and leave the temporary source in place for independent verification.\n\n'
        'Passage:\n\n' + PASTE
    )
    original = hashes()
    journals = journal_hashes()
    atomic_write(stage / "baseline.json", json_bytes(original))
    preview_hash = sha(PASTE.encode("utf-8"))
    report = dict(profile=PROFILE.name, model=model["default"], expected_sha256=preview_hash,
                  expected_bytes=len(PASTE.encode("utf-8")), checks={}, event_log=str(stage / "events.jsonl"))
    checks = report["checks"]
    errors = []
    owned = {}
    try:
        with native.profile_scope(), native.attach_existing_gateway_only():
            asyncio.run(run_chat(stage, model, prompt))
    except BaseException as exc:
        errors.append(f"Chat execution: {type(exc).__name__}: {exc}")
    finally:
        try:
            owned = find_fixture(original, title)
            events_path = stage / "events.jsonl"
            events = []
            if events_path.exists():
                for line in events_path.read_text(encoding="utf-8").split("\n"):
                    if line.startswith("{"):
                        events.append(json.loads(line))
            tool_calls = [e["name"].rsplit("__", 1)[-1] for e in events if e.get("type") == "tool_use"]
            tool_results = [(e["name"].rsplit("__", 1)[-1], e) for e in events if e.get("type") == "tool_result"]
            results = [(name, as_result(e)) for name, e in tool_results if not e.get("is_error")]
            tool_errors = [name for name, e in tool_results if e.get("is_error")]
            terminal = [e for e in events if e.get("type") == "result"]
            if terminal and terminal[-1].get("session_id"):
                full_results = stored_tools(terminal[-1]["session_id"])
                # Use one response per tool call, retaining the progress trace for errors.
                if full_results:
                    results = full_results
            checks["chat_completed"] = bool(terminal and terminal[-1].get("exit_code") == 0)
            checks["no_tool_errors"] = not tool_errors
            report.update(tool_calls=tool_calls, tool_errors=tool_errors, terminal=terminal[-1] if terminal else None)
            previews = [c for name, item in results if name == "notebook_paste_preview" for c in item.get("candidates", [])]
            # Hermes caps progress output at 5,000 characters. A displayed
            # candidate's digest can still be complete even if its wrapper is cut.
            hash_field = json.dumps(f'"sha256": "{preview_hash}"')[1:-1]
            checks["original_preview_matches"] = any(c.get("sha256") == preview_hash for c in previews) or any(
                name == "notebook_paste_preview" and not event.get("is_error") and hash_field in event.get("output", "")
                for name, event in tool_results)
            writes = [item for name, item in results if name in {"notebook_capture", "notebook_add_passage"} and item.get("saved")]
            checks["no_routine_recovery_copies"] = bool(writes) and all(
                i.get("history_retained") is False and not i.get("transaction") for i in writes)
            checks["one_temporary_date_only_book"] = len(owned) == 1
            if len(owned) == 1:
                relative, raw = next(iter(owned.items()))
                doc = parse(raw)
                quotes = [s for s in verbatim.spans(doc.body) if s["kind"] == "quotation"]
                checks["saved_utf8_exact"] = len(doc.passages) == 1 and len(quotes) == 1 and quotes[0]["text"].encode("utf-8") == PASTE.encode("utf-8")
                checks["trusted_paste_origin"] = len(quotes) == 1 and quotes[0]["origin"] == "trusted_user_message"
                report["observed_file"] = safe_path(ROOT, relative).relative_to(ROOT).as_posix()
                if len(doc.passages) == 1:
                    pid = doc.passages[0].meta["id"]
                    reads = [item for name, item in results if name == "notebook_read" and item.get("id") == pid]
                    checks["live_readback_exact"] = any(i.get("quotation") == PASTE and i.get("exact_match") is True for i in reads)
                    receipts = [item.get("paste_receipt", {}) for item in writes if item.get("id") == pid]
                    checks["receipt_hashes_match"] = any(r.get("exact_match") is True and
                        r.get("expected_sha256") == r.get("current_sha256") == preview_hash for r in receipts)
                    report["actual_sha256"] = sha(quotes[0]["text"].encode("utf-8")) if len(quotes) == 1 else None
                    report["actual_bytes"] = len(quotes[0]["text"].encode("utf-8")) if len(quotes) == 1 else None
            checks["live_notebook_validation_passed"] = any(name == "notebook_validate" and item.get("valid")
                                                           for name, item in results)
        except BaseException as exc:
            errors.append(f"Evidence: {type(exc).__name__}: {exc}")
        finally:
            try:
                if owned:
                    operations.write_validated(ROOT, dict.fromkeys(owned), owned, retain_history=False)
                checks["notebook_and_export_restored"] = hashes() == original
                checks["prior_journals_preserved"] = journal_hashes() == journals
            except BaseException as exc:
                errors.append(f"Cleanup: {type(exc).__name__}: {exc}")
    report.update(passed=bool(checks) and all(checks.values()) and not errors, errors=errors)
    report_path = ROOT / "08-System/Reports" / ("zettel-markdown-live-" + run_id + ".json")
    atomic_write(report_path, json_bytes(report))
    print(json.dumps({**report, "terminal": None, "report": str(report_path)}, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
