"""Maintainer-only single-turn test through the existing native Hermes gateway."""
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
import asyncio
import hashlib
import json

from configure_hermes_review_schedule import (
    ROOT, profile_scope, attach_existing_gateway_only, load_settings,
)


def hashes():
    paths = [ROOT / "My Library.json"]
    paths.extend(path for folder in ROOT.iterdir()
                 if folder.is_dir() and folder.name[:2] in {f"{n:02}" for n in range(8)}
                 for path in folder.rglob("*") if path.is_file())
    return {path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in paths}


def check_events(rows):
    terminals = [row for row in rows if row.get("type") == "result"]
    uses = [row for row in rows if row.get("type") == "tool_use"]
    results = [row for row in rows if row.get("type") == "tool_result"]
    # Native lazy-tool discovery is read-only and part of normal Hermes operation.
    # It may describe only the one permitted book tool in this test.
    allowed = all(row["name"] == "mcp__books__book_lookup" or
                  (row["name"] == "tool_describe" and row.get("input") ==
                   {"names": ["mcp__books__book_lookup"]}) for row in uses)
    book_results = [row for row in results if row["name"] == "mcp__books__book_lookup"]
    if not terminals or not uses or not book_results or not allowed:
        return False
    decoded = json.loads(book_results[-1]["output"])
    if isinstance(decoded.get("result"), str):
        decoded = json.loads(decoded["result"])
    return bool(terminals[-1].get("exit_code") == 0 and
                all(not row.get("is_error") for row in results) and
                decoded["metadata"]["title"] == "Fantastic Mr. Fox" and
                "Roald Dahl" in decoded["metadata"]["authors"] and
                decoded["catalog_reference_key"] is None and
                decoded["passage_verified"] is False and
                decoded["evidence"])


def main():
    _, pin = load_settings()
    before = hashes()
    events_path = ROOT / "08-System/Reports/books-live-chat-events.jsonl"
    if events_path.exists():
        raise RuntimeError("An existing live test requires inspection before another request")
    prompt = (
        "Read-only integration test. Look up the book at "
        "https://www.amazon.com/dp/0000000000 using your book lookup tool. "
        "The supplied bibliographic hints are title Fantastic Mr. Fox and author Roald Dahl. "
        "Tell me the returned title, author and metadata source, whether it uniquely matches "
        "my local Zotero export, and whether you can verify quotations from this lookup. "
        "Report blocked sources and any uncertainty accurately. Do not create or edit any "
        "note, passage, library record, setting or schedule. Do not use unrelated tools."
    )
    args = SimpleNamespace(oneshot=prompt, quiet=True, oneshot_exit=True,
                           toolsets="mcp-books", model=pin["default"],
                           provider=pin["provider"], base_url=pin["base_url"],
                           in_dir=str(ROOT), max_turns=5)
    with profile_scope(), attach_existing_gateway_only():
        from hermes_cli import gateway_client, gateway_chat
        from hermes_cli.stream_json import StreamJsonEmitter
        original = gateway_chat.connect_gateway
        gateway_chat.connect_gateway = gateway_client.connect_gateway
        try:
            with events_path.open("x", encoding="utf-8") as stream, redirect_stdout(stream):
                emitter = StreamJsonEmitter(model=pin["default"])
                result = asyncio.run(gateway_chat.run_gateway_chat(args, emitter=emitter))
        finally:
            gateway_chat.connect_gateway = original
    rows = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.startswith("{")]
    terminals = [row for row in rows if row.get("type") == "result"]
    uses = [row for row in rows if row.get("type") == "tool_use"]
    tool_results = [row for row in rows if row.get("type") == "tool_result"]
    unchanged = hashes() == before
    passed = check_events(rows) and unchanged
    report = dict(passed=passed, execution="Native Hermes gateway one-shot chat", model=pin["default"],
                  endpoint=pin["base_url"], toolsets=["mcp-books"],
                  session=terminals[-1].get("session_id") if terminals else None,
                  tool_calls=[dict(name=row["name"], arguments=row.get("input")) for row in uses],
                  notebook_and_export_unchanged=unchanged,
                  final_response=terminals[-1].get("text") if terminals else None,
                  limitations=["Metadata retrieval does not verify book text or quotations",
                               "Automatic note creation from this lookup was not exercised"])
    (ROOT / "08-System/Reports/books-live-chat.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
