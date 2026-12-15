"""Maintainer-only, plan-first use of the installed local Better BibTeX API.

The default action reads native state and writes a reviewable local plan/AUX files.
Only an explicit execute action with the reviewed plan hash can create the four
NEW source collections. Existing category targets are always refused: scanAUX
replaces a target's membership. Never updates Zotero's database directly.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import datetime as dt
import hashlib
import itertools
import json
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request


ROOT = Path(__file__).resolve().parents[2]
INVENTORY = ROOT / "08-System/Reports/zotero-organization-inventory.json"
STAGE = ROOT / "08-System/Staging/zotero-organization-20261111"
PLAN = STAGE / "plan.json"
ENDPOINT = "http://127.0.0.1:23119/better-bibtex/json-rpc"
LIBRARY_ID = 1
CATEGORIES = ("Articles", "Books", "Interviews", "Other-Sources")
PARENT = "Zettelkasten/03-Resources"
RENAMED = {"SBCADRG7": "Zettelkasten", "WJ4JVLI8": "00-Inbox",
           "GZ9YNTIW": "01-Projects", "4BUWGNEA": "02-Areas",
           "Z5PQYJD2": "03-Resources", "2KTYETGM": "04-Archive"}
REVIEWED_MOVES = {"MMJDPUN4": "4BUWGNEA", "5A2JWR5G": "4BUWGNEA",
                  "FAMMUVKP": "GZ9YNTIW", "93MU2EYR": "2KTYETGM", "LXPZP9GC": "2KTYETGM"}
READ_METHODS = {"user.groups", "item.collections", "item.citationkey", "item.export"}


class Refusal(ValueError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Refusal("Local API redirects are refused")


def encoded(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def checksum(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


class Client:
    def __init__(self, *, allow_write=False):
        self.allow_write = allow_write
        self.sequence = itertools.count(1)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def rpc(self, method, params):
        if method not in READ_METHODS and not (self.allow_write and method == "collection.scanAUX"):
            raise Refusal("This action has no authority to call a modifying API")
        request_id = next(self.sequence)
        body = dict(jsonrpc="2.0", id=request_id, method=method, params=params)
        request = urllib.request.Request(ENDPOINT, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with self.opener.open(request, timeout=30) as response:
            if response.geturl() != ENDPOINT:
                raise Refusal("Local API target changed")
            raw = response.read(32_000_001)
        if len(raw) > 32_000_000:
            raise Refusal("Local API response exceeded the bound")
        result = json.loads(raw)
        if result.get("id") != request_id or result.get("jsonrpc") != "2.0":
            raise Refusal("Unexpected local API response identity")
        if "error" in result:
            raise Refusal(f"Better BibTeX refused {method} (code {result['error'].get('code')})")
        return result["result"]


def batches(values, size=100):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def collection_state(client):
    libraries = client.rpc("user.groups", dict(includeCollections=True))
    found = [library for library in libraries if library.get("id") == LIBRARY_ID]
    if len(found) != 1 or not isinstance(found[0].get("collections"), list):
        raise Refusal("The complete personal-library collection enumeration is unavailable")
    collections = found[0]["collections"]
    by_key = {collection["key"]: collection for collection in collections}
    if len(by_key) != len(collections):
        raise Refusal("Duplicate native collection keys")
    paths = defaultdict(list)

    def path(key, seen=()):
        if key in seen or key not in by_key:
            raise Refusal("Collection hierarchy contains a cycle or missing parent")
        collection = by_key[key]
        parent = collection.get("parentCollection")
        return (path(parent, (*seen, key)) + "/" if parent else "") + collection["name"]

    for key in by_key:
        paths[path(key)].append(key)
    return dict(collections=collections, by_key=by_key, paths=dict(paths))


def verify_hierarchy(state, *, require_absent=True):
    for key, expected in RENAMED.items():
        if state["by_key"].get(key, {}).get("name") != expected:
            raise Refusal("Complete the reviewed native-UI renames before planning: " + expected)
    if state["paths"].get(PARENT) != ["Z5PQYJD2"]:
        raise Refusal("The source parent is missing, ambiguous, or has changed identity")
    for category in CATEGORIES:
        path = PARENT + "/" + category
        if require_absent and any(existing.casefold() == path.casefold() for existing in state["paths"]):
            raise Refusal("Refusing existing target; scanAUX would replace its membership: " + path)
        for ancestor in ("Zettelkasten", PARENT):
            if sum(len(keys) for path, keys in state["paths"].items() if path.casefold() == ancestor.casefold()) != 1:
                raise Refusal("Target ancestor is ambiguous")


def source_inventory():
    inventory = json.loads(INVENTORY.read_text(encoding="utf-8"))
    groups = inventory["proposal"]["reference_keys_by_category"]
    if set(groups) != set(CATEGORIES):
        raise Refusal("The reviewed category set differs")
    keys = [key for category in CATEGORIES for key in groups[category]]
    if (len(keys) != 1176 or len(set(keys)) != 1176
            or any(not isinstance(key, str) or not key or re.search(r"[\s,{}\\\x00-\x1f\x7f]", key) for key in keys)):
        raise Refusal("Citation keys must remain unique and literal AUX arguments")
    return inventory, {category: sorted(groups[category]) for category in CATEGORIES}, sorted(keys)


def verify_baseline_structure(state, inventory):
    originals = inventory["zotero"]["collections"]
    by_id = {row["collectionID"]: row for row in originals}
    if set(state["by_key"]) != {row["key"] for row in originals}:
        raise Refusal("Collection identities changed beyond the reviewed native-UI work")
    for original in originals:
        key = original["key"]
        live = state["by_key"][key]
        old_parent = by_id[original["parentCollectionID"]]["key"] if original["parentCollectionID"] else None
        allowed_parents = {old_parent, REVIEWED_MOVES.get(key, old_parent)}
        if (live["name"] != RENAMED.get(key, original["collectionName"])
                or (live.get("parentCollection") or None) not in allowed_parents):
            raise Refusal("An existing collection changed outside the reviewed rename/move scope")


def snapshot(client, inventory, keys):
    native_keys = sorted(f"{row['libraryID']}:{row['key']}" for row in inventory["zotero"]["item_keys"])
    key_map = {}
    for batch in batches(native_keys):
        key_map.update(client.rpc("item.citationkey", dict(item_keys=batch)))
    if set(key_map) != set(native_keys) or set(key_map.values()) != set(keys) or len(set(key_map.values())) != len(keys):
        raise Refusal("Native item-key/citation-key coverage differs from the baseline")
    memberships, metadata = {}, []
    for batch in batches(keys):
        membership = client.rpc("item.collections", dict(citekeys=batch, includeParents=False))
        if set(membership) != set(batch):
            raise Refusal("Native collection membership lookup omitted or duplicated a citation key")
        memberships.update({key: sorted(collection["key"] for collection in value) for key, value in membership.items()})
        output = client.rpc("item.export", dict(citekeys=batch, translator="Better CSL JSON", libraryID=LIBRARY_ID))
        records = json.loads(output) if isinstance(output, str) else output
        if not isinstance(records, list) or len(records) != len(batch):
            raise Refusal("Native metadata export did not return the requested complete batch")
        if {str(record.get("id") or record.get("citation-key")) for record in records} != set(batch):
            raise Refusal("Native metadata export citation keys differ")
        metadata.extend(records)
    metadata.sort(key=lambda item: str(item.get("id") or item.get("citation-key")))
    return dict(item_key_to_citation_key=key_map, memberships=memberships, metadata=metadata)


def create_plan(client):
    if PLAN.exists():
        raise Refusal("A saved plan exists; preserve it for review rather than overwrite it")
    inventory, groups, keys = source_inventory()
    state = collection_state(client)
    verify_hierarchy(state)
    verify_baseline_structure(state, inventory)
    before = snapshot(client, inventory, keys)
    # A second enumeration catches category creation or renaming during the reads.
    fresh = collection_state(client)
    verify_hierarchy(fresh)
    if checksum(fresh["collections"]) != checksum(state["collections"]):
        raise Refusal("Collection structure changed while planning")
    STAGE.mkdir(parents=True, exist_ok=True)
    (STAGE / "before.json").write_bytes(encoded(before))
    aux = {}
    for category in CATEGORIES:
        path = STAGE / (category + ".aux")
        path.write_text("".join("\\citation{" + key + "}\n" for key in groups[category]), encoding="utf-8")
        aux[category] = dict(aux_path=str(path.resolve()), sha256=file_hash(path), items=len(groups[category]))
    plan = dict(created_at=utc_now(), local_api=ENDPOINT, source_parent=PARENT,
        categories={category: dict(collection_path="//" + PARENT + "/" + category, **aux[category]) for category in CATEGORIES},
        inventory_sha256=file_hash(INVENTORY), before_sha256=file_hash(STAGE / "before.json"),
        before_metadata_sha256=checksum(before["metadata"]), before_key_map_sha256=checksum(before["item_key_to_citation_key"]),
        collection_state=state["collections"], category_reference_keys=groups,
        expected_counts={category: len(groups[category]) for category in CATEGORIES},
        overwrite_existing_targets=False, allowed_mutation="Create four new source-category collections and add existing bibliographic items only",
        concurrent_collection_edits_allowed=False,
        native_api_limit="scanAUX has no atomic create-only option. Existing targets are checked immediately before each call; the user must not concurrently create or edit these collections.",
        aux_parser_verification="Installed Better BibTeX AUX parser captures citation arguments then trims/splits only on commas. Colons, semicolons, dollar signs and URL-like keys remain literal. All1176keys passed conservative whitespace/comma/brace/backslash/control-character checks.",
        needs_final_sqlite_validation="Attachment/note parent relationships and all original collectionItems rows require the parent's closed-app read-only comparison to the saved DB backup.")
    PLAN.write_bytes(encoded(plan))
    return dict(action="plan", modifying_api_calls=0, plan=str(PLAN), approved_plan_sha256=file_hash(PLAN), expected_counts=plan["expected_counts"])


def execute_plan(client, approved_hash):
    if not approved_hash or file_hash(PLAN) != approved_hash:
        raise Refusal("Execute requires the exact hash of the reviewed saved plan")
    plan = json.loads(PLAN.read_text(encoding="utf-8"))
    if (STAGE / "execution.json").exists():
        raise Refusal("An execution record exists; inspect its outcome and never replay scanAUX blindly")
    inventory, groups, keys = source_inventory()
    if file_hash(INVENTORY) != plan["inventory_sha256"] or groups != plan["category_reference_keys"]:
        raise Refusal("The reviewed inventory or category assignments changed")
    if file_hash(STAGE / "before.json") != plan["before_sha256"]:
        raise Refusal("The saved before snapshot changed")
    state = collection_state(client)
    verify_hierarchy(state)
    if checksum(state["collections"]) != checksum(plan["collection_state"]):
        raise Refusal("Collections changed after the reviewed plan")
    current = snapshot(client, inventory, keys)
    before = json.loads((STAGE / "before.json").read_text(encoding="utf-8"))
    if current != before:
        raise Refusal("Metadata, citation keys, or memberships changed after the reviewed plan")
    for category, spec in plan["categories"].items():
        expected_path = STAGE / (category + ".aux")
        if (spec["collection_path"] != "//" + PARENT + "/" + category
                or Path(spec["aux_path"]) != expected_path.resolve() or file_hash(expected_path) != spec["sha256"]):
            raise Refusal("A prepared AUX file changed")
    execution = dict(started_at=utc_now(), approved_plan_sha256=approved_hash, completed=[], passed=False)
    record = STAGE / "execution.json"
    # A durable, exclusive marker prevents two helpers passing the read preflight together.
    with record.open("xb") as stream:
        stream.write(encoded(execution))
    try:
        for category in CATEGORIES:
            live = collection_state(client)
            verify_hierarchy(live, require_absent=False)
            if any(path.casefold() == (PARENT + "/" + category).casefold() for path in live["paths"]):
                raise Refusal("A target already exists; refusing membership replacement")
            spec = plan["categories"][category]
            result = client.rpc("collection.scanAUX", dict(collection=spec["collection_path"], aux=spec["aux_path"]))
            execution["completed"].append(dict(category=category, result=result))
            record.write_bytes(encoded(execution))
        final_state = collection_state(client)
        after = snapshot(client, inventory, keys)
        (STAGE / "after.json").write_bytes(encoded(after))
        new_keys = {category: final_state["paths"].get(PARENT + "/" + category, []) for category in CATEGORIES}
        if any(len(value) != 1 for value in new_keys.values()):
            raise Refusal("A resulting category path is missing or ambiguous")
        original_collections = {collection["key"]: collection for collection in plan["collection_state"]}
        added_keys = {value[0] for value in new_keys.values()}
        exact_additions = (len(added_keys) == 4 and set(final_state["by_key"]) == set(original_collections) | added_keys
                           and not set(original_collections) & added_keys)
        structure_preserved = all(key in final_state["by_key"] and all(
            final_state["by_key"][key].get(field) == collection.get(field) for field in ("name", "parentCollection"))
            for key, collection in original_collections.items())
        expected_category = {key: category for category in CATEGORIES for key in groups[category]}
        membership_ok = all(set(after["memberships"][key]) == set(before["memberships"][key]) | {new_keys[expected_category[key]][0]} for key in keys)
        counts = {category: sum(new_keys[category][0] in membership for membership in after["memberships"].values()) for category in CATEGORIES}
        execution.update(finished_at=utc_now(), passed=membership_ok and exact_additions and structure_preserved and current["metadata"] == after["metadata"]
            and current["item_key_to_citation_key"] == after["item_key_to_citation_key"] and counts == plan["expected_counts"],
            metadata_unchanged=current["metadata"] == after["metadata"], item_and_citation_keys_unchanged=current["item_key_to_citation_key"] == after["item_key_to_citation_key"],
            all_previous_bibliographic_memberships_preserved=membership_ok, actual_counts=counts,
            existing_collection_structure_preserved=structure_preserved, exactly_four_new_collections=exact_additions)
        if not execution["passed"]:
            raise Refusal("Native readback did not satisfy the reviewed plan; inspect execution and preserve the backup")
    except Exception as exc:
        execution.update(finished_at=utc_now(), error_type=type(exc).__name__, error=str(exc), passed=False)
        raise
    finally:
        record.write_bytes(encoded(execution))
    return execution


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=("plan", "execute"), default="plan")
    parser.add_argument("--approved-plan-sha256")
    args = parser.parse_args()
    if args.action == "plan" and args.approved_plan_sha256:
        parser.error("Approval hash is only valid for execute")
    try:
        result = create_plan(Client()) if args.action == "plan" else execute_plan(Client(allow_write=True), args.approved_plan_sha256)
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    except (Refusal, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps(dict(passed=False, action=args.action, error_type=type(exc).__name__, reason=str(exc))))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
