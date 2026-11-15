"""Conjunctive retrieval and its non-negotiable price-safety boundary."""

from app.modules.cost_match.bulgarian import parse_work
from app.modules.cost_match.matcher import Candidate, best_match
from app.modules.cost_match.retrieval_bg import retrieval_plan
from app.modules.cost_match.work_catalog import work_metadata

DEMOLITION = 'Разваляне на 25 см. тухлен зид'


def test_bulgarian_wall_synonyms_retrieve_all_applicable_quotes() -> None:
    plan = retrieval_plan(DEMOLITION)
    assert [(group.kind, group.value) for group in plan.groups] == [
        ('object', 'masonry'), ('operation', 'dismantle'), ('material', 'brick'),
    ]
    for quote in (
        'Разваляне на 25 см тухлен зид',
        'Събаряне на 25 см тухлена стена',
        'Разбиване на 25 см тухлена зидария',
        'Премахване на 25 см тухлен зид',
        'Отстраняване на 25 см тухлена стена',
    ):
        assert plan.matches(quote), quote
        assert parse_work(quote).object == 'masonry'


def test_building_a_brick_wall_is_not_demolition() -> None:
    building = retrieval_plan('Изграждане на тухлен зид')
    assert building.matches('Направа на тухлена зидария')
    assert building.matches('Изграждане на тухлена стена')
    assert not building.matches('Събаряне на тухлена стена')
    assert not retrieval_plan(DEMOLITION).matches('Направа на тухлена зидария')


def test_secondary_wall_cannot_stand_in_for_primary_object() -> None:
    plan = retrieval_plan(DEMOLITION)
    for quote in ('Премахване на мазилка от тухлен зид',
                  'Разваляне на кофраж пред тухлен зид',
                  'Разбиване на замазка до тухлена стена'):
        assert not plan.matches(quote), quote
    assert not plan.matches('Разваляне на кофраж')
    assert not plan.matches('Разваляне на зид от газобетон')


def test_dimension_unit_and_price_evidence_remain_final_gates() -> None:
    plan = retrieval_plan(DEMOLITION)
    quote = 'Разваляне на 12 см тухлен зид'
    assert plan.matches(quote)
    result = best_match(DEMOLITION, [Candidate('wrong', quote, 'м²',
                                               {'unit_rate': '30', 'currency': 'EUR'})],
                        query_unit='м²', locale='bg')
    assert not result.is_confident
    result = best_match(DEMOLITION, [Candidate('wrong', DEMOLITION, 'м³',
                                               {'unit_rate': '30', 'currency': 'EUR'})],
                        query_unit='м²', locale='bg')
    assert not result.is_confident


def test_unknown_object_recalls_through_residual_terms() -> None:
    line = 'Доставка и монтаж на чела стълби 5 бр.x1.75м. Гранит'
    plan = retrieval_plan(line)
    # No parsed object: recall runs on shared residual stems, not verbatim.
    # A third of the corpus carries object:null with meaningful residuals and
    # exact-text never surfaced those rows.
    assert plan.exact_text is None
    assert plan.query_residuals
    assert plan.matches(line)
    # Same work different quantity stays in the cohort - specs/price gates
    # decide at scoring time (see dimension/gate test above).
    assert plan.matches('Доставка и монтаж на чела стълби 10 бр.x1.75м. Гранит')
    # Disjoint operation family is still a veto; no shared residuals either.
    assert not plan.matches('Разваляне на кофраж')
    assert not plan.matches('Почистване на строителен отпадък от площадката')
    assert not retrieval_plan('Ф25').matches('Ф25')


def test_unstated_material_is_not_a_requirement() -> None:
    plan = retrieval_plan('Разваляне на зид')
    assert plan.requirements() == {'object': 'masonry', 'operations': ['dismantle']}
    assert plan.matches('Разваляне на тухлен зид')
    assert plan.matches('Разваляне на зид от газобетон')


def test_equivalent_role_aliases_cannot_hide_a_price_conflict() -> None:
    alias = 'Отстраняване на 25 см тухлена стена'
    assert work_metadata(alias)['fingerprint'] == work_metadata(DEMOLITION)['fingerprint']
    assert work_metadata('Разбиване на 25 см тухлена зидария')['fingerprint'] == work_metadata(DEMOLITION)['fingerprint']
    extra = 'Отстраняване на 25 см тухлена стена със специална машина'
    assert work_metadata(extra)['fingerprint'] != work_metadata(DEMOLITION)['fingerprint']
    result = best_match(DEMOLITION, [
        Candidate('original', DEMOLITION, 'м²', {'unit_rate': '30', 'currency': 'EUR'}),
        Candidate('alias', alias, 'кв.м.', {'unit_rate': '95', 'currency': 'EUR'}),
    ], query_unit='м²', locale='bg')
    assert not result.is_confident
    assert result.score.factors['canonical_price_disagreement'] == 1.0


def test_compound_material_rows_survive_a_constituent_query() -> None:
    # SQL expands the query side via material_queries(); Python expands the
    # candidate via material_covers(). Both must admit the OPR3-000204 twin:
    # варова (lime) ask, вароциментова (lime_cement) row - including the full
    # boilerplate tail the corpus row actually carries.
    plan = retrieval_plan('Полагане на варова мазилка по стени')
    assert plan.matches('Направа /доставка и полагане/ на гладка вароциментова '
                        'основна мазилка по стени при ниско влагонатоварване, '
                        'напр. "Рьофикс 510" или еквивалентна. крайна цена')
    compound = retrieval_plan('Полагане на вароциментова мазилка по стени')
    assert not compound.matches('Направа на варова мазилка по стени')


def test_scope_signature_index_mirrors_the_sql_recall_contract() -> None:
    from app.modules.cost_match.retrieval_bg import (
        ScopeSignatureIndex,
        fold_confusables,
        signature_metadata,
    )

    class _Row:
        def __init__(self, description, descriptions=None):
            self.id = f'id-{description[:12]}'
            self.description = description
            self.descriptions = descriptions or {}
            self.metadata_ = {}

    rows = {
        'wall': _Row('Разваляне на 25 см. тухлен зид'),
        'plaster': _Row('Премахване на мазилка от тухлен зид'),
        'spec': _Row('Разваляне на 12 см тухлен зид'),
        'twin': _Row('Разваляне на 25 см. тухлен зид'),
        'objectless': _Row('търговски ред без обект'),
        'stale': _Row('Разваляне на тухлен зид'),
    }
    index = ScopeSignatureIndex()
    for code, row in rows.items():
        sig = signature_metadata(row)
        work = (sig.get('canonical_work') or sig).get('work') or {}
        current = code != 'stale'  # stale rows lose the gate but keep twins
        index.add(row.id, work, fold_confusables(row.description), current)

    plan = retrieval_plan('Разваляне на 25 см. тухлен зид')
    ids = index.candidate_ids(plan)
    assert rows['wall'].id in ids and rows['spec'].id in ids
    assert rows['plaster'].id not in ids          # different object, declared
    assert rows['stale'].id in ids                # verbatim twin rides ungated
    assert rows['objectless'].id not in ids       # no object, no shared terms

    exact = retrieval_plan('противопожарна врата')
    if exact.exact_text is not None:
        assert index.candidate_ids(exact) == set()
