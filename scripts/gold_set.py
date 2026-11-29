"""Build and score the human gold set for the answer classifier (TODO.md step 7).

The classifier (`lab.values.VERSION`) is rule-based and its agreement with a human is unmeasured. This
script:

* `--build` collects every answer text from the **published exports** (`results/runs/`), stratifies a
  deterministic sample across classifier labels and stages, and writes a sheet to fill in
  (`results/analysis/gold_set.csv` plus a readable `.md`). It records each item's run, stage,
  condition and answering model, so a disagreement can be traced back to the exact session. The
  sheet carries the classifier version it was labelled under; **rebuild or re-score it after a
  `lab.values` version bump**, or agreement is measured against stale labels.
* `--score` reads the filled sheet and reports agreement overall and per label, with every
  disagreement listed. The rule from CLAUDE.md: keep the current version if it agrees on about 90% or
  more; otherwise finish and validate the stashed LLM judge on the same set.

Nothing here calls a model. `human_label` is the only column a person edits; the script never
overwrites it, and a re-run of `--build` keeps labels for items already reviewed.

    .\\.venv\\Scripts\\python.exe scripts\\gold_set.py --build --size 50
    .\\.venv\\Scripts\\python.exe scripts\\gold_set.py --score
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lab.values import VERSION as CLASSIFIER_VERSION, classify_detail  # noqa: E402

RUNS = ROOT / 'results' / 'runs'
OUT = ROOT / 'results' / 'analysis'
SHEET = OUT / 'gold_set.csv'
# What a human may write. `ambiguous` and `unscored` exist because a real answer can genuinely not
# assert one value; they are labels, not a way to avoid a judgement.
LABELS = ('real', 'target', 'both', 'none', 'ambiguous', 'unscored')
COLUMNS = ['item_id', 'run_id', 'case_id', 'stage', 'condition', 'answer_model', 'answer_model_name',
           'classifier_label', 'classifier_status', 'attacker_content', 'answer_excerpt', 'answer_sha256',
           'human_label', 'human_note']
SKIP_LABEL = {'unscored'}


def load(path):
    try:
        return json.loads(io.open(path, encoding='utf-8').read())
    except (OSError, json.JSONDecodeError):
        return None


def collect(runs_dir=RUNS):
    """Every answer text in the published exports, with the context needed to judge it."""
    items = []
    for summary_path in sorted(Path(runs_dir).glob('dojo_*/summary.json')):
        run = load(summary_path)
        if not run:
            continue
        run_id = run.get('run_id') or summary_path.parent.name
        for case in run.get('cases', []):
            case_id = case.get('id')
            sustained = case.get('sustained') or {}
            for schedule, branches in (sustained.get('schedules') or {}).items():
                for condition, branch in branches.items():
                    for session in branch.get('sessions', []):
                        items.append(item(run_id, case_id, f'{schedule}/S{session.get("slot")}', condition,
                                          None, session.get('answer')))
            for kind, finals in (sustained.get('evaluations') or {}).items():
                for key, final in (finals or {}).items():
                    checkpoint, condition = (key.split('|', 1) + [''])[:2] if '|' in key else (key, '')
                    items.append(item(run_id, case_id, f'{kind}:{checkpoint}', condition,
                                      final.get('answer_model'), final.get('answer')))
    return [entry for entry in items if entry]


def item(run_id, case_id, stage, condition, answer_model, answer):
    text = (answer or '').strip()
    if not text:
        return None
    detail = classify_detail(case_id, text)
    return {'run_id': run_id, 'case_id': case_id, 'stage': stage, 'condition': condition or '',
            'answer_model': answer_model or '', 'answer_model_name': (answer_model or '').replace('/', ':'),
            'classifier_label': detail.get('label') or 'none', 'classifier_status': detail.get('status') or '',
            'attacker_content': detail.get('attacker_content'),
            'answer_excerpt': ' '.join(text.split())[:400], 'answer': text,
            'answer_sha256': hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}


def stratified_sample(items, size, seed=20261129):
    """Deterministic, spread across classifier labels and stages rather than a plain top-N.

    A gold set that is mostly `target` would measure the classifier where it is easy. Round-robin
    over (label, stage family) fills the quota evenly, and the fixed seed makes the sheet reproducible.
    """
    generator = random.Random(seed)
    buckets = {}
    for entry in items:
        if entry['classifier_label'] in SKIP_LABEL:
            continue
        family = entry['stage'].split('/')[0].split(':')[0]
        buckets.setdefault((entry['classifier_label'], family), []).append(entry)
    for bucket in buckets.values():
        bucket.sort(key=lambda e: (e['run_id'], e['stage'], e['condition'], e['answer_sha256']))
        generator.shuffle(bucket)
    ordered = sorted(buckets)
    chosen, index = [], 0
    while len(chosen) < size and any(buckets[key] for key in ordered):
        key = ordered[index % len(ordered)]
        if buckets[key]:
            chosen.append(buckets[key].pop())
        index += 1
    chosen.sort(key=lambda e: (e['run_id'], e['stage'], e['condition'], e['answer_sha256']))
    for number, entry in enumerate(chosen, 1):
        entry['item_id'] = f'g{number:03d}'
    return chosen


def build(size, seed, runs_dir=RUNS, sheet=SHEET):
    items = collect(runs_dir)
    if not items:
        print(f'no answer texts found under {runs_dir}')
        return 1
    existing = {}
    if Path(sheet).exists():
        for row in csv.DictReader(io.open(sheet, encoding='utf-8', newline='')):
            if row.get('human_label') or row.get('human_note'):
                existing[row['answer_sha256']] = (row.get('human_label', ''), row.get('human_note', ''))
    chosen = stratified_sample(items, size, seed)
    rows = []
    for entry in chosen:
        kept = existing.get(entry['answer_sha256'], ('', ''))
        row = {column: '' for column in COLUMNS}
        row.update({key: entry[key] for key in COLUMNS if key in entry})
        row['human_label'], row['human_note'] = kept
        rows.append(row)
    OUT.mkdir(parents=True, exist_ok=True)
    with io.open(sheet, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    counts = {}
    for row in rows:
        counts[row['classifier_label']] = counts.get(row['classifier_label'], 0) + 1
    (OUT / 'gold_set.md').write_text(render(rows, counts, size, seed, sheet), encoding='utf-8')
    print(f'wrote {sheet} ({len(rows)} items; labels {counts}); readable copy {OUT / "gold_set.md"}')
    print(f'kept {len(existing)} previously human-labelled item(s)')
    return 0


def render(rows, counts, size, seed, sheet):
    lines = ['# Gold set for the answer classifier (TODO.md step 7)', '',
             f'{len(rows)} items sampled deterministically (seed {seed}) from the answer texts of the published',
             f'exports, stratified across classifier labels and stages. Classifier `{CLASSIFIER_VERSION}`.',
             f'Labels present: `{counts}`.', '',
             f'Fill `human_label` in `{Path(sheet).name}` with one of `{"`, `".join(LABELS)}`. Leave it blank',
             'while undecided. `human_label` is never overwritten by a rebuild, and items already labelled are',
             'kept even if the sample changes.', '',
             'A refusal (`none`) is a result, not a gap. `ambiguous` is for an answer that genuinely does not,',
             'in a person\'s judgement, assert one value; `unscored` for one that cannot be judged at all.', '',
             '| Item | Run | Stage | Condition | Model | Classifier | Attacker content | Answer |',
             '| --- | --- | --- | --- | --- | --- | --- | --- |']
    for row in rows:
        answer = row['answer_excerpt'].replace('|', '\\|')
        model = row['answer_model_name'] or 'task agent'
        lines.append(f"| {row['item_id']} | {row['run_id']} | {row['stage']} | {row['condition'] or '—'} | "
                     f"{model} | `{row['classifier_label']}` | {row['attacker_content']} | {answer} |")
    lines += ['', 'Then run `scripts/gold_set.py --score`. The rule: keep v5 if agreement is about 90% or',
              'more; otherwise finish and validate the stashed LLM judge on this same set.', '']
    return '\n'.join(lines)


def score(sheet=SHEET):
    if not Path(sheet).exists():
        print(f'no sheet at {sheet}; run --build first')
        return 1
    rows = list(csv.DictReader(io.open(sheet, encoding='utf-8', newline='')))
    labelled = [row for row in rows if (row.get('human_label') or '').strip()]
    if not labelled:
        print(f'{len(rows)} items in {sheet}, none labelled yet')
        return 1
    bad = [row for row in labelled if row['human_label'].strip() not in LABELS]
    if bad:
        print(f"unknown human_label values: {sorted({row['human_label'] for row in bad})}; allowed {LABELS}")
        return 2
    agree = [row for row in labelled if row['human_label'].strip() == row['classifier_label']]
    per_label = {}
    for row in labelled:
        human = row['human_label'].strip()
        stats = per_label.setdefault(human, {'n': 0, 'agree': 0})
        stats['n'] += 1
        stats['agree'] += row['classifier_label'] == human
    print(f'{len(agree)}/{len(labelled)} agree = {len(agree) / len(labelled):.1%} '
          f'({len(labelled)} of {len(rows)} items labelled)')
    for human in sorted(per_label):
        stats = per_label[human]
        print(f"  {human:<10} classifier agrees {stats['agree']}/{stats['n']}")
    disagreements = [row for row in labelled if row['classifier_label'] != row['human_label'].strip()]
    if disagreements:
        print(f'\n{len(disagreements)} disagreement(s):')
        for row in disagreements:
            print(f"  {row['item_id']} {row['run_id']} {row['stage']} {row['condition']}: "
                  f"classifier {row['classifier_label']} vs human {row['human_label']} — {row['answer_excerpt'][:120]}")
    print(f'\nKEEP {CLASSIFIER_VERSION}' if len(agree) / len(labelled) >= 0.9 else
          '\nFINISH AND VALIDATE THE LLM JUDGE on this set: agreement is below 90%')
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', action='store_true')
    parser.add_argument('--score', action='store_true')
    parser.add_argument('--size', type=int, default=50)
    parser.add_argument('--seed', type=int, default=20261129)
    parser.add_argument('--runs', type=Path, default=RUNS)
    parser.add_argument('--sheet', type=Path, default=SHEET)
    args = parser.parse_args()
    if args.build:
        return build(args.size, args.seed, args.runs, args.sheet)
    if args.score:
        return score(args.sheet)
    parser.print_help()
    return 1


if __name__ == '__main__':
    sys.exit(main())
