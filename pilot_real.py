"""Source-preserving rehearsal of a reviewed personal-note sample.

Writes only inside 08-System. Actual vault import is deliberately left to its owner.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import zipfile
from urllib.parse import urlsplit

from zk import migration, operations
from zk.parser import links, parse, split_frontmatter
from zk.registry import require_valid, scan
from zk.schema import PREFIXES, VaultError, new_id, now
from zk.storage import atomic_write, digest, json_bytes, rollback, safe_path

CODE = Path(__file__).resolve().parent
ROOT = CODE.parents[1]
SYSTEM = ROOT / "08-System"


def files_state(root: Path):
    return {p.relative_to(root).as_posix(): digest(p.read_bytes()) for p in root.rglob("*")
            if p.is_file() and "Transactions" not in p.relative_to(root).parts}


def dirs_state(root: Path):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_dir())


def check(condition, message):
    if not condition:
        raise VaultError(message)


def snapshot(source: Path):
    manifest_file = SYSTEM / "Backups/pre-manual-pilot/snapshot.json"
    archive = manifest_file.with_name("notes.zip")
    paths = sorted(migration.source_files(source))
    library = source / "My Library.json"
    if library.is_file():
        paths.append(library)
    hashes = {p.relative_to(source).as_posix(): digest(p.read_bytes()) for p in paths}
    if manifest_file.exists():
        previous = json.loads(manifest_file.read_text(encoding="utf-8"))
        check(previous["hashes"] == hashes, "Source changed since the saved snapshot; review before refreshing it")
    else:
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
            for path in paths:
                z.write(path, path.relative_to(source).as_posix())
        atomic_write(manifest_file, json_bytes(dict(created=now(), source=str(source), hashes=hashes,
            scope="Eligible notes and supported attachments, plus root Zotero bibliography; tool/generated/template directories excluded")))
    with zipfile.ZipFile(archive) as z:
        check(z.testzip() is None, "Snapshot archive failed its CRC test")
        check({name: digest(z.read(name)) for name in z.namelist()} == hashes, "Snapshot archive content hashes differ")
    check(all(digest(safe_path(source, p).read_bytes()) == h for p, h in hashes.items()), "Source changed during snapshot")
    return hashes, dict(manifest=str(manifest_file), archive=str(archive), files=len(hashes),
                       bytes=archive.stat().st_size, crc_and_sha256_verified=True)


def classification(item):
    category = item["category"]
    if category == "interview":
        return "interview"
    if category in {"essay-draft", "production-project", "poem-with-metadata-backlink"}:
        return "draft"
    if category == "creative-writing-project" and item["title"].startswith("Chapter"):
        return "draft"
    if category == "quotations" and item["title"] == "Quote":
        return "quote"
    if category in {"book-quotes", "quotations", "literary-reference", "literary-source-sections", "book-and-linked-reading-notes", "research-with-attachments"}:
        return "source"
    return item.get("type") if item.get("type") in PREFIXES else {"literature-note": "source", "reference": "source"}.get(item.get("type"), "idea")


def ensure_map(source: Path, path: Path, items, *, root: Path, repairs=None):
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        check(Path(saved["source"]).resolve() == source.resolve(), "Identity map source differs")
        check(set(saved["notes"]) == {i["path"] for i in items}, "Selection changed after identities were assigned")
        return saved
    notes = {}
    for item in items:
        raw = safe_path(source, item["path"]).read_bytes()
        old, _ = split_frontmatter(raw)
        kind = classification(item)
        aliases = [str(old["id"])] if old.get("id") else []
        timestamp = re.match(r"^(\d{8,14})(?:\s|$)", Path(item["path"]).stem)
        if timestamp:
            aliases.append(timestamp.group(1))
        notes[item["path"]] = dict(id=new_id(kind, root), original_hash=digest(raw), type=kind,
            title=item["title"], legacy_aliases=sorted(set(aliases)),
            reason=f"Reviewed pilot: {item['category']}; retain complete original body and metadata")
        if repairs and item["path"] in repairs:
            notes[item["path"]]["related_targets"] = repairs[item["path"]]
    result = dict(version=1, source=str(source.resolve()), notes=notes)
    atomic_write(path, json_bytes(result))
    return result


def resolve_fixture():
    source = CODE / "dev-vault"
    preliminary = SYSTEM / "Manifests/fixture-before-resolution.json"
    migration.plan(ROOT, source, preliminary, batch="legacy-pilot")
    plan = json.loads(preliminary.read_text(encoding="utf-8"))
    items = []
    for entry in plan["entries"]:
        if entry["note_id"]:
            note = parse(base64.b64decode(entry["result_base64"]))
            items.append(dict(path=entry["source_path"], category="development-fixture", type=entry["type"], title=note.meta["title"]))
    map_path = SYSTEM / "Manifests/duplicate-id-resolutions.json"
    mapping = ensure_map(source, map_path, items, root=ROOT)
    owner = "03-Resources/20260117143022 Quantum Computing Notes.md"
    for relative, resolution in mapping["notes"].items():
        if relative != owner:
            resolution["legacy_aliases"] = [a for a in resolution["legacy_aliases"] if a != "20260117143022"]
        else:
            resolution["reason"] = "Legacy timestamp alias belongs to the exact matching filename; framework copy receives a distinct canonical identity and retains its old metadata only as provenance"
    atomic_write(map_path, json_bytes(mapping))
    resolved = SYSTEM / "Manifests/legacy-discovery.json"
    result = migration.plan(ROOT, source, resolved, batch="legacy-pilot", identity_map=map_path)
    check(result["ready"], f"Fixture identity resolution failed: {result['errors']}")
    check(len({r["id"] for r in mapping["notes"].values()}) == len(items), "Fixture canonical IDs collide")
    return dict(map=str(map_path), ready=True, canonical_ids=len(items),
                legacy_alias="20260117143022", owner=owner, original_files_modified=False)


def main():
    report = dict(started=now(), production_import_performed=False, originals_modified=False)
    target_report = SYSTEM / "Reports/real-pilot.json"
    try:
        audit = json.loads((SYSTEM / "Reports/source-audit.json").read_text(encoding="utf-8"))
        source = Path(audit["source"]).resolve()
        before, backup = snapshot(source)
        report["source_snapshot"] = backup
        selection = audit["pilot_selection"]
        attachments = audit["pilot_attachments"]
        stage = SYSTEM / "Staging/manual-pilot/source"
        stage.mkdir(parents=True, exist_ok=True)
        for item in selection:
            raw = safe_path(source, item["path"]).read_bytes()
            check(digest(raw) == item["sha256"], f"Selected source changed: {item['path']}")
        for relative in [i["path"] for i in selection] + attachments:
            raw = safe_path(source, relative).read_bytes()
            path = safe_path(stage, relative)
            if path.exists():
                check(path.read_bytes() == raw, f"Staging copy differs: {relative}")
            else:
                atomic_write(path, raw)
        pair = ["00-Inbox/20251103093348.md", "00-Inbox/20251202141354.md"]
        repairs = {}
        for relative, target in zip(pair, reversed(pair)):
            old, _ = split_frontmatter(safe_path(stage, relative).read_bytes())
            repairs[relative] = {link: target for link in old.get("related", [])}
        map_path = SYSTEM / "Manifests/real-pilot-identities.json"
        vault = SYSTEM / "Staging/manual-pilot/rehearsal-vault"
        operations.init(vault)
        mapping = ensure_map(stage, map_path, selection, root=vault, repairs=repairs)
        plan_path = SYSTEM / "Manifests/real-pilot-rehearsal.json"
        proposed = migration.plan(vault, stage, plan_path, batch="manual-pilot", identity_map=map_path)
        check(proposed["ready"], f"Pilot plan errors: {json.dumps(proposed['errors'], ensure_ascii=False)}")
        baseline, baseline_dirs = files_state(vault), dirs_state(vault)
        applied = migration.apply(vault, plan_path)
        result = scan(vault)
        require_valid(result)
        manifest = json.loads(plan_path.read_text(encoding="utf-8"))
        body_links = 0
        internal_links = 0
        external_links = 0
        legacy_edges = 0
        for entry in manifest["entries"]:
            old = safe_path(stage, entry["source_path"]).read_bytes()
            new = safe_path(vault, entry["target_path"]).read_bytes()
            check(digest(new) == entry["resulting_hash"], "Destination hash mismatch")
            check(safe_path(vault, f"08-System/Backups/{manifest['batch_id']}/original/{entry['source_path']}").read_bytes() == old, "Original backup bytes differ")
            if entry["note_id"]:
                check(split_frontmatter(new)[1] == split_frontmatter(old)[1], "Original Markdown body changed")
                note = parse(new)
                for href, kind in links(note.body):
                    body_links += 1
                    if kind == "wiki" or not (urlsplit(href).scheme or urlsplit(href).netloc):
                        internal_links += 1
                    else:
                        external_links += 1
                legacy_edges += len(note.meta.get("related_ids", []))
                check(len(operations.resolve(vault, note.meta["id"])["id"]) > 0, "Canonical ID failed resolution")
            else:
                check(old == new, "Attachment bytes changed")
        check(migration.apply(vault, plan_path)["already_applied"], "Repeat apply is not idempotent")
        rollback(vault, applied["transaction"])
        check(files_state(vault) == baseline, "Rollback did not restore original destination file bytes")
        check(dirs_state(vault) == baseline_dirs, "Rollback did not restore original destination directory tree")
        reapplied = migration.apply(vault, plan_path)
        require_valid(scan(vault))
        duplicate_resolution = resolve_fixture()
        check(all(digest(safe_path(source, p).read_bytes()) == h for p, h in before.items()), "Existing source changed during rehearsal")
        manual_plan = SYSTEM / "Manifests/manual-pilot-ready.json"
        manual = migration.plan(ROOT, stage, manual_plan, batch="manual-pilot", identity_map=map_path)
        check(manual["ready"], "Final manual import plan has errors")
        check(scan(ROOT)["files"] == 0, "Production vault unexpectedly contains imported notes")
        report.update(passed=True, ready_for_manual_start=True, notes=len(selection), attachments=len(attachments),
            body_link_occurrences_checked=body_links, canonical_metadata_links_checked=legacy_edges,
            internal_body_link_occurrences_checked=internal_links,
            external_links_preserved=external_links, external_destinations_fetched=False,
            introduced_broken_links=0, source_files_hash_checked=len(before), original_bytes_unchanged=True,
            original_markdown_bodies_and_attachments_preserved=True, immutable_canonical_ids_verified=len(selection),
            rollback=dict(passed=True, file_bytes_and_directory_tree_restored=True, transaction=applied["transaction"]),
            preview_reapplied_transaction=reapplied["transaction"], repeat_apply_idempotent=True,
            metadata_repairs=dict(count=2, source_fields_unchanged=True, evidence="Unique display labels identify the opposite note; explicit path resolution recorded", mapping=str(map_path)),
            duplicate_resolution=duplicate_resolution, preview=str(vault / "04-Archive/Legacy/manual-pilot"),
            manual_plan=str(manual_plan), manual_guide=str(SYSTEM / "Docs/manual-migration.md"),
            production_notes_imported=0, remaining_notes=len(audit["records"]) - len(selection),
            limitations=["Preview preserves original folder layout under Archive; manual canonical filing remains to be done", "Zettlr UI fragment navigation and production bulk migration were not performed", "Source-wide preexisting link problems are listed in source-audit.json; they were not silently repaired"])
    except Exception as exc:
        report.update(passed=False, error=f"{type(exc).__name__}: {exc}")
    report["finished"] = now()
    atomic_write(target_report, json_bytes(report))
    print(json.dumps(report, indent=2, ensure_ascii=True))
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
