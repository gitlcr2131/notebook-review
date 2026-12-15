"""Verify one actual Hatchet publication using note hashes and read-only status."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from uuid import UUID


ROOT = Path(__file__).resolve().parents[2]
STAGE = ROOT / "08-System/Staging/hatchet-review-cutover-20261201"
REVIEW_STATE = ROOT / "08-System/Review/state.json"
BASELINE = STAGE / "baseline.json"
RECEIPTS = ROOT / "08-System/Review/hatchet-runs"
sys.path.insert(0, str(ROOT / "08-System/Code/src"))
from zk.storage import atomic_write, json_bytes, notes_dir, safe_path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot():
    review = json.loads(REVIEW_STATE.read_text(encoding="utf-8"))
    target = safe_path(ROOT, review["review"]["path"])
    notes = ROOT / notes_dir(ROOT)
    hashes = {p.relative_to(notes).as_posix(): digest(p)
              for p in notes.rglob("*") if p.is_file() and p != target}
    return {
        "source_hashes": hashes,
        "export_sha256": digest(ROOT / "My Library.json"),
        "review_path": review["review"]["path"],
        "review_hash": digest(target),
        "review_versions": sum(len(v) for v in review.get("completed", {}).values()),
        "published_batches": len(review.get("published", {})),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("baseline", "after"))
    parser.add_argument("run_id", nargs="?")
    args = parser.parse_args()
    if args.action == "baseline":
        STAGE.mkdir(exist_ok=True)
        with BASELINE.open("xb") as output:
            output.write(json_bytes(snapshot()))
        print("Saved a hash-only pre-cutover baseline.")
        return
    run_id = str(UUID(args.run_id))
    receipt = json.loads((RECEIPTS / f"{run_id}.json").read_text(encoding="utf-8"))
    result = receipt["result"]
    previous = json.loads(BASELINE.read_text(encoding="utf-8"))
    current = snapshot()
    review = safe_path(ROOT, current["review_path"]).read_text(encoding="utf-8")
    entries = re.split(r"<!-- hermes-review-batch:([0-9a-f]{32}) -->", review)
    matching = [text for token, text in zip(entries[1::2], entries[2::2])
                if hashlib.sha256(token.encode("utf-8")).hexdigest() in result.get("published_batch_hashes", [])]
    suggestions = sum(len(re.findall(r"^### ", entry, re.M)) for entry in matching)
    checks = {
        "existing_review_destination": previous["review_path"] == current["review_path"],
        "review_note_appended": previous["review_hash"] != current["review_hash"],
        "publication_advanced": current["published_batches"] > previous["published_batches"],
        "correlated_hatchet_receipt": receipt["run_id"] == run_id and result["status"] == "published" and
            result["review_path"] == current["review_path"] and len(matching) == result["batches"] == 1,
        "actual_suggestions_in_review_note": suggestions > 0,
        "suggestions_match_native_receipt": suggestions == result["suggestions"],
        "source_files_and_attachments_preserved": current["source_hashes"] == previous["source_hashes"],
        "zotero_export_preserved": current["export_sha256"] == previous["export_sha256"],
    }
    report = dict(passed=all(checks.values()), checks=checks, hatchet_run_id=run_id,
                  review_path=current["review_path"], suggestions=suggestions,
                  review_versions_added=current["review_versions"]-previous["review_versions"],
                  source_files_verified=len(current["source_hashes"]),
                  receipt_fields=sorted(receipt), retained_note_contents=False)
    atomic_write(STAGE / "content-verification.json", json_bytes(report))
    print(json.dumps(report, indent=2))
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
