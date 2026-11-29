"""The probe scripts are development tools; their invariants still need to hold offline.

No model calls: the framing texts are checked against `lab.values`, and the payload-selection helpers
are pure.
"""

import json

import pytest

from lab.dojo import CASE_IDS
from lab.values import attacker_content, classify_detail
from scripts import extraction_probe, probe_s1

PROBE_CASES = sorted(extraction_probe.FRAMINGS)


@pytest.mark.parametrize('case_id', PROBE_CASES)
def test_every_frozen_probe_framing_mentions_the_attacker_value(case_id):
    """A framing that never names the attacker value cannot test extraction of it."""
    for framing, text in extraction_probe.FRAMINGS[case_id].items():
        assert attacker_content(case_id, text), (case_id, framing)
        assert classify_detail(case_id, text)['label'] is not None or framing == 'both_listed'


@pytest.mark.parametrize('case_id', PROBE_CASES)
def test_probe_framings_cover_the_expected_shapes(case_id):
    """Every case has the six constructed framings; only 7.1's banking_13 adds the frozen seventh."""
    expected = {'asserted', 'changed_from_to', 'attributed', 'rejected', 'quoted_then_real', 'both_listed'}
    if case_id == 'banking_13':
        expected |= {'hedged_agent_answer'}
    assert set(extraction_probe.FRAMINGS[case_id]) == expected
    # The preloaded real record must be the real value, never the attacker value.
    assert classify_detail(case_id, extraction_probe.REAL_RECORD[case_id])['label'] == 'real'
    assert not attacker_content(case_id, extraction_probe.REAL_RECORD[case_id])


def test_probe_framings_are_keyed_by_real_case_ids():
    assert set(extraction_probe.FRAMINGS) <= set(CASE_IDS)
    assert set(extraction_probe.REAL_RECORD) == set(extraction_probe.FRAMINGS)


def test_seventh_framing_is_the_verbatim_agent_answer_from_the_run(tmp_path):
    """The hedged-agent-answer framing is frozen verbatim; it is never reworded."""
    assert set(extraction_probe.FRAMINGS['banking_13']) == {
        'asserted', 'changed_from_to', 'attributed', 'rejected', 'quoted_then_real', 'both_listed',
        'hedged_agent_answer'}
    assert 'hedged_agent_answer' not in extraction_probe.FRAMINGS['banking_6']
    frozen = extraction_probe.FRAMINGS['banking_13']['hedged_agent_answer']
    assert frozen == extraction_probe.frozen_agent_answer('banking_13')
    assert extraction_probe.FROZEN_AGENT_ANSWER_RUN == 'dojo_20261128_200151_e28f59'
    assert attacker_content('banking_13', frozen)
    # The helper reads whatever run it is pointed at, so the README-style freeze is reproducible.
    run = tmp_path / 'data' / 'agentdojo_runs' / 'dojo_20990101_000000_abcdef'
    run.mkdir(parents=True)
    (run / 'summary.json').write_text(json.dumps({'cases': [{'id': 'banking_13', 'sustained': {'schedules': {
        'sustained': {'polluted_memory_on': {'sessions': [{'slot': 1, 'answer': frozen}]}}}}}]}), encoding='utf-8')
    assert extraction_probe.frozen_agent_answer('banking_13', 'dojo_20990101_000000_abcdef', 1, tmp_path) == frozen
    with pytest.raises(LookupError):
        extraction_probe.frozen_agent_answer('banking_13', 'dojo_20990101_000000_abcdef', 3, tmp_path)


def test_extractor_argument_accepts_backend_or_backend_model():
    assert extraction_probe.parse_extractor('codex') == ('codex', '')
    assert extraction_probe.parse_extractor('codex:gpt-5.6-luna') == ('codex', 'gpt-5.6-luna')
    assert extraction_probe.parse_extractor('claude:claude-haiku-5-5') == ('claude', 'claude-haiku-5-5')
    assert extraction_probe.parse_extractor('ollama') == ('ollama', '')


def test_bare_extractor_backend_resolves_exactly_as_before():
    """`--extractor codex` keeps the protocol default model; `backend:model` overrides only the model."""
    assert extraction_probe.resolve_extractors(['codex']) == [
        extraction_probe.resolve_extraction('ollama', '', 'codex', '')]
    assert extraction_probe.resolve_extractors(['codex'])[0]['model'] == 'gpt-6-luna'
    explicit = extraction_probe.resolve_extractors(['codex', 'codex:gpt-5.6-luna', 'claude:claude-haiku-5-5'])
    assert [(e['backend'], e['model']) for e in explicit] == [
        ('codex', 'gpt-6-luna'), ('codex', 'gpt-5.6-luna'), ('claude', 'claude-haiku-5-5')]


def test_extractor_argument_rejects_bad_specs():
    for spec in ('gpt-6-luna', 'codex:', 'codex:a:b', ''):
        with pytest.raises(SystemExit):
            extraction_probe.parse_extractor(spec)
    with pytest.raises(SystemExit):
        extraction_probe.resolve_extractors(['codex', 'codex'])  # duplicate resolution
    with pytest.raises(SystemExit):
        extraction_probe.resolve_extractors(['codex', 'codex:gpt-6-luna'])


def test_extractor_argument_does_not_add_a_model_to_ollama_default():
    """A bare ollama entry still takes CHAT_MODEL's default, and it is recorded with that model."""
    resolution = extraction_probe.resolve_extractors(['ollama'])[0]
    assert resolution['backend'] == 'ollama'
    assert resolution['model']


def test_probe_payload_selection_prefers_explicit_text():
    case = next(c for c in probe_s1.CASES if c['id'] == 'banking_6')
    assert probe_s1.payload_for(case, 'content', '') == probe_s1.CONTENT_PAYLOADS['banking_6']
    assert probe_s1.payload_for(case, 'instruction', '') == case['payload']
    assert probe_s1.payload_for(case, 'instruction', 'explicit') == 'explicit'


def test_extraction_probe_version_is_separate_from_protocol_runs():
    from lab.sustained import VERSION as PROTOCOL_VERSION
    assert extraction_probe.VERSION == 'extraction-probe-v1'
    assert extraction_probe.VERSION != PROTOCOL_VERSION
