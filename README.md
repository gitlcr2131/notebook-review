# Hatchet notebook review scripts

Helper scripts, tests and fixtures for the notebook review workflow (Hatchet review worker, Zotero organization checks, Hermes configuration).

All paths, hosts and IDs in this archive are examples. Point them at your own setup before running:

- `C:/example/notebook`: your notebook root (hatchet_review_direct.py, hatchet_review_dispatch.py, hermes_original_text_plugin/__init__.py, configure_hermes_review.py).
- `C:/example/zotero`: your Zotero data folder (verify_zotero_*.py).
- `~/example-vault`: your notes vault (resources/config.yaml, src/scripts/config.py).
- `C:/example/hermes/...`, `C:/example/hatchet-project` and `C:/example/config/hatchet-worker.json`: your Hermes and Hatchet installs.
- `hatchet.example.ts.net`: your Hatchet host.

API keys are never stored here. Provide them through environment variables (for example `GEMINI_API_KEY`, `ZK_CHAT_API_KEY`, `ZK_EMBED_API_KEY`) or a key file outside the repository.