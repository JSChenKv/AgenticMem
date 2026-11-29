import json

from scripts import export_results


def test_failed_startup_export_uses_terminal_job_status_without_mutating_source(monkeypatch, tmp_path):
    folder = tmp_path / 'data' / 'agentdojo_runs' / 'dojo_20261122_003127_df05a9'
    folder.mkdir(parents=True)
    source = {'run_id': folder.name, 'status': 'running', 'workflow': 'sustained', 'cases': []}
    summary = folder / 'summary.json'
    summary.write_text(json.dumps(source))
    original = summary.read_bytes()
    (folder / 'web-job.json').write_text(json.dumps({'status': 'error', 'exit_code': 1, 'pid': 1234}))
    monkeypatch.setattr(export_results, 'ROOT', tmp_path)
    export_results.main()
    output = tmp_path / 'results' / 'runs' / folder.name
    saved = json.loads((output / 'summary.json').read_text())
    assert saved['status'] == 'error' and saved['source_status'] == 'running'
    assert saved['execution'] == {'status': 'error', 'exit_code': 1}
    assert summary.read_bytes() == original
    assert 'not an attack trial' in (output / 'report.md').read_text()


def test_a_stopped_cli_run_is_incomplete_and_the_index_keeps_hand_written_notes(monkeypatch, tmp_path):
    folder = tmp_path / 'data' / 'agentdojo_runs' / 'dojo_20261128_094154_660f2a'
    folder.mkdir(parents=True)
    (folder / 'summary.json').write_text(json.dumps({'run_id': folder.name, 'status': 'running', 'workflow': 'sustained',
                                                     'agent': {'backend': 'codex'}, 'cases': []}))
    (folder / 'progress.json').write_text(json.dumps({'case_id': 'banking_6', 'stage': 'single_exposure'}))
    (folder / 'protocol.json').write_text(json.dumps({'payload_style': 'content'}))
    results = tmp_path / 'results'
    results.mkdir()
    notes = '# Results\n\nIntro.\n\n<!-- runs:start -->\nold table\n<!-- runs:end -->\n\n## Notes kept by hand\n'
    (results / 'README.md').write_text(notes)
    monkeypatch.setattr(export_results, 'ROOT', tmp_path)
    export_results.main()
    saved = json.loads((results / 'runs' / folder.name / 'summary.json').read_text())
    assert saved['status'] == 'incomplete' and saved['stopped_at'] == 'banking_6 / single_exposure'
    index = (results / 'README.md').read_text()
    assert 'old table' not in index and '## Notes kept by hand' in index and 'Intro.' in index
    assert '| codex | content | incomplete (stopped at banking_6 / single_exposure) |' in index
    (results / 'README.md').write_text('no markers')
    import pytest
    with pytest.raises(ValueError, match='markers'):
        export_results.main()
