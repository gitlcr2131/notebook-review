"""Read-only closed-app proof for the five original PDF copies, after seven merges."""
from __future__ import annotations

from collections import defaultdict
import datetime as dt
import json
from pathlib import Path
import sqlite3
import xml.etree.ElementTree as ET

from verify_zotero_duplicate_merge import ROOT, LIVE, database, notes_unchanged, sha


STAGE = ROOT / "08-System/Staging/zotero-source-recovery-20261111"
REPORT = ROOT / "08-System/Reports/zotero-source-recovery-final.json"
STORAGE = LIVE.parent / "storage"


def stable_hash(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("Refusing linked source file: " + str(path))
    before = path.stat()
    digest = sha(path)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("File changed while hashing: " + str(path))
    return dict(bytes=after.st_size, sha256=digest, mtime_ns=after.st_mtime_ns)


def storage_delta(new_keys):
    baseline = json.loads((ROOT / "08-System/Reports/zotero-storage-before-organization-20261111.json").read_text(encoding="utf-8"))["files"]
    current = {}
    for path in STORAGE.rglob("*"):
        if path.is_symlink() or path.is_junction():
            raise ValueError("Refusing storage link: " + str(path))
        if path.is_file():
            current[path.relative_to(STORAGE).as_posix()] = stable_hash(path)
    missing = sorted(set(baseline) - set(current))
    changed = sorted(name for name in set(baseline) & set(current)
                     if any(baseline[name][field] != current[name][field] for field in ("bytes", "sha256")))
    added = {name: current[name] for name in set(current) - set(baseline)}
    unexpected = sorted(name for name in added if name.split("/", 1)[0] not in new_keys)
    directories = {name.split("/", 1)[0] for name in added}
    return dict(passed=not missing and not changed and not unexpected and directories == new_keys,
                original_files=len(baseline), current_files=len(current), missing=missing, changed=changed,
                unexpected_added=unexpected, added=dict(sorted(added.items())),
                allowed_additions="Five new attachment directories; PDF index caches may exist inside them."), current


def original_source_coverage(items, relations, storage_files, plan):
    """Recheck all exported source bytes and their original parent/collection links."""
    audit = json.loads((ROOT / "08-System/Reports/zotero-original-import-source-audit-20261111.json").read_text(encoding="utf-8"))
    original = Path(plan["original_rdf"])
    if sha(original) != plan["original_rdf_sha256"]:
        raise ValueError("Original RDF changed")
    ns = {"rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#", "dc": "http://purl.org/dc/elements/1.1/",
          "dct": "http://purl.org/dc/terms/", "z": "http://www.zotero.org/namespaces/export#"}
    about, resource = "{" + ns["rdf"] + "}about", "{" + ns["rdf"] + "}resource"
    xml = ET.parse(original).getroot()
    collections = {node.get(about): node for node in xml.findall("z:Collection", ns)}
    parents = {child.get(resource): ref for ref, node in collections.items()
               for child in node.findall("dct:hasPart", ns) if child.get(resource) in collections}

    def original_path(ref):
        name = collections[ref].findtext("dc:title", namespaces=ns)
        return original_path(parents[ref]) + "/" + name if ref in parents else name

    inventory = json.loads((ROOT / "08-System/Reports/zotero-organization-inventory.json").read_text(encoding="utf-8"))["zotero"]
    paths = {value: key for key, value in inventory["collection_paths"].items()}
    collection_ids = {row["key"]: row["collectionID"] for row in inventory["collections"]}
    direct_memberships = defaultdict(set)
    for ref, node in collections.items():
        path = original_path(ref)
        key = paths.get(path) or paths["My Library/" + path]
        for child in node.findall("dct:hasPart", ns):
            direct_memberships[child.get(resource)].add(collection_ids[key])

    by_id = {item["itemID"]: item for item in items.values()}
    by_cite = defaultdict(list)
    replacements = defaultdict(set)
    for item in items.values():
        if item["fields"].get("citationKey"):
            by_cite[item["fields"]["citationKey"]].append(item["key"])
    for subject, predicate, value in relations:
        if predicate == "dc:replaces" and value.startswith(("http://zotero.org/", "https://zotero.org/")):
            replacements[value.rsplit("/", 1)[-1]].add(subject)

    def survivor(key):
        seen = set()
        while items[key]["deleted"]:
            if key in seen or len(replacements[key]) != 1:
                raise ValueError("Ambiguous original source parent: " + key)
            seen.add(key)
            key = next(iter(replacements[key]))
        return items[key]["itemID"]

    by_hash = defaultdict(list)
    primary_count = 0
    for item in items.values():
        attachment = item.get("attachment")
        if not attachment or item["deleted"] or (item["parentID"] and by_id[item["parentID"]]["deleted"]):
            continue
        path = attachment["path"]
        if not path.startswith("storage:"):
            continue
        relative = item["key"] + "/" + path.removeprefix("storage:").replace("\\", "/")
        if relative in storage_files:
            primary_count += 1
            by_hash[storage_files[relative]["sha256"]].append(item)
    failures, results = [], []
    for row in audit["results"]:
        path = Path(row.get("resolved_export_file") or original.parent / row["export_path"])
        observed = stable_hash(path)
        source_unchanged = observed["sha256"] == row["sha256"] and observed["bytes"] == row["bytes"]
        matches = by_hash[row["sha256"]]
        expected_parents = set()
        for parent in row["parents"]:
            keys = by_cite[parent["citation_key"]]
            if len(keys) != 1:
                raise ValueError("Original citation key does not resolve uniquely: " + parent["citation_key"])
            expected_parents.add(survivor(keys[0]))
        if expected_parents:
            correct = [item for item in matches if item["parentID"] in expected_parents]
        else:
            memberships = direct_memberships[row["rdf_ref"]]
            correct = [item for item in matches if not item["parentID"] and memberships <= set(item["collections"])]
        passed = source_unchanged and bool(correct)
        result = dict(rdf_ref=row["rdf_ref"], original_sha256=row["sha256"], original_unchanged=source_unchanged,
                      active_matching_attachment_keys=sorted(item["key"] for item in correct), passed=passed)
        results.append(result)
        if not passed:
            failures.append(result)
    return dict(passed=len(results) == 822 and not failures, original_local_sources=len(results),
                active_stored_primary_files=primary_count, covered_with_original_parent_or_standalone_memberships=sum(row["passed"] for row in results),
                failures=failures, results=results, original_rdf_unchanged=sha(original) == plan["original_rdf_sha256"])


def main():
    report = dict(checked_at=dt.datetime.now(dt.timezone.utc).isoformat(), passed=False,
                  mode="closed-app mode=ro/query_only", source_mutations=False)
    try:
        plan_path = STAGE / "plan.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        journal = json.loads((STAGE / "execution.json").read_text(encoding="utf-8"))
        baseline = json.loads((STAGE / "verification-baseline.json").read_text(encoding="utf-8"))
        if journal.get("state") != "native-completed" or journal["plan_sha256"] != sha(plan_path):
            raise ValueError("Native recovery incomplete or reviewed plan changed; do not replay")
        if not baseline["seven_merge_verified"] or sha(Path(baseline["database"])) != baseline["database_sha256"]:
            raise ValueError("Verified post-merge database baseline changed")
        start_hash = sha(LIVE)
        before, after = database(Path(baseline["database"])), database(LIVE)
        old, new = before["items"], after["items"]
        created = {row["rdf_ref"]: row for row in journal["created"]}
        new_keys = {row["key"] for row in created.values()}
        checks = dict(exactly_five_journaled_new_attachment_identities=len(created) == len(new_keys) == 5
                      and set(new) == set(old) | new_keys and not set(old) & new_keys,
                      all_original_item_identities_and_added_dates_unchanged=all(after["identity"].get(key) == value for key, value in before["identity"].items()),
                      original_collection_hierarchy_unchanged=before["collections"] == after["collections"],
                      collection_trash_unchanged=before["deleted_collections"] == after["deleted_collections"],
                      original_annotations_and_relations_unchanged=before["annotations"] == after["annotations"] and set(before["relations"]) == set(after["relations"]),
                      original_membership_order_rows_preserved=before["membership_order_rows"] <= after["membership_order_rows"])
        expected_old = json.loads(json.dumps(old))
        new_ok = True
        for spec in plan["files"]:
            row = created[spec["rdf_ref"]]
            item = new[row["key"]]
            parent_id = spec["parent"]["itemID"] if spec["parent"] else False
            if spec["parent"]:
                expected_old[spec["parent"]["key"]]["children"].append(row["key"])
                expected_old[spec["parent"]["key"]]["children"].sort()
            new_ok &= row["verified"] and row["sha256"] == spec["sha256"] and item["itemID"] == row["itemID"]
            new_ok &= item["typeName"] == "attachment" and item["libraryID"] == 1 and not item["deleted"]
            new_ok &= item["parentID"] == parent_id and item["collections"] == sorted(c["collectionID"] for c in spec["collections"])
            new_ok &= item["fields"].get("title") == spec["title"] and not item["creators"] and not item["tags"] and item["note"] == ""
            new_ok &= item["attachment"]["linkMode"] == 0 and item["attachment"]["contentType"] == "application/pdf"
            copied = Path(row["path"])
            observed = stable_hash(copied)
            relative = copied.relative_to(STORAGE)
            new_ok &= relative.parts[0] == item["key"] and observed["sha256"] == spec["sha256"] and observed["bytes"] == spec["bytes"]
        checks["five_new_pdf_copies_match_originals_and_exact_parents_or_collections"] = bool(new_ok)
        checks["all_original_items_fields_creators_tags_notes_and_source_records_unchanged"] = all(new.get(key) == value for key, value in expected_old.items())
        checks["all_original_raw_attachment_and_note_columns_unchanged"] = all(
            after["raw_children"][table].get(item_id) == row for table, rows in before["raw_children"].items() for item_id, row in rows.items())
        checks["no_original_or_new_record_trashed"] = {key for key, item in old.items() if item["deleted"]} == {key for key, item in new.items() if item["deleted"]}
        by_id = {item["itemID"]: item for item in new.values()}
        bib_count = sum(item["typeName"] not in {"attachment", "note", "annotation"} and not item["deleted"] for item in new.values())
        attachments = sum(item["typeName"] == "attachment" and not item["deleted"] and (not item["parentID"] or not by_id[item["parentID"]]["deleted"]) for item in new.values())
        checks["1157_bibliographic_records_and_846_active_attachments"] = bib_count == 1157 and attachments == 846
        checks["bibliographic_export_byte_identical_to_verified_postmerge_copy"] = sha(ROOT / "My Library.json") == baseline["export_sha256"] == sha(Path(baseline["export"]))
        storage, file_map = storage_delta(new_keys)
        checks["all_1573_original_files_unchanged_only_five_new_storage_directories"] = storage["passed"]
        coverage = original_source_coverage(new, after["relations"], file_map, plan)
        checks["all_822_original_exported_sources_unchanged_active_and_correctly_linked"] = coverage["passed"] and coverage["active_stored_primary_files"] == 822
        notes = notes_unchanged()
        checks["all_1395_original_note_and_yaml_files_unchanged"] = notes["passed"]
        checks["live_database_unchanged_during_read"] = start_hash == sha(LIVE)
        report.update(passed=all(checks.values()), checks=checks, source_connections_closed=True, storage=storage,
                      original_source_verification=coverage, note_file_verification=notes,
                      new_attachment_keys=sorted(new_keys), active_bibliographic=bib_count, active_attachments=attachments,
                      verified_postmerge_baseline=baseline, limits=[notes["limit"], "Original RDF URL-only entries contain no exported local file to hash."])
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, ET.ParseError) as exc:
        report.update(passed=False, error_type=type(exc).__name__, reason=str(exc))
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(dict(passed=report["passed"], report=str(REPORT), checks=report.get("checks"), reason=report.get("reason")), indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
