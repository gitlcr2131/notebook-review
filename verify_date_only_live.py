"""Temporary native Qwen capture, independent readback, and guarded cleanup."""
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
import asyncio
import json
import re

import verify_ingestion_live as shared
from zk import notebook_tools
from zk.parser import parse
from zk.storage import atomic_write, json_bytes

shared.STAGE = shared.ROOT / '08-System/Staging/date-only-filenames-20261111'
shared.STATE = shared.STAGE / 'live-state.json'
TITLE = 'Filename verification — Chronological discovery'
BODY = 'Keep the discovery date in the filename and the meaningful title inside the note.'


def chat():
    state = shared.read_state()
    _, pin = shared.load_settings()
    events_path = shared.STAGE / 'qwen-events.jsonl'
    prompt = (
        'This is a temporary notebook verification. Please save one new idea titled '
        + TITLE + '. Its complete text is: ' + BODY + '\n'
        'Apply a few relevant tags. Use your normal current notebook workflow, then read '
        'back the actual saved note, validate, and tell me its exact saved filename. '
        'The maintainer will undo this test afterward. Do not undo it yourself, create '
        'other notes, or change any existing note. Use only notebook tools.'
    )
    args = SimpleNamespace(oneshot=prompt, quiet=True, oneshot_exit=True,
        toolsets='mcp-notebook', model=pin['default'], provider=pin['provider'],
        base_url=pin['base_url'], in_dir=str(shared.ROOT), max_turns=10)
    try:
        with shared.profile_scope(), shared.attach_existing_gateway_only():
            from hermes_cli import gateway_client, gateway_chat
            from hermes_cli.stream_json import StreamJsonEmitter
            original = gateway_chat.connect_gateway
            gateway_chat.connect_gateway = gateway_client.connect_gateway
            try:
                with events_path.open('x', encoding='utf-8') as output, redirect_stdout(output):
                    asyncio.run(gateway_chat.run_gateway_chat(args,
                        emitter=StreamJsonEmitter(model=pin['default'])))
            finally:
                gateway_chat.connect_gateway = original
    finally:
        events, malformed = [], []
        for number, line in enumerate(events_path.read_text(encoding='utf-8').splitlines()
                                      if events_path.exists() else [], start=1):
            if not line.startswith('{'):
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                malformed.append(number)
        shared.record_transactions(state, events)
        state['terminal'] = [e for e in events if e.get('type') == 'result']
        state['tool_calls'] = [e for e in events if e.get('type') == 'tool_use']
        state['tool_errors'] = [e for e in events if e.get('type') == 'tool_result' and e.get('is_error')]
        state['malformed_event_lines'] = malformed
        shared.save(state)
    if malformed:
        raise RuntimeError(f'Malformed event lines: {malformed}; valid transaction tokens retained for cleanup')
    candidates = [row for row in notebook_tools.call('notebook_search',
        {'query': TITLE, 'limit': 50}, shared.ROOT)['results']
        if row.get('title') == TITLE and row.get('fragment') is None]
    state['checks'] = {'one_test_note': len(candidates) == 1,
                       'no_tool_errors': not state['tool_errors'],
                       'qwen_read_back': any(e.get('name', '').endswith('__notebook_read') for e in state['tool_calls']),
                       'qwen_validated': any(e.get('name', '').endswith('__notebook_validate') for e in state['tool_calls']),
                       'chat_completed': any(e.get('exit_code') == 0 for e in state['terminal'])}
    if len(candidates) == 1:
        note = notebook_tools.call('notebook_read', {'reference': candidates[0]['id']}, shared.ROOT)
        document = parse((shared.ROOT / note['path']).read_bytes())
        state['observed_note'] = note
        meta = note['metadata']
        filename = Path(note['path']).name
        state['checks'].update(
            date_only_filename=bool(re.fullmatch(r'\d{14}\.md', filename)),
            newly_created_path=note['path'].replace('\\', '/') not in state['before'],
            capture_transaction_recorded=bool(state['transactions']) and
                sum(e.get('name', '').endswith('__notebook_capture') for e in state['tool_calls']) == 1,
            qwen_reported_actual_filename=any(filename in str(e.get('text', '')) for e in state['terminal']),
            identity_matches_filename=filename == str(meta['id']) + '.md',
            correct_idea_folder=Path(note['path']).parent.as_posix() == '07-Knowledge/Ideas',
            title_preserved=meta['title'] == TITLE,
            heading_preserved=('# ' + TITLE) in document.body,
            text_preserved=BODY in document.body,
            themes_saved=bool(meta.get('themes')),
            zettlr_tags_saved=bool(meta.get('tags')),
        )
    state['validation'] = notebook_tools.call('notebook_validate', {}, shared.ROOT)
    state['checks']['notebook_valid'] = state['validation']['valid']
    shared.save(state)


def main():
    if shared.STATE.exists():
        raise RuntimeError('An existing verification state must be inspected; refusing replay or cleanup')
    failures = []
    try:
        shared.prepare()
        chat()
    except BaseException as exc:
        failures.append(type(exc).__name__ + ': ' + str(exc))
    finally:
        if shared.STATE.exists():
            try:
                shared.cleanup()
            except BaseException as exc:
                failures.append('Cleanup: ' + type(exc).__name__ + ': ' + str(exc))
    state = shared.read_state() if shared.STATE.exists() else {}
    checks = state.get('checks', {})
    checks.update(originals_and_export_unchanged=shared.hashes() == state.get('before'),
                  rollback_complete=state.get('cleanup_complete', False),
                  watcher_restored=state.get('review_restored', False))
    report = dict(passed=not failures and bool(checks) and all(checks.values()),
                  model=state.get('model'), checks=checks, errors=failures,
                  observed_note=state.get('observed_note'), terminal=state.get('terminal'),
                  transactions_undone=len(state.get('undone', [])),
                  evidence=str(shared.STATE))
    atomic_write(shared.ROOT / '08-System/Reports/date-only-live-verification-20261111.json',
                 json_bytes(report))
    print(json.dumps(report, ensure_ascii=True, indent=2))
    if not report['passed']:
        raise RuntimeError('Live filename verification did not pass; inspect the saved evidence')


if __name__ == '__main__':
    main()
