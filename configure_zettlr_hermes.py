"""Update only the notebook MCP allowlist and its Hermes workflow guidance."""
from pathlib import Path
import hashlib
import json
import time
import yaml
from zk import notebook_tools
from zk.storage import atomic_write, json_bytes

root = Path(__file__).resolve().parents[2]
profile = Path('C:/example/hermes/profile')
path = profile / 'config.yaml'
before = path.read_bytes()
config = yaml.safe_load(before)
server = config['mcp_servers']['notebook']
assert server['command'] == str(root / '08-System/Code/.venv/Scripts/python.exe')
assert server['args'] == ['-m', 'zk.mcp_server', '--mode', 'notebook']
backup = profile / 'backups' / ('zettlr-compatibility-' + time.strftime('%Y%m%d-%H%M%S'))
backup.mkdir(parents=True, exist_ok=False)
atomic_write(backup / 'config.yaml', before)
server['tools']['include'] = [tool['name'] for tool in notebook_tools.TOOLS]
if path.read_bytes() != before:
    raise RuntimeError('Profile changed during preparation')
atomic_write(path, yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode('utf-8'))
soul_path = profile / 'SOUL.md'
soul = soul_path.read_bytes()
atomic_write(backup / 'SOUL.md', soul)
guidance = '''

<!-- zettlr-compatibility:start -->
## Zettlr notebook compatibility
Create finished notes with notebook_capture; the user writes and edits in Zettlr.
Never ask them to fill template variables, citation identifiers, YAML, or IDs.
Preserve the user's YYYYMMDDHHMMSS identities and chronological discovery.
New notebook notes and passages receive collision-checked timestamp IDs internally;
new filenames are exactly YYYYMMDDHHMMSS.md, with titles inside the note.
Preserve existing IDs on reuse and promotion.
Do not replace Zettlr's standard timestamp detection or rename existing notes.
Use zotero_search/get_item to identify the real source. Pass its reference_key
to notebook_capture, or use notebook_cite_source on an existing note/passsage.
Never invent citation keys or claim a library record verifies quoted wording.
Use notebook_set_themes for topic changes. The tools maintain Zettlr tags while
keeping the book's own themes separate from individual passage themes.
Use notebook_add_passage to render the current passage template, preserving exact
quotation and commentary. It generates heading anchors and a local passage index.
Keep cross-file source navigation file-only; use the book's passage index to jump
inside it in Zettlr. Promotion keeps the existing identity and citation.
After writing, read back the result and run notebook_validate. Keep IDs and undo
transaction tokens internal. Original notes and the Zotero export remain unchanged;
legacy migration remains manual and user-selected. No shell work is assigned to the user.
<!-- zettlr-compatibility:end -->
'''.replace('passsage', 'passage').encode('utf-8')
start, end = b'<!-- zettlr-compatibility:start -->', b'<!-- zettlr-compatibility:end -->'
if start in soul:
    left, right = soul.index(start), soul.index(end) + len(end)
    changed = soul[:left] + guidance.strip() + soul[right:]
else:
    changed = soul + guidance
if soul_path.read_bytes() != soul:
    raise RuntimeError('Profile instructions changed during preparation')
atomic_write(soul_path, changed)
report = dict(profile='zettel', backup=str(backup), tools=server['tools']['include'],
              other_config_preserved=True, library_mode='read-only-export',
              config_before_sha256=hashlib.sha256(before).hexdigest(),
              config_after_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
atomic_write(root / '08-System/Reports/hermes-zettlr-configuration.json', json_bytes(report))
print(json.dumps(report, indent=2))
