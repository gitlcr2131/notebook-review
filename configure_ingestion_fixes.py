"""Apply narrowly scoped ingestion instructions and UTF-8 MCP runtime settings."""
from copy import deepcopy
from pathlib import Path
import hashlib
import json
import re
import time
import yaml
from zk.storage import atomic_write, json_bytes

ROOT = Path(__file__).resolve().parents[2]
PROFILE = Path('C:/example/hermes/profile')


def source_revision():
    code = ROOT / '08-System/Code/src/zk'
    return hashlib.sha256(b''.join(path.name.encode('utf-8') + b'\0' + path.read_bytes()
                                  for path in sorted(code.glob('*.py')))).hexdigest()


def main(*, report_name='ingestion-profile-fixes-20261111.json', backup_prefix='ingestion-profile'):
    config_path, soul_path = PROFILE / 'config.yaml', PROFILE / 'SOUL.md'
    raw, soul_raw = config_path.read_bytes(), soul_path.read_bytes()
    before = yaml.safe_load(raw)
    after = deepcopy(before)
    tool_config = after.setdefault('tools', {})
    search = tool_config.get('tool_search')
    tool_config['tool_search'] = {**(search if isinstance(search, dict) else {}), 'enabled': 'off'}
    touched = []
    expected = str(ROOT / '08-System/Code/.venv/Scripts/python.exe')
    code = ROOT / '08-System/Code/src/zk'
    revision = source_revision()
    for name, server in after['mcp_servers'].items():
        if server.get('command') != expected:
            continue
        args = server.get('args', [])
        if args[:3] != ['-m', 'zk.mcp_server', '--mode']:
            continue
        env = server.setdefault('env', {})
        env.update(PYTHONUTF8='1', PYTHONIOENCODING='utf-8', ZK_INGESTION_CODE_SHA256=revision)
        if name == 'books':
            env['ZK_BOOKS_CODE_SHA256'] = hashlib.sha256((code / 'book_tools.py').read_bytes()).hexdigest()
        touched.append(name)
    assert {'books', 'notebook', 'zotero', 'notebook-review'} == set(touched), touched
    guidance = (ROOT / '08-System/Config/hermes-ingestion-guidance.md').read_text(encoding='utf-8').strip()
    soul = soul_raw.decode('utf-8')
    # Consolidate only our managed blocks; user text between them stays intact.
    managed = ('notebook-workflow', 'zettlr-compatibility', 'notebook-review',
               'notebook-books', 'notebook-ingestion')
    removed_blocks = []
    for marker in managed:
        pattern = rf'<!-- {marker}:start -->.*?<!-- {marker}:end -->'
        if soul.count(f'<!-- {marker}:start -->') != soul.count(f'<!-- {marker}:end -->'):
            raise RuntimeError(f'Incomplete managed guidance block: {marker}')
        soul, count = re.subn(pattern, '', soul, flags=re.DOTALL)
        if count:
            removed_blocks.append(marker)
    unmanaged = soul.rstrip()
    soul = unmanaged + '\n\n' + guidance + '\n'
    new_config = yaml.safe_dump(after, sort_keys=False, allow_unicode=True).encode('utf-8')
    new_soul = soul.encode('utf-8')
    if raw == new_config and soul_raw == new_soul:
        print(json.dumps({'already_configured': True, 'revision': revision}))
        return
    backup = ROOT / '08-System/Backups' / (backup_prefix + '-' + time.strftime('%Y%m%d-%H%M%S'))
    backup.mkdir(parents=True, exist_ok=False)
    atomic_write(backup / 'config.yaml', raw)
    atomic_write(backup / 'SOUL.md', soul_raw)
    if config_path.read_bytes() != raw or soul_path.read_bytes() != soul_raw:
        raise RuntimeError('Profile changed during preparation; nothing applied')
    atomic_write(config_path, new_config)
    atomic_write(soul_path, new_soul)
    assert yaml.safe_load(config_path.read_bytes()) == after
    assert soul_path.read_bytes() == new_soul
    preserved = deepcopy(after)
    for name in touched:
        preserved['mcp_servers'][name] = before['mcp_servers'][name]
    if 'tools' in before:
        preserved['tools'] = before['tools']
    else:
        preserved.pop('tools', None)
    assert preserved == before, 'Unrelated profile settings changed'
    report = dict(passed=True, backup=str(backup), servers=touched, revision=revision,
                  model_and_tool_allowlists_preserved=True, watcher_schedule_unchanged=True,
                  tool_schemas='direct; deferred tool discovery disabled for local Qwen reliability',
                  applied_guidance_sha256=hashlib.sha256(new_soul).hexdigest(),
                  managed_blocks_consolidated=removed_blocks,
                  guidance_bytes_before=len(soul_raw), guidance_bytes_after=len(new_soul),
                  unmanaged_guidance_preserved=True,
                  runtime_refresh_pending=True)
    atomic_write(ROOT / '08-System/Reports' / report_name, json_bytes(report))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
