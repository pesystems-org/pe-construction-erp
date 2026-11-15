"""Boilerplate vocabulary - the noise words a line carries without work.

Split into two honest sets (the old flat ``_BOILERPLATE`` mixed them and
swallowed real work nouns - the audit's signature-poison list):

- ``BOILERPLATE_FUNCTION`` - connectives/administrative noise. Always
  droppable from word_roots; can never name work.
- ``BOILERPLATE_CONTEXTUAL`` - REAL work nouns that are noise only inside
  a marked inclusion/administrative clause ("вкл. транспорт на отпадък").
  They stay in word_roots outside those clauses - "изкопаване" IS work
  when the line leads with it.
"""

from __future__ import annotations

BOILERPLATE_FUNCTION = frozenset(
    {
        "вкл", "включително", "включва", "включващ", "включваща", "включващи",
        "съгласно", "всички", "свързани", "свързаните", "съпътстващи",
        "съпътстващите", "съпътстващ", "с", "със", "това", "разходи",
        "разходите", "необходими", "необходимите", "необходим", "присъщи",
        "присъщите", "изисквания", "изискванията", "на", "за", "и", "от",
        "до", "в", "по", "при", "след", "тс", "техническата",
        "спецификация", "техническите", "спецификации", "проект", "проекта",
        "крайна", "цена", "крайната", "цената", "му", "им", "материал",
        "материали", "материалите", "строителни", "строителен",
        "регламентирано", "нерегламентирано", "определено", "разстояние",
        "дейности", "работи", "операции", "манипулации", "км", "km", "м",
        "бдс", "en", "iso", "дин", "din", "зуо", "збутр", "писмр", "част",
        "части", "чл", "ал", "всичко", "необходимо", "вобд", "не", "повеч",
        "възложителя", "възложител", "обек", "обект", "обекта", "обекти",
        "сметка", "сметки", "сметката", "помощна", "помощни", "помощните",
        "помощен", "помощната", "пк",
    }
)

# Real nouns: noise inside a вкл./съгласно clause, work everywhere else.
BOILERPLATE_CONTEXTUAL = frozenset(
    {
        "изкопаване", "натоварване", "транспортиране", "транспорт", "превоз",
        "превозване", "извозване", "разтоварване", "складиране", "депониране",
        "оформяне", "оформянето", "отпадък", "отпадъци", "отпадъците",
        "депо", "сметище", "крепежни", "елементи", "консумативи",
        "аксесоари",
    }
)

BOILERPLATE_ALL = BOILERPLATE_FUNCTION | BOILERPLATE_CONTEXTUAL
