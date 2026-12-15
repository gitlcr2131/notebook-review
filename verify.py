"""Run the offline suite and executable pilot without touching production notes."""
from __future__ import annotations

import json
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import yaml

from zk import migration, operations
from zk.parser import parse, serialize, split_frontmatter
from zk.registry import require_valid, scan
from zk.schema import metadata, new_id, now
from zk.notebook_tools import TOOLS
from zk.storage import atomic_write, digest, json_bytes, rollback


def tree_hashes(root):
    return {path.relative_to(root).as_posix(): digest(path.read_bytes()) for path in root.rglob("*") if path.is_file()}


def pilot():
    with tempfile.TemporaryDirectory(prefix="zk-pilot-") as directory:
        work = Path(directory)
        source, vault = work / "source", work / "vault"
        source.mkdir()
        operations.init(vault)
        source_meta = metadata("source", "Fictional pilot book", source_kind="book", themes=["curiosity"], root=vault)
        identity = new_id("quote", vault)
        pm = dict(id=identity, source_id=source_meta["id"], kind="quote", state="embedded", locator="Chapter 2, page 12",
                  locator_type="page", themes=["curiosity", "learning"], verification="unverified")
        body = "# Fictional pilot book\r\n\r\nSynthetic text for verification only.\r\n\r\n<!-- zk:passage\r\n"
        body += yaml.safe_dump(pm, sort_keys=False).replace("\n", "\r\n") + "-->\r\n\r\n"
        body += f'<a id="{identity}"></a>\r\n\r\n### Curiosity and learning\r\n\r\n> A question opens another door.\r\n\r\n**My note:** Keep exploring.\r\n\r\n<!-- zk:end-passage -->\r\n'
        (source / "book.md").write_bytes(serialize(source_meta, body))
        (source / "reader.md").write_bytes(b"---\r\ntype: literature-note\r\ndate: 2020-01-02\r\nid: '20200102120000'\r\n---\r\n# Reading report\r\n\r\n[Book](book.md) and [attachment](cover.png).\r\n")
        (source / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\nsynthetic-pilot-bytes")
        before = tree_hashes(source)
        manifest_path = work / "plan.json"
        planned = migration.plan(vault, source, manifest_path, batch="pilot")
        assert planned["ready"], planned
        assert before == tree_hashes(source)
        imported = migration.apply(vault, manifest_path)
        assert migration.apply(vault, manifest_path)["already_applied"]
        for entry in json.loads(manifest_path.read_text())["entries"]:
            original = (source / entry["source_path"]).read_bytes()
            copied = (vault / entry["target_path"]).read_bytes()
            assert (split_frontmatter(original)[1] == split_frontmatter(copied)[1]) if entry["note_id"] else original == copied
        location = operations.resolve(vault, identity)
        source_file = vault / location["path"]
        original_source = source_file.read_bytes()
        quote_markdown = next(p for p in parse(original_source).passages if p.meta["id"] == identity).quotes
        promoted = operations.promote(vault, identity)
        canonical = parse((vault / promoted["path"]).read_bytes())
        assert canonical.meta["id"] == identity
        assert canonical.meta["source_location"] == pm["locator"]
        assert quote_markdown in canonical.body
        assert operations.resolve(vault, identity)["fragment"] is None
        rollback(vault, promoted["transaction"])
        assert source_file.read_bytes() == original_source
        assert operations.resolve(vault, identity)["fragment"] == identity
        assert before == tree_hashes(source)
        capture_path = vault / "00-Inbox/Captures/columbia.md"
        quote = "# Spirit of youth\n\n> Hold fast to the spirit of youth. Let years to come do what they may.\n"
        capture_path.write_text(quote, encoding="utf-8")
        capture_bytes = capture_path.read_bytes()
        processed = operations.process(vault)
        captured = processed["processed"][0]
        assert split_frontmatter((vault / captured["path"]).read_bytes())[1] == capture_bytes, "Capture body bytes changed"
        assert parse((vault / captured["path"]).read_bytes()).meta["verification"] == "unverified"
        assert operations.process(vault)["unchanged"]
        assert operations.search(vault, "youth", note_type="quote")
        final = scan(vault)
        require_valid(final)
        return dict(passed=True, files_imported=imported["files"], original_source_files_unchanged=True,
                    markdown_body_and_attachment_bytes_preserved=True, links_valid=True,
                    stable_id_promotion_and_rollback=True, quotation_and_locator_preserved=True,
                    columbia_capture_filed_unverified=True, repeat_apply_and_processing_idempotent=True,
                    final_records=len(final["records"]), corpus="synthetic; no production import")


def main():
    code = Path(__file__).resolve().parent
    root = code.parents[1]
    started = time.monotonic()
    tests = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=code, capture_output=True, text=True, encoding="utf-8")
    count = re.search(r"Ran (\d+) tests?", tests.stdout + tests.stderr)
    report = dict(checked_at=now(), tests_passed=tests.returncode == 0, test_output=tests.stdout + tests.stderr,
                  tests_run=int(count.group(1)) if count else None, notebook_tools=len(TOOLS),
                  production_notes_modified=False, limits=["Reviewed classification accuracy metrics not established", "Installed Zettlr fragment navigation not checked", "Hermes integration evidence is recorded separately in mcp-verification.json", "Live local inference reported separately in local-services.json"])
    real_pilot_path = root / "08-System/Reports/real-pilot.json"
    if real_pilot_path.exists():
        real_pilot = json.loads(real_pilot_path.read_text(encoding="utf-8"))
        report["real_note_pilot"] = dict(passed=real_pilot.get("passed", False), notes=real_pilot.get("notes"),
                                       attachments=real_pilot.get("attachments"), report=str(real_pilot_path))
    if tests.returncode == 0:
        try:
            report["pilot"] = pilot()
        except Exception as exc:
            report["pilot"] = dict(passed=False, error=f"{type(exc).__name__}: {exc}")
    report["passed"] = report["tests_passed"] and report.get("pilot", {}).get("passed", False)
    report["elapsed_seconds"] = round(time.monotonic() - started, 2)
    report["root_validation"] = {k: v for k, v in scan(root).items() if k in ("files", "errors", "warnings")}
    report["passed"] = report["passed"] and not report["root_validation"]["errors"]
    target = root / "08-System/Reports/verification.json"
    atomic_write(target, json_bytes(report))
    print(json.dumps({k: v for k, v in report.items() if k != "test_output"}, indent=2))
    print(report["test_output"])
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
