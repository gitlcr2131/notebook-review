"""Exercise the installed stdio servers; undo synthetic notebook writes afterward."""
from pathlib import Path
import hashlib
import json
import queue
import re
import subprocess
import sys
import threading
import time

from zk.schema import now
from zk.storage import atomic_write, json_bytes

ROOT = Path(__file__).resolve().parents[2]


class Server:
    def __init__(self, mode):
        self.process = subprocess.Popen([sys.executable, '-m', 'zk.mcp_server', '--mode', mode],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, encoding='utf-8', cwd=ROOT)
        self.responses = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.counter = 0
        self.request('initialize', {'protocolVersion': '2025-11-25', 'capabilities': {},
                                   'clientInfo': {'name': 'local-verifier', 'version': '1'}})
        self.process.stdin.write(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) + '\n')
        self.process.stdin.flush()

    def _read(self):
        for line in self.process.stdout:
            self.responses.put(json.loads(line))

    def request(self, method, params=None):
        self.counter += 1
        self.process.stdin.write(json.dumps(dict(jsonrpc='2.0', id=self.counter, method=method, params=params or {})) + '\n')
        self.process.stdin.flush()
        answer = self.responses.get(timeout=30)
        assert answer['id'] == self.counter, answer
        return answer

    def tool(self, name, **arguments):
        answer = self.request('tools/call', dict(name=name, arguments=arguments))
        assert 'error' not in answer, answer
        result = answer['result']
        assert not result.get('isError'), result
        return json.loads(result['content'][0]['text'])

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def notebook_hashes():
    return {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for folder in ROOT.iterdir() if folder.is_dir() and folder.name[:2] in {f'{n:02}' for n in range(8)}
            for p in folder.rglob('*') if p.is_file()}


def main():
    report = dict(checked_at=now(), passed=False, user_runs_commands=False, migration_automatic=False)
    export = ROOT / 'My Library.json'
    before = hashlib.sha256(export.read_bytes()).hexdigest()
    before_notes = notebook_hashes()
    zotero = Server('zotero')
    notebook = None
    transactions = []
    try:
        tools = zotero.request('tools/list')['result']['tools']
        assert {t['name'] for t in tools} == {'zotero_library_status', 'zotero_search', 'zotero_get_item'}
        assert all(t['annotations']['readOnlyHint'] for t in tools)
        status = zotero.tool('zotero_library_status')
        found = zotero.tool('zotero_search', query='hydrogen', limit=2)
        assert status['items'] == 1176 and found['total_matches'] == 32, (status, found)
        item = zotero.tool('zotero_get_item', reference_key=found['results'][0]['reference_key'])
        reference_key = item['item']['reference_key']
        assert item['item']['title'] == found['results'][0]['title']
        for name in ('zotero_delete_item', 'zotero_add_item', 'zotero_authorize', 'notebook_capture'):
            denied = zotero.request('tools/call', dict(name=name, arguments={}))
            assert 'error' in denied, denied
        report['zotero'] = dict(items=status['items'], mode=status['mode'], matches=found['total_matches'],
                                titles=[i['title'] for i in found['results']], tools=len(tools),
                                write_calls_rejected=True, sha256=before, export_modified=status['export_modified'])
        notebook = Server('notebook')
        notebook_tools = notebook.request('tools/list')['result']['tools']
        assert len(notebook_tools) == 10, notebook_tools
        assert {'notebook_set_themes', 'notebook_cite_source'} <= {t['name'] for t in notebook_tools}
        initial_records = notebook.tool('notebook_validate')['records']
        title = 'Synthetic MCP verification ' + str(time.time_ns())
        source = notebook.tool('notebook_capture', type='source', title=title, text='Temporary synthetic test source.', themes=['curiosity'])
        transactions.append(source['transaction'])
        cited = notebook.tool('notebook_cite_source', reference=source['id'], reference_key=reference_key)
        transactions.append(cited['transaction'])
        quotation = 'An exact synthetic line — café.\r\nA second line.'
        comment = 'My separate interpretation — preserved.\r\nAnother thought.'
        passage = notebook.tool('notebook_add_passage', source_id=source['id'], title=title + ' passage',
                                quotation=quotation, commentary=comment, locator='page 42', locator_type='page')
        transactions.append(passage['transaction'])
        themed = notebook.tool('notebook_set_themes', reference=passage['id'], themes=['learning'])
        transactions.append(themed['transaction'])
        found = notebook.tool('notebook_search', query=title)
        assert any(r['id'] == passage['id'] for r in found['results'])
        promoted = notebook.tool('notebook_promote', reference=passage['id'])
        transactions.append(promoted['transaction'])
        assert promoted['id'] == passage['id']
        readback = notebook.tool('notebook_read', reference=passage['id'])
        assert '> An exact synthetic line — café.\r\n> A second line.' in readback['content']
        assert comment in readback['content']
        assert readback['metadata']['source_ids'] == [source['id']]
        assert readback['metadata']['source_location'] == 'page 42'
        assert readback['metadata']['tags'] == ['learning']
        assert readback['metadata']['citation_keys'] == [reference_key]
        assert '[@' in readback['content']
        assert re.fullmatch(r'[0-9]{14}', source['id']) and re.fullmatch(r'[0-9]{14}', passage['id'])
        assert Path(source['path']).name.startswith(source['id'] + '-')
        assert Path(promoted['path']).name.startswith(passage['id'] + '-')
        owner = notebook.tool('notebook_read', reference=source['id'])
        assert owner['metadata']['themes'] == ['curiosity']
        assert owner['metadata']['tags'] == ['curiosity', 'learning']
        assert notebook.tool('notebook_validate')['valid']
        report['notebook'] = dict(capture_passage_search_promotion_readback=True, auto_ids=True,
                                  exact_quotation_and_commentary=True, locator_and_source_preserved=True,
                                  links_valid=True, timestamp_identities=True, chronological_filenames=True,
                                  native_tags_and_validated_citations=True, tools=len(notebook_tools),
                                  initial_records=initial_records)
    finally:
        if notebook:
            try:
                for transaction in reversed(transactions):
                    assert notebook.tool('notebook_undo', transaction=transaction)['valid']
                final_records = notebook.tool('notebook_validate')['records']
                assert final_records == initial_records
                report['final_notebook_records'] = final_records
            finally:
                notebook.close()
        zotero.close()
    assert notebook_hashes() == before_notes, 'Notebook files differ after undo'
    assert hashlib.sha256(export.read_bytes()).hexdigest() == before, 'Library export changed'
    report.update(passed=True, library_unchanged=True, notebook_restored_exactly=True,
                  synthetic_operations_undone=len(transactions), real_note_migration_started=False,
                  stdio_discovery='3 Zotero and 10 notebook tools connected',
                  hermes_model_chat='Pending: existing Windows gateway session conflict')
    atomic_write(ROOT / '08-System/Reports/mcp-verification.json', json_bytes(report))
    print(json.dumps(report, indent=2, ensure_ascii=True))


if __name__ == '__main__':
    main()
