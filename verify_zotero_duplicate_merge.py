"""Independent read-only verification after the reviewed duplicate merge and app close."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from verify_zotero_organization import verify_storage


ROOT = Path(__file__).resolve().parents[2]
STAGE = ROOT / "08-System/Staging/zotero-merge-20261111"
LIVE = Path("C:/example/zotero/zotero.sqlite")
REPORT = ROOT / "08-System/Reports/zotero-duplicate-merge-final.json"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def metadata_equal(field, actual, expected):
    """Zotero hyphenates ISBN values when saving; no other field is normalized."""
    if field == "ISBN":
        return re.sub(r"[-\s]", "", str(actual)).upper() == re.sub(r"[-\s]", "", str(expected)).upper()
    return actual == expected


def database(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        deleted = {row[0] for row in conn.execute("SELECT itemID FROM deletedItems")}
        items = {row["itemID"]: dict(itemID=row["itemID"], key=row["key"], libraryID=row["libraryID"],
            typeName=row["typeName"], deleted=row["itemID"] in deleted, fields={}, creators=[], collections=[], tags=[],
            parentID=False, children=[]) for row in conn.execute("SELECT i.*,t.typeName FROM items i JOIN itemTypes t ON t.itemTypeID=i.itemTypeID")}
        identity = {row["key"]: (row["itemID"], row["libraryID"], row["dateAdded"]) for row in conn.execute("SELECT * FROM items")}
        for row in conn.execute("SELECT d.itemID,f.fieldName,v.value FROM itemData d JOIN fields f ON f.fieldID=d.fieldID JOIN itemDataValues v ON v.valueID=d.valueID"):
            if items[row["itemID"]]["typeName"] != "note":
                items[row["itemID"]]["fields"][row["fieldName"]] = row["value"]
        for row in conn.execute("SELECT ic.itemID,t.creatorType,c.firstName,c.lastName,c.fieldMode FROM itemCreators ic JOIN creators c ON c.creatorID=ic.creatorID JOIN creatorTypes t ON t.creatorTypeID=ic.creatorTypeID ORDER BY ic.itemID,ic.orderIndex"):
            items[row["itemID"]]["creators"].append({key: row[key] for key in ("creatorType", "firstName", "lastName", "fieldMode")})
        for row in conn.execute("SELECT it.itemID,t.name,it.type FROM itemTags it JOIN tags t ON t.tagID=it.tagID ORDER BY t.name,it.type"):
            items[row["itemID"]]["tags"].append(dict(tag=row["name"], type=row["type"]))
        for row in conn.execute("SELECT * FROM collectionItems"):
            items[row["itemID"]]["collections"].append(row["collectionID"])
        for item in items.values():
            item["collections"].sort()
        for row in conn.execute("SELECT * FROM itemAttachments"):
            item = items[row["itemID"]]
            item["parentID"] = row["parentItemID"] or False
            item["attachment"] = dict(linkMode=row["linkMode"], contentType=row["contentType"] or "", path=row["path"] or "")
            item["note"] = ""
        for row in conn.execute("SELECT * FROM itemNotes"):
            item = items[row["itemID"]]
            if item["typeName"] == "note":
                item["parentID"] = row["parentItemID"] or False
            item["note"] = row["note"]
        for item in items.values():
            if item["parentID"]:
                items[item["parentID"]]["children"].append(item["key"])
        for item in items.values():
            item["children"].sort()
        collections = [tuple(row) for row in conn.execute("SELECT collectionID,key,collectionName,parentCollectionID,libraryID FROM collections ORDER BY collectionID")]
        deleted_collections = [tuple(row) for row in conn.execute("SELECT * FROM deletedCollections ORDER BY collectionID")]
        annotations = [tuple(row) for row in conn.execute("SELECT * FROM itemAnnotations ORDER BY itemID")]
        raw_children = {table: {row["itemID"]: {key: row[key] for key in row.keys() if key != "parentItemID"}
            for row in conn.execute("SELECT * FROM " + table)} for table in ("itemAttachments", "itemNotes")}
        relations = [tuple(row) for row in conn.execute("SELECT i.key,p.predicate,r.object FROM itemRelations r JOIN items i ON i.itemID=r.itemID JOIN relationPredicates p ON p.predicateID=r.predicateID")]
        order_rows = set(tuple(row) for row in conn.execute("SELECT collectionID,itemID,orderIndex FROM collectionItems"))
    return dict(items={item["key"]: item for item in items.values()}, identity=identity, collections=collections, deleted_collections=deleted_collections,
                annotations=annotations, raw_children=raw_children, relations=relations, membership_order_rows=order_rows)


def notes_unchanged():
    baseline = json.loads((ROOT / "08-System/Reports/zotero-merge-note-citation-scan.json").read_text(encoding="utf-8"))
    expected = baseline["file_sha256"]
    reference = ROOT.parent / "reference"
    roots = [reference] + [folder for folder in ROOT.iterdir() if folder.is_dir() and folder.name[:2] in {f"{n:02}" for n in range(8)}]
    current = {str(path.resolve()) for folder in roots for path in folder.rglob("*") if path.is_file() and path.suffix.lower() in {".md", ".yaml", ".yml"}}
    missing, added = sorted(set(expected) - current), sorted(current - set(expected))
    changed = [name for name, digest in expected.items() if Path(name).is_file() and sha(Path(name)) != digest]
    return dict(passed=not missing and not added and not changed, files=len(expected), missing=missing, added=added, changed=changed,
                scope=baseline["scope"], limit="Word, LaTeX and locations outside the original scan were not searched or modified.")


def main():
    report = dict(checked_at=dt.datetime.now(dt.timezone.utc).isoformat(), passed=False, mode="closed-app mode=ro/query_only", source_mutations=False)
    try:
        plan = json.loads((STAGE / "plan.json").read_text(encoding="utf-8"))
        journal = json.loads((STAGE / "execution.json").read_text(encoding="utf-8"))
        if journal.get("state") != "native-completed":
            raise ValueError("Native operation is incomplete; inspect its journal without replaying")
        if journal["plan_sha256"] != sha(STAGE / "plan.json") or sha(Path(plan["backup_path"])) != plan["backup_sha256"]:
            raise ValueError("Reviewed plan or pre-merge backup changed")
        start_hash = sha(LIVE)
        before, after = database(Path(plan["backup_path"])), database(LIVE)
        old, new = before["items"], after["items"]
        old_key_by_id = {item["itemID"]: key for key, item in old.items()}
        new_by_id = {item["itemID"]: item for item in new.values()}
        groups = plan["groups"]
        canonical = {loser: group["keeper"] for group in groups for loser in group["losers"]}
        keepers = {group["keeper"] for group in groups} | {edit["key"] for edit in plan["metadata_only"]}
        restored = {row["key"] for row in plan["restorations"]}
        edited = keepers | set(canonical)
        expected_identity = dict(before["identity"])
        for group in groups:
            key = group["keeper"]
            identity = expected_identity[key]
            earliest = min(before["identity"][member][2] for member in [key, *group["losers"]])
            expected_identity[key] = (*identity[:2], earliest)
        checks = dict(all_native_item_identities_and_approved_earliest_dates_preserved=expected_identity == after["identity"],
            all_collections_and_hierarchy_unchanged=before["collections"] == after["collections"],
            no_collection_trash_changes=before["deleted_collections"] == after["deleted_collections"],
            annotations_unchanged=before["annotations"] == after["annotations"])
        old_deleted = {key for key, item in old.items() if item["deleted"]}
        new_deleted = {key for key, item in new.items() if item["deleted"]}
        checks["exact_trash_transition_only_seven_losers_and_nine_restores"] = new_deleted == (old_deleted | set(canonical)) - restored
        checks["all_841_attachment_records_active"] = sum(item["typeName"] == "attachment" and not item["deleted"] and (not item["parentID"] or not new_by_id[item["parentID"]]["deleted"]) for item in new.values()) == plan["expected_active_attachments_after"]
        checks["active_bibliographic_count_1157"] = sum(item["typeName"] not in {"attachment", "note", "annotation"} and not item["deleted"] for item in new.values()) == plan["active_bibliographic_after"]
        checks["all_child_sources_match_reviewed_restoration_and_reparenting"] = all(new.get(key) == expected for key, expected in plan["expected_children_after"].items())
        children = {key for key, item in old.items() if item["typeName"] in {"attachment", "note"}}
        expected_children = dict(plan["expected_children_after"])
        checks["all_other_attachment_and_note_records_unchanged"] = all(new.get(key) == old[key] for key in children - set(expected_children))
        checks["all_raw_attachment_and_note_columns_except_approved_parent_links_unchanged"] = before["raw_children"] == after["raw_children"]
        checks["all_record_fields_outside_planned_edits_preserved"] = all(new[key]["fields"] == item["fields"] and new[key]["creators"] == item["creators"] for key, item in old.items() if key not in edited)
        checks["independent_sqlite_matches_full_native_after_snapshots"] = all(new.get(key) == value for key, value in journal["after"].items())
        managed = {row["collectionID"] for row in plan["categories"]}
        memberships_ok, metadata_ok, aliases_ok, tag_union_ok = True, True, True, True
        for edit in [*groups, *plan["metadata_only"]]:
            key = edit.get("keeper") or edit["key"]
            members = set(old[key]["collections"])
            tags = {tag["tag"] for tag in old[key]["tags"]}
            for loser in edit.get("losers", []):
                members.update(old[loser]["collections"])
                tags.update(tag["tag"] for tag in old[loser]["tags"])
            target_id = next(row["collectionID"] for row in plan["categories"] if row["key"] == edit["category_key"])
            memberships_ok &= set(new[key]["collections"]) == (members - managed) | {target_id}
            tag_union_ok &= tags <= {tag["tag"] for tag in new[key]["tags"]}
            metadata_ok &= new[key]["typeName"] == edit["type"] and new[key]["fields"].get("citationKey") == edit["canonical_key"]
            native = journal["native_after_json"][key]
            metadata_ok &= all(metadata_equal(field, native.get(field, ""), value) for field, value in edit.get("fields", {}).items())
            if edit.get("creators"):
                metadata_ok &= new[key]["creators"] == edit["creators"]
            aliases_ok &= all(alias in new[key]["fields"].get("extra", "") for alias in edit.get("aliases", []))
        checks.update(all_legacy_memberships_unioned_and_only_managed_categories_reconciled=bool(memberships_ok),
            corrected_types_metadata_and_canonical_citation_keys_match_plan=bool(metadata_ok),
            all_retired_citation_keys_retained_as_aliases=bool(aliases_ok),all_original_tags_retained_on_survivors=bool(tag_union_ok))
        unaffected = set(old) - edited
        checks["unaffected_collection_memberships_unchanged"] = all(new[key]["collections"] == old[key]["collections"] for key in unaffected)
        checks["all_untouched_membership_order_rows_preserved"] = {row for row in before["membership_order_rows"] if old_key_by_id[row[1]] not in edited} <= after["membership_order_rows"]
        checks["native_merge_replacement_links_exist"] = all(any(subject == keeper and predicate == "dc:replaces" and value.endswith("/" + loser) for subject, predicate, value in after["relations"]) for loser, keeper in canonical.items())
        def normalized_relation(relation):
            subject, predicate, value = relation
            tail = value.rsplit("/", 1)[-1]
            if value.startswith(("http://zotero.org/", "https://zotero.org/")) and tail in canonical:
                value = value.rsplit("/", 1)[0] + "/" + canonical[tail]
            return canonical.get(subject, subject), predicate, value
        # Native undelete removes old merge markers pointing at the restored item.
        # Installed Zotero item.js, lines 1997-2024, explicitly implements this.
        restored_relation_removals = {row for row in before["relations"] if row[1] == "dc:replaces"
            and row[2].startswith(("http://zotero.org/", "https://zotero.org/"))
            and row[2].rsplit("/", 1)[-1] in restored}
        old_relations = {normalized_relation(row) for row in before["relations"] if row not in restored_relation_removals}
        new_relations = {normalized_relation(row) for row in after["relations"]}
        def approved_added_relation(row):
            subject, predicate, value = row
            return predicate == "dc:replaces" and canonical.get(value.rsplit("/", 1)[-1]) == subject
        checks["all_relation_changes_limited_to_native_approved_merge_and_restore_operations"] = old_relations <= new_relations and all(
            normalized_relation(row) in old_relations or approved_added_relation(row) for row in after["relations"])
        checks["nine_restored_sources_no_longer_marked_as_replaced"] = len(restored_relation_removals) == len(restored) and not restored_relation_removals.intersection(after["relations"])
        export = json.loads((ROOT / "My Library.json").read_text(encoding="utf-8-sig"))
        expected_refs = {item["fields"].get("citationKey") for item in old.values() if item["typeName"] not in {"attachment", "note", "annotation"} and not item["deleted"]}
        expected_refs -= set(plan["retired_to_canonical"])
        export_refs = [str(item.get("id") or "") for item in export]
        checks["refreshed_export_has_1157_unique_expected_canonical_records"] = len(export_refs) == len(set(export_refs)) == plan["active_bibliographic_after"] and set(export_refs) == expected_refs
        notes = notes_unchanged()
        storage = verify_storage()
        checks["all_1395_original_note_and_yaml_files_unchanged"] = notes["passed"]
        checks["all_1573_source_files_byte_identical"] = storage["passed"]
        checks["database_unchanged_during_read"] = start_hash == sha(LIVE)
        report.update(passed=all(checks.values()), checks=checks, note_file_verification=notes, storage=storage,
            native_restore_relation_behavior=dict(removed_replacement_links=len(restored_relation_removals),
                evidence="Installed Zotero app/omni.ja chrome/content/zotero/xpcom/data/item.js lines 1997-2024: undeleting removes dc:replaces links to that item."),
            source_connections_closed=True, active_bibliographic_after=plan["active_bibliographic_after"], active_attachments_after=plan["expected_active_attachments_after"],
            merged_pairs=len(groups), restored_source_records=len(restored), separate_edition_corrections=len(plan["metadata_only"]),
            limits=["Retired citation keys are preserved in Zotero Extra/tex.ids and the mapping; CSL JSON exposes canonical records only.", notes["limit"]])
    except (OSError, ValueError, KeyError, TypeError, StopIteration, sqlite3.Error) as exc:
        report.update(passed=False, error_type=type(exc).__name__, reason=str(exc))
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(dict(passed=report["passed"], report=str(REPORT), checks=report.get("checks"), reason=report.get("reason")), indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
