"""Native Qwen verification against the original synthetic paste and saved bytes."""
from pathlib import Path
import argparse
import hashlib
import json
import sqlite3

import verify_routine_history_live as driver
from zk.storage import atomic_write, json_bytes


def configure(case):
    stage = driver.shared.ROOT / f'08-System/Staging/exact-paste-live-{case}-20261111'
    driver.shared.STAGE, driver.shared.STATE = stage, stage / 'live-state.json'
    driver.REPORT_NAME = f'exact-paste-live-{case}-20261111.json'
    if case == 'markdown':
        driver.TITLE = 'Temporary Markdown preservation book'
        driver.PASSAGE_TITLE = 'Exact Markdown verification — No outer quotation marks'
        driver.QUOTE = (
            '**A copied passage — unchanged.**  \n'
            'A second line keeps *emphasis*, `code`, and [a reference](missing-reference.md).\n\n'
            '> Already quoted in Markdown; don’t add another marker.\n'
            '> Preserve the comma, semicolon; and ellipsis…\n\n'
            '- First item with a nonbreaking\u00a0space.\n'
            '- Second item keeps decomposed cafe\u0301 and an emoji 👩‍🔬.\n\n'
            '    An indented line stays indented.\n'
        )
        def prompt():
            return (
                'This is a temporary verification. Create exactly one source book titled '
                + driver.TITLE + ', by Test Fixture, then save the following as one embedded '
                'passage titled ' + driver.PASSAGE_TITLE + '. No catalog or public lookup is '
                'needed for this synthetic book. Infer a few useful themes. Read and verify the '
                'saved passage against what I pasted, and report its filename and exact-text '
                'verification result. Do not change existing notes or promote anything. The '
                'maintainer will remove this temporary test. Use only notebook tools.\n\n'
                'Passage:\n\n' + driver.QUOTE
            )
        driver.capture_prompt = prompt


def transcript_check(session_id):
    database = driver.shared.PROFILE / 'state.db'
    with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=10) as connection:
        connection.execute('PRAGMA query_only=ON')
        connection.row_factory = sqlite3.Row
        rows = [dict(row) for row in connection.execute('SELECT * FROM messages WHERE session_id=?', (session_id,))]
    serialized = json.dumps(rows, ensure_ascii=False, default=str)
    return dict(session_history_present=bool(rows), hidden_handoff_not_in_transcript='_trusted_paste' not in serialized,
                user_messages=sum(row.get('role') == 'user' for row in rows), query_scope='one synthetic session, read-only')


def main(case):
    configure(case)
    base_error = None
    try:
        driver.main()
    except RuntimeError as exc:
        base_error = str(exc)
    path = driver.shared.ROOT / '08-System/Reports' / driver.REPORT_NAME
    if not path.exists():
        raise RuntimeError('Native test did not produce a verification report')
    result = json.loads(path.read_text(encoding='utf-8'))
    passage_saves = [save for save in result.get('save_results', []) if save.get('fragment')]
    expected_hash = hashlib.sha256(driver.QUOTE.encode('utf-8')).hexdigest()
    receipts = [save.get('paste_receipt', {}) for save in passage_saves]
    raw = [part for save in passage_saves for part in save.get('verbatim', []) if part.get('kind') == 'quotation']
    result['checks'].update(
        one_authenticated_passage=len(receipts) == 1,
        trusted_original_origin=len(raw) == 1 and raw[0].get('origin') == 'trusted_user_message',
        raw_saved_utf8_matches=len(raw) == 1 and raw[0]['text'].encode('utf-8') == driver.QUOTE.encode('utf-8'),
        original_paste_hash_matches=len(receipts) == 1 and receipts[0].get('sha256') == expected_hash,
        machine_comparison_passed=len(receipts) == 1 and receipts[0].get('exact_match') is True,
    )
    terminal = result.get('terminal') or []
    if terminal and terminal[-1].get('session_id'):
        result['transcript_verification'] = transcript_check(terminal[-1]['session_id'])
        result['checks'].update(hermes_work_history_present=result['transcript_verification']['session_history_present'],
            private_handoff_not_duplicated_in_history=result['transcript_verification']['hidden_handoff_not_in_transcript'])
    else:
        result['checks']['hermes_work_history_present'] = False
    result['expected_paste_sha256'] = expected_hash
    result['expected_paste_utf8_bytes'] = len(driver.QUOTE.encode('utf-8'))
    result['base_test_error'] = base_error
    result['passed'] = all(result['checks'].values()) and not result.get('errors')
    atomic_write(path, json_bytes(result))
    print(json.dumps({'case':case, 'passed':result['passed'], 'checks':result['checks'],
                      'report':str(path), 'transcript_verification':result.get('transcript_verification')}, indent=2))
    if not result['passed']:
        raise RuntimeError('Exact-paste native verification failed; inspect the saved evidence')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('case', choices=('curly', 'markdown'))
    main(parser.parse_args().case)
