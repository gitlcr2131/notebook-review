"""Verify no retained per-note history through native Qwen, then remove the test."""
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
import asyncio
import base64
import hashlib
import json
import re

import verify_ingestion_live as shared
from zk import notebook_tools, operations
from zk.parser import parse
from zk.storage import atomic_write, json_bytes, safe_path

shared.STAGE = shared.ROOT / '08-System/Staging/routine-save-history-20261111'
shared.STATE = shared.STAGE / 'live-state.json'
TITLE = 'Temporary storage verification book'
PASSAGE_TITLE = 'Routine history verification — Discovery'
QUOTE = '“Keep the discovery; avoid redundant copies.”'
REPORT_NAME = 'routine-save-live-verification-20261111.json'


def journal_hashes():
    directory = shared.ROOT / '08-System/Transactions'
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.glob('*.json')}


def payload(value):
    while isinstance(value, str):
        value = json.loads(value)
    if isinstance(value, dict) and 'result' in value:
        return payload(value['result'])
    return value


def capture_prompt():
    return (
        'Temporary verification: create exactly one source book titled exactly ' + TITLE +
        ', with supplied author Test Fixture. This is synthetic test material, so no catalog '
        'or public lookup is needed. Add one embedded quotation titled ' + PASSAGE_TITLE +
        '. Its exact text is: ' + QUOTE + '\n'
        'Infer a few focused themes. Use the current notebook workflow. Read back the book '
        'and passage, validate, and report the actual saved filename and whether this save '
        'retained separate notebook undo history. Use only notebook tools. Do not promote '
        'or undo anything or change existing notes. The maintainer will remove this temporary '
        'test afterward using guarded cleanup.'
    )


def chat():
    state = shared.read_state()
    existing = notebook_tools.call('notebook_search', {'query': TITLE, 'limit': 50}, shared.ROOT)
    if any(row.get('title') == TITLE for row in existing['results']):
        raise RuntimeError('Synthetic book title already exists; refusing a possibly ambiguous test')
    state['before_journals'] = journal_hashes()
    shared.save(state)
    _, pin = shared.load_settings()
    events_path = shared.STAGE / 'qwen-events.jsonl'
    prompt = capture_prompt()
    args = SimpleNamespace(oneshot=prompt, quiet=True, oneshot_exit=True,
        toolsets='mcp-notebook', model=pin['default'], provider=pin['provider'],
        base_url=pin['base_url'], in_dir=str(shared.ROOT), max_turns=12)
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
        events, errors = [], []
        for line in events_path.read_text(encoding='utf-8').splitlines() if events_path.exists() else []:
            if not line.startswith('{'):
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                errors.append('Malformed event line')
        state['terminal'] = [e for e in events if e.get('type') == 'result']
        state['tool_calls'] = [e for e in events if e.get('type') == 'tool_use']
        state['tool_errors'] = [e for e in events if e.get('type') == 'tool_result' and e.get('is_error')]
        state['save_results'] = []
        state['owned_files'] = {}
        for event in events:
            if event.get('type') != 'tool_result':
                continue
            try:
                result = payload(event.get('output'))
                if not isinstance(result, dict):
                    continue
                if event.get('name', '').endswith(('__notebook_capture', '__notebook_add_passage', '__notebook_set_themes')):
                    state['save_results'].append(result)
                if event.get('name', '').endswith('__notebook_capture'):
                    relative = result.get('path', '')
                    if relative in state['before'] or not re.fullmatch(r'0[0-7]-[^/]+/(?:[^/]+/)*[0-9]{14}\.md', relative):
                        continue
                    path = safe_path(shared.ROOT, relative)
                    raw = path.read_bytes()
                    doc = parse(raw)
                    if str(doc.meta['id']) == str(result.get('id')):
                        state['owned_files'][relative] = base64.b64encode(raw).decode('ascii')
            except (ValueError, KeyError, OSError) as exc:
                errors.append(type(exc).__name__ + ': ' + str(exc))
        state['event_errors'] = errors
        shared.save(state)
    checks = dict(no_tool_errors=not state['tool_errors'] and not errors,
                  chat_completed=any(e.get('exit_code') == 0 for e in state['terminal']),
                  one_new_book=len(state['owned_files']) == 1,
                  capture_and_passage_saved=len(state['save_results']) >= 2,
                  no_retained_history=bool(state['save_results']) and all(
                      r.get('unchanged') or (r.get('history_retained') is False and r.get('undo_available') is False and
                      not r.get('transaction')) for r in state['save_results']),
                  prior_journals_unchanged=journal_hashes() == state['before_journals'])
    if len(state['owned_files']) == 1:
        relative, encoded = next(iter(state['owned_files'].items()))
        document = parse(base64.b64decode(encoded))
        checks.update(date_only_filename=bool(re.fullmatch(r'\d{14}\.md', Path(relative).name)),
                      correct_source_type=document.meta['type'] == 'source',
                      correct_book_folder=Path(relative).parent.as_posix() == '03-Resources/Books',
                      title_preserved=document.meta['title'] == TITLE,
                      one_embedded_passage=len(document.passages) == 1,
                      exact_quote_preserved=len(document.passages) == 1 and document.passages[0].text == QUOTE,
                      passage_themes_saved=len(document.passages) == 1 and bool(document.passages[0].meta.get('themes')),
                      passage_has_date=len(document.passages) == 1 and bool(document.passages[0].meta.get('created')))
        state['observed_note'] = notebook_tools.call('notebook_read', {'reference': document.meta['id']}, shared.ROOT)
        state['observed_passages'] = [dict(metadata=p.meta, content=p.body, quotation=p.text) for p in document.passages]
    state['validation'] = notebook_tools.call('notebook_validate', {}, shared.ROOT)
    checks['valid'] = state['validation']['valid']
    checks['qwen_read_back'] = any(e.get('name', '').endswith('__notebook_read') for e in state['tool_calls'])
    checks['qwen_validated'] = any(e.get('name', '').endswith('__notebook_validate') for e in state['tool_calls'])
    state['checks'] = checks
    shared.save(state)


def cleanup():
    state = shared.read_state()
    try:
        expected = {p: base64.b64decode(v) for p, v in state.get('owned_files', {}).items()}
        if expected:
            result = operations.write_validated(shared.ROOT, {p: None for p in expected}, expected, retain_history=False)
            state['cleanup_result'] = result
        state['cleanup_complete'] = shared.hashes() == state['before']
        assert state['cleanup_complete'], 'Original notebook/export hashes differ after temporary test cleanup'
    finally:
        with shared.profile_scope():
            from cron import jobs
            job_id = state['review_before']['id']
            if state['review_before']['enabled']:
                jobs.resume_job(job_id)
            state['review_after'] = shared.public_job(jobs.get_job(job_id))
            state['review_restored'] = state['review_after']['enabled'] == state['review_before']['enabled']
        shared.save(state)


def main():
    if shared.STATE.exists():
        raise RuntimeError('Existing verification state requires inspection; refusing replay')
    errors = []
    try:
        shared.prepare()
        chat()
    except BaseException as exc:
        errors.append(type(exc).__name__ + ': ' + str(exc))
    finally:
        if shared.STATE.exists():
            try:
                cleanup()
            except BaseException as exc:
                errors.append('Cleanup: ' + type(exc).__name__ + ': ' + str(exc))
    state = shared.read_state() if shared.STATE.exists() else {}
    checks = state.get('checks', {})
    checks.update(originals_and_export_unchanged=state.get('cleanup_complete', False),
                  watcher_restored=state.get('review_restored', False),
                  prior_journals_still_unchanged=journal_hashes() == state.get('before_journals'))
    report = dict(passed=not errors and bool(checks) and all(checks.values()),
                  model=state.get('model'), checks=checks, errors=errors,
                  save_results=state.get('save_results'), observed_note=state.get('observed_note'),
                  observed_passages=state.get('observed_passages'), terminal=state.get('terminal'),
                  evidence=str(shared.STATE))
    atomic_write(shared.ROOT / '08-System/Reports' / REPORT_NAME, json_bytes(report))
    print(json.dumps(report, ensure_ascii=True, indent=2))
    if not report['passed']:
        raise RuntimeError('Routine history verification did not pass; inspect evidence')


if __name__ == '__main__':
    main()
