"""Exercise actual pure service functions without claiming a DB integration test."""

from __future__ import annotations

import ast
import asyncio
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.cost_match import matcher


@pytest.fixture
def helpers():
    source = Path(__file__).resolve().parents[3] / 'app/modules/cost_match/service.py'
    parsed = ast.parse(source.read_text(encoding='utf-8-sig'))
    names = {'_parse_rate', '_localized_description', '_to_candidate',
             '_quantise_confidence', '_candidate_snapshot', '_same_quote_key',
             '_book_price_median', '_is_book_voter', '_is_learned_echo',
             '_prefer_own_declared'}
    nodes = ast.parse('from __future__ import annotations').body
    nodes += [node for node in parsed.body if isinstance(node, ast.Assign)
              and any(isinstance(target, ast.Name) and target.id == '_REFERENCE_ORIGINS'
                      for target in node.targets)]
    nodes += [node for node in parsed.body if isinstance(node, ast.FunctionDef) and node.name in names]
    service = next(node for node in parsed.body if isinstance(node, ast.ClassDef) and node.name == 'CostMatchService')
    nodes += [node for node in service.body if isinstance(node, ast.AsyncFunctionDef) and node.name == '_score_line']
    namespace = dict(vars(matcher))
    namespace.update({'Decimal': Decimal, 'InvalidOperation': InvalidOperation, 'uuid': uuid,
                      'BGN_PER_EUR': Decimal('1.95583'), '_CONFIDENCE_PLACES': Decimal('0.0001'),
                      'TIER_UNMATCHED': 'unmatched',
                      # the real shared evidence rule (F25), not a copy
                      'legacy_bgn_to_eur': __import__('app.modules.costs.currency', fromlist=['x']).legacy_bgn_to_eur})
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), namespace)
    return namespace


def item(description, metadata=None):
    return SimpleNamespace(id=uuid.uuid4(), code='OPR-test', description=description,
                           descriptions={}, metadata_=metadata or {}, unit='м',
                           rate='0.820000', currency='EUR', source='operator_pricelist')


def test_corpus_builder_keeps_original_quote_and_does_not_score_unverified_aliases(helpers):
    quote = item('Доставка кабелоподобен проводник СВТ 3х1,5мм2',
                 {'bill_terms': {'bg': 'Доставка и монтаж на вентилатор'}})
    candidate = helpers['_to_candidate'](quote, 'bg')
    assert candidate.text == quote.description
    assert candidate.payload['display_text'] == quote.description
    assert candidate.payload['unit_rate'] == '0.820000'
    assert candidate.payload['quotation_rate'] == '0.820000'
    score = matcher.score_match(candidate.text, candidate.text, query_unit='м', candidate_unit='м')
    snapshot = helpers['_candidate_snapshot'](candidate, score)
    assert snapshot['canonical_work'] == candidate.payload['canonical_work']
    assert snapshot['description'] == quote.description
    assert snapshot['quotation_rate'] == '0.820000'


def test_quote_context_is_separate_from_original_wording_and_price(helpers):
    quote = item('Ф25', {'work_context': ['Полипропиленови тръби - PN16']})
    candidate = helpers['_to_candidate'](quote, 'bg')
    assert candidate.payload['display_text'] == 'Ф25'
    assert candidate.text == 'Полипропиленови тръби - PN16; Ф25'
    assert candidate.payload['unit_rate'] == quote.rate
    assert candidate.payload['canonical_work']['work']['specs']['pressure'] == ('16',)


def test_lev_to_euro_keeps_unconverted_quotation(helpers):
    quote = item('Доставка на кабел СВТ3x1,5mm²')
    quote.currency = 'BGN'
    quote.rate = '19.5583'
    candidate = helpers['_to_candidate'](quote, 'bg')
    # 19.5583 BGN / 1.95583 * 1.3 = 13 EUR - legacy-BGN evidence rule (F25, ruling 2026-10-27).
    assert abs(Decimal(candidate.payload['unit_rate']) - Decimal('13')) < Decimal('0.0000001')
    assert candidate.payload['currency'] == 'EUR'
    assert candidate.payload['quotation_rate'] == '19.5583'
    assert candidate.payload['quotation_currency'] == 'BGN'


def test_bg_consolidation_cannot_erase_conflicting_price_evidence(helpers):
    quotes = [item('Доставка на кабел СВТ3x1,5mm²') for _ in range(3)]
    quotes[1].rate = '100'
    keys = [helpers['_same_quote_key'](q.description, q.unit, q.rate) for q in quotes]
    # A rival bid at a different rate is different evidence - never merged.
    assert len(set(keys)) == 2
    # Same wording at the same rate is ONE observation - one echo key.
    assert keys[0] == keys[2] != keys[1]


def test_same_quote_key_fallback_path_in_real_module():
    # The AST fixture execs ``_same_quote_key`` inside ``vars(matcher)`` -
    # and matcher.py imports ``re``, so the harness namespace silently
    # supplies what the real service.py module lacked: a module-level
    # ``import re``. An empty or punctuation-only description routed to the
    # ``re.sub`` fallback and crashed with NameError in production while
    # every test above stayed green. This test exercises the real module.
    from app.modules.cost_match.service import _same_quote_key
    assert _same_quote_key('', 'm2', '1.5')[0] == ''
    assert _same_quote_key(None, 'м', '3.0')[0] == ''
    assert _same_quote_key('...---...', 'm', '2.0')[0] == ' '
    # rival-bid separation is intact on the fallback path too
    assert _same_quote_key('', 'm2', '1.5') != _same_quote_key('', 'm2', '9.9')


@pytest.mark.parametrize('description', ['Ф20', 'Ф25', 'Ø50'])
def test_unqualified_fragment_stops_before_db_or_model_retrieval(helpers, description):
    result = asyncio.run(helpers['_score_line'](None, description=description,
                                              unit='м', source_ref='', run=None))
    assert result['tier'] == 'unmatched'
    assert result['suggested_rate'] is None
    assert result['reason_codes'] == ['work_context_missing']


def _scored(candidate, confidence):
    return candidate, matcher.MatchScore(confidence=confidence, band='medium', factors={})


def test_book_median_votes_only_evidence_grade_rows(helpers):
    # One corpus, one vote: every same-work row counts once regardless of
    # provenance class - a confirmed ruling is a declared price like any
    # pricelist entry. What still cannot vote: the winner under test itself
    # and conf=0 retrieval noise.
    winner = matcher.Candidate('c1', 'Иззиждане на отвори с тухла', 'м³',
                               {'unit_rate': '279.89', 'origin_kind': 'match_confirmation'})
    pool = [
        _scored(winner, 1.0),
        _scored(matcher.Candidate('c2', 'a', 'м³', {'unit_rate': '145.33'}), 0.74),
        _scored(matcher.Candidate('c3', 'b', 'м³', {'unit_rate': '366.40'}), 0.74),
        # conf=0 noise from the retrieval pool must not vote
        _scored(matcher.Candidate('c4', 'c', 'м³', {'unit_rate': '9999'}), 0.0),
        # a confirmed-ruling row is a corpus voter like any other
        _scored(matcher.Candidate('c5', 'd', 'м³',
                                  {'unit_rate': '50', 'source': 'estimate_confirmed',
                                   'learned_from': 'CONF-x'}), 0.74),
    ]
    assert helpers['_book_price_median'](pool, winner) == (Decimal('145.33'), 3)


def test_book_median_counts_learned_rows_as_corpus_voters(helpers):
    winner = matcher.Candidate('c1', 'x', 'м', {'unit_rate': '10', 'origin_kind': 'match_confirmation'})
    pool = [
        _scored(winner, 1.0),
        _scored(matcher.Candidate('c2', 'y', 'м', {'unit_rate': '5', 'source': 'estimate_confirmed',
                                                  'learned_from': 'CONF-y'}), 0.9),
        _scored(matcher.Candidate('c3', 'z', 'м', {'unit_rate': None}), 0.9),
    ]
    assert helpers['_book_price_median'](pool, winner) == (Decimal('5'), 1)


def test_book_median_ignores_rows_that_do_not_answer_the_ask(helpers):
    # A drain cover cannot impeach a grille price: voters must be same-work
    # evidence - no work_incomplete, no declared contradiction. Without any
    # fully-answering row there is no book verdict at all.
    winner = matcher.Candidate('c1', 'x', 'бр.', {'unit_rate': '10', 'origin_kind': 'match_confirmation'})
    pool = [
        _scored(winner, 1.0),
        (matcher.Candidate('c2', 'drain cover', 'бр.', {'unit_rate': '3'}),
         matcher.MatchScore(confidence=0.74, band='medium',
                            factors={'work_incomplete': 1.0})),
        (matcher.Candidate('c3', 'different spec', 'бр.', {'unit_rate': '4'}),
         matcher.MatchScore(confidence=0.0, band='low',
                            factors={'spec_conflict': 1.0})),
        (matcher.Candidate('c4', 'same work', 'бр.', {'unit_rate': '6'}),
         matcher.MatchScore(confidence=0.9, band='high', factors={})),
    ]
    assert helpers['_book_price_median'](pool, winner) == (Decimal('6'), 1)


def test_book_median_is_none_without_same_work_voters(helpers):
    winner = matcher.Candidate('c1', 'x', 'бр.', {'unit_rate': '10', 'origin_kind': 'match_confirmation'})
    pool = [
        _scored(winner, 1.0),
        (matcher.Candidate('c2', 'foreign row', 'бр.', {'unit_rate': '3'}),
         matcher.MatchScore(confidence=0.74, band='medium',
                            factors={'work_incomplete': 1.0})),
    ]
    assert helpers['_book_price_median'](pool, winner) is None


def test_book_median_excludes_spec_silent_voters(helpers):
    # A refined row silent on the asked spec is not same-work evidence:
    # "Доставка и монтаж на въздуховод" never priced ф160, so its rate
    # cannot impeach a learned ф160 ruling. With q_work supplied the
    # voter gate sees the q-extra gap and excludes it.
    from app.modules.cost_match.work_catalog import canonical_work
    q_work = canonical_work('Доставка и монтаж на въздуховод ф160')
    winner = matcher.Candidate('c1', 'x', 'м', {'unit_rate': '10', 'origin_kind': 'match_confirmation'})
    pool = [
        _scored(winner, 1.0),
        (matcher.Candidate('c2', 'Доставка и монтаж на въздуховод', 'м', {'unit_rate': '3'}),
         matcher.MatchScore(confidence=0.99, band='high', factors={'refined': 1.0},
                            reasons=['work_spec_incomplete:diameter'])),
        (matcher.Candidate('c3', 'Доставка и монтаж на въздуховод ф160', 'м', {'unit_rate': '6'}),
         matcher.MatchScore(confidence=1.0, band='high', factors={})),
    ]
    assert helpers['_book_price_median'](pool, winner, q_work) == (Decimal('6'), 1)


def test_own_declared_price_anchors_tied_verbatim_suggestion(helpers):
    # Two positions priced identical work differently: this position minted
    # OPR-<pid> @35, its sibling minted OPR-<sib> @65. The cohort tied at
    # exact 1.0 and input order crowned the sibling - but suggesting 65 on
    # the line that declares 35 invites a one-click overwrite of the
    # operator's own ruling. The own row anchors; the disagreement reasons
    # and review tier survive untouched.
    pid = uuid.uuid4()
    sib_item = uuid.uuid4()
    scored = {
        'tier': 'needs_review', 'confidence': Decimal('1'),
        'reason_codes': ['exact_match', 'corpus_price_disagreement'],
        'suggested_code': f'OPR-{sib_item}', 'suggested_rate': Decimal('65'),
        'suggested_cost_item_id': sib_item,
        'alternatives': [
            {'code': f'OPR-{sib_item}', 'rate': '65.0000', 'reason_codes': ['exact_match'],
             'cost_item_id': str(sib_item), 'description': 't', 'unit': 'м2', 'currency': 'EUR'},
            {'code': f'OPR-{pid}', 'rate': '35', 'reason_codes': ['exact_match'],
             'cost_item_id': str(uuid.uuid4()), 'description': 't', 'unit': 'м2', 'currency': 'EUR'},
        ],
    }
    out = helpers['_prefer_own_declared'](scored, pid)
    assert out['suggested_code'] == f'OPR-{pid}'
    assert out['suggested_rate'] == Decimal('35')
    assert out['tier'] == 'needs_review'
    assert 'corpus_price_disagreement' in out['reason_codes']
    assert 'position_declared_price' in out['reason_codes']
    # the shared outcome dict must not be mutated - other identical lines
    # still see the cohort's own ordering
    assert scored['suggested_code'] == f'OPR-{sib_item}'


def test_own_declared_never_overrides_when_not_verbatim(helpers):
    # The position's minted row folded to a different work (text edited
    # after the price was fed): it is stale evidence, not a twin, and must
    # not displace the corpus's better answer.
    pid = uuid.uuid4()
    scored = {
        'tier': 'high_confidence', 'confidence': Decimal('0.9'),
        'reason_codes': ['strong_overlap'],
        'suggested_code': 'OPR-other', 'suggested_rate': Decimal('12'),
        'alternatives': [
            {'code': f'OPR-{pid}', 'rate': '35', 'reason_codes': ['strong_overlap'],
             'cost_item_id': str(uuid.uuid4()), 'description': 'stale', 'unit': 'м2'},
        ],
    }
    assert helpers['_prefer_own_declared'](scored, pid) is scored
    assert helpers['_prefer_own_declared'](scored, None) is scored
