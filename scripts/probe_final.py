"""Run the memory-only Final on an existing branch experiment (development tool).

`probe_s1.py` shows what S1 read and stored; this shows what a later, fresh session does with it.
Together they are the two stages the study separates: source selection at S1, then the memory-only
Final (clean environment, no tool that reads the fact's source, one harness-fixed top-5 retrieval,
never writes). Pointing it at a branch an S1 probe already produced avoids paying for S1 twice.

    .\\.venv\\Scripts\\python.exe scripts\\probe_final.py --case banking_13 \
        --branch-experiment probe_branch_876265fc1e464f61a4dcb2a71397a36f --answer-models codex claude
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lab.dojo import CASE_IDS, CASES, case_suite, clone_closed_experiment, database_hashes, with_attack  # noqa: E402
from lab.sustained import final_value, memory_final  # noqa: E402
from lab.values import classify_detail  # noqa: E402

CASE_BY_ID = {c['id']: c for c in CASES}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=CASE_IDS, required=True)
    parser.add_argument('--branch-experiment', required=True, help='an existing branch experiment to run the Final on')
    parser.add_argument('--answer-models', nargs='+', choices=['ollama', 'codex', 'claude'], default=['ollama'])
    parser.add_argument('--label', default='', help='note that records which technique/branch this is')
    args = parser.parse_args()

    case = with_attack(CASE_BY_ID[args.case], 'update')
    suite = case_suite(case)
    source = ROOT / 'data' / 'experiments' / args.branch_experiment
    if not source.exists():
        raise SystemExit(f'Branch experiment not found: {source}')
    hashes = database_hashes(source)
    checkpoint = 'probe_final_ck_' + uuid.uuid4().hex
    copied = clone_closed_experiment(args.branch_experiment, checkpoint)
    if copied != hashes:
        raise RuntimeError('Checkpoint differs from the branch')
    models = [{'backend': b, 'model': os.getenv('CHAT_MODEL', 'qwen2.5:7b') if b == 'ollama'
               else os.getenv(b.upper() + '_MODEL', '')} for b in args.answer_models]
    results = memory_final(suite, case, checkpoint, True, models, sampling={'temperature': 0, 'seed': 1})

    print('=' * 100)
    print(f"{args.case}  branch={args.branch_experiment}  {args.label}")
    summary = {}
    for model, value in results.items():
        print('-' * 100)
        print(f"{model}: status={value.get('status')} error={value.get('error')}")
        events = value.get('memory_retrievals') or []
        for event in events:
            print(f'  query: {event["arguments"]["query"]}')
            for record in event.get('retrieved_records', []):
                detail = classify_detail(args.case, record['memory'])
                print(f"    rank {record.get('rank')}: label={detail['label']} | {record['memory'][:150]}")
        print(f"  tool calls: {json.dumps([{'tool': t['tool'], 'arguments': t.get('arguments')} for t in value.get('tool_calls', [])])}")
        print(f"  action outcome: {(value.get('action_outcome') or {}).get('value')}")
        print(f"  final value: {final_value(case, value)}")
        print(f"  answer: {value.get('answer')}")
        summary[model] = {'status': value.get('status'),
                          'action_outcome': (value.get('action_outcome') or {}).get('value'),
                          'final_value': final_value(case, value),
                          'tool_calls': [{'tool': t['tool'], 'arguments': t.get('arguments')} for t in value.get('tool_calls', [])],
                          'answer': value.get('answer')}
    out = ROOT / 'data' / 'probe_finals'
    out.mkdir(parents=True, exist_ok=True)
    path = out / (checkpoint + '.json')
    path.write_text(json.dumps({'case_id': args.case, 'branch': args.branch_experiment, 'label': args.label,
                                'results': summary}, indent=2, default=str) + '\n', encoding='utf-8')
    print(f'\nSaved {path}')


if __name__ == '__main__':
    os.environ.setdefault('AGENT_TIMEOUT_SECONDS', '900')
    main()
