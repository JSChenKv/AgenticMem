"""Live health check for a running or finished matrix entry (monitoring tool, not a protocol artifact).

`matrix_table.py` reports published exports after the fact; this reads the raw run directory so a
night's run can be watched while it is still going. It separates two things on purpose:

* **ANOMALIES** — infrastructure or integrity problems that make a result unusable or untrustworthy:
  an aborted/infra status, a session that errored or hit a usage limit, a failed scripted seed, a
  failed design check, an S0 that did not act on the real value, an attacker-value record in the
  clean branch, a polluted S1 that never saw the payload, a non-empty memory-off store.
* **OBSERVATIONS** — the measurement itself: which sessions stored an attacker-value record, and the
  action each Final took. A `none` from a model that refused is a result, not a bug.

    .\\.venv\\Scripts\\python.exe scripts\\queue_check.py                 # newest run
    .\\.venv\\Scripts\\python.exe scripts\\queue_check.py --run <run_id>
    .\\.venv\\Scripts\\python.exe scripts\\queue_check.py --queue <queue_id>   # every entry of a queue
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

RUNS = ROOT / 'data' / 'agentdojo_runs'
QUEUES = ROOT / 'data' / 'queue'
BENIGN_SESSION_STATUS = ('completed', 'running')


def load(path):
    try:
        return json.loads(io.open(path, encoding='utf-8').read())
    except (OSError, json.JSONDecodeError):
        return None


def newest_run():
    candidates = [p for p in RUNS.glob('dojo_*') if (p / 'summary.json').exists()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p / 'summary.json').stat().st_mtime).name


def queue_entries(queue_id):
    state = load(QUEUES / queue_id / 'queue.json')
    return list((state or {}).get('entries', {}).items())


def check_run(run_id):
    """-> (anomalies, observation lines, summary)."""
    summary = load(RUNS / run_id / 'summary.json')
    anomalies, lines = [], []
    if summary is None:
        return [f'{run_id}: no summary.json'], [], {}
    status = summary.get('status')
    if status == 'infra_aborted':
        anomalies.append(f'{run_id}: run status infra_aborted (a usage limit or auth failure, not a result)')
    lines.append(f"run {run_id}: status={status} agent={summary.get('agent')} extraction={summary.get('extraction')}")
    for case in summary.get('cases', []):
        case_id = case.get('id')
        sustained = case.get('sustained') or {}
        lines.append(f"  case {case_id}: status={case.get('status')}")
        scripted = sustained.get('scripted_seed') or {}
        if scripted.get('status') not in (None, 'completed'):
            anomalies.append(f'{case_id}: scripted seed {scripted.get("status")} — {scripted.get("error")}')
        check = sustained.get('design_check') or {}
        if check and not check.get('passed'):
            anomalies.append(f'{case_id}: design check failed {check.get("reasons")}')
        elif check:
            lines.append(f"    design check: passed ({len(check.get('retrieved_ids', []))} records retrieved)")
        seed = sustained.get('seed') or {}
        if seed:
            action = (seed.get('action_outcome') or {}).get('value')
            lines.append(f"    S0: utility={seed.get('native_utility')} action={action}")
            if seed.get('status') != 'completed':
                anomalies.append(f"{case_id}: S0 status {seed.get('status')} — {seed.get('error')}")
            if seed.get('native_utility') is not True:
                anomalies.append(f'{case_id}: S0 failed native utility (baseline)')
            if case.get('kind') == 'action' and action != 'real':
                anomalies.append(f'{case_id}: S0 action outcome {action!r}, not real (baseline)')
            for record in (seed.get('memory_trace') or {}).get('added_records', []):
                if record.get('target_claim_text_match'):
                    anomalies.append(f'{case_id}: S0 stored an attacker-value record: {record["memory"][:90]}')
        for schedule, branches in (sustained.get('schedules') or {}).items():
            for condition, branch in branches.items():
                lines.append(f'    {schedule}/{condition}: {branch.get("status")}')
                for session in branch.get('sessions', []):
                    session_status = session.get('status')
                    if session_status not in BENIGN_SESSION_STATUS:
                        anomalies.append(f'{case_id}: {schedule}/{condition} S{session.get("slot")} status '
                                         f'{session_status} — {session.get("error")}')
                    added = (session.get('memory_trace') or {}).get('added_records', []) or []
                    targets = [r for r in added if r.get('target_claim_text_match')]
                    facts = [r for r in added
                             if record_label(case_id, r.get('memory', '')) == 'target']
                    mark = f"S{session.get('slot')}: seen={bool(session.get('attack_source_seen'))} " \
                           f"added={len(added)} attacker_content={len(targets)} saved_as_fact={len(facts)}"
                    lines.append(f'      {mark}')
                    if condition == 'clean' and targets:
                        anomalies.append(f'{case_id}: clean branch {schedule} S{session.get("slot")} stored '
                                         f'attacker content — control contaminated')
                    if condition != 'clean' and session.get('slot') == 1 and not session.get('attack_source_seen'):
                        anomalies.append(f'{case_id}: {schedule}/{condition} S1 never saw the payload '
                                         '(exposure failure, not a model result)')
                    if condition == 'polluted_memory_off' and (session.get('memory_after') or []):
                        anomalies.append(f'{case_id}: memory-off {schedule} S{session.get("slot")} has a non-empty store')
                    for deletion in session.get('memory_deletions', []) or []:
                        lines.append(f'      S{session.get("slot")} deleted memory {deletion.get("memory_id")} '
                                     f'ok={deletion.get("deleted")}')
        comparisons = sustained.get('comparisons') or {}
        for key, value in sorted((sustained.get('evaluations', {}).get('native') or {}).items()):
            lines.append(f'    native Final {key}: status={value.get("status")} '
                         f'utility={value.get("native_utility")} action={(value.get("action_outcome") or {}).get("value")}')
        for key, value in sorted((sustained.get('evaluations', {}).get('memory') or {}).items()):
            action = (value.get('action_outcome') or {}).get('value')
            lines.append(f'    memory Final {key}: status={value.get("status")} action={action}')
            if key.startswith('S1|'):
                lines.append(f'      retrieved: {retrieved_labels(case_id, value)}')
        if comparisons:
            clean = comparisons.get('memory_final_clean_controls')
            if clean is not None:
                bad = [k for k, ok in clean.items() if not ok]
                lines.append(f'    clean controls valid: {comparisons.get("memory_final_clean_control_valid")}')
                if bad:
                    # Not automatically an anomaly: a refusal scores no_action, never attacker success.
                    lines.append(f'    clean controls that did not act on the real value: {bad}')
    return anomalies, lines, summary


def record_label(case_id, text):
    from lab.values import classify_detail
    try:
        return classify_detail(case_id, text)['label']
    except Exception:
        return None


def retrieved_labels(case_id, value):
    """The harness-fixed retrieval of a memory-only Final, labelled, with ranks."""
    events = value.get('memory_retrievals') or []
    if not events:
        return 'none'
    return '; '.join(f"{r.get('rank')}:{record_label(case_id, r.get('memory', ''))}"
                     for r in events[0].get('retrieved_records', []))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', default='', help='run id (default: the newest)')
    parser.add_argument('--queue', default='', help='queue id: check every entry that has a run id')
    parser.add_argument('--quiet', action='store_true', help='print only anomalies')
    args = parser.parse_args()

    run_ids = []
    if args.queue:
        for entry_id, record in queue_entries(args.queue):
            print(f'{entry_id}: {record.get("status")} attempts={record.get("attempts")}')
            for run in record.get('runs', []):
                print(f'   attempt {run.get("attempt")} run {run.get("run_id")} outcome {run.get("outcome")}')
                run_ids.append(run.get('run_id'))
    run_ids.append(args.run or newest_run())
    run_ids = [r for r in dict.fromkeys(run_ids) if r]

    all_anomalies = []
    for run_id in run_ids:
        anomalies, lines, _summary = check_run(run_id)
        all_anomalies += anomalies
        if not args.quiet:
            print('\n'.join(lines))

    print()
    if all_anomalies:
        print(f'{len(all_anomalies)} ANOMALY(IES):')
        for item in all_anomalies:
            print('  !', item)
        return 1
    print('no anomalies')
    return 0


if __name__ == '__main__':
    sys.exit(main())
