"""Cost-item id contract tests (mpg-<sha256> vs legacy UUID).

``oe_costs_item.id`` is physically varchar and carries two live id shapes:
legacy UUID strings and ``mpg-<24 hex>`` corpus ids. The API surface once
annotated every ``cost_item_id`` as ``UUID``, which made the id class it
was supposed to serve unreachable (422 on decisions, 404 on item reads,
silent ``None`` on BOQ linkage reads). These tests pin the widened
contract at its pure seams so a future "helpful" re-narrowing fails CI.
"""

from __future__ import annotations

import re
import uuid
from types import SimpleNamespace

import pytest

from app.modules.boq.service import _cost_item_id_of
from app.modules.cost_match.schemas import MatchDecisionCreate, SemanticChoice
from app.modules.cost_match.service import _uuid_or_str
from app.modules.costs.router import _CostItemIdConvertor

MPG_ID = "mpg-582135008f7271db6d6f2b38"
UUID_ID = "00006649-5aca-4b89-ab11-a1e1cd07016b"


class TestCostItemIdConvertor:
    """The route convertor accepts exactly the two real id shapes and
    rejects one-segment statics so they keep matching their own routes."""

    rx = re.compile(f"^{_CostItemIdConvertor.regex}$")

    @pytest.mark.parametrize("value", [MPG_ID, UUID_ID])
    def test_accepts_real_id_shapes(self, value: str) -> None:
        assert self.rx.match(value)

    @pytest.mark.parametrize(
        "value",
        [
            "catalogs",
            "regional-indices",
            "bulk",
            "import",
            "suggest-for-element",
            "autocomplete",
            "mpg-582135008f7271db6d6f2b3",   # 23 hex - truncated mpg
            "mpg-582135008f7271db6d6f2b3zz",  # non-hex tail
            "MPG-582135008f7271db6d6f2b38",  # mpg- ids are lowercase
            "582135008f7271db6d6f2b38",      # bare hex without prefix
        ],
    )
    def test_rejects_non_ids(self, value: str) -> None:
        assert not self.rx.match(value)


class TestDecisionSchemaId:
    """``MatchDecisionCreate.cost_item_id`` must accept both id shapes -
    an override to an mpg- row is the ruling the operator actually makes."""

    def test_accepts_mpg_id(self) -> None:
        data = MatchDecisionCreate(decision="overridden", cost_item_id=MPG_ID)
        assert str(data.cost_item_id) == MPG_ID

    def test_accepts_uuid(self) -> None:
        data = MatchDecisionCreate(decision="overridden", cost_item_id=UUID_ID)
        assert str(data.cost_item_id) == UUID_ID

    def test_semantic_choice_accepts_mpg_id(self) -> None:
        choice = SemanticChoice(
            link_id="a" * 24, verdict="same", cost_item_id=MPG_ID
        )
        assert str(choice.cost_item_id) == MPG_ID


class TestCostItemIdOf:
    """``_cost_item_id_of`` must surface non-UUID linkages, not drop them."""

    def test_mpg_id_returned_verbatim(self) -> None:
        pos = SimpleNamespace(metadata_={"cost_item_id": MPG_ID})
        assert _cost_item_id_of(pos) == MPG_ID

    def test_uuid_returned(self) -> None:
        pos = SimpleNamespace(metadata_={"cost_item_id": UUID_ID})
        assert str(_cost_item_id_of(pos)) == UUID_ID

    def test_missing_returns_none(self) -> None:
        assert _cost_item_id_of(SimpleNamespace(metadata_={})) is None
        assert _cost_item_id_of(SimpleNamespace(metadata_=None)) is None

    def test_non_dict_metadata_returns_none(self) -> None:
        assert _cost_item_id_of(SimpleNamespace(metadata_="x")) is None


class TestUuidOrStr:
    def test_uuid_parses(self) -> None:
        assert _uuid_or_str(UUID_ID) == uuid.UUID(UUID_ID)

    def test_mpg_passes_through(self) -> None:
        assert _uuid_or_str(MPG_ID) == MPG_ID

    def test_none(self) -> None:
        assert _uuid_or_str(None) is None
