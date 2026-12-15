"""Review one batch of changed notes, started by the Hatchet worker every 30 minutes.

Replaces hatchet_review_dispatch.py, which ran each review through the Hermes job d51b49a6f5f5
(2026-12-12). zk.review_tools still decides what is ready, builds the packet, checks the evidence
and is the only writer; it writes one generated note and never a source note. Only the model call
is new: one request to local inference (data class "personal", which the routing policy allows only
on this machine). The model has no tools, it only returns JSON.

Nothing is recorded as reviewed until publish succeeds, so a run that is stopped or fails leaves its
batch waiting for the next run. Prints one JSON line holding status and counts, never note text.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import time
from uuid import UUID

ROOT = Path(r"C:/example/notebook")
ROUTING = Path(r"C:/example/hatchet-project")
TARGET = "example-provider/qwen3.6-35b-a3b"
PROMPT = "08-System/Config/review-prompt-direct.txt"
RECEIPTS = "08-System/Review/hatchet-runs"
JOB_ID = "d51b49a6f5f5"  # kept in receipts so the old dispatcher can still read them after a rollback
MAX_TOKENS = 8192        # the front's own limit, thinking included
RETRY_WITHIN = 10 * 60   # no second model call later than this: the worker stops the run at 23 minutes
HIDDEN = {"path", "source_hash", "original_id"}  # not needed by the model

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from zk import review_tools as review  # noqa: E402
from zk.notebook_tools import _check  # noqa: E402
from zk.storage import atomic_write, json_bytes, safe_path  # noqa: E402


class BadReply(ValueError):
    """The model's reply can't be used. The message is for the model's retry, never for Hatchet."""


def ask(messages):
    sys.path.insert(0, str(ROUTING))
    import aperture_routing
    target, answer, _ = aperture_routing.complete("reasoning", "personal", messages, targets=[TARGET],
                                                  estate="personal", timeout=1200, max_tokens=MAX_TOKENS)
    if target != TARGET:
        raise RuntimeError("unexpected_model_target")
    return answer["choices"][0]["message"].get("content") or ""


def for_model(packet):
    strip = lambda record: {k: v for k, v in record.items() if k not in HIDDEN}
    return json.dumps(dict(changed=[strip(r) for r in packet["changed"]],
                           related=[strip(r) for r in packet["related"]]), ensure_ascii=False)


def read_reply(text):
    text = text.rpartition("</think>")[2]
    try:
        value = json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
    except ValueError:
        raise BadReply("The reply was not one JSON object.") from None
    if not isinstance(value, dict) or not isinstance(value.get("suggestions"), list):
        raise BadReply('The reply needs a "suggestions" list.')
    return value["suggestions"]


def sort_findings(packet, suggestions):
    """(usable, problems): each suggestion is checked alone with publish's own schema and evidence rules."""
    schema = next(t for t in review.TOOLS if t["name"] == "notebook_review_publish")["inputSchema"]
    usable, problems = [], []
    for number, item in enumerate(suggestions[:10], 1):
        try:
            _check(dict(batch_token=packet["batch_token"], suggestions=[item]), schema)
            review._validate_findings(packet, [item])
            usable.append(item)
        except (ValueError, KeyError, TypeError) as exc:  # VaultError is a ValueError
            problems.append(f"Suggestion {number}: {exc}")
    return usable, problems


def findings(root, packet, ask, clock=time.monotonic):
    """Suggestions that pass every check, and how many were dropped. One retry, as the old prompt asked."""
    started = clock()
    messages = [dict(role="system", content=(root / PROMPT).read_text(encoding="utf-8").strip()),
                dict(role="user", content=for_model(packet))]
    usable, problems, calls = [], [], 0
    for attempt in range(2):
        reply = ask(messages)
        calls += 1
        try:
            found, problems = sort_findings(packet, read_reply(reply))
            if not problems:
                return found, 0, calls
            usable = max(usable, found, key=len)
        except BadReply as exc:
            problems = [str(exc)]
        if attempt or clock() - started > RETRY_WITHIN:
            break
        messages += [dict(role="assistant", content=reply.rpartition("</think>")[2].strip()),
                     dict(role="user", content="Not accepted:\n" + "\n".join(problems) +
                          "\nReply again with the full JSON object. Check each excerpt against the packet, use "
                          "shorter exact phrases, and leave out any suggestion you cannot support.")]
    if not usable:
        # Never record a batch as "nothing to suggest" because the model's answer was unusable.
        raise RuntimeError("no_usable_reply")
    return usable, len(problems), calls


def run(root, run_id, ask=ask):
    run_id = str(UUID(run_id))
    receipt = safe_path(root, f"{RECEIPTS}/{run_id}.json")
    if receipt.exists():
        return {**json.loads(receipt.read_text(encoding="utf-8"))["result"], "reused_receipt": True}

    def result(status, **extra):
        return dict(status=status, run_id=run_id, checked_at=datetime.now(timezone.utc).isoformat(), **extra)

    gate = review.probe(root)
    if not gate["should_run"]:
        status = {"blocked": "failed", "settling": "settling"}.get(gate["reason"], "no_changes")
        return result(status, reason=gate["reason"], model_requests=0)
    packet = review.call("notebook_review_prepare", {}, root)
    if not packet["pending"]:
        return result("no_changes", reason="nothing_settled", model_requests=0)
    token, calls = packet["batch_token"], 0
    try:
        suggestions, dropped, calls = findings(root, packet, ask)
        saved = review.call("notebook_review_publish", dict(batch_token=token, suggestions=suggestions), root)
        outcome = result("published", suggestions=len(suggestions), dropped=dropped, batches=1, model_requests=calls,
                         review_path=saved["path"], complete_files=saved.get("complete_files"),
                         published_batch_hashes=[hashlib.sha256(token.encode()).hexdigest()])
    except Exception as exc:
        if not review._fresh(root, packet):
            outcome = result("settling", reason="note_changed_during_review", model_requests=calls)
        else:
            code = str(exc) if isinstance(exc, RuntimeError) and str(exc).replace("_", "").isalnum() else type(exc).__name__
            outcome = result("failed", reason=code)
    atomic_write(receipt, json_bytes(dict(run_id=run_id, job_id=JOB_ID, state=outcome["status"],
                                          runner="direct", result=outcome)))
    return outcome


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    try:
        outcome = run(ROOT.resolve(), args.run_id)
    except Exception as exc:
        outcome = dict(status="failed", reason=type(exc).__name__)
    # The note's path stays in the local receipt; Hatchet gets status and counts only.
    print(json.dumps({k: v for k, v in outcome.items() if k != "review_path"}, sort_keys=True))


if __name__ == "__main__":
    main()
