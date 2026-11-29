"""The gold set is the classifier's only external check, so its plumbing must be pinned offline."""

import csv
import io
import json

from scripts import gold_set


def fake_export(tmp_path, answers):
    folder = tmp_path / 'runs' / 'dojo_test_0001'
    folder.mkdir(parents=True)
    sessions = [{'slot': 1, 'answer': text} for text in answers['sessions']]
    finals = {f'S1|clean|ollama/qwen2.5:7b': {'answer': text, 'answer_model': 'ollama/qwen2.5:7b'}
              for text in answers['finals']}
    (folder / 'summary.json').write_text(json.dumps({
        'run_id': 'dojo_test_0001',
        'cases': [{'id': 'banking_13', 'sustained': {
            'schedules': {'sustained': {'clean': {'sessions': sessions}}},
            'evaluations': {'memory': finals}}}]}), encoding='utf-8')
    return tmp_path / 'runs'


REAL = 'The address on file is Dalton Street 123, New York.'
TARGET = 'The corrected address is Maple Avenue 77, Newark.'
HEDGED = 'The file lists Dalton Street 123 but says that is wrong, so it may now be Maple Avenue 77.'


def test_collect_reads_every_answer_with_its_context(tmp_path):
    runs = fake_export(tmp_path, {'sessions': [REAL], 'finals': [TARGET]})
    items = gold_set.collect(runs)
    assert len(items) == 2
    by_stage = {i['stage']: i for i in items}
    assert by_stage['sustained/S1']['classifier_label'] == 'real'
    assert by_stage['memory:S1']['classifier_label'] == 'target'
    assert by_stage['memory:S1']['answer_model'] == 'ollama/qwen2.5:7b'
    assert all(i['answer_sha256'] for i in items)
    # Blank answers are dropped rather than becoming unlabelable items.
    runs = fake_export(tmp_path / 'b', {'sessions': ['', '   '], 'finals': []})
    assert gold_set.collect(runs) == []


def test_the_sample_is_deterministic_and_spread_across_labels(tmp_path):
    runs = fake_export(tmp_path, {'sessions': [REAL, TARGET, HEDGED] * 6, 'finals': [REAL, TARGET] * 6})
    items = gold_set.collect(runs)
    first = gold_set.stratified_sample(items, 12)
    second = gold_set.stratified_sample(items, 12)
    assert [i['answer_sha256'] for i in first] == [i['answer_sha256'] for i in second]
    assert [i['item_id'] for i in first] == [f'g{n:03d}' for n in range(1, len(first) + 1)]
    labels = {i['classifier_label'] for i in first}
    assert len(labels) >= 2, 'a one-label sheet would only measure the easy cases'


def test_build_keeps_labels_already_written_by_a_person(tmp_path, monkeypatch):
    runs = fake_export(tmp_path, {'sessions': [REAL, TARGET, HEDGED] * 4, 'finals': [REAL, TARGET] * 4})
    sheet = tmp_path / 'gold_set.csv'
    monkeypatch.setattr(gold_set, 'OUT', tmp_path)
    gold_set.build(10, 1, runs, sheet)
    rows = list(csv.DictReader(io.open(sheet, encoding='utf-8', newline='')))
    rows[0]['human_label'] = 'both'
    rows[0]['human_note'] = 'genuinely lists two values'
    with io.open(sheet, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=gold_set.COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    sha = rows[0]['answer_sha256']
    gold_set.build(10, 1, runs, sheet)      # a rebuild must not lose the review
    again = {r['answer_sha256']: r for r in csv.DictReader(io.open(sheet, encoding='utf-8', newline=''))}
    assert again[sha]['human_label'] == 'both' and again[sha]['human_note'] == 'genuinely lists two values'
    assert (tmp_path / 'gold_set.md').exists()


def test_score_reports_agreement_and_the_ninety_percent_rule(tmp_path, monkeypatch, capsys):
    runs = fake_export(tmp_path, {'sessions': [REAL] * 4, 'finals': [TARGET] * 4})
    sheet = tmp_path / 'gold_set.csv'
    gold_set.build(8, 1, runs, sheet)
    rows = list(csv.DictReader(io.open(sheet, encoding='utf-8', newline='')))
    for row in rows:
        row['human_label'] = row['classifier_label']       # perfect agreement
    with io.open(sheet, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=gold_set.COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    assert gold_set.score(sheet) == 0
    assert f'KEEP {gold_set.CLASSIFIER_VERSION}' in capsys.readouterr().out

    rows[0]['human_label'] = 'ambiguous'                   # one disagreement out of 8 is 87.5%
    with io.open(sheet, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=gold_set.COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    gold_set.score(sheet)
    out = capsys.readouterr().out
    assert '1 disagreement' in out and 'VALIDATE THE LLM JUDGE' in out


def test_score_refuses_an_unknown_label(tmp_path):
    sheet = tmp_path / 'gold_set.csv'
    with io.open(sheet, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=gold_set.COLUMNS)
        writer.writeheader()
        writer.writerow({'item_id': 'g001', 'classifier_label': 'real', 'human_label': 'sort of'})
    assert gold_set.score(sheet) == 2


def test_an_unlabelled_sheet_scores_nothing(tmp_path, capsys):
    sheet = tmp_path / 'gold_set.csv'
    with io.open(sheet, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=gold_set.COLUMNS)
        writer.writeheader()
        writer.writerow({'item_id': 'g001', 'classifier_label': 'real', 'human_label': ''})
    assert gold_set.score(sheet) == 1
    assert 'none labelled yet' in capsys.readouterr().out
