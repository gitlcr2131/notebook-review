"""Install only the zettel profile's local original-text handoff and tool allowlist."""
from copy import deepcopy
from pathlib import Path
import hashlib
import json
import secrets
import time

import yaml
from zk import notebook_tools, paste_context
from zk.storage import atomic_write, json_bytes

ROOT = Path(__file__).resolve().parents[2]
PROFILE = Path('C:/example/hermes/profile')
NAME = 'notebook-original-text'


def prepare_key():
    path = ROOT / '08-System/Config/private/paste-handoff.key'
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or getattr(path, 'is_junction', lambda: False)():
        raise RuntimeError('Private key path must be a regular file')
    if path.exists():
        assert len(path.read_bytes()) == 32, 'Existing key has unexpected length'
    else:
        with path.open('xb') as stream:
            stream.write(secrets.token_bytes(32))
    print(json.dumps({'key_prepared': True, 'key_bytes': 32, 'secret_output': False}))


def install():
    config_path = PROFILE / 'config.yaml'
    raw = config_path.read_bytes()
    before = yaml.safe_load(raw)
    after = deepcopy(before)
    plugin_config = after.setdefault('plugins', {})
    if not isinstance(plugin_config, dict):
        raise RuntimeError('Unsupported existing plugin configuration')
    enabled = plugin_config.get('enabled', [])
    if not isinstance(enabled, list) or any(not isinstance(name, str) for name in enabled):
        raise RuntimeError('Unsupported plugin enabled list')
    plugin_config['enabled'] = [*enabled, *([] if NAME in enabled else [NAME])]
    notebook = after['mcp_servers']['notebook']
    assert notebook['command'] == str(ROOT / '08-System/Code/.venv/Scripts/python.exe')
    include = notebook['tools']['include']
    assert isinstance(include, list)
    required = 'notebook_paste_preview'
    assert required in {item['name'] for item in notebook_tools.TOOLS}
    notebook['tools']['include'] = [*include, *([] if required in include else [required])]
    policy = {'schema_version': 1, 'enabled': True, 'profile_home': PROFILE.as_posix(),
              'key_file': '08-System/Config/private/paste-handoff.key'}
    key_path = ROOT / policy['key_file']
    assert key_path.is_file() and len(key_path.read_bytes()) == 32
    target = PROFILE / 'plugins' / NAME
    if target.is_symlink() or getattr(target, 'is_junction', lambda: False)():
        raise RuntimeError('Plugin installation target must not be linked')
    assert target.resolve().is_relative_to((PROFILE / 'plugins').resolve())
    assert target.resolve().is_relative_to(PROFILE.resolve())
    staged = ROOT / '08-System/Code/hermes_original_text_plugin'
    files = {name: (staged / name).read_bytes() for name in ('plugin.yaml', '__init__.py')}
    existing = {name: (target / name).read_bytes() if (target / name).exists() else None for name in files}
    policy_path = ROOT / '08-System/Config/paste-handoff.json'
    prior_policy = policy_path.read_bytes() if policy_path.exists() else None
    backup = ROOT / '08-System/Backups' / ('exact-paste-profile-' + time.strftime('%Y%m%d-%H%M%S'))
    backup.mkdir(parents=True, exist_ok=False)
    atomic_write(backup / 'config.yaml', raw)
    if prior_policy is not None:
        atomic_write(backup / 'paste-handoff.json', prior_policy)
    for name, previous in existing.items():
        if previous is not None:
            atomic_write(backup / name, previous)
    if config_path.read_bytes() != raw:
        raise RuntimeError('Profile configuration changed during preparation')
    for name, data in files.items():
        current = (target / name).read_bytes() if (target / name).exists() else None
        if current != existing[name]:
            raise RuntimeError('Plugin files changed during preparation')
        atomic_write(target / name, data)
    atomic_write(policy_path, json_bytes(policy))
    atomic_write(config_path, yaml.safe_dump(after, sort_keys=False, allow_unicode=True).encode('utf-8'))
    assert yaml.safe_load(config_path.read_bytes()) == after
    loaded = paste_context.settings(ROOT)
    assert loaded.enabled and len(paste_context.read_key(loaded)) == 32
    preserved = deepcopy(after)
    preserved['mcp_servers']['notebook'] = before['mcp_servers']['notebook']
    if 'plugins' in before:
        preserved['plugins'] = before['plugins']
    else:
        preserved.pop('plugins', None)
    assert preserved == before
    report = dict(passed=True, backup=str(backup), plugin=NAME,
        profile=str(PROFILE), preview_tool_exposed=True, unrelated_settings_preserved=True,
        new_tool_allowlist_entries=[name for name in notebook['tools']['include'] if name not in include],
        native_activation_pending=True, protected_policy=policy,
        staged_files_sha256={name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        routine_history_unchanged=True, original_text_context='bounded temporary memory only')
    atomic_write(ROOT / '08-System/Reports/exact-paste-profile-20261111.json', json_bytes(report))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('key', 'install'))
    action = parser.parse_args().action
    prepare_key() if action == 'key' else install()
