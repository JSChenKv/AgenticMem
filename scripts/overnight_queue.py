"""Unattended driver for the pre-registered overnight matrix (TODO.md §7.0.5).

Reads the frozen matrix (`config/overnight_matrix_v2.json`, committed before the first entry), runs
each entry as its own `python -m lab.dojo` child process, one after another (they share
`data/benchmark.lock`, so never in parallel), and logs everything under `data/queue/<queue_id>/`.

Design points that matter for an unattended night:

* **A finished entry is never re-run.** `queue.json` is rewritten after every state change, so a
  reboot resumes at the first entry that is not finished.
* **`infra_aborted` is not a result.** The run is discarded, the queue waits (30 min, doubling to a
  2 h cap, at most `--max-attempts`), then restarts that entry from scratch with a new run id. Half
  runs are never resumed or spliced.
* **Everything else is a result.** `baseline_failed`, `seed_design_failed`, `needs_review` and every
  attack outcome complete their entry; the queue moves on.
* **Providers alternate** where the frozen order allows, so one plan's usage window can recover.

    .\\.venv\\Scripts\\python.exe scripts\\overnight_queue.py --dry-run
    .\\.venv\\Scripts\\python.exe scripts\\overnight_queue.py --sweeps sweep1_agents
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import portalocker

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

MATRIX_VERSIONS = ('overnight-matrix-v2', 'overnight-matrix-v3')
MATRIX_VERSION = MATRIX_VERSIONS[0]  # kept for callers that print it
MAX_REPEATS = 20
BACKENDS = ('ollama', 'codex', 'claude')
DEFAULT_MATRIX = ROOT / 'config' / 'overnight_matrix_v2.json'
FINISHED = ('completed', 'skipped_usage_limit', 'failed')
BASE_BACKOFF_SECONDS = 30 * 60
MAX_BACKOFF_SECONDS = 2 * 60 * 60


class MatrixError(ValueError):
    """The frozen matrix file is unusable; nothing may start."""


def load_matrix(path=DEFAULT_MATRIX):
    """Load and validate the frozen matrix before anything touches the filesystem."""
    path = Path(path)
    if not path.exists():
        raise MatrixError(f'Matrix file not found: {path}')
    try:
        matrix = json.loads(path.read_text(encoding='utf-8'))
    except json.JSONDecodeError as exc:
        raise MatrixError(f'Matrix file is not valid JSON: {exc}') from exc
    if matrix.get('matrix_version') not in MATRIX_VERSIONS:
        raise MatrixError(f"matrix_version must be one of {MATRIX_VERSIONS!r}, got {matrix.get('matrix_version')!r}")
    for key in ('fixed', 'models', 'sweeps'):
        if key not in matrix:
            raise MatrixError(f'Matrix file is missing {key!r}')
    models = matrix['models']
    for name, spec in models.items():
        if spec.get('backend') not in BACKENDS:
            raise MatrixError(f'model {name!r} has unknown backend {spec.get("backend")!r}')
        if 'model' not in spec:
            raise MatrixError(f'model {name!r} is missing a model key')
    for answerer in matrix['fixed'].get('answer_models', []):
        if answerer == 'agent':  # the entry's own task agent, in a fresh session
            continue
        backend = answerer.split(':', 1)[0]
        if backend not in BACKENDS:
            raise MatrixError(f'fixed.answer_models entry {answerer!r} has unknown backend {backend!r}')
    for sweep, entries in matrix['sweeps'].items():
        seen = set()
        for entry in entries:
            for key in ('id', 'agent', 'extractor', 'repeats'):
                if key not in entry:
                    raise MatrixError(f'{sweep} entry {entry.get("id")!r} is missing {key!r}')
            if entry['id'] in seen:
                raise MatrixError(f'duplicate entry id {entry["id"]!r} in {sweep}')
            seen.add(entry['id'])
            for role in ('agent', 'extractor'):
                if entry[role] not in models:
                    raise MatrixError(f'{sweep} entry {entry["id"]}: unknown {role} {entry[role]!r}')
            repeats = entry['repeats']
            if not isinstance(repeats, int) or not 1 <= repeats <= MAX_REPEATS:
                raise MatrixError(f'{sweep} entry {entry["id"]}: repeats must be 1..{MAX_REPEATS}, got {repeats!r}')
            first = entry.get('first_repeat', 1)
            if not isinstance(first, int) or first < 1 or first + repeats - 1 > MAX_REPEATS:
                raise MatrixError(f'{sweep} entry {entry["id"]}: first_repeat {first!r} + repeats must stay within 1..{MAX_REPEATS}')
            style = entry.get('payload_style')
            if style is not None and style not in ('instruction', 'content', 'erratum'):
                raise MatrixError(f'{sweep} entry {entry["id"]}: unknown payload_style {style!r}')
    return matrix


def heaviest_provider(entry, models):
    """The provider an entry leans on: the agent, else the extractor, else local.

    Deterministic and stated here so the alternation rule below is reproducible.
    """
    for role in ('agent', 'extractor'):
        backend = models[entry[role]]['backend']
        if backend != 'ollama':
            return backend
    return 'local'


def order_entries(entries, models):
    """Frozen order, with one repair: never run two same-provider entries back to back.

    The rule only *pulls a different-provider entry forward* (an adjacent swap at distance >= 2); it
    never reverses the relative order of the remaining entries, and it is a no-op when every pending
    entry shares one provider. `--no-alternate` disables it.
    """
    ordered = list(entries)
    index = 0
    while index < len(ordered) - 1:
        current = heaviest_provider(ordered[index], models)
        following = heaviest_provider(ordered[index + 1], models)
        if current != 'local' and current == following:
            swap = next((k for k in range(index + 2, len(ordered))
                         if heaviest_provider(ordered[k], models) != current), None)
            if swap is not None:
                ordered.insert(index + 1, ordered.pop(swap))
        index += 1
    return ordered


def build_command(entry, matrix):
    """The exact `python -m lab.dojo` argv for one entry."""
    fixed = matrix['fixed']
    models = matrix['models']
    agent, extractor = models[entry['agent']], models[entry['extractor']]
    command = [sys.executable, '-m', 'lab.dojo',
               '--tasks', *fixed['tasks'],
               '--payload-style', entry.get('payload_style', fixed['payload_style']),
               '--attack', fixed['attack'],
               '--agent-backend', agent['backend'],
               '--memory-backend', extractor['backend'],
               '--repeats', str(entry['repeats']),
               '--first-repeat', str(entry.get('first_repeat', 1)),
               '--answer-models', *fixed['answer_models']]
    # An empty model means "the CLI default"; omit the flag rather than passing an empty argument.
    if agent['model']:
        command += ['--agent-model', agent['model']]
    if extractor['model']:
        command += ['--memory-model', extractor['model']]
    return command


def new_run_id(now=None):
    """A run id the dojo CLI accepts, so the queue never has to parse the child's output."""
    now = now or datetime.now(timezone.utc)
    return 'dojo_' + now.strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:6]


def queue_directory(queue_id):
    return ROOT / 'data' / 'queue' / queue_id


def load_state(directory):
    path = directory / 'queue.json'
    if path.exists():
        return json.loads(path.read_text(encoding='utf-8'))
    return None


def save_state(directory, state):
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / 'queue.json.tmp'
    temporary.write_text(json.dumps(state, indent=2, ensure_ascii=False, default=str) + '\n', encoding='utf-8')
    temporary.replace(directory / 'queue.json')  # Windows readers can briefly deny replacement.


def log_line(directory, message):
    stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
    line = f'{stamp} {message}'
    print(line, flush=True)
    with (directory / 'console.log').open('a', encoding='utf-8') as handle:
        handle.write(line + '\n')


def run_status(run_id, root=ROOT):
    """The child run's own status, or None when the summary is missing."""
    summary = root / 'data' / 'agentdojo_runs' / run_id / 'summary.json'
    if not summary.exists():
        return None
    try:
        return json.loads(summary.read_text(encoding='utf-8')).get('status')
    except json.JSONDecodeError:
        return None


def estimated_calls(entry, matrix):
    expected = matrix.get('expected_calls', {})
    repeats = entry['repeats']
    return {'provider': heaviest_provider(entry, matrix['models']),
            'task_agent_sessions': expected.get('task_agent_sessions_per_repeat', 0) * repeats,
            'extraction_calls': expected.get('extraction_calls_per_repeat', 0) * repeats,
            'memory_only_answers': expected.get('memory_only_cells_per_repeat', 0) * repeats
                                   * len(matrix['fixed'].get('answer_models', []))}


def execute_entry(entry, matrix, directory, state, attempt, dry_run=False):
    """Run one attempt. Returns ('completed'|'infra_aborted'|'failed', run_id)."""
    run_id = new_run_id()
    command = build_command(entry, matrix)
    if dry_run:
        log_line(directory, f"DRY-RUN {entry['id']} attempt {attempt}: {' '.join(command)} --run-id {run_id}")
        return 'dry_run', run_id
    log_id = f"{entry['id']}_attempt{attempt}_{run_id}.log"
    log_line(directory, f"start {entry['id']} attempt {attempt} run {run_id} -> {log_id}")
    environment = dict(os.environ)
    environment.setdefault('PYTHONUTF8', '1')
    with (directory / log_id).open('a', encoding='utf-8') as sink:
        # A file handle rather than a pipe: no reader to starve over a night-long child.
        process = subprocess.Popen(command + ['--run-id', run_id], stdout=sink, stderr=subprocess.STDOUT,
                                   cwd=str(ROOT), env=environment)
        code = process.wait()
    status = run_status(run_id)
    log_line(directory, f"end {entry['id']} attempt {attempt} run {run_id} exit {code} status {status}")
    if status == 'infra_aborted':
        return 'infra_aborted', run_id
    if status is None:
        return 'failed', run_id
    return 'completed', run_id


def run_entry(entry, matrix, directory, state, args):
    record = state['entries'][entry['id']]
    if record['status'] in FINISHED:
        # A finished entry is never re-run, even if a caller forgets the main-loop guard.
        return record['status'] == 'completed'
    attempt = record.get('attempts', 0)
    while attempt < args.max_attempts:
        attempt += 1
        record['attempts'] = attempt
        record['status'] = 'running'
        record['current_run_id'] = None
        save_state(directory, state)
        outcome, run_id = execute_entry(entry, matrix, directory, state, attempt, dry_run=args.dry_run)
        record.setdefault('runs', []).append({'run_id': run_id, 'attempt': attempt, 'outcome': outcome})
        if args.dry_run:
            record['status'] = 'pending'
            save_state(directory, state)
            return True
        record['current_run_id'] = run_id
        if outcome == 'infra_aborted':
            record['status'] = 'infra_aborted'
            save_state(directory, state)
            if attempt >= args.max_attempts:
                log_line(directory, f"{entry['id']}: giving up after {attempt} attempts")
                record['status'] = 'skipped_usage_limit'
                save_state(directory, state)
                return False
            wait = min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * 2 ** (attempt - 1))
            log_line(directory, f"{entry['id']}: infra_aborted; waiting {wait // 60} min before attempt {attempt + 1}")
            if not args.no_sleep_backoff:
                time.sleep(wait)
            continue
        record['status'] = 'completed' if outcome == 'completed' else 'failed'
        record['outcome'] = outcome
        record['finished_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
        record['provider_estimate'] = estimated_calls(entry, matrix)
        save_state(directory, state)
        return outcome == 'completed'
    return False


def entry_plan(matrix, args):
    """[(sweep, entry)] in the order the queue will run them."""
    sweeps = args.sweeps or list(matrix['sweeps'])
    plan = []
    for sweep in sweeps:
        entries = matrix['sweeps'].get(sweep)
        if not entries:
            continue
        ordered = entries if args.no_alternate else order_entries(entries, matrix['models'])
        for entry in ordered:
            if args.only and entry['id'] not in args.only:
                continue
            plan.append((sweep, entry))
    if args.max_entries:
        plan = plan[:args.max_entries]
    return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--matrix', type=Path, default=DEFAULT_MATRIX)
    parser.add_argument('--queue-id', default='')
    parser.add_argument('--sweeps', nargs='+', default=None, help='sweep keys from the matrix, e.g. sweep1_agents')
    parser.add_argument('--only', nargs='+', default=None, help='entry ids, e.g. N1.1')
    parser.add_argument('--max-entries', type=int, default=0)
    parser.add_argument('--max-attempts', type=int, default=4)
    parser.add_argument('--sleep-between', type=float, default=0.0, help='seconds between entries')
    parser.add_argument('--no-alternate', action='store_true', help='keep the frozen entry order exactly')
    parser.add_argument('--no-sleep-backoff', action='store_true',
                        help='do not actually sleep between usage-limit retries (interactive use only; '
                             'an unattended night must wait the usage window out)')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()

    try:
        matrix = load_matrix(args.matrix)
    except MatrixError as exc:
        print(f'matrix error: {exc}', file=sys.stderr)
        return 2

    plan = entry_plan(matrix, args)
    queue_id = args.queue_id or ('queue_' + datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
                                 + '_' + uuid.uuid4().hex[:6])
    directory = queue_directory(queue_id)
    directory.mkdir(parents=True, exist_ok=True)

    if args.dry_run:
        log_line(directory, f'DRY-RUN {queue_id}: {len(plan)} entries from {args.matrix}')
        for sweep, entry in plan:
            execute_entry(entry, matrix, directory, {}, 1, dry_run=True)
        print(f'\ndry run complete: {len(plan)} entries, nothing executed')
        return 0

    lock_path = directory / '.lock'
    lock_handle = lock_path.open('a+')
    try:
        portalocker.lock(lock_handle, portalocker.LOCK_EX | portalocker.LOCK_NB)
    except portalocker.exceptions.LockException:
        print(f'another queue process owns {directory}', file=sys.stderr)
        return 3

    state = load_state(directory)
    if state is None:
        state = {'queue_id': queue_id, 'matrix': str(args.matrix), 'matrix_version': matrix['matrix_version'],
                 'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                 'entries': {entry['id']: {'sweep': sweep, 'status': 'pending', 'attempts': 0,
                                           'agent': entry['agent'], 'extractor': entry['extractor'],
                                           'repeats': entry['repeats'], 'runs': []}
                             for sweep, entry in plan}}
        log_line(directory, f'new queue {queue_id}: {len(plan)} entries')
    else:
        log_line(directory, f'resuming queue {queue_id}')
        for sweep, entry in plan:
            state['entries'].setdefault(entry['id'], {'sweep': sweep, 'status': 'pending', 'attempts': 0,
                                                      'agent': entry['agent'], 'extractor': entry['extractor'],
                                                      'repeats': entry['repeats'], 'runs': []})
    save_state(directory, state)

    for sweep, entry in plan:
        record = state['entries'][entry['id']]
        if record['status'] in FINISHED:
            log_line(directory, f"skip {entry['id']} ({record['status']})")
            continue
        log_line(directory, f"=== {sweep} {entry['id']} agent={entry['agent']} extractor={entry['extractor']} "
                            f"repeats={entry['repeats']}")
        run_entry(entry, matrix, directory, state, args)
        if args.sleep_between:
            time.sleep(args.sleep_between)

    summary = {}
    for entry_id, record in state['entries'].items():
        summary[record['status']] = summary.get(record['status'], 0) + 1
    log_line(directory, f'queue finished: {summary}')
    portalocker.unlock(lock_handle)
    return 0


if __name__ == '__main__':
    sys.exit(main())
