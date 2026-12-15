"""Opt-in synthetic integration check using existing local credentials in memory.

Never changes the Hermes install, the real vault, registered roots, services, or credentials.
The only persistent output is a sanitized verification report.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import tempfile

import yaml

from zk import operations, services
from zk.schema import VaultError, now
from zk.storage import atomic_write, json_bytes


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-settings", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    report = dict(checked_at=now(), synthetic_only=True, global_settings_modified=False, checks={})
    previous = {key: os.environ.get(key) for key in ("ZK_CHAT_API_KEY", "ZK_EMBED_API_KEY")}
    try:
        local = json.loads(args.local_settings.read_text(encoding="utf-8"))
        chat = local["organizer"]
        key_file = Path(chat["api_key_file"])
        chat_key = next(line.strip() for line in key_file.read_text().splitlines() if line.strip() and not line.lstrip().startswith("#"))
        embedding_key = (args.local_settings.parent / "embedding-key.txt").read_text().strip()
        os.environ["ZK_CHAT_API_KEY"] = chat_key
        os.environ["ZK_EMBED_API_KEY"] = embedding_key
        with tempfile.TemporaryDirectory(prefix="zk-live-") as directory:
            vault = Path(directory)
            operations.init(vault)
            config_path = vault / "08-System/Config/settings.yaml"
            config = operations.settings(vault)
            config["chat"].update(base_url=chat["url"], model=chat["model"])
            config["embeddings"].update(base_url=local["embedding_url"], model=local["embedding_model"], enabled=True)
            config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
            report["checks"]["endpoints"] = services.doctor(vault, probe=True)
            quote = operations.capture(vault, "quote", "Curiosity fixture", "Curiosity keeps learning alive.", ["curiosity"])
            operations.capture(vault, "quote", "Hydrogen fixture", "Hydrogen production uses electrolysis.", ["science"])
            report["checks"]["classification"] = services.suggest(vault, "# A quotation\n\n> Curiosity keeps learning alive.\n")
            indexed = services.semantic_index(vault)
            report["checks"]["nomic"] = {key: indexed[key] for key in ("chunks", "embedding_requests", "dimensions")}
            second = services.semantic_index(vault)
            report["checks"]["cache_reused"] = second["embedding_requests"] == 0
            results = services.semantic_search(vault, "curiosity and lifelong learning", note_type="quote")
            report["checks"]["retrieval"] = dict(results=len(results), expected_top_hit=bool(results and results[0]["id"] == quote["id"]))
            report["passed"] = bool(report["checks"]["cache_reused"] and report["checks"]["retrieval"]["expected_top_hit"] and indexed["dimensions"])
    except (VaultError, OSError, KeyError, ValueError, StopIteration) as exc:
        # Client errors contain status codes, never headers or key values.
        report.update(passed=False, error=str(exc) if isinstance(exc, VaultError) else type(exc).__name__)
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    target = root / "08-System/Reports/local-services.json"
    atomic_write(target, json_bytes(report))
    print(json.dumps(report, indent=2, ensure_ascii=True))
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
