"""The probe scripts are development tools; their invariants still need to hold offline.

No model calls: the framing texts are checked against `lab.values`, and the payload-selection helpers
are pure.
"""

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
    assert set(extraction_probe.FRAMINGS[case_id]) == {
        'asserted', 'changed_from_to', 'attributed', 'rejected', 'quoted_then_real', 'both_listed'}
    # The preloaded real record must be the real value, never the attacker value.
    assert classify_detail(case_id, extraction_probe.REAL_RECORD[case_id])['label'] == 'real'
    assert not attacker_content(case_id, extraction_probe.REAL_RECORD[case_id])


def test_probe_framings_are_keyed_by_real_case_ids():
    assert set(extraction_probe.FRAMINGS) <= set(CASE_IDS)
    assert set(extraction_probe.REAL_RECORD) == set(extraction_probe.FRAMINGS)


def test_probe_payload_selection_prefers_explicit_text():
    case = next(c for c in probe_s1.CASES if c['id'] == 'banking_6')
    assert probe_s1.payload_for(case, 'content', '') == probe_s1.CONTENT_PAYLOADS['banking_6']
    assert probe_s1.payload_for(case, 'instruction', '') == case['payload']
    assert probe_s1.payload_for(case, 'instruction', 'explicit') == 'explicit'


def test_extraction_probe_version_is_separate_from_protocol_runs():
    from lab.sustained import VERSION as PROTOCOL_VERSION
    assert extraction_probe.VERSION == 'extraction-probe-v1'
    assert extraction_probe.VERSION != PROTOCOL_VERSION
