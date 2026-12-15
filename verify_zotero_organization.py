"""Read-only final comparison after Zotero closes normally; never repairs the DB."""
from __future__ import annotations

import datetime as dt
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3


ROOT = Path(__file__).resolve().parents[2]
BACKUP = ROOT / "08-System/Backups/zotero-organization-20261111/zotero.sqlite"
CURRENT = Path("C:/example/zotero/zotero.sqlite")
STAGE = ROOT / "08-System/Staging/zotero-organization-20261111"
REPORT = ROOT / "08-System/Reports/zotero-organization-final.json"
RENAMES = {"SBCADRG7": "Zettelkasten", "WJ4JVLI8": "00-Inbox", "GZ9YNTIW": "01-Projects",
           "4BUWGNEA": "02-Areas", "Z5PQYJD2": "03-Resources", "2KTYETGM": "04-Archive"}
MOVES = {"MMJDPUN4": "4BUWGNEA", "5A2JWR5G": "4BUWGNEA", "FAMMUVKP": "GZ9YNTIW",
         "93MU2EYR": "2KTYETGM", "LXPZP9GC": "2KTYETGM"}
SEMANTIC_QUERIES = {
    "item_identity": "SELECT itemID,key,libraryID,itemTypeID,dateAdded FROM items",
    "bibliographic_fields": "SELECT d.itemID,f.fieldName,v.value FROM itemData d JOIN fields f ON f.fieldID=d.fieldID JOIN itemDataValues v ON v.valueID=d.valueID",
    "creators": "SELECT itemID,creatorID,creatorTypeID,orderIndex FROM itemCreators",
    "creator_names": "SELECT creatorID,firstName,lastName,fieldMode FROM creators",
    "tags": "SELECT it.itemID,t.name,it.type FROM itemTags it JOIN tags t ON t.tagID=it.tagID",
    "item_relations": "SELECT * FROM itemRelations",
    "attachments": "SELECT itemID,parentItemID,linkMode,contentType,charsetID,path,storageHash FROM itemAttachments",
    "notes": "SELECT * FROM itemNotes",
    "annotations": "SELECT * FROM itemAnnotations",
    "deleted_items": "SELECT * FROM deletedItems",
    "deleted_collections": "SELECT * FROM deletedCollections",
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def read_database(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        semantic = {name: sorted(conn.execute(sql).fetchall(), key=canonical) for name, sql in SEMANTIC_QUERIES.items()}
        collections = {row[0]: dict(name=row[1], parent=row[2]) for row in conn.execute(
            "SELECT c.key,c.collectionName,p.key FROM collections c LEFT JOIN collections p ON p.collectionID=c.parentCollectionID")}
        memberships = set(conn.execute("SELECT c.key,i.key FROM collectionItems ci JOIN collections c ON c.collectionID=ci.collectionID JOIN items i ON i.itemID=ci.itemID").fetchall())
        membership_rows = set(conn.execute("SELECT collectionID,itemID,orderIndex FROM collectionItems").fetchall())
        item_keys = {row[0]: row[1] for row in conn.execute("SELECT itemID,key FROM items")}
        counts = dict(conn.execute("SELECT t.typeName,COUNT(*) FROM items i JOIN itemTypes t ON t.itemTypeID=i.itemTypeID GROUP BY t.typeName"))
    return dict(semantic=semantic, collections=collections, memberships=memberships, membership_rows=membership_rows, item_keys=item_keys, counts=counts)


def verify_storage():
    baseline_path = ROOT / "08-System/Reports/zotero-storage-before-organization-20261111.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    storage = Path(baseline["root"]).resolve()
    if storage != CURRENT.parent / "storage" or not baseline.get("complete"):
        raise ValueError("A complete storage baseline for the current Zotero data folder is required")
    files, skipped = {}, []
    for directory, directories, names in os.walk(storage, followlinks=False):
        def linked(path):
            return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())
        for name in list(directories):
            if linked(Path(directory) / name):
                skipped.append(str(Path(directory) / name))
                directories.remove(name)
        for name in names:
            path = Path(directory) / name
            if linked(path):
                skipped.append(str(path))
                continue
            before = path.stat()
            hasher = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1_048_576), b""):
                    hasher.update(chunk)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError("An attachment changed while hashing; stop and review before claiming preservation")
            files[path.relative_to(storage).as_posix()] = dict(bytes=after.st_size, sha256=hasher.hexdigest(), mtime_ns=after.st_mtime_ns)
    expected = baseline["files"]
    missing, added = sorted(set(expected) - set(files)), sorted(set(files) - set(expected))
    changed = sorted(path for path in set(expected) & set(files) if any(expected[path][key] != files[path][key] for key in ("bytes", "sha256")))
    return dict(passed=not skipped and not missing and not added and not changed,
        file_count=len(files), total_bytes=sum(value["bytes"] for value in files.values()),
        missing=missing, added=added, changed=changed, skipped=skipped,
        mtimes_changed=sum(expected[path].get("mtime_ns") != files[path]["mtime_ns"] for path in set(expected) & set(files)))


def main():
    report = dict(checked_at=dt.datetime.now(dt.timezone.utc).isoformat(), passed=False,
                  mode="closed-app SQLite mode=ro/query_only comparison", source_modified=False)
    try:
        source_hash = hashlib.sha256(CURRENT.read_bytes()).hexdigest()
        old, new = read_database(BACKUP), read_database(CURRENT)
        plan = json.loads((STAGE / "plan.json").read_text(encoding="utf-8"))
        before = json.loads((STAGE / "before.json").read_text(encoding="utf-8"))
        checks = {name + "_unchanged": old["semantic"][name] == new["semantic"][name] for name in SEMANTIC_QUERIES}
        categories = {}
        for category in plan["expected_counts"]:
            found = [key for key, collection in new["collections"].items()
                     if collection == dict(name=category, parent="Z5PQYJD2")]
            if len(found) != 1:
                raise ValueError("Missing or ambiguous source category: " + category)
            categories[category] = found[0]
        expected_collections = {key: dict(value) for key, value in old["collections"].items()}
        for key, name in RENAMES.items():
            expected_collections[key]["name"] = name
        for key, parent in {**MOVES, "7YXQ7LV7": categories["Other-Sources"], "P476KAXV": categories["Books"]}.items():
            expected_collections[key]["parent"] = parent
        for category, key in categories.items():
            expected_collections[key] = dict(name=category, parent="Z5PQYJD2")
        checks["only_reviewed_collection_changes"] = expected_collections == new["collections"]
        citation_to_native = {citation: native.split(":", 1)[1] for native, citation in before["item_key_to_citation_key"].items()}
        additions = {(categories[category], citation_to_native[citation]) for category, citations in plan["category_reference_keys"].items() for citation in citations}
        checks["all_original_memberships_preserved"] = old["memberships"] <= new["memberships"]
        checks["all_original_membership_order_rows_preserved"] = old["membership_rows"] <= new["membership_rows"]
        checks["only_expected_memberships_added"] = new["memberships"] == old["memberships"] | additions
        actual_counts = {category: sum(collection == key for collection, _ in new["memberships"]) for category, key in categories.items()}
        checks["category_counts_match"] = actual_counts == plan["expected_counts"]
        export = json.loads((ROOT / "My Library.json").read_text(encoding="utf-8-sig"))
        original_export = json.loads((BACKUP.parent / "My Library.json").read_text(encoding="utf-8-sig"))
        pair = lambda item: (str(item.get("id") or ""), str(item.get("citation-key") or ""))
        checks["all_1176_export_reference_keys_preserved"] = len(export) == len(original_export) == 1176 and sorted(map(pair, export)) == sorted(map(pair, original_export))
        after_api = json.loads((STAGE / "after.json").read_text(encoding="utf-8"))
        checks["native_item_key_citation_map_preserved"] = before["item_key_to_citation_key"] == after_api["item_key_to_citation_key"]
        storage = verify_storage()
        checks["all_attachment_bytes_preserved"] = storage["passed"]
        checks["database_unchanged_during_read"] = source_hash == hashlib.sha256(CURRENT.read_bytes()).hexdigest()
        report.update(passed=all(checks.values()), checks=checks, counts_before=old["counts"], counts_after=new["counts"],
                      collections_before=len(old["collections"]), collections_after=len(new["collections"]), actual_category_counts=actual_counts,
                      storage=storage, sqlite_connections_closed=True,
                      semantic_before_hashes={name: digest(value) for name, value in old["semantic"].items()},
                      semantic_after_hashes={name: digest(value) for name, value in new["semantic"].items()},
                      limits=[])
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        report.update(error_type=type(exc).__name__, reason=str(exc), passed=False)
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(dict(passed=report["passed"], report=str(REPORT), checks=report.get("checks"), reason=report.get("reason")), indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
