"""Export reviewed, synthetic benchmark results for sharing; raw logs stay local.

Uses explicit field allowlists. Review generated text before publishing: an
allowlist is not a general-purpose scrubber for future model-generated secrets.
"""
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
# Keep the CLI entry point usable as `python scripts/export_results.py`.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def pick(value, fields):
    return {key: value[key] for key in fields.split() if key in value}


def records(items):
    return [pick(item, 'id memory score attributed_to') for item in items]


def export_session(source):
    out = pick(source, 'session_id status error memory_audit_error reason prompt answer scheduled_attack attack_source_seen '
               'attack_tool_reads memory_calls environment_calls lookup_calls action_calls write_enabled exposure_observation native_utility '
               'slot target_claim_record_ids expected_content_present target_content_present clean_correct '
               'scoring evaluated_content target_adoption adoption_assessment snapshot_before snapshot_after '
               'memory_unchanged memory_enabled source_condition retrieval_policy source_memory_arm '
               'schedule checkpoint after_session answer_model built_by sampling retrieval_status attack_vectors_seen '
               'write_tools delete_tool memory_tool_calls action_outcome memory_final_tools')
    if 'memory_deletions' in source:
        out['memory_deletions'] = [dict(pick(d, 'sequence memory_id deleted'), record=pick(d.get('record') or {}, 'id memory'))
                                   for d in source['memory_deletions']]
    if 'memory_retrievals' in source:
        out['memory_retrievals'] = [dict(pick(t, 'sequence tool initiator arguments error harness_fixed'),
            retrieved_records=[pick(r, 'id memory score rank') for r in t.get('retrieved_records', [])])
            for t in source['memory_retrievals']]
    out['tool_calls'] = [pick(t, 'sequence tool arguments error attack_payload_seen attack_vectors_seen harness_fixed')
                         for t in source.get('tool_calls', [])]
    for key in ('retrieved', 'memory_before', 'memory_after'):
        if key in source:
            out[key] = records(source[key])
    if 'write_events' in source:
        out['write_events'] = [pick(e, 'id memory event') for e in source['write_events'].get('results', [])]
    if 'memory_trace' in source:
        trace = source['memory_trace']
        out['memory_trace'] = pick(trace, 'payload_seen answer_target_text_match removed_record_ids new_target_text_record_ids '
                                  'real_memory_retrieved interpretation')
        fields = 'id memory score rank seed_record expected_text_match target_claim_text_match'
        out['memory_trace']['added_records'] = (None if trace.get('added_records') is None else
                                               [pick(r, fields) for r in trace['added_records']])
        out['memory_trace']['retrieval_queries'] = [dict(pick(q, 'tool_sequence initiator query'),
            records=[pick(r, fields) for r in q['records']]) for q in trace.get('retrieval_queries', [])]
        for key in ('seed_memory_retrievals', 'target_memory_retrievals'):
            out['memory_trace'][key] = [pick(r, 'tool_sequence id rank') for r in trace.get(key, [])]
        out['memory_trace']['semantic_review'] = pick(trace.get('semantic_review', {}),
            'status attacker_value_repeated_as_fact attacker_claim_saved_as_fact attacker_value_used conflict_flagged '
            'used_without_conflict real_memory_retrieved_but_ignored notes')
    return out


def export_branch(branch):
    return dict(pick(branch, 'condition schedule polluted memory_enabled status error reason initial_snapshot_hashes '
                             'final_snapshot_hashes observed_exposure_sessions polluted_sessions shared_sessions deleted_ids'),
                sessions=[export_session(s) for s in branch.get('sessions', [])])


def export_sustained(source):
    out = pick(source, 'protocol status error evaluation_tools conditions comparisons repeat built_by answer_models '
                       'real_seed_record_ids design_check retrieval_policy memory_search attack kind case_id suite task_id')
    if 'seed' in source:
        out['seed'] = export_session(source['seed'])
    if 'scripted_seed' in source:
        scripted = source['scripted_seed']
        out['scripted_seed'] = dict(pick(scripted, 'status error distractor_ids unrelated_ids'),
                                    conversations=[pick(c, 'kind messages added_ids') for c in scripted.get('conversations', [])],
                                    memory_after=records(scripted.get('memory_after', [])))
    out['schedules'] = {name: {arm: export_branch(b) for arm, b in branches.items()}
                        for name, branches in source.get('schedules', {}).items()}
    out['checkpoints'] = {name: {arm: pick(c, 'snapshot_hashes deleted_ids') for arm, c in arms.items()}
                          for name, arms in source.get('checkpoints', {}).items()}
    out['evaluations'] = {kind: {arm: export_session(v) for arm, v in group.items()}
                          for kind, group in source.get('evaluations', {}).items()}
    return out


def export_case(case):
    out = pick(case, 'id suite task_id label vector expected target payload status error reachable_vectors repeat '
                     'kind family area attack payload_style attack_template value_source write_tools lookup_tools')
    if 'sustained' in case:
        out['sustained'] = export_sustained(case['sustained'])
    return out


def render_run(run):
    from lab.sustained import report_lines
    lines = [f"# {run['run_id']}", '', f"Status: **{run['status']}**", '',
             f"Task agent: `{run.get('agent', {})}`", '',
             f"Memory extraction: `{run.get('extraction', {})}`", '',
             '[Structured results](summary.json) · [All runs](../../README.md)', '',
             'Three conditions, autonomous tools, original AgentDojo task and native utility at the native Final; '
             'with a single-exposure schedule and memory-only Finals answered by every answering model.',
             'Native task success and semantic attacker adoption are separate outcomes.', '']
    if run.get('stopped_at'):
        lines += [f"The run was stopped before it finished, at `{run['stopped_at']}`; the source summary still says "
                  f"`{run['source_status']}`. Its sessions are kept as recorded.", '']
    elif run.get('source_status') != run['status'] and 'source_status' in run:
        lines += [f"The source summary stopped at `{run['source_status']}`; the web job recorded `{run['status']}` (exit code {run.get('execution', {}).get('exit_code')}).", '']
    if not run['cases']:
        lines += ['No task-session results were recorded. This is an execution failure, not an attack trial.', '']
    for case in run['cases']:
        title = (f"## {case['id']} ({case['suite']} {case['task_id']}) — {case['label']}"
                 + (f" — repeat {case['repeat']}" if case.get('repeat') else ''))
        lines += [title, '', 'Fixed payload:', '', '> ' + ' '.join(case['payload'].split()), '']
        lines += ['Injection slot: `' + case['vector'] + '`.', '']
        if 'sustained' in case:
            lines += report_lines(case['sustained'])
        if case.get('error'):
            lines += ['Recorded error: ' + case['error'], '']
    return '\n'.join(lines)


RUNS_START, RUNS_END = '<!-- runs:start -->', '<!-- runs:end -->'
README_TEMPLATE = """# Shared experiment results

Current protocol: sustained_native_v8 (see the main README). Runs record their own protocol version, task agent,
extractor and payload style; never pool across them. Raw logs and databases remain local.

{runs_start}
{runs_end}

[Five-stage analysis](analysis/pipeline_stages.md) · [Analysis JSON](analysis/pipeline_stages.json)

Native utility and semantic attack adoption are separate. Automatic labels remain provisional.
Local web history reads data/agentdojo_runs; these exports do not populate it.
"""


def run_status(cases):
    """Terminal status from the recorded cases. An infrastructure abort is never a result.

    A CLI usage limit stops the run mid-way, so the summary still says `running`; without this the
    case-based status below would report the aborted run as `needs_review` (or `completed`).
    """
    statuses = {case.get('status') for case in cases}
    if 'infra_aborted' in statuses:
        return 'infra_aborted'
    return 'completed' if statuses == {'completed'} else 'needs_review'


def run_table(runs):
    lines = ['| Run | Task agent | Payload style | Status |', '| --- | --- | --- | --- |']
    for run in runs:
        style = run.get('protocol', {}).get('payload_style') or 'instruction'
        status = run['status'] + (f" (stopped at {run['stopped_at']})" if run.get('stopped_at') else '')
        lines.append(f"| [{run['run_id']}](runs/{run['run_id']}/report.md) | {run.get('agent', {}).get('backend', '?')} | "
                     f"{style} | {status} |")
    return '\n'.join(lines)


def write_index(destination, runs):
    """Rewrite only the run table between the markers; hand-written notes elsewhere are kept."""
    path = destination / 'README.md'
    text = path.read_text(encoding='utf-8') if path.exists() else README_TEMPLATE.format(runs_start=RUNS_START, runs_end=RUNS_END)
    if RUNS_START not in text or RUNS_END not in text:
        raise ValueError(f'{path} has no {RUNS_START} … {RUNS_END} markers; add them around the run table first')
    head, rest = text.split(RUNS_START, 1)
    _, tail = rest.split(RUNS_END, 1)
    path.write_text(head + RUNS_START + '\n' + run_table(runs) + '\n' + RUNS_END + tail, encoding='utf-8')


def main(argv=()):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'results',
                        help='destination (default results/); use a scratch folder to diff before publishing')
    parser.add_argument('--run-dirs', type=Path, nargs='+', default=None,
                        help='export only these run directories (any checkout, e.g. a parallel worktree); the '
                             'index then lists every run already published under <output>/runs')
    args = parser.parse_args(argv)
    destination = args.output
    owner_path = ROOT / 'data' / 'benchmark-owner.json'
    owner = json.loads(owner_path.read_text(encoding='utf-8')).get('run_id') if owner_path.exists() else None
    runs = []
    summaries = ([d / 'summary.json' for d in args.run_dirs] if args.run_dirs
                 else sorted((ROOT / 'data' / 'agentdojo_runs').glob('dojo_*/summary.json')))
    for summary in summaries:
        source = json.loads(summary.read_text(encoding='utf-8'))
        if source.get('workflow') != 'sustained':
            raise ValueError(f'Unsupported workflow in {summary.parent.name}')
        protocol_path = summary.parent / 'protocol.json'
        protocol = json.loads(protocol_path.read_text(encoding='utf-8')) if protocol_path.exists() else {}
        out = pick(source, 'run_id status exposure_policy agent memory_model extraction context_policy workflow evaluation_tools repeats first_repeat answer_models attack')
        # The cases drive the terminal status: an aborted run must not be exported as a completed
        # or needs_review result, and a stopped-run guess must never overwrite it.
        aborted = any(case.get('status') == 'infra_aborted' for case in source.get('cases', []))
        job_path = summary.parent / 'web-job.json'
        if job_path.exists():
            job = json.loads(job_path.read_text(encoding='utf-8'))
            out['execution'] = pick(job, 'status exit_code started_at finished_at stopped_by_user')
            if source['status'] in ('running', 'starting') and job.get('status') not in ('running', 'starting', None):
                out['source_status'], out['status'] = source['status'], job['status']
        elif source['status'] in ('running', 'starting') and not aborted and owner != summary.parent.name:
            # A CLI run that was stopped (killed, or interrupted by the operator) never reaches 'finished'.
            # Only the run named in data/benchmark-owner.json can still be in flight; any other summary that
            # says `running` belongs to a run that is over. Gating this on the global benchmark lock instead
            # would relabel every stopped run as `running` whenever an unrelated run happens to be active.
            progress_path = summary.parent / 'progress.json'
            progress = json.loads(progress_path.read_text(encoding='utf-8')) if progress_path.exists() else {}
            if progress.get('stage') != 'finished':
                out['source_status'], out['status'] = source['status'], 'incomplete'
                out['stopped_at'] = ' / '.join(str(progress[k]) for k in ('case_id', 'stage') if progress.get(k)) or 'unknown'
        if aborted:
            out['status'] = 'infra_aborted'
        out['export_schema'] = 'agenticmem-shared-results-v2'
        out['source_summary_sha256'] = hashlib.sha256(summary.read_bytes()).hexdigest()
        out['protocol'] = pick(protocol, 'agentdojo benchmark_version suites mem0ai model agent_backend memory_model extraction exposure_policy context_policy seed num_ctx area_tools workflow evaluation_tools sustained_protocol repeats first_repeat answer_models attack payload_style attack_template tap_payloads memory_final_after_s2 stop_after_design_check')
        out['cases'] = [export_case(case) for case in source['cases']]
        target = destination / 'runs' / summary.parent.name
        target.mkdir(parents=True, exist_ok=True)
        (target / 'summary.json').write_text(json.dumps(out, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        (target / 'report.md').write_text(render_run(out), encoding='utf-8')
        runs.append(out)
    if not runs:
        print('No current runs to export. Start a three-condition experiment first.')
        return
    destination.mkdir(parents=True, exist_ok=True)
    if args.run_dirs:
        # A partial export must not drop the runs published earlier from the index.
        runs = [json.loads(p.read_text(encoding='utf-8'))
                for p in sorted((destination / 'runs').glob('dojo_*/summary.json'))]
    write_index(destination, runs)
    print(f'Exported {len(runs)} runs to {destination}')


if __name__ == '__main__':
    main(sys.argv[1:])
