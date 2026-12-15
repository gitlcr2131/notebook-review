"""Agent-operated live Hermes review pilot; never a user-facing workflow.

seed creates only two explicitly synthetic captures. verify observes the actual
Hermes result and writes its evidence report. cleanup restores the owned review
and ledger using compare-and-swap, then uses the notebook's guarded undo tools.
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
from pathlib import Path
import posixpath
import re
import time
from urllib.parse import unquote

from zk import notebook_tools, registry, review_tools
from zk.schema import VaultError, now
from zk.storage import atomic_write, commit, digest, json_bytes, safe_path

ROOT = Path(__file__).resolve().parents[2]
REPORT = "08-System/Reports/review-live-pilot.json"
EVIDENCE = "08-System/Reports/review-live-pilot-evidence.json"
PILOTS = (
    ("Synthetic watcher pilot — feedback experiments", """SYNTHETIC TEST NOTE — created only to verify the notebook review watcher.

A useful feedback loop begins with a learning question and a prediction before a small experiment. Compare the observed result with that prediction, then choose one adjustment for the next attempt.

Record the prediction before the experiment so that hindsight cannot silently change it. The missing step in this idea is a decision rule for how much contradictory evidence should change the belief. A weekly review could compare experiments, but I have not decided what information that review needs."""),
    ("Synthetic watcher pilot — learning log", """SYNTHETIC TEST NOTE — created only to verify the notebook review watcher.

A learning log records a prediction, the observed result, and the next question after each small experiment. Keeping these entries together should make recurring mistakes and successful adjustments easier to see.

The log needs a recurring review that turns recorded observations into the next experiment. It does not yet specify a review cadence or a rule for deciding which observation warrants a change in belief. Comparing predicted and observed results could connect individual entries to a feedback loop."""),
)


def require(condition, message):
    if not condition:
        raise VaultError(message)


def encode(raw):
    return base64.b64encode(raw).decode("ascii")


def decode(value):
    return base64.b64decode(value, validate=True)


def read_json(root, relative):
    return json.loads(safe_path(root, relative).read_text(encoding="utf-8"))


def save_report(root, report):
    atomic_write(safe_path(root, REPORT), json_bytes(report))


def note_hashes(root):
    return {path: digest(safe_path(root, path).read_bytes()) for path in registry.markdown_paths(root)}


def seed(root=ROOT):
    require(not safe_path(root, REPORT).exists(), "A pilot report already exists; inspect it before starting another pilot")
    state_raw = safe_path(root, review_tools.STATE).read_bytes()
    state = json.loads(state_raw)
    require(not state.get("pending") and not state.get("published") and not state.get("completed") and not state.get("progress"),
            "Pilot requires an initialized, empty review ledger")
    relative = state["review"]["path"]
    require(relative.startswith("05-MOCs/Generated/"), "Unexpected review location")
    review_raw = safe_path(root, relative).read_bytes()
    baseline = note_hashes(root)
    report = dict(version=1, started=now(), phase="seeding", review_path=relative,
                  baseline_note_hashes=baseline, baseline_state=encode(state_raw),
                  baseline_review=encode(review_raw), pilots=[], verifications=[])
    save_report(root, report)
    for title, text in PILOTS:
        result = notebook_tools.call("notebook_capture", dict(type="idea", title=title, text=text, themes=["learning", "feedback"]), root)
        raw = safe_path(root, result["path"]).read_bytes()
        record = dict(id=result["id"], path=result["path"], transaction=result["transaction"], sha256=digest(raw), bytes=len(raw))
        report["pilots"].append(record)
        save_report(root, report)
        settled = time.time() - 180
        os.utime(safe_path(root, result["path"]), (settled, settled))
    expected = dict(baseline, **{p["path"]: p["sha256"] for p in report["pilots"]})
    require(note_hashes(root) == expected, "Unexpected notebook change during pilot seed")
    require(safe_path(root, review_tools.STATE).read_bytes() == state_raw, "Review ledger changed during pilot seed")
    report.update(phase="seeded", seeded=now())
    save_report(root, report)
    return dict(phase="seeded", pilots=report["pilots"], baseline_authored_notes=len(baseline) - 1, report=REPORT)


def owned_state(root, report, *, allow_unpublished=False):
    raw = safe_path(root, review_tools.STATE).read_bytes()
    state = json.loads(raw)
    expected = {p["path"]: p["sha256"] for p in report["pilots"]}
    refs = {"n_" + digest(path.encode())[:20]: checksum for path, checksum in expected.items()}
    baseline = json.loads(decode(report["baseline_state"]))
    require(state.get("review") == baseline.get("review"), "Review ownership changed")
    require(not state.get("pending"), "A review batch is still pending; finish or inspect it before verification/cleanup")
    require(not state.get("progress"), "Pilot notes are only partially reviewed")
    require(set(state.get("completed", {})).issubset(refs), "Unrelated notes entered the review ledger")
    for ref, values in state.get("completed", {}).items():
        require(values == [refs[ref]], "Unexpected reviewed source version")
    packets = {}
    for token, publication in state.get("published", {}).items():
        require(re.fullmatch(r"[0-9a-f]{32}", token), "Invalid published batch token")
        require(publication.get("path") == report["review_path"], "Published review path changed")
        require(publication.get("source_versions") and all(expected.get(path) == checksum for path, checksum in publication["source_versions"].items()),
                "An unrelated source was included in a published batch")
        packet = read_json(root, f"08-System/Review/batches/{token}.json")
        for record in packet["changed"] + packet["related"]:
            require(expected.get(record["path"]) == record["source_hash"], "Batch contains an unrelated source version")
        packets[token] = packet
    if not allow_unpublished:
        require(set(state.get("completed", {})) == set(refs), "Hermes has not reviewed both pilot notes")
        require(packets, "No live review has been published")
    return state, raw, packets


def assert_sources(root, report, *, undone=()):
    expected = dict(report["baseline_note_hashes"])
    expected.pop(report["review_path"])
    for pilot in report["pilots"]:
        if pilot["transaction"] not in undone:
            expected[pilot["path"]] = pilot["sha256"]
    actual = note_hashes(root)
    actual.pop(report["review_path"], None)
    require(actual == expected, "Original or pilot source files changed; cleanup refused")


def unliteral(text):
    return html.unescape(re.sub(r"\\([\\`*_{}\[\]()#!|])", r"\1", text))


def grounded_connections(review, relative, packets, pilots):
    records = {r["path"]: r for packet in packets.values() for r in packet["changed"] + packet["related"]}
    expected = {p["path"] for p in pilots}
    connections = []
    for section in re.split(r"(?m)^### ", review)[1:]:
        if "Kind: connection · Confidence:" not in section:
            continue
        evidence = []
        for match in re.finditer(r"Evidence from \[.*?\]\(([^\n]+)\):\n\n((?:>[^\n]*\n)+)", section):
            target = posixpath.normpath(posixpath.join(posixpath.dirname(relative), unquote(match[1])))
            quote = unliteral("\n".join(line[2:] if line.startswith("> ") else line[1:] for line in match[2].rstrip("\n").splitlines()))
            require(target in records and quote.strip() and quote in records[target]["text"], "Rendered evidence is not an exact packet excerpt")
            evidence.append(dict(path=target, excerpt=quote))
        if {item["path"] for item in evidence} == expected:
            connections.append(dict(title=unliteral(section.splitlines()[0]), evidence=evidence))
    require(connections, "No grounded connection between both pilot notes was found")
    return connections


def verify(root=ROOT):
    report = read_json(root, REPORT)
    require(report["phase"] in {"seeded", "verified"}, "Pilot is not ready for verification")
    assert_sources(root, report)
    state, state_raw, packets = owned_state(root, report)
    review_raw = safe_path(root, report["review_path"]).read_bytes()
    checksum = digest(review_raw)
    connections = grounded_connections(review_raw.decode("utf-8"), report["review_path"], packets, report["pilots"])
    tokens = sorted(packets)
    if report.get("last_verified"):
        require(checksum == report["last_verified"]["review_sha256"], "The unchanged second run changed the review note")
        require(tokens == report["last_verified"]["published_tokens"], "The unchanged second run added a publication")
    validation = registry.scan(root)
    require(not validation["errors"], "Notebook link/schema validation failed: " + str(validation["errors"]))
    observation = dict(at=now(), review_sha256=checksum, published_tokens=tokens, grounded_connections=len(connections),
                       sources_unchanged=True, notebook_valid=True, backlog=state.get("backlog", {}))
    report["verifications"].append(observation)
    report.update(phase="verified", last_verified=observation)
    evidence = dict(observed=observation, review_utf8=review_raw.decode("utf-8"), review_base64=encode(review_raw),
                    state=state, state_base64=encode(state_raw), packets=packets, grounded_connections=connections,
                    pilot_sources=[dict(**p, utf8=safe_path(root, p["path"]).read_text(encoding="utf-8")) for p in report["pilots"]])
    atomic_write(safe_path(root, EVIDENCE), json_bytes(evidence))
    save_report(root, report)
    return dict(phase="verified", **observation, verification_runs=len(report["verifications"]), evidence=EVIDENCE)


def cleanup(root=ROOT):
    report = read_json(root, REPORT)
    require(report["phase"] in {"verified", "restoring", "cleaned"}, "Verify the live review before cleanup")
    if report["phase"] == "cleaned":
        require(note_hashes(root) == report["baseline_note_hashes"], "Notebook changed after completed cleanup")
        require(safe_path(root, review_tools.STATE).read_bytes() == decode(report["baseline_state"]), "Review ledger changed after cleanup")
        return dict(phase="cleaned", unchanged=True)
    require(safe_path(root, EVIDENCE).is_file(), "Full pilot evidence has not been saved")
    baseline_review, baseline_state = decode(report["baseline_review"]), decode(report["baseline_state"])
    undone = report.setdefault("undone", [])
    baseline_present = (safe_path(root, report["review_path"]).read_bytes() == baseline_review
                        and safe_path(root, review_tools.STATE).read_bytes() == baseline_state)
    if baseline_present and not report.get("restoration_transaction"):
        # A process can stop after the durable restoration commit but before the
        # separate evidence report is updated. Exact baseline bytes prove this
        # stage already occurred; never restore from an approximate match.
        report.update(phase="restoring", restoration_transaction="baseline-observed-after-interruption")
        save_report(root, report)
    if baseline_present:
        for pilot in report["pilots"]:
            journal = read_json(root, f"08-System/Transactions/{pilot['transaction']}.json")
            if journal.get("state") == "rolled-back" and pilot["transaction"] not in undone:
                require(journal.get("id") == pilot["transaction"] and journal.get("notebook_tool") == "notebook_capture",
                        "Unexpected capture undo journal")
                require(not safe_path(root, pilot["path"]).exists(), "Rolled-back pilot note was recreated")
                undone.append(pilot["transaction"])
                save_report(root, report)
    assert_sources(root, report, undone=undone)
    if not report.get("restoration_transaction"):
        state, state_raw, packets = owned_state(root, report)
        current = safe_path(root, report["review_path"]).read_bytes()
        require(digest(current) == report["last_verified"]["review_sha256"], "Review was edited after verification; cleanup refused")
        require(sorted(packets) == report["last_verified"]["published_tokens"], "Publications changed after verification")
        guards = {p["path"]: p["sha256"] for p in report["pilots"]}
        guards.update({p: h for p, h in report["baseline_note_hashes"].items() if p != report["review_path"]})
        transaction = commit(root, {report["review_path"]: baseline_review, review_tools.STATE: baseline_state},
                             {report["review_path"]: current, review_tools.STATE: state_raw}, read_guards=guards)
        report.update(phase="restoring", restoration_transaction=transaction)
        save_report(root, report)
    require(safe_path(root, report["review_path"]).read_bytes() == baseline_review, "Restored review was edited during cleanup")
    require(safe_path(root, review_tools.STATE).read_bytes() == baseline_state, "Restored review ledger changed during cleanup")
    for pilot in reversed(report["pilots"]):
        if pilot["transaction"] in undone:
            continue
        require(safe_path(root, review_tools.STATE).read_bytes() == baseline_state, "Watcher ran during cleanup; keep the native job paused")
        require(safe_path(root, report["review_path"]).read_bytes() == baseline_review, "Review changed during cleanup")
        result = notebook_tools.call("notebook_undo", dict(transaction=pilot["transaction"]), root)
        require(result["state"] == "rolled-back" and result["valid"], "Capture undo did not verify cleanly")
        undone.append(pilot["transaction"])
        save_report(root, report)
    require(note_hashes(root) == report["baseline_note_hashes"], "Notebook was not restored to its exact pre-pilot note bytes")
    require(safe_path(root, review_tools.STATE).read_bytes() == baseline_state, "Review ledger did not remain restored")
    report.update(phase="cleaned", cleaned=now(), all_note_bytes_restored=True)
    save_report(root, report)
    return dict(phase="cleaned", captures_undone=len(undone), all_note_bytes_restored=True, evidence=EVIDENCE)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("seed", "verify", "cleanup"))
    args = parser.parse_args()
    print(json.dumps(globals()[args.phase](), indent=2, ensure_ascii=False))
