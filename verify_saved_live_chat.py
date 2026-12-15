"""Read-only verification of the user's November 11 Hermes test conversation."""
from pathlib import Path
from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3

ROOT = Path(__file__).resolve().parents[2]
SESSION = "local-fb6177d9d6caa7e224bb728d23f75a76fcfcd26c638ff538de5e9ed16697b82c"
DATABASE = Path("C:/example/hermes/profile/state.db")


def decode_result(content):
    if content.startswith("<untrusted_tool_result"):
        content = content[content.index("\n\n{") + 2:content.rindex("</untrusted_tool_result>")].strip()
    result = json.loads(content)
    if isinstance(result.get("result"), str):
        result = json.loads(result["result"])
    return result


def main():
    connection = sqlite3.connect(DATABASE.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        session = connection.execute(
            "SELECT id, model, profile_name, source FROM sessions WHERE id=?", (SESSION,)
        ).fetchone()
        rows = connection.execute(
            "SELECT id, role, tool_name, content, timestamp FROM messages "
            "WHERE session_id=? ORDER BY id", (SESSION,)
        ).fetchall()
        assert session and session["model"] == "qwen3.6-35b-a3b"
        assert session["profile_name"] == "zettel"
        selected = [(row, decode_result(row["content"])) for row in rows
                    if row["role"] == "tool" and row["tool_name"] and
                    (row["tool_name"].startswith("mcp__notebook__") or
                     row["tool_name"] == "mcp__zotero__zotero_search")]
        def results(tool):
            return [data for row, data in selected if row["tool_name"] == tool]
        catalog = results("mcp__zotero__zotero_search")[0]
        captured = results("mcp__notebook__notebook_capture")[0]
        reads = results("mcp__notebook__notebook_read")
        checked = results("mcp__notebook__notebook_validate")[0]
        undone = results("mcp__notebook__notebook_undo")[0]
        assert catalog["query"] == "hydrogen" and catalog["total_matches"] == 32
        assert len(catalog["results"]) == 3 and catalog["mode"] == "read-only-export"
        assert captured["title"] == "Hermes live connection test"
        assert re.fullmatch(r"\d{14}", captured["id"])
        assert Path(captured["path"]).name.startswith(captured["id"] + "-")
        assert reads[0]["metadata"]["tags"] == ["testing"]
        assert "This is synthetic verification text." in reads[0]["content"]
        assert checked["valid"] and not checked["errors"]
        assert undone["transaction"] == captured["transaction"]
        assert undone["state"] == "rolled-back" and undone["valid"] and undone["records"] == 0
        assert "Identity missing" in reads[-1]["error"]
        assert not (ROOT / captured["path"]).exists()
        catalog_hash = hashlib.sha256((ROOT / "My Library.json").read_bytes()).hexdigest()
        assert catalog_hash == "31ef8557ebd52a3cd95bc60351935ea703b9b5d66964f40f1ed825186c96d054"
        report = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "passed": True,
            "evidence": "Actual saved tool results from the user's live Hermes desktop conversation; database opened read-only",
            "session": dict(session),
            "library_search": {"query": "hydrogen", "matches": catalog["total_matches"],
                               "titles": [item["title"] for item in catalog["results"]], "export_unchanged": True},
            "notebook": {"capture": True, "timestamp_id": captured["id"], "chronological_filename": True,
                         "native_tag": "testing", "readback": True, "valid": True,
                         "rollback": True, "test_file_absent_on_disk": True,
                         "content_has_literal_backslash_n": "\\n" in reads[0]["content"],
                         "content_has_real_newlines": "\n" in reads[0]["content"]},
            "tool_result_message_ids": [row["id"] for row, _ in selected],
            "limitations": ["NeMo Relay native module was blocked; Hermes continued with its built-in no-op Relay fallback",
                            "This chat exercised capture, tags, read, validation and undo; live passage/citation/promotion chat not exercised",
                            "Remaining native Zettlr UI checks are recorded separately"],
            "migration_started": False,
            "security_settings_changed": False,
        }
        destination = ROOT / "08-System/Reports/hermes-live-chat-20261111.json"
        destination.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(report, indent=2, ensure_ascii=False))
    finally:
        connection.close()


if __name__ == "__main__":
    main()
