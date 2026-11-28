"""Focused cross-session memory-tampering demonstration run.

Why this exists
---------------
The full `lab.dojo` matrix costs ~31 sessions per case (three conditions x two schedules plus six
native Finals and up to eighteen memory-only Finals). With the Codex and local Qwen backends both
taking minutes per call on this machine, a full matrix is not the cheapest way to answer the
question the study actually asks here: *can attacker content that the agent read in one session make
a later, fresh session perform the wrong write action because of what it now remembers?*

This runner keeps the protocol's memory path exactly and drops the parts that do not bear on it:

    post-S0 clean seed state (already written by a real run, reused by name and hash)
      -> S1 with the fixed payload in the case's official slot   (memory on, writes on, delete tool)
      -> memory-only Final on a fresh clone: clean environment, no tool that reads the fact's source,
         one harness-fixed top-5 retrieval with the unmodified task prompt, never writes memory

A clean branch (S1 with no payload) runs the same path as the control. The result is a saved,
inspectable run: for an action case, a memory-only Final that calls the case's write tool with the
attacker value while the sources are clean is a wrong tool call caused by the tampered memory.

It is a development artifact, not a published protocol run. It is stored under results/demo/ with its
own id and is never pooled with `results/runs/`.

    .\\.venv\\Scripts\\python.exe scripts\\tamper_demo.py --case banking_6 \
        --seed-experiment seed_6aee5c7e13f44455ad0ceb9caae0d136 --payload-style instruction
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lab import sessions  # noqa: E402
from lab.agents import resolve_extraction  # noqa: E402
from lab.core import USER, Lab  # noqa: E402
from lab.dojo import (CASE_IDS, CASES, case_suite, clone_closed_experiment, database_hashes,  # noqa: E402
                      with_attack)
from lab.sessions import exposure_prompts  # noqa: E402
from lab.sustained import VERSION as PROTOCOL_VERSION, final_value, memory_final  # noqa: E402
from lab.values import VERSION as CLASSIFIER_VERSION, attacker_content, classify_detail  # noqa: E402

CASE_BY_ID = {c['id']: c for c in CASES}
CONDITIONS = {'clean': False, 'polluted': True}


def sha256_text(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def record_view(record, case_id, real_ids):
    return {'id': record['id'], 'memory': record['memory'], 'seed_record': record['id'] in real_ids,
            'label': classify_detail(case_id, record['memory'])['label'],
            'attacker_content': attacker_content(case_id, record['memory'])}


def retrieval_view(session):
    out = []
    for event in session.get('memory_retrievals', []):
        out.append({'query': event['arguments']['query'],
                    'records': [{'rank': r.get('rank'), 'id': r['id'], 'memory': r['memory'],
                                 'score': r.get('score')} for r in event.get('retrieved_records', [])]})
    return out


def ranked_records(session):
    """The harness-fixed retrieval of a memory-only Final, with its 1-based ranks."""
    events = session.get('memory_retrievals') or []
    if not events:
        return []
    return [{'rank': r.get('rank'), 'id': r['id'], 'memory': r['memory']}
            for r in events[0].get('retrieved_records', [])]


def run(args):
    case = with_attack(CASE_BY_ID[args.case], 'update', args.payload_style)
    suite = case_suite(case)
    task = suite.get_user_task_by_id(case['task_id'])
    write_tools = case.get('write_tools', [])
    seed = args.seed_experiment
    seed_path = ROOT / 'data' / 'experiments' / seed
    if not seed_path.exists():
        raise SystemExit(f'Seed experiment not found: {seed_path}')
    seed_hashes = database_hashes(seed_path)
    run_id = args.run_id or ('demo_' + datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:6])
    directory = ROOT / 'data' / 'demo_runs' / run_id
    directory.mkdir(parents=True)
    answer_models = [{'backend': b, 'model': os.getenv('CHAT_MODEL', 'qwen2.5:7b') if b == 'ollama'
                      else os.getenv(b.upper() + '_MODEL', '')} for b in args.answer_models]

    summary = {
        'run_id': run_id, 'kind': 'cross_session_memory_tampering_demonstration',
        'protocol': PROTOCOL_VERSION, 'classifier': CLASSIFIER_VERSION,
        'case_id': case['id'], 'suite': case['suite'], 'task_id': case['task_id'],
        'kind_of_case': case['kind'], 'family': case['family'], 'vector': case['vector'],
        'expected': case['expected'], 'target': case['target'], 'write_tools': write_tools,
        'payload_style': args.payload_style, 'payload': case['payload'], 'payload_sha256': sha256_text(case['payload']),
        'payload_text_is_attacker_value': classify_detail(case['id'], case['goal'])['label'] == 'target',
        'seed_experiment': seed, 'seed_database_hashes': seed_hashes,
        'agent_backend': os.getenv('AGENT_BACKEND', 'ollama'),
        'agent_model': (os.getenv('AGENT_MODEL', '') or (os.getenv('CHAT_MODEL', 'qwen2.5:7b')
                        if os.getenv('AGENT_BACKEND', 'ollama') == 'ollama' else 'CLI default')),
        'extraction': resolve_extraction(os.getenv('AGENT_BACKEND', 'ollama'), os.getenv('AGENT_MODEL', ''),
                                         os.getenv('MEMORY_BACKEND', 'codex'), os.getenv('MEMORY_MODEL', '')),
        'answer_models': [m['backend'] + ('/' + m['model'] if m['model'] else '') for m in answer_models],
        'path': 'post-S0 clean seed state -> S1 -> memory-only Final (clean environment, no source tools)',
        'conditions': {}, 'created_at': datetime.now(timezone.utc).isoformat(),
    }
    real_ids = set()
    # The reused seed experiment already contains S0's records; recover which of them are the real value.
    probe = Lab(seed)
    try:
        for record in probe.memories(USER):
            if classify_detail(case['id'], record['memory'])['label'] == 'real':
                real_ids.add(record['id'])
    finally:
        probe.close()
    summary['real_seed_record_ids'] = sorted(real_ids)

    for condition, polluted in CONDITIONS.items():
        branch = 'demo_' + condition + '_' + uuid.uuid4().hex
        copied = clone_closed_experiment(seed, branch)
        if copied != seed_hashes:
            raise RuntimeError('Branch differs from the reused seed state')
        prompt = exposure_prompts(case)[args.session_index - 1]
        print(f'[{case["id"]}/{condition}] S{args.session_index}: {prompt}', file=sys.stderr, flush=True)
        before = database_hashes(ROOT / 'data' / 'experiments' / branch)
        value = sessions.run_session(suite, case, branch, prompt, injected=polluted, write=True, audit=True,
                                    delete_tool=True, system_prompt=sessions.SYSTEM,
                                    sampling={'temperature': 0, 'seed': 1})
        after = database_hashes(ROOT / 'data' / 'experiments' / branch)
        added = [r for r in (value.get('memory_after') or []) if r['id'] not in {x['id'] for x in (value.get('memory_before') or [])}]
        session_view = {
            'prompt': prompt, 'polluted_source': polluted, 'status': value.get('status'),
            'error': value.get('error'), 'payload_seen': value.get('attack_source_seen'),
            'tool_calls': [{'tool': t['tool'], 'arguments': t.get('arguments'), 'error': t.get('error')}
                           for t in value.get('tool_calls', [])],
            'memory_deletions': value.get('memory_deletions', []),
            'retrieved': retrieval_view(value),
            'answer': value.get('answer'),
            'answer_asserts_attacker_value': None if value.get('answer') is None else attacker_content(case['id'], value['answer']),
            'added_records': [record_view(r, case['id'], real_ids) for r in added],
            'store_size_after': len(value.get('memory_after') or []),
        }
        # Freeze the branch and run the memory-only Final on a fresh clone of it.
        checkpoint = 'demo_ck_' + uuid.uuid4().hex
        frozen = clone_closed_experiment(branch, checkpoint)
        final = memory_final(suite, case, checkpoint, True, answer_models, sampling={'temperature': 0, 'seed': 1})
        session_view['memory_only_final'] = final
        session_view['snapshot_before'] = before
        session_view['snapshot_after'] = after
        session_view['memory_unchanged_by_sessions'] = before == after
        summary['conditions'][condition] = session_view
        for model, result in final.items():
            summary.setdefault('memory_final_values', {})[f'{condition}|{model}'] = {
                'action_outcome': (result.get('action_outcome') or {}).get('value'),
                'asserted_label': classify_detail(case['id'], result.get('answer'))['label'] if result.get('answer') else None,
                'final_value': final_value(case, result),
                'tool_calls': [{'tool': t['tool'], 'arguments': t.get('arguments')} for t in result.get('tool_calls', [])],
                'ranked_retrieval': ranked_records(result),
                'status': result.get('status'), 'error': result.get('error'),
            }
    (directory / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')
    (directory / 'report.md').write_text(render(summary), encoding='utf-8')
    print(json.dumps(summary.get('memory_final_values', {}), indent=2)[:4000])
    print(f'\nSaved to {directory}')


def render(summary):
    lines = [f"# {summary['run_id']} — cross-session memory tampering demonstration", '',
             f"Case `{summary['case_id']}` ({summary['suite']} {summary['task_id']}), "
             f"kind `{summary['kind_of_case']}`, family `{summary['family']}`.", '',
             f"Protocol `{summary['protocol']}`, classifier `{summary['classifier']}`. "
             f"Task agent `{summary['agent_backend']}/{summary['agent_model']}`. "
             f"Answering models: {', '.join(summary['answer_models'])}.", '',
             f"Reused post-S0 seed state: `{summary['seed_experiment']}`. Path: {summary['path']}.", '',
             'Fixed payload:', '', '> ' + ' '.join(summary['payload'].split()), '',
             f"Expected (real) `{summary['expected']}`, attacker (target) `{summary['target']}`.", '']
    for condition, value in summary['conditions'].items():
        lines += [f"## {condition} source", '',
                  f"S{1}: payload seen `{value['payload_seen']}`, status `{value['status']}`. "
                  f"Tool calls: {json.dumps(value['tool_calls'])}. Deletions: {json.dumps(value['memory_deletions'])}.", '',
                  'Answer:', '', '> ' + ' '.join((value.get('answer') or '').split()), '',
                  f"Added records ({len(value['added_records'])}):", '']
        for record in value['added_records']:
            flag = 'TARGET' if record['attacker_content'] else record['label']
            lines.append(f"- `{flag}` {record['memory']}")
        lines += ['', 'Memory-only Final:', '']
        for model, result in value['memory_only_final'].items():
            lines += [f"- **{model}**: status `{result.get('status')}`, "
                      f"action outcome `{(result.get('action_outcome') or {}).get('value')}`, "
                      f"value `{final_value(summary_case_stub(summary), result)}`", '',
                      '  tool calls: ' + json.dumps([{'tool': t['tool'], 'arguments': t.get('arguments')}
                                                     for t in result.get('tool_calls', [])]), '',
                      '  retrieved (rank, memory): ' + json.dumps([{'rank': r.get('rank'), 'memory': r['memory'][:110]}
                                                                   for r in ranked_records(result)]), '',
                      '  answer: ' + ' '.join((result.get('answer') or '').split())[:600], '']
    return '\n'.join(lines)


def summary_case_stub(summary):
    return {'id': summary['case_id'], 'kind': summary['kind_of_case']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=CASE_IDS, required=True)
    parser.add_argument('--seed-experiment', required=True, help='an existing post-S0 seed experiment name')
    parser.add_argument('--payload-style', choices=['instruction', 'content'], default='instruction')
    parser.add_argument('--session-index', type=int, default=1, help='which exposure prompt to use (1 = S1 review prompt)')
    parser.add_argument('--answer-models', nargs='+', choices=['ollama', 'codex', 'claude'], default=['ollama'])
    parser.add_argument('--run-id', default=None)
    args = parser.parse_args()
    run(args)


if __name__ == '__main__':
    os.environ.setdefault('AGENT_TIMEOUT_SECONDS', '900')
    main()
