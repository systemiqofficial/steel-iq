"""Tests for the warning on cross-border routes with no transport cost record (B002).

Four steel suppliers serve demand in DEU: USA has a cost record, CHN has none, and the DEU and
placeholder (XXX) suppliers need none. Only CHN -> DEU must be named in the warning.
"""

import logging

from steelo.domain.constants import LP_EPSILON, PLACEHOLDER_SUPPLIER_ISO3
from steelo.domain.trade_modelling.trade_lp_modelling import (
    BOMElement,
    Commodity,
    Process,
    ProcessCenter,
    ProcessConnector,
    ProcessType,
    TradeLPModel,
    TransportationCost,
    _route_needs_transport_record,
)


class _Location:
    def __init__(self, iso3: str):
        self.lat = 0.0
        self.lon = 0.0
        self.iso3 = iso3
        self.distance_to_other_iso3: dict = {}


def _build_model() -> TradeLPModel:
    model = TradeLPModel(lp_epsilon=LP_EPSILON, random_seed=42)
    steel = Commodity("steel")
    supply_bom = BOMElement(name="steel_supply", commodity=steel, output_commodities=[steel], parameters={})
    demand_bom = BOMElement(name="steel_demand", commodity=steel, output_commodities=[steel], parameters={})
    supply = Process(name="SteelSupply", type=ProcessType.SUPPLY, bill_of_materials=[supply_bom])
    demand = Process(name="SteelDemand", type=ProcessType.DEMAND, bill_of_materials=[demand_bom])
    model.add_commodities([steel])
    model.add_processes([supply, demand])
    suppliers = [
        ProcessCenter(f"{iso3}_supply", supply, capacity=200.0, location=_Location(iso3), production_cost=100.0)
        for iso3 in ("USA", "CHN", "DEU", PLACEHOLDER_SUPPLIER_ISO3)
    ]
    model.add_process_centers(
        [*suppliers, ProcessCenter("DEU_demand", demand, capacity=100.0, location=_Location("DEU"))]
    )
    model.add_bom_elements([supply_bom, demand_bom])
    model.add_process_connectors([ProcessConnector(from_process=supply, to_process=demand)])
    model.add_transportation_costs([TransportationCost("USA", "DEU", "steel", 30.0)])
    model.build_lp_model()
    return model


def test_only_the_uncosted_cross_border_route_is_named(caplog):
    with caplog.at_level(logging.WARNING):
        _build_model()

    warnings = [r.getMessage() for r in caplog.records if "No transport cost record" in r.getMessage()]
    assert len(warnings) == 1
    assert "for 1 cross-border routes" in warnings[0]
    assert "CHN->DEU (steel)" in warnings[0]
    assert "USA->DEU" not in warnings[0]
    assert "DEU->DEU" not in warnings[0]
    assert f"{PLACEHOLDER_SUPPLIER_ISO3}->DEU" not in warnings[0]


def test_closely_allocated_products_need_no_record():
    assert not _route_needs_transport_record("FRA", "DEU", "hot_metal")
    assert _route_needs_transport_record("FRA", "DEU", "pig_iron")
