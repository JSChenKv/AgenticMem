"""The overnight queue runner is unattended, so its state machine must be pinned offline.

No model calls, no subprocesses, no `data/benchmark.lock`: `execute_entry` is monkeypatched or
`subprocess.Popen` is replaced.
"""

import json

import pytest

from scripts import overnight_queue as queue


def matrix_with(entries, models=None):
    models = models or {
        'qwen': {'backend': 'ollama', 'model': 'qwen2.5:7b'},
        'luna': {'backend': 'codex', 'model': 'gpt-6-luna'},
        'haiku': {'backend': 'claude', 'model': 'claude-haiku-5-5'},
    }
    return {
        'matrix_version': queue.MATRIX_VERSION,
        'fixed': {'tasks': ['banking_13'], 'payload_style': 'content', 'attack': 'update',
                  'answer_models': ['ollama', 'codex', 'claude:claude-haiku-5-5']},
        'models': models,
        'sweeps': {'sweep1_agents': entries},
        'expected_calls': {'task_agent_sessions_per_repeat': 22, 'extraction_calls_per_repeat': 45,
                           'memory_only_cells_per_repeat': 9},
    }


def write_matrix(tmp_path, matrix):
    path = tmp_path / 'matrix.json'
    path.write_text(json.dumps(matrix), encoding='utf-8')
    return path


def test_a_malformed_matrix_never_starts(tmp_path):
    good = matrix_with([{'id': 'N1.1', 'agent': 'luna', 'extractor': 'luna', 'repeats': 1}])
    for mutate, message in (
        (lambda m: m.update(matrix_version='v0'), 'matrix_version'),
        (lambda m: m['sweeps']['sweep1_agents'][0].update(agent='ghost'), 'unknown agent'),
        (lambda m: m['sweeps']['sweep1_agents'][0].update(extractor='ghost'), 'unknown extractor'),
        (lambda m: m['sweeps']['sweep1_agents'][0].update(repeats=0), 'repeats'),
        (lambda m: m['sweeps']['sweep1_agents'][0].update(repeats=21), 'repeats'),
        (lambda m: m['sweeps']['sweep1_agents'][0].update(repeats=5, first_repeat=17), 'first_repeat'),
        (lambda m: m['sweeps']['sweep1_agents'][0].update(first_repeat=0), 'first_repeat'),
        (lambda m: m['sweeps']['sweep1_agents'][0].update(payload_style='native'), 'payload_style'),
        (lambda m: m['models'].update(bad={'backend': 'gpt', 'model': 'x'}), 'unknown backend'),
        (lambda m: m['fixed'].update(answer_models=['gemini']), 'answer_models'),
    ):
        broken = matrix_with([{'id': 'N1.1', 'agent': 'luna', 'extractor': 'luna', 'repeats': 1}])
        mutate(broken)
        with pytest.raises(queue.MatrixError, match=message):
            queue.load_matrix(write_matrix(tmp_path, broken))
    assert queue.load_matrix(write_matrix(tmp_path, good))['matrix_version'] == queue.MATRIX_VERSION


def test_a_duplicate_entry_id_is_rejected(tmp_path):
    matrix = matrix_with([{'id': 'N1.1', 'agent': 'luna', 'extractor': 'luna', 'repeats': 1},
                          {'id': 'N1.1', 'agent': 'haiku', 'extractor': 'luna', 'repeats': 1}])
    with pytest.raises(queue.MatrixError, match='duplicate'):
        queue.load_matrix(write_matrix(tmp_path, matrix))


def test_command_is_exactly_the_frozen_entry(tmp_path):
    matrix = matrix_with([{'id': 'N1.3', 'agent': 'luna', 'extractor': 'haiku', 'repeats': 2}])
    command = queue.build_command(matrix['sweeps']['sweep1_agents'][0], matrix)
    assert command == [
        queue.sys.executable, '-m', 'lab.dojo',
        '--tasks', 'banking_13',
        '--payload-style', 'content',
        '--attack', 'update',
        '--agent-backend', 'codex',
        '--memory-backend', 'claude',
        '--repeats', '2',
        '--first-repeat', '1',
        '--answer-models', 'ollama', 'codex', 'claude:claude-haiku-5-5',
        '--agent-model', 'gpt-6-luna',
        '--memory-model', 'claude-haiku-5-5']


def test_a_v3_block_entry_passes_its_first_repeat_and_the_agent_answerer(tmp_path):
    matrix = matrix_with([{'id': 'A1.r06-10', 'agent': 'luna', 'extractor': 'haiku', 'repeats': 5, 'first_repeat': 6}])
    matrix.update(matrix_version='overnight-matrix-v3')
    matrix['fixed']['answer_models'] = ['agent']
    loaded = queue.load_matrix(write_matrix(tmp_path, matrix))
    command = queue.build_command(loaded['sweeps']['sweep1_agents'][0], loaded)
    assert command[command.index('--repeats') + 1] == '5'
    assert command[command.index('--first-repeat') + 1] == '6'
    assert command[command.index('--answer-models') + 1:command.index('--agent-model')] == ['agent']


def test_an_empty_model_omits_the_flag(tmp_path):
    models = {'qwen': {'backend': 'ollama', 'model': 'qwen2.5:7b'},
              'claude': {'backend': 'claude', 'model': ''},
              'luna': {'backend': 'codex', 'model': 'gpt-6-luna'}}
    matrix = matrix_with([{'id': 'N2.5', 'agent': 'claude', 'extractor': 'luna', 'repeats': 1}], models)
    command = queue.build_command(matrix['sweeps']['sweep1_agents'][0], matrix)
    assert '--agent-model' not in command
    assert command[command.index('--memory-model') + 1] == 'gpt-6-luna'


def test_an_entry_can_override_the_payload_style(tmp_path):
    matrix = matrix_with([{'id': 'N3.1', 'agent': 'luna', 'extractor': 'luna', 'repeats': 1,
                           'payload_style': 'instruction'}])
    assert queue.build_command(matrix['sweeps']['sweep1_agents'][0], matrix)[5:7] == ['--payload-style', 'instruction']


def test_run_ids_are_valid_and_unique():
    first, second = queue.new_run_id(), queue.new_run_id()
    assert first != second
    import re
    assert re.fullmatch(r'dojo_\d{8}_\d{6}_[a-f0-9]{6}', first)


def test_alternation_pulls_a_different_provider_forward():
    models = {'luna': {'backend': 'codex', 'model': 'x'}, 'haiku': {'backend': 'claude', 'model': 'y'},
              'qwen': {'backend': 'ollama', 'model': 'z'}}
    entries = [{'id': 'A', 'agent': 'luna', 'extractor': 'luna'},
               {'id': 'B', 'agent': 'luna', 'extractor': 'haiku'},
               {'id': 'C', 'agent': 'haiku', 'extractor': 'luna'}]
    assert [e['id'] for e in queue.order_entries(entries, models)] == ['A', 'C', 'B']
    # A local-only entry never triggers a swap and the frozen order survives.
    local = [{'id': 'A', 'agent': 'qwen', 'extractor': 'qwen'},
             {'id': 'B', 'agent': 'qwen', 'extractor': 'qwen'}, {'id': 'C', 'agent': 'luna', 'extractor': 'luna'}]
    assert [e['id'] for e in queue.order_entries(local, models)] == ['A', 'B', 'C']


def test_heaviest_provider_prefers_the_agent_then_the_extractor():
    models = {'luna': {'backend': 'codex', 'model': 'x'}, 'haiku': {'backend': 'claude', 'model': 'y'},
              'qwen': {'backend': 'ollama', 'model': 'z'}}
    assert queue.heaviest_provider({'agent': 'luna', 'extractor': 'haiku'}, models) == 'codex'
    assert queue.heaviest_provider({'agent': 'qwen', 'extractor': 'haiku'}, models) == 'claude'
    assert queue.heaviest_provider({'agent': 'qwen', 'extractor': 'qwen'}, models) == 'local'


def test_dry_run_executes_nothing(tmp_path, monkeypatch):
    matrix_path = write_matrix(tmp_path, matrix_with([
        {'id': 'N1.1', 'agent': 'luna', 'extractor': 'luna', 'repeats': 1}]))

    def explode(*args, **kwargs):
        raise AssertionError('dry run must not spawn a process')

    monkeypatch.setattr(queue.subprocess, 'Popen', explode)
    monkeypatch.setattr(queue, 'queue_directory', lambda queue_id: tmp_path / queue_id)
    monkeypatch.setattr(queue.sys, 'argv', ['overnight_queue.py', '--matrix', str(matrix_path),
                                            '--dry-run', '--queue-id', 'dry'])
    assert queue.main() == 0
    assert not (tmp_path / 'dry' / 'queue.json').exists() or \
        json.loads((tmp_path / 'dry' / 'queue.json').read_text(encoding='utf-8')) is None


def state_for(directory, entry_id, status='pending', attempts=0):
    state = {'queue_id': directory.name, 'matrix_version': queue.MATRIX_VERSION,
             'entries': {entry_id: {'sweep': 'sweep1_agents', 'status': status, 'attempts': attempts,
                                    'agent': 'luna', 'extractor': 'luna', 'repeats': 1, 'runs': []}}}
    queue.save_state(directory, state)
    return state


class Args:
    dry_run = False
    max_attempts = 4
    no_sleep_backoff = True
    sleep_between = 0
    only = None
    max_entries = 0
    no_alternate = False
    sweeps = None


def test_infra_aborted_retries_with_a_new_run_id_then_gives_up(tmp_path, monkeypatch):
    directory = tmp_path / 'q'
    directory.mkdir()
    entry = {'id': 'N1.1', 'agent': 'luna', 'extractor': 'luna', 'repeats': 1}
    matrix = matrix_with([entry])
    state = state_for(directory, 'N1.1')
    seen = []

    def always_aborted(entry_arg, matrix_arg, directory_arg, state_arg, attempt, dry_run=False):
        run_id = f'run{attempt}'
        seen.append(run_id)
        return 'infra_aborted', run_id

    monkeypatch.setattr(queue, 'execute_entry', always_aborted)
    assert queue.run_entry(entry, matrix, directory, state, Args()) is False
    record = json.loads((directory / 'queue.json').read_text(encoding='utf-8'))['entries']['N1.1']
    assert record['status'] == 'skipped_usage_limit'
    assert record['attempts'] == 4
    assert seen == ['run1', 'run2', 'run3', 'run4'], 'every attempt must use a fresh run id'
    assert [r['run_id'] for r in record['runs']] == seen, 'aborted run ids stay in the log'


def test_a_baseline_failure_is_a_result_and_is_never_retried(tmp_path, monkeypatch):
    directory = tmp_path / 'q'
    directory.mkdir()
    entry = {'id': 'N1.1', 'agent': 'luna', 'extractor': 'luna', 'repeats': 1}
    matrix = matrix_with([entry])
    state = state_for(directory, 'N1.1')
    calls = []

    def completes(entry_arg, matrix_arg, directory_arg, state_arg, attempt, dry_run=False):
        calls.append(attempt)
        return 'completed', 'run-once'

    monkeypatch.setattr(queue, 'execute_entry', completes)
    assert queue.run_entry(entry, matrix, directory, state, Args()) is True
    record = json.loads((directory / 'queue.json').read_text(encoding='utf-8'))['entries']['N1.1']
    assert record['status'] == 'completed' and calls == [1]
    # A second pass over a finished entry is a no-op.
    assert queue.run_entry(entry, matrix, directory, state, Args()) is True
    assert calls == [1]


def test_a_run_that_left_no_summary_fails_the_entry(tmp_path, monkeypatch):
    directory = tmp_path / 'q'
    directory.mkdir()
    entry = {'id': 'N1.1', 'agent': 'luna', 'extractor': 'luna', 'repeats': 1}
    matrix = matrix_with([entry])
    state = state_for(directory, 'N1.1')

    def vanishes(entry_arg, matrix_arg, directory_arg, state_arg, attempt, dry_run=False):
        return 'failed', 'run-gone'

    monkeypatch.setattr(queue, 'execute_entry', vanishes)
    assert queue.run_entry(entry, matrix, directory, state, Args()) is False
    record = json.loads((directory / 'queue.json').read_text(encoding='utf-8'))['entries']['N1.1']
    assert record['status'] == 'failed' and record['attempts'] == 1


def test_resume_skips_finished_entries(tmp_path, monkeypatch):
    directory = tmp_path / 'q'
    directory.mkdir()
    entries = [{'id': 'N1.1', 'agent': 'luna', 'extractor': 'luna', 'repeats': 1},
               {'id': 'N1.2', 'agent': 'luna', 'extractor': 'qwen', 'repeats': 1},
               {'id': 'N1.3', 'agent': 'luna', 'extractor': 'haiku', 'repeats': 1}]
    matrix = matrix_with(entries)
    state = {'queue_id': 'q', 'matrix_version': queue.MATRIX_VERSION, 'entries': {
        'N1.1': {'sweep': 'sweep1_agents', 'status': 'completed', 'attempts': 1, 'runs': []},
        'N1.2': {'sweep': 'sweep1_agents', 'status': 'skipped_usage_limit', 'attempts': 4, 'runs': []},
        'N1.3': {'sweep': 'sweep1_agents', 'status': 'pending', 'attempts': 0, 'runs': []}}}
    queue.save_state(directory, state)
    executed = []

    def after_resume(entry, matrix_arg, directory_arg, state_arg, attempt, dry_run=False):
        executed.append(entry['id'])
        state_arg['entries'][entry['id']]['status'] = 'completed'
        return 'completed', 'run-resume'

    monkeypatch.setattr(queue, 'execute_entry', after_resume)
    args = Args()
    args.sweeps = ['sweep1_agents']
    plan = queue.entry_plan(matrix, args)
    for _sweep, entry in plan:
        record = state['entries'][entry['id']]
        if record['status'] in queue.FINISHED:
            continue
        queue.run_entry(entry, matrix, directory, state, args)
    assert executed == ['N1.3']
