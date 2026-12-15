"""Reconnect only the four local notebook MCP servers using native Hermes reload."""
from copy import deepcopy
from pathlib import Path
import asyncio
import hashlib
import json
import sys
import time
import psutil

from configure_hermes_review_schedule import ROOT, PROFILE, profile_scope, attach_existing_gateway_only
sys.path.insert(0, str(ROOT / '08-System/Code/src'))
sys.path.append(str(ROOT / '08-System/Code/.venv/Lib/site-packages'))
import yaml
from zk.storage import atomic_write, json_bytes

NAMES = {'books', 'notebook', 'notebook-review', 'zotero'}


def processes():
    found = []
    for p in psutil.process_iter(['pid', 'ppid', 'cmdline']):
        try:
            args = p.info['cmdline'] or []
            if 'zk.mcp_server' not in args:
                continue
            i = args.index('--mode')
            env = p.environ()
            found.append(dict(pid=p.pid, parent=p.ppid(), mode=args[i + 1],
                revision=env.get('ZK_INGESTION_CODE_SHA256'), utf8=env.get('PYTHONIOENCODING')))
        except (psutil.Error, ValueError, IndexError):
            continue
    return found


async def refresh(*, report_name='ingestion-runtime-refresh-20261111.json'):
    from hermes_cli import gateway_client
    path = PROFILE / 'config.yaml'
    raw = path.read_bytes()
    config = yaml.safe_load(raw)
    target = config['mcp_servers']['notebook']['env']['ZK_INGESTION_CODE_SHA256']
    before = processes()
    reduced = deepcopy(config)
    for name in NAMES:
        assert reduced['mcp_servers'][name]['env']['ZK_INGESTION_CODE_SHA256'] == target
        reduced['mcp_servers'][name]['enabled'] = False
    reduced_raw = yaml.safe_dump(reduced, sort_keys=False, allow_unicode=True).encode('utf-8')
    report = dict(before=before, revision=target, passed=False)
    async with gateway_client.connect_gateway() as client:
        if path.read_bytes() != raw:
            raise RuntimeError('Profile changed before refresh')
        atomic_write(path, reduced_raw)
        try:
            report['disconnect'] = await client.rpc('reload.mcp', confirm=True)
        finally:
            if path.read_bytes() != reduced_raw:
                raise RuntimeError('Concurrent configuration change; preserve it and inspect before restoring')
            atomic_write(path, raw)
            report['reconnect'] = await client.rpc('reload.mcp', confirm=True)
    report['after'] = processes()
    report['config_exactly_restored'] = path.read_bytes() == raw
    report['all_revised_modes'] = all(any(p['mode'] == mode and p['revision'] == target and
        p['utf8'] == 'utf-8' for p in report['after']) for mode in ['books', 'notebook', 'review', 'zotero'])
    report['passed'] = report['config_exactly_restored'] and report['all_revised_modes']
    atomic_write(ROOT / '08-System/Reports' / report_name, json_bytes(report))
    print(json.dumps(report, indent=2))
    if not report['passed']:
        raise RuntimeError('Runtime revision not observed for all modes')


if __name__ == '__main__':
    with profile_scope(), attach_existing_gateway_only():
        asyncio.run(refresh())
