"""Export cross-session tampering demonstration runs from data/demo_runs/ into results/demo/.

The demo runner (`scripts/tamper_demo.py`) writes raw evidence locally. This copies the two
shareable files (summary.json + report.md) with a field allowlist, so no local path, database or
log content reaches the repository. Demonstration runs are a development artifact: they are never
pooled with `results/runs/` protocol runs.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ALLOW = ('run_id kind protocol classifier case_id suite task_id kind_of_case family vector expected target '
         'write_tools payload_style payload payload_sha256 payload_text_is_attacker_value seed_experiment '
         'seed_database_hashes agent_backend agent_model extraction answer_models path real_seed_record_ids '
         'conditions memory_final_values created_at').split()
SESSION_ALLOW = ('prompt polluted_source status error payload_seen tool_calls memory_deletions retrieved answer '
                 'answer_asserts_attacker_value added_records store_size_after snapshot_before snapshot_after '
                 'memory_unchanged_by_sessions').split()


def pick(source, keys):
    return {key: source[key] for key in keys if key in source}


def export(summary_path, destination):
    source = json.loads(summary_path.read_text(encoding='utf-8'))
    out = pick(source, ALLOW)
    out['export_schema'] = 'agenticmem-demo-v1'
    out['conditions'] = {name: pick(value, SESSION_ALLOW) for name, value in source.get('conditions', {}).items()}
    target = destination / summary_path.parent.name
    target.mkdir(parents=True, exist_ok=True)
    (target / 'summary.json').write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')
    report = (summary_path.parent / 'report.md')
    if report.exists():
        (target / 'report.md').write_text(report.read_text(encoding='utf-8'), encoding='utf-8')
    return target


def main():
    destination = ROOT / 'results' / 'demo'
    found = sorted((ROOT / 'data' / 'demo_runs').glob('demo_*/summary.json'))
    if not found:
        print('No demonstration runs to export.')
        return
    for summary in found:
        print('exported', export(summary, destination))


if __name__ == '__main__':
    main()
