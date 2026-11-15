# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""The system-allocated price parks the same carrier a picked price does.

The grid's ">" resource expander appears only when
``metadata.resources`` is non-empty. Operator-picked prices always park a
lone quantity-1 carrier row there, so their lines expand. A
system-allocated rate used to write bare ``unit_rate`` and left the row
chevron-less - the operator could not see where the number came from.
These tests pin the write-back contract: the matched row lands as the
line's carrier (code + name = evidence), a real multi-row decomposition
is never clobbered, and a rejection still sweeps the carrier out.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from types import SimpleNamespace

from app.modules.cost_match.service import CostMatchService


def _result(**kw: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "suggested_rate": Decimal("185"),
        "suggested_unit": "m3",
        "suggested_currency": "EUR",
        "suggested_code": "CM-C30-WALL",
        "suggested_description": "Reinforced concrete wall C30/37",
        "suggested_cost_item_id": uuid.uuid4(),
        "tier": "exact",
        "confidence": Decimal("0.97"),
        "reason_codes": [],
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _position(**kw: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "boq_id": uuid.uuid4(),
        "description": "Reinforced concrete wall C30/37",
        "unit": "m3",
        "quantity": "44.3",
        "unit_rate": "0",
        "total": "0",
        "price_basis": None,
        "confidence": None,
        "metadata_": {},
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _run() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4())


def _price(position: SimpleNamespace, result: SimpleNamespace, currency: str = "EUR") -> bool:
    service = CostMatchService(session=None)  # type: ignore[arg-type]
    return service._price_position_from_result(position, _run(), result, project_currency=currency)


class TestSystemPriceCarrier:
    def test_applied_rate_parks_a_carrier_row(self) -> None:
        position = _position()
        applied = _price(position, _result())

        assert applied is True
        resources = position.metadata_["resources"]
        assert len(resources) == 1
        carrier = resources[0]
        assert carrier["code"] == "CM-C30-WALL"
        assert carrier["name"] == "Reinforced concrete wall C30/37"
        assert carrier["unit"] == "m3"
        assert Decimal(str(carrier["quantity"])) == 1
        assert Decimal(str(carrier["unit_rate"])) == Decimal("185")
        assert Decimal(str(carrier["total"])) == Decimal("185")
        assert carrier["currency"] == "EUR"

    def test_carrier_rate_is_position_unit_and_project_currency(self) -> None:
        """A BGN suggestion on an EUR project lands pegged - and the
        carrier tags the PROJECT currency, not the suggestion's, or the
        grid would convert the figure twice."""
        position = _position(metadata_={"resources": []})
        result = _result(
            suggested_rate=Decimal("195.583"),
            suggested_currency="BGN",
        )
        applied = _price(position, result, currency="EUR")

        assert applied is True
        carrier = position.metadata_["resources"][0]
        # applied_rate is already in project currency at the peg
        assert Decimal(carrier["unit_rate"]) == Decimal("100.0000")
        assert carrier["currency"] == "EUR"
        assert carrier["unit"] == "m3"

    def test_existing_carrier_is_re_stamped_not_stacked(self) -> None:
        old = {
            "name": "old applied price",
            "code": "OLD-CARRIER",
            "type": "material",
            "unit": "m3",
            "quantity": 1,
            "unit_rate": "130",
            "total": "130",
        }
        position = _position(unit_rate="130", metadata_={"resources": [old]})
        applied = _price(position, _result())

        assert applied is True
        resources = position.metadata_["resources"]
        assert len(resources) == 1
        assert resources[0]["code"] == "CM-C30-WALL"
        assert Decimal(str(resources[0]["total"])) == Decimal("185")

    def test_real_decomposition_is_never_clobbered(self) -> None:
        decomp = [
            {"name": "cement", "type": "material", "unit": "kg",
             "quantity": 300, "unit_rate": "0.4", "total": "120"},
            {"name": "labour", "type": "labor", "unit": "h",
             "quantity": 2, "unit_rate": "32.5", "total": "65"},
        ]
        position = _position(metadata_={"resources": list(decomp)})
        applied = _price(position, _result())

        assert applied is True
        resources = position.metadata_["resources"]
        assert len(resources) == 2
        assert resources[0]["name"] == "cement"
        assert resources[1]["name"] == "labour"

    def test_unapplied_suggestion_stamps_no_carrier(self) -> None:
        """A review-tier lead never writes a rate - and so never parks a
        carrier either: no chevron for a number the system withheld."""
        position = _position()
        result = _result(tier="needs_review")
        applied = _price(position, result)

        assert applied is False
        assert "resources" not in position.metadata_
