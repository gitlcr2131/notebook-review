"""Complete the local notebook profile configuration, preserving a rollback copy."""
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
backup = profile / 'backups' / ('notebook-complete-' + time.strftime('%Y%m%d-%H%M%S'))
backup.mkdir(parents=True, exist_ok=False)
atomic_write(backup / 'config.yaml', before)
server['tools']['include'] = [tool['name'] for tool in notebook_tools.TOOLS]
# Preserve the pre-install gateway topology. A standalone trial could not resolve
# the existing host-owner conflict; it must not become an unrelated lasting change.
install = json.loads((root / '08-System/Reports/hermes-mcp-install.json').read_text())
baseline = yaml.safe_load((Path(install['backup']) / 'config.yaml').read_bytes())
if 'standalone' in baseline.get('gateway', {}):
    config.setdefault('gateway', {})['standalone'] = baseline['gateway']['standalone']
elif 'gateway' in config:
    config['gateway'].pop('standalone', None)
    if not config['gateway'] and 'gateway' not in baseline:
        del config['gateway']
if path.read_bytes() != before:
    raise RuntimeError('Profile changed while preparing its update')
atomic_write(path, yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode('utf-8'))
soul_path = profile / 'SOUL.md'
soul = soul_path.read_bytes()
atomic_write(backup / 'SOUL.md', soul)
addition = b'\nUse notebook_undo with the internal transaction returned by a completed notebook operation when the user requests undo. Never expose transaction IDs as a user task. Interrupted operations require maintenance; report the limitation, never ask the user to run commands.\nThe user confirmed My Library.json as the shared Zotero export used by Zettlr.\n'
if addition not in soul:
    atomic_write(soul_path, soul + addition)
report = dict(backup=str(backup), profile='zettel', original_gateway_topology_preserved=True,
              notebook_tools=[t['name'] for t in notebook_tools.TOOLS],
              config_before_sha256=hashlib.sha256(before).hexdigest(),
              config_after_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
atomic_write(root / '08-System/Reports/hermes-mcp-final-config.json', json_bytes(report))
print(json.dumps(report, indent=2))
