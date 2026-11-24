"""Tests that overlapping tariff rows on one route combine, whatever their order (B004).

One USA -> DEU steel route carries a 13.07% row, a 25% row and a 50 USD/t row. With an average
steel price of USD 600/t in the USA, the tax must be 0.1307 * 600 + 0.25 * 600 + 50 in any row order.
"""

from itertools import permutations
from types import SimpleNamespace

import pytest

from steelo.domain.trade_modelling.set_up_steel_trade_lp import enforce_trade_tariffs_on_allocations

NAN = float("nan")
STEEL_PRICE_USA = 600.0


class _CapturingLPModel:
    def add_tariff_information(self, quota_dict, tax_dict):
        self.quota_dict = quota_dict
        self.tax_dict = tax_dict


def _tariff(tax_absolute: float = NAN, tax_percentage: float = NAN, from_iso3: str = "USA") -> SimpleNamespace:
    return SimpleNamespace(
        from_iso3=from_iso3,
        to_iso3="DEU",
        commodity="steel",
        quota=NAN,
        tax_absolute=tax_absolute,
        tax_percentage=tax_percentage,
    )


def _tax_dict(tariffs: list[SimpleNamespace]) -> dict:
    message_bus = SimpleNamespace(
        env=SimpleNamespace(average_commodity_price_per_region={("steel", "USA"): STEEL_PRICE_USA})
    )
    lp_model = _CapturingLPModel()
    enforce_trade_tariffs_on_allocations(message_bus, tariffs, lp_model=lp_model)  # type: ignore[arg-type]
    return lp_model.tax_dict


@pytest.mark.parametrize(
    "tariffs",
    list(permutations([_tariff(tax_percentage=0.1307), _tariff(tax_percentage=0.25), _tariff(tax_absolute=50.0)])),
)
def test_overlapping_rows_add_up_in_any_order(tariffs):
    expected = 0.1307 * STEEL_PRICE_USA + 0.25 * STEEL_PRICE_USA + 50.0

    assert _tax_dict(list(tariffs)) == {("USA", "DEU", "steel"): pytest.approx(expected)}


def test_wildcard_origin_percentage_adds_to_a_specific_row():
    """A '*' origin row expands to every priced country and adds to a row already set on that route."""
    tariffs = [_tariff(tax_absolute=50.0), _tariff(tax_percentage=0.25, from_iso3="*")]

    assert _tax_dict(tariffs) == {("USA", "DEU", "steel"): pytest.approx(50.0 + 0.25 * STEEL_PRICE_USA)}
