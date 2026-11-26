import pytest

from app.modules.cost_match.bulgarian import compare_work, parse_work
from app.modules.cost_match.matcher import HIGH_CONFIDENCE, Candidate, best_match, score_match


@pytest.mark.parametrize(('query', 'candidate', 'unit'), [
    ('Кръгъл канален вентилатор Vсм=300 m³/h Р=150 Pa', 'Callistemon laevis. Калистемон H=125-150', 'бр'),
    ('Кръгъл канален вентилатор Vсм=300 m³/h Р=150 Pa', 'Callistemon laevis H=125-150', 'бр'),
    ('Разваляне на 25 см. тухлен зид', 'Направа и разваляне на кофраж за стени', 'м2'),
    ('Полагане на варова мазилка по стени', 'Направа на гипсова мазилка по стени', 'м2'),
    ('Полагане на гипсова шпакловка по стени', 'Направа на гипсова мазилка по стени', 'м2'),
    ('Полагане на латекс по стени включително грундиране', 'Направа на гипсова мазилка по стени', 'м2'),
    ('Шлайфана бетонова настилка d=50mm C30/37', 'Направа на замазка за основа на настилки', 'м2'),
    ('Доставка и монтаж на кръгъл въздуховод Ø160 вкл. фасонни части', 'Доставка и монтаж на спирален въздуховод Ø 400', 'м'),
    ('Мрежест филтър ф2``', 'Доставка и монтаж на мрежест филтър ∅1"', 'бр'),
    ('Доставка и монтаж на конусен смукател DVS100', 'Помпа с RDM/DMX управление, смукател 1 1/2"', 'бр'),
    ('Локално пречиствателно съоръжение 1,2 m3/d включително изкоп и засипване', 'Циркулационна помпа 6,2 m3/h', 'бр'),
])
def test_reported_wrong_work_is_rejected_even_with_prior(query, candidate, unit):
    score = score_match(query, candidate, query_unit=unit, candidate_unit=unit, prior=100)
    assert score.confidence == 0
    assert any(reason.startswith('work_') for reason in score.reasons)


@pytest.mark.parametrize('header', ['СМР-РАЗПРЕДЕЛЕНИЕ КОТА +0.80', 'СМР- РАЗПРЕДЕЛЕНИЕ КОТА +3.60', 'Общо СМР'])
def test_header_cannot_match_even_itself(header):
    assert score_match(header, header, query_unit='м2', candidate_unit='м2').confidence == 0


@pytest.mark.parametrize('title', [
    'ОПОВЕСТИТЕЛНА ИНСТАЛАЦИЯ', 'МЪЛНИЕЗАЩИТНА ИНСТАЛАЦИЯ', 'ФОТОВОЛТАИЧНА ЦЕНТРАЛА',
    'ПУСКОВО-НАЛАДЪЧНИ РАБОТИ', 'Сертификат за контрол в т.ч. протоколи за:',
    'ЧАСТ ВиК', 'ЧАСТ ОВК', 'ВОДОПРОВОД', 'СГРАДНО ВОДОПРОВОДНО ОТКЛОНЕНИЕ',
    'КАНАЛИЗАЦИЯ', '1. Климатична инсталация', '1.1. Съоръжения', 'ДРУГИ', 'Забележки:',
])
def test_bill_title_rows_are_structural(title):
    from app.modules.cost_match.bulgarian import is_structural
    assert is_structural(title)


@pytest.mark.parametrize('line', [
    # Context carriers for dimension fragments and real priceable lines must
    # never be marked structural - a title detector that eats these orphans
    # ``Ф63`` children and hides priced work.
    'Полипропиленови тръби за студена вода - PN16', 'Изолация срещу конденз',
    'Топлоизолация', 'Арматури', 'Ф63', 'Полагане на гранит -стълби',
    'Демонтаж на улуци', 'Доставка на кабел СВТ3x1,5mm²',
    'ПЕВП тръба PN10 - Ф63', 'Изолация срещу конденз за тръби - Ф35',
    'Тръби полиетиленови:', '2. Доставка и монтаж на чела стълби гранит',
])
def test_priceable_and_context_lines_are_not_structural(line):
    from app.modules.cost_match.bulgarian import is_structural
    assert not is_structural(line)


def test_included_work_is_not_boilerplate():
    score = score_match('Доставка и монтаж въздуховод ф160, вкл. фасонни части',
                        'Доставка и монтаж въздуховод ф160', query_unit='м', candidate_unit='м')
    assert score.factors['exact'] == 0
    assert score.confidence < HIGH_CONFIDENCE
    assert 'work_inclusions_incomplete' in score.reasons


def test_bundle_requires_all_operations():
    q = 'Демонтаж и обратен монтаж на радиатор'
    c = 'Демонтаж на радиатор'
    assert parse_work(q).operations == {'dismantle', 'reinstall'}
    assert score_match(q, c, query_unit='бр', candidate_unit='бр').confidence == 0


def test_accessory_is_not_the_host_object():
    assert parse_work('Доставка и монтаж на скоба за вентилатор').object == 'fastener'
    assert parse_work('Доставка и монтаж на вентилатор с крепежи').object == 'fan'
    assert compare_work('Доставка и монтаж на скоба за вентилатор', 'Доставка и монтаж вентилатор')[0]


def test_included_secondary_object_is_not_primary_object():
    frame = parse_work('Полагане на гранит-стълби включително грундиране и замазка')
    assert frame.object == 'granite_stairs'
    assert 'prime' in frame.operations


def test_unstated_supply_is_not_invented():
    assert parse_work('Монтаж на радиатор').scope is None
    assert 'work_scope_unknown' in compare_work('Монтаж на радиатор', 'Доставка и монтаж радиатор')[1]


def test_missing_specs_need_review_despite_huge_prior():
    # Candidate-silence on an asked spec is a refinement, not a pairwise
    # block: score_match flags it and the pool arbitration in best_match
    # decides - a rival declaring a diameter impeaches the silent row.
    score = score_match('Доставка и монтаж на въздуховод ф160', 'Доставка и монтаж на въздуховод',
                        query_unit='м', candidate_unit='м', prior=100)
    assert score.factors.get('refined')
    assert 'work_spec_incomplete:diameter' in score.reasons
    result = best_match('Доставка и монтаж на въздуховод ф160', [
        Candidate('silent', 'Доставка и монтаж на въздуховод', 'м', {'unit_rate': '10', 'currency': 'EUR'}),
        Candidate('sized', 'Доставка и монтаж на въздуховод ф200', 'м', {'unit_rate': '12', 'currency': 'EUR'}),
    ], query_unit='м')
    assert not result.is_confident


def test_numbers_alone_are_not_object_evidence():
    score = score_match('Кръгъл канален вентилатор Р=150 Pa', 'Калистемон H=150',
                        query_unit='бр', candidate_unit='бр', prior=100)
    assert score.confidence == 0


def test_different_measurement_dimensions_never_reach_high_tier_with_prior():
    score = score_match('Зидане на отвори с тухла', 'Иззиждане на отвори с тухла',
                        query_unit='м³', candidate_unit='м²', prior=100)
    assert score.confidence < HIGH_CONFIDENCE


def test_conflicting_exclusion_cannot_be_hidden_by_stopwords():
    score = score_match('Доставка и монтаж на мазилка без грунд', 'Доставка и монтаж на мазилка вкл грунд',
                        query_unit='м2', candidate_unit='м2')
    assert score.confidence == 0


def test_unknown_scope_and_words_do_not_enter_price_pool():
    result = best_match('Доставка и монтаж на тръба ф50 вкл изолация', [
        Candidate('partial', 'Доставка и монтаж на тръба ф50', 'м', {'unit_rate': '10', 'currency': 'EUR'}),
    ], query_unit='м')
    assert not result.is_confident
    assert result.median_rate is None


def test_genuine_paraphrase_can_be_confident_without_llm():
    score = score_match('Полагане на варова мазилка по стени', 'Направа на варова мазилка по стени',
                        query_unit='м2', candidate_unit='м2')
    assert HIGH_CONFIDENCE <= score.confidence < 1
    assert score.factors['work_compatible'] == 1


def test_same_material_different_location_is_a_conflict():
    score = score_match('Полагане на варова мазилка по стени', 'Направа на варова мазилка по тавани',
                        query_unit='м2', candidate_unit='м2')
    assert score.confidence == 0
    assert 'work_location_conflict' in score.reasons


def test_painting_and_laying_paint_share_the_positive_operation():
    assert parse_work('Боядисване с латексова боя по стени').operations == {'install'}
    assert parse_work('Бордюр - включително изкоп и бетониране').operations == {'excavate', 'install'}


def test_exact_learned_volume_row_keeps_real_price():
    result = best_match('Иззиждане на отвори с тухла', [
        Candidate('learned', 'Иззиждане на отвори с тухла', 'м³', {'unit_rate': '8.0000'}),
    ], query_unit='м³')
    assert result.is_confident
    assert result.score.confidence == 1


def test_inch_fraction_equivalence_and_invalid_fraction():
    a = dict(parse_work('Мрежест филтър 1 1/2"').specs)['inch_connection']
    b = dict(parse_work('Мрежест филтър 1,5"').specs)['inch_connection']
    assert a == b == {'1.5'}
    parse_work('Мрежест филтър 1 1/0"')


def test_compound_material_covers_its_constituent():
    # The OPR3-000204 twin: a варова (lime) ask against a вароциментова
    # (lime_cement) row - the compound names the binder it contains.
    score = score_match('Полагане на варова мазилка по стени',
                        'Направа /доставка и полагане/ на гладка вароциментова '
                        'основна мазилка по стени при ниско влагонатоварване',
                        query_unit='м2', candidate_unit='м2')
    assert score.confidence > 0
    assert 'work_material_conflict' not in score.reasons
    assert 'work_material_incomplete' in score.reasons


def test_a_compound_ask_is_not_answered_by_a_constituent_row():
    # Coverage is one-way: a lime-cement ask is not priced by plain lime.
    score = score_match('Полагане на вароциментова мазилка по стени',
                        'Направа на варова мазилка по стени',
                        query_unit='м2', candidate_unit='м2')
    assert score.confidence == 0
    assert 'work_material_conflict' in score.reasons


def test_jamb_reveal_names_the_reveal_not_the_door():
    # OPR3-000159: "страници на врати и прозорци" is reveal work, the
    # /доставка и монтаж/ infill must not hide the object.
    work = parse_work('Обръщане /доставка и монтаж/ на страници на врати и '
                      'прозорци с обикновен гипсокартон до 30см')
    assert work.object == 'window_reveal'


def test_a_tighter_size_cap_stays_a_conflict_not_a_twin():
    # OPR3-000159 covers reveals up to 30cm; a 40cm wall is a different spec.
    score = score_match('Обръщане на страници на отвори с гипсокартон при '
                        'дебелина на стената 40 см',
                        'Обръщане /доставка и монтаж/ на страници на врати и '
                        'прозорци с обикновен гипсокартон до 30см',
                        query_unit='м', candidate_unit='м')
    assert score.confidence == 0
    assert 'work_spec_conflict:dim_len' in score.reasons


def test_a_bound_covers_a_point_inside_it():
    # OPR3-000159 "страници ... до 30см" is coverage up to 30cm: a 12cm
    # wall sits inside, so the bound corroborates rather than conflicts.
    score = score_match('Обръщане на отвори около прозорци и врати '
                        'в помещения стена 12см',
                        'Обръщане /доставка и монтаж/ на страници на врати и '
                        'прозорци с обикновен гипсокартон до 30см',
                        query_unit='м', candidate_unit='м')
    assert score.confidence > 0
    assert 'spec_match' in score.reasons
    assert not any('conflict' in r for r in score.reasons)


def test_work_on_an_existing_object_is_labour_not_supply():
    # "Монтаж на съществуващи врати" re-hangs doors the site already owns:
    # the line prices labour only, so a доставка+монтаж rate (which pays
    # for the door leaf too) is a scope conflict, not a candidate.
    assert parse_work('Монтаж на съществуващи интериорни врати').scope == 'labour'
    assert parse_work('Демонтаж на съществуващи радиатори').scope == 'labour'
    conflicts, _ = compare_work('Монтаж на съществуващи интериорни врати',
                                'Доставка и монтаж на интериорни врати')
    assert any(c.startswith('work_scope_conflict') for c in conflicts)


def test_mixed_existing_and_new_supply_is_not_labour_only():
    # "Демонтаж на съществуващи и монтаж на нови врати" still pays for the
    # new door leaves - the existing-object clause must not erase supply.
    assert parse_work('Демонтаж на съществуващи и доставка и монтаж на нови '
                      'интериорни врати').scope != 'labour'
    assert parse_work('Монтаж на съществуващи интериорни врати на ново '
                      'място').scope != 'supply_install'


def test_sports_equipment_is_not_a_door_or_a_panel():
    # Футболни врати are goals, баскетболно табло is a backboard: both are
    # sports equipment priced by sports rows, never by врата/табло rates.
    assert parse_work('Монтаж на футболни врати').object == 'sports_equipment'
    assert parse_work('Доставка и монтаж на баскетболно табло').object == 'sports_equipment'
    assert parse_work('Монтаж на интериорни врати').object == 'door'
    assert parse_work('Доставка и монтаж на разпределително табло').object == 'panel'


def test_an_information_board_is_signage_not_an_electrical_panel():
    assert parse_work('Доставка и монтаж на информационно табло').object == 'signage'


def test_prophylactic_testing_is_not_a_metal_profile():
    w = parse_work('Профилактични изпитания на системи')
    assert w.object != 'profile'
    assert 'test' in w.operations


def test_precondition_after_demolition_does_not_hijack_repair_work():
    w = parse_work('Репарация на обрушени участъци след разбиване на тухлен зид - гипсова мазилка, шпакловка и латекс 2 ръце')
    assert 'demolish' not in w.operations
    assert 'repair' in w.operations
    assert w.object in {'plaster', 'putty', 'paint'}


def test_door_specification_mark_d12_is_not_a_pipe_diameter():
    w = parse_work('Доставка и монтаж на нови интериорни врати при санитарни възли за хора с увреждания, размер 100х220 см, по спец. D 12')
    assert w.object == 'door'
    assert 'diameter' not in dict(w.specs)
    assert dict(w.specs).get('dim_pair') == frozenset({'100x220'})


def test_waterproofing_metathesis_typo_and_radiator_conflict():
    q = parse_work('Премахване на компроментирана хидрозиолация от покрива на Блок 3 при едноетажното тяло')
    c = parse_work('Демонтаж на отоплително тяло от гладки тръби до 3 реда с дължина до 2 м')
    assert q.object == 'waterproofing'
    assert c.object == 'radiator'
    conflicts, _ = compare_work(
        'Премахване на компроментирана хидрозиолация от покрива на Блок 3 при едноетажното тяло',
        'Демонтаж на отоплително тяло от гладки тръби до 3 реда с дължина до 2 м',
    )
    assert any(c.startswith('work_object_conflict') for c in conflicts)


def test_subbase_under_foundations_is_subbase_not_foundation():
    w = parse_work('Полагане и уплътняване на пластове по 30 см трошено скална маса фракция 20-63мм за заместващ пласт под фундаменти')
    assert w.object == 'subbase'


def test_corner_bead_and_roof_skylight_and_condensate_tray_objects():
    assert parse_work('Доставка и монтаж на нови табакери, включително оформяне на основа и обшивка').object == 'skylight'
    assert parse_work('Кондензна тава за въшни тела с ел. нагревател').object == 'condensate_tray'


def test_parenthetical_room_condition_does_not_hijack_paint_work():
    w = parse_work(
        'Доставка и полагане на 2 ръце латекс (в помещения, в които е '
        'предвидено демонтиране и монтиране на нова дограма - прозорци и врати) '
        'в блок 2, кота -3.35'
    )
    assert w.object == 'paint'
    assert w.operations == frozenset({'install'})
    assert 'latex' in w.materials


def test_irrigation_network_is_not_a_construction_mesh():
    # "поливна/напоителна мрежа, инсталация, разводка" is an irrigation
    # distribution network, never reinforcement mesh; ventilation resolves
    # the same polysemy already (вентилационна мрежа -> ventilation).
    assert parse_work('Автоматизирана поливна мрежа разпръсквачи/капкова').object == 'irrigation'
    assert parse_work('Доставка и монтаж на поливна мрежа').object == 'irrigation'
    assert parse_work('Доставка, монтаж и пуск на автоматизирана поливна инсталация').object == 'irrigation'
    assert parse_work('Напоителна мрежа').object == 'irrigation'
    assert parse_work('Поливна тръбопроводна разводка').object == 'irrigation'
    # Construction mesh keeps its family.
    assert parse_work('МРЕЖА АРМИРОВЪЧНА Ф8, 15/15 СМ (5.3 КГ)').object == 'mesh'
    assert parse_work('Предпазна мрежа').object == 'mesh'


def test_mounting_state_participle_is_not_a_billed_install():
    # "монтирани на метална рамка" describes HOW the removed panels are
    # attached - the state being dismantled, not install work. The line
    # must stay labour-on-existing (EXIST), or honest demolition voters
    # are op-vetoed and the cell fills with install-priced replacements.
    from app.modules.cost_match.sign import sign
    w = parse_work(
        'Демонтаж съществуващи външни фасадни термопанели от пресован '
        'стиропор, монтирани на метална рамка')
    assert w.operations == frozenset({'dismantle'})
    assert sign(
        'Демонтаж съществуващи външни фасадни термопанели от пресован '
        'стиропор, монтирани на метална рамка', 'м2').op_class == 'EXIST'
    # Same class members: other attachment-state participles.
    assert sign('Демонтаж на водосточни тръби, закрепени на фасадата',
                'м').op_class == 'EXIST'
    assert sign('Демонтаж на елементи, вградени в стената', 'бр').op_class == 'EXIST'
    # Real replacements keep BOTH: noun/imperative install forms survive.
    assert sign('Демонтаж на стари и монтаж на нови термопанели',
                'м2').op_class == 'BOTH'
    assert sign('Демонтаж на панели и монтиране на нови', 'м2').operations
    w2 = parse_work('Подмяна на дограма, монтирана на метална рамка')
    assert 'install' in w2.operations  # подмяна spans remove+install


def test_misspelled_op_stems_still_mint_the_operation():
    # Common consonant-drop typos of high-frequency op stems (демотаж,
    # демонатж, монатж, мотаж) mint no operation -> op_class=None -> the
    # op gate stays neutral and supply-priced rows vote on demolition
    # lines. The vocabulary must read them like the correctly spelled
    # forms: same work, same cell.
    from app.modules.cost_match.sign import sign
    # Removal misspellings sign like демонтаж.
    assert sign('Демотаж на външни метални врати', 'м2').op_class == 'EXIST'
    assert sign('Демонатж на врати', 'бр').op_class == 'EXIST'
    # Install misspellings sign like монтаж.
    assert sign('Доставка и монатж на вертикални щори', 'м2').op_class == 'BOTH'
    assert sign('доставка и мотаж черна газова тръба', 'м').op_class == 'BOTH'
    # Both ops survive on a mixed supply+install+demolish typo line.
    w = parse_work('Доставка монтаж и демонатж фасадно скеле')
    assert {'install', 'dismantle'} <= set(w.operations)


def test_object_location_adjectives_sign_apart_from_substrate():
    # Adjectival surface qualifiers are part of WHAT the object is:
    # "покривни сифон" is a roof siphon, "подови сифони" floor siphons -
    # different products, not the same work located differently. Plain
    # prepositional substrate ("шпакловка по тавани") stays plain
    # ``locations`` evidence and never mints an object location.
    from app.modules.cost_match.sign import sign
    assert 'roof' in sign('Демонтаж стари покривни сифон', 'бр.').object_locations
    assert 'roof' in sign(
        'демонтаж на стари отводнителни покривни сифони по покриви', 'бр.'
    ).object_locations
    assert 'floor' in sign('Демонтаж на подови сифони', 'бр.').object_locations
    assert 'floor' in sign('Демонтаж на подов сифон', 'бр.').object_locations
    assert 'wall' in sign('Доставка и монтаж на стенни решетки', 'бр.').object_locations
    assert 'plinth' in sign('Демонтаж на цокълни панели', 'м2').object_locations
    assert 'facade' in sign('Доставка на фасадни елементи', 'бр.').object_locations
    # Substrate wording is where the work lands, not what the object is.
    assert not sign('Шпакловка по тавани', 'м2').object_locations
    assert not sign('Демонтаж на сифони', 'бр.').object_locations
    assert not sign('Демонтаж сифон за мивка', 'бр.').object_locations


def test_object_location_conflict_vetoes_only_proven_disagreement():
    # The gate vetoes a row only when BOTH sides prove object locations
    # and share none - roof vs floor siphons are different work. Silence
    # stays compatible: a row that never said where its siphon sits has
    # not contradicted roof, and a query with no location qualifier
    # narrows nothing.
    from app.modules.cost_match.gate import gate
    from app.modules.cost_match.sign import sign
    q_roof = sign('Демонтаж стари покривни сифон', 'бр.')
    assert not gate(q_roof, sign('демонтаж на подови сифони', 'бр.')).in_cell
    v = gate(q_roof, sign('демонтаж на подови сифони', 'бр.'))
    assert v.veto is not None and v.veto.startswith('object_location_conflict')
    assert gate(q_roof, sign('демонтаж на стари покривни сифон', 'бр.')).in_cell
    assert gate(q_roof, sign('демонтаж на стари покривни сифони по покриви', 'бр.')).in_cell
    # Unsigned rows stay voters; unsigned queries veto nobody on location.
    assert gate(q_roof, sign('демонтаж на сифони', 'бр.')).in_cell
    q_plain = sign('Демонтаж на сифони', 'бр.')
    assert gate(q_plain, sign('демонтаж на подови сифони', 'бр.')).in_cell
    assert gate(q_plain, sign('демонтаж стари покривни сифон', 'бр.')).in_cell


def test_book_median_object_location_subset_arbitrates_first():
    # When the query names an object-type location, the location-matched
    # subset is a narrower verified cell and arbitrates before the whole
    # pool - the same rule signature twins already follow. Rows qualify on
    # adjectival object-locations OR a plain location mention of the same
    # value; the subset needs >=3 members and a non-diverged verdict.
    from decimal import Decimal

    from app.modules.cost_match.index import CorpusRow
    from app.modules.cost_match.price import book_median
    from app.modules.cost_match.sign import sign

    def row(ref, desc, rate):
        return CorpusRow(
            ref=ref, sig=sign(desc, 'бр.'), rate=Decimal(str(rate)),
            meta={'unit': 'бр.', 'text': desc},
        )

    q = sign('Демонтаж стари покривни сифон', 'бр.')
    voters = [
        row('roof1', 'демонтаж на стари покривни сифони', '14.84'),
        row('roof2', 'демонтаж на стари отводнителни покривни сифони по покриви', '10.44'),
        row('roof3', 'демонтаж на покривни сифони', '32.04'),
        row('floor1', 'демонтаж на подови сифони', '5.00'),
        row('gen1', 'демонтаж на сифони', '6.00'),
    ]
    median, refs, _seed, diverged, _dis, arb = book_median(voters, q, q_unit='бр.')
    assert arb == 'object_location'
    assert str(median) == '14.84'
    assert set(refs) == {'roof1', 'roof2', 'roof3'}
    # Below the member floor the whole cell verdict stands.
    thin = [voters[0], voters[1], voters[3], voters[4]]
    median2, refs2, _s2, _d2, _g2, arb2 = book_median(thin, q, q_unit='бр.')
    assert arb2 is None
    # A query with no object-location qualifier never narrows the pool -
    # "стари" keeps it a signature-non-twin of every voter so only the
    # object-location lane could possibly fire.
    q_plain = sign('Демонтаж на стари сифони', 'бр.')
    _m3, _r3, _s3, _d3, _g3, arb3 = book_median(voters, q_plain, q_unit='бр.')
    assert arb3 is None


def test_gerund_process_noun_does_not_steal_the_object():
    """A Bulgarian gerund names the *method*, not the billable object:
    "(бетониране или анкериране)" is how the bench gets fixed, not what is
    bought. The purchasable head noun must win the object slot; the gerund
    still feeds the operation set where the verb table says so."""
    bench = parse_work(
        'Доставка и монтаж на пейка с облегалка, с основа от бетон '
        '(бетониране или анкериране)')
    assert bench.object == 'street_furniture'
    # Анкериране = процес на закрепване към основата (operator domain
    # definition) - it contributes no separate billable op here.
    assert 'install' in bench.operations

    painted = parse_work(
        'Ремонт и боядисване на пейка и пергола')
    assert painted.object == 'street_furniture'

    # Fallback preserved: a line whose ONLY candidate is a process noun
    # still signs that process - nothing better exists to demote to.
    anchor_only = parse_work('Анкериране на стълбове към основата')
    assert anchor_only.object == 'fastener'

    # Controls: real objects and real process-lines are untouched.
    assert parse_work('Боядисване на стена с латексова боя').object == 'paint'
    assert parse_work('Полагане на армировка').object == 'reinforcement'
    assert parse_work('Демонтаж на пейки').object == 'street_furniture'
