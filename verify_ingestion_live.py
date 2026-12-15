"""Maintainer-only native Qwen discovery test with bounded writes and guarded undo."""
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
import argparse
import asyncio
import hashlib
import json
import sys

from configure_hermes_review_schedule import (
    ROOT, PROFILE, profile_scope, attach_existing_gateway_only, load_settings, select_job, public_job,
)
sys.path.insert(0, str(ROOT / '08-System/Code/src'))
sys.path.append(str(ROOT / '08-System/Code/.venv/Lib/site-packages'))
from zk import notebook_tools
from zk.parser import parse
from zk.storage import atomic_write, json_bytes

STAGE = ROOT / '08-System/Staging/ingestion-fixes-20261111'
STATE = STAGE / 'live-state.json'
BOOK = 'Void Sovereign 2: A LitRPG Apocalypse'
QUOTE = '““Everyone deals with trauma differently. Some choose to convert all that pain into rage, while others seal themselves within a shell in more ways than one,””'
SECOND = 'Everyone deals with trauma differently.'


def hashes():
    paths = [ROOT / 'My Library.json']
    paths.extend(p for folder in ROOT.iterdir() if folder.is_dir() and folder.name[:2] in
                 {f'{i:02}' for i in range(8)} for p in folder.rglob('*') if p.is_file())
    return {str(p.relative_to(ROOT)).replace('\\', '/'): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def save(state):
    atomic_write(STATE, json_bytes(state))


def read_state():
    return json.loads(STATE.read_text(encoding='utf-8'))


def prepare():
    if STATE.exists():
        raise RuntimeError('Existing test state requires inspection; refusing a new baseline')
    _, pin = load_settings()
    with profile_scope():
        from cron import jobs
        job = select_job(jobs.list_jobs(include_disabled=True))
        if not job or job.get('state') == 'running':
            raise RuntimeError('Review job missing or running; cannot isolate test')
        state = dict(model=pin, before=hashes(), transactions=[], review_before=public_job(job),
                     stage='preparing', cleanup_complete=False)
        STAGE.mkdir(parents=True, exist_ok=True)
        save(state)
        if job.get('enabled'):
            jobs.pause_job(job['id'], reason='Temporary ingestion verification; resume after guarded cleanup')
        state['review_paused'] = not jobs.get_job(job['id']).get('enabled')
        state['stage'] = 'prepared'
        save(state)
    print(json.dumps({'prepared': True, 'model': pin['default'], 'review_temporarily_paused': state['review_paused']}))


def snapshot():
    found = notebook_tools.call('notebook_search', dict(query='Void Sovereign', limit=50), ROOT)
    notes = []
    for row in found['results']:
        if row.get('fragment') is None:
            note = notebook_tools.call('notebook_read', {'reference': row['id']}, ROOT)
            if note['metadata']['type'] == 'source' and note['metadata'].get('source_title', note['metadata'].get('title')) == BOOK:
                notes.append(note)
    passages = []
    for source in notes:
        for p in parse((ROOT / source['path']).read_bytes()).passages:
            passages.append(dict(id=p.meta['id'], metadata=p.meta, content=p.body))
    return dict(sources=notes, passages=passages,
                validation=notebook_tools.call('notebook_validate', {}, ROOT))


def record_transactions(state, events):
    def visit(value):
        if isinstance(value, str):
            try:
                visit(json.loads(value))
            except (json.JSONDecodeError, ValueError):
                pass
        elif isinstance(value, dict):
            token = value.get('transaction')
            if token and (ROOT / f'08-System/Transactions/{token}.json').exists() and token not in state['transactions']:
                state['transactions'].append(token)
            for v in value.values():
                visit(v)
        elif isinstance(value, list):
            for v in value:
                visit(v)
    for event in events:
        if event.get('type') == 'tool_result':
            visit(event.get('output'))


def chat(number):
    state = read_state()
    _, pin = load_settings()
    events_path = STAGE / f'chat-{number}-events.jsonl'
    if events_path.exists():
        raise RuntimeError('Test chat already submitted; inspect its results rather than retrying')
    if number == 1:
        prompt = (
            'Temporary ingestion verification; the maintainer will undo all test writes afterward. '
            'Please save this discovery from the book Void Sovereign 2: A LitRPG Apocalypse by Zaker Syed, '
            'using its Amazon share link https://a.co/XXXXXXX. This is a book excerpt, not a request '
            'for a standalone quote. Its passage title is Ingestion test — Trauma and rage. '
            'Keep the exact supplied punctuation and double curly quotation marks, even if unusual. '
            'No page or location was provided. My separate commentary is: Temporary verification — '
            'the wording contrasts outward rage with withdrawal. Here is the exact quotation:\n' + QUOTE +
            '\nUse only your book, notebook, and read-only Zotero tools. Read back what you saved, '
            'compare it with my supplied text, validate, and summarize accurately. Do not undo yet, '
            'promote anything, edit existing unrelated notes, or claim the quotation was source-verified.'
        )
    else:
        prompt = (
            'A second temporary ingestion verification, in a new chat. Add another supplied excerpt '
            'to my existing book Void Sovereign 2: A LitRPG Apocalypse by Zaker Syed. This shorter '
            'excerpt is intentionally a separate test entry with distinct commentary; keep it separate '
            'from the earlier longer passage. Title it Ingestion test — Individual responses. '
            'The exact quotation is: ' + SECOND +
            '\nMy separate commentary is: Temporary verification — compare individual responses, '
            'without treating fictional dialogue as a clinical claim. Use the book already recorded; '
            'find and read it rather than rely on chat memory. No page or location is known. '
            'Include meaningful tags inferred from the content on both test excerpts. '
            'Use only notebook and read-only Zotero tools. Read the saved result and validate. '
            'The maintainer will undo the test afterward; do not undo or promote it now.'
        )
    args = SimpleNamespace(oneshot=prompt, quiet=True, oneshot_exit=True,
                           toolsets='mcp-notebook,mcp-books,mcp-zotero', model=pin['default'],
                           provider=pin['provider'], base_url=pin['base_url'], in_dir=str(ROOT), max_turns=14)
    try:
        with profile_scope(), attach_existing_gateway_only():
            from hermes_cli import gateway_client, gateway_chat
            from hermes_cli.stream_json import StreamJsonEmitter
            original = gateway_chat.connect_gateway
            gateway_chat.connect_gateway = gateway_client.connect_gateway
            try:
                with events_path.open('x', encoding='utf-8') as out, redirect_stdout(out):
                    asyncio.run(gateway_chat.run_gateway_chat(args, emitter=StreamJsonEmitter(model=pin['default'])))
            finally:
                gateway_chat.connect_gateway = original
    finally:
        events = [json.loads(line) for line in events_path.read_text(encoding='utf-8').splitlines() if line.startswith('{')]
        record_transactions(state, events)
        state[f'chat_{number}'] = dict(snapshot=snapshot(),
            terminal=[e for e in events if e.get('type') == 'result'],
            tool_calls=[e for e in events if e.get('type') == 'tool_use'],
            tool_errors=[e for e in events if e.get('type') == 'tool_result' and e.get('is_error')])
        state['stage'] = f'chat-{number}-completed'
        save(state)
    result = state[f'chat_{number}']
    print(json.dumps(dict(chat=number, transactions=len(state['transactions']),
        sources=len(result['snapshot']['sources']), passages=len(result['snapshot']['passages']),
        valid=result['snapshot']['validation']['valid'], errors=result['tool_errors'],
        terminal=result['terminal']), ensure_ascii=True, indent=2))


def cleanup():
    state = read_state()
    if state.get('cleanup_complete'):
        print(json.dumps({'already_cleaned': True})); return
    undone = []
    try:
        for token in reversed(state['transactions']):
            result = notebook_tools.call('notebook_undo', {'transaction': token}, ROOT)
            assert result['valid'] and result['state'] == 'rolled-back', result
            undone.append(token)
        assert hashes() == state['before'], 'Original notebook/export hashes differ after cleanup'
        state['cleanup_complete'] = True
        state['undone'] = undone
    finally:
        with profile_scope():
            from cron import jobs
            job_id = state['review_before']['id']
            if state['review_before']['enabled']:
                jobs.resume_job(job_id)
            state['review_after'] = public_job(jobs.get_job(job_id))
            state['review_restored'] = state['review_after']['enabled'] == state['review_before']['enabled']
        save(state)
    print(json.dumps({'cleanup_complete': state['cleanup_complete'], 'undone': len(undone),
                      'originals_and_export_unchanged': True, 'review_restored': state['review_restored']}))


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('action', choices=['prepare', 'chat1', 'chat2', 'chat3', 'cleanup'])
    action = p.parse_args().action
    if action == 'prepare': prepare()
    elif action == 'cleanup': cleanup()
    else: chat(int(action[-1]))
