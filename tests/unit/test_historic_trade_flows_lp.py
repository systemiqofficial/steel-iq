"""Tests for historic trade flows as soft constraints in the trade LP.

The model is two steel suppliers, CHN (USD 500/t) and USA (USD 100/t), serving 100 t of demand in DEU.
Left alone the LP buys everything from the USA; a historic flow pulls volume onto its route when its
penalty outweighs the USD 400/t cost gap.
"""

import logging

import pyomo.environ as pyo
import pytest

from steelo.domain import HistoricTradeFlows, Year
from steelo.domain.constants import LP_EPSILON
from steelo.domain.trade_modelling.set_up_steel_trade_lp import add_historic_trade_flows_to_lp
from steelo.domain.trade_modelling.trade_lp_modelling import (
    BOMElement,
    Commodity,
    Process,
    ProcessCenter,
    ProcessConnector,
    ProcessType,
    TradeLPModel,
)


class _Location:
    def __init__(self, iso3: str):
        self.lat = 0.0
        self.lon = 0.0
        self.iso3 = iso3
        self.distance_to_other_iso3: dict = {}


def _build_model(targets: dict | None = None) -> TradeLPModel:
    model = TradeLPModel(lp_epsilon=LP_EPSILON, random_seed=42)
    steel = Commodity("steel")
    supply_bom = BOMElement(name="steel_supply", commodity=steel, output_commodities=[steel], parameters={})
    demand_bom = BOMElement(name="steel_demand", commodity=steel, output_commodities=[steel], parameters={})
    supply = Process(name="SteelSupply", type=ProcessType.SUPPLY, bill_of_materials=[supply_bom])
    demand = Process(name="SteelDemand", type=ProcessType.DEMAND, bill_of_materials=[demand_bom])
    model.add_commodities([steel])
    model.add_processes([supply, demand])
    model.add_process_centers(
        [
            ProcessCenter("CHN_supply", supply, capacity=200.0, location=_Location("CHN"), production_cost=500.0),
            ProcessCenter("USA_supply", supply, capacity=200.0, location=_Location("USA"), production_cost=100.0),
            ProcessCenter("DEU_demand", demand, capacity=100.0, location=_Location("DEU")),
        ]
    )
    model.add_bom_elements([supply_bom, demand_bom])
    model.add_process_connectors([ProcessConnector(from_process=supply, to_process=demand)])
    if targets is not None:
        model.add_historic_trade_flow_targets(targets)
    model.build_lp_model()
    result = model.solve_lp_model()
    assert result.solver.termination_condition == pyo.TerminationCondition.optimal
    model.extract_solution()
    return model


def _flow(model: TradeLPModel, source: str) -> float:
    return pyo.value(model.lp_model.allocation_variables[source, "DEU_demand", "steel"])


def test_without_targets_the_cheapest_route_wins():
    model = _build_model()

    assert _flow(model, "USA_supply") == pytest.approx(100.0)
    assert _flow(model, "CHN_supply") == pytest.approx(0.0, abs=LP_EPSILON)
    assert len(model.lp_model.historic_flow_constraints) == 0


def test_penalty_above_cost_gap_holds_the_reference_volume():
    model = _build_model({("CHN", "DEU", "steel"): (60.0, 1000.0)})

    assert _flow(model, "CHN_supply") == pytest.approx(60.0)
    assert _flow(model, "USA_supply") == pytest.approx(40.0)
    assert model.get_historic_trade_flow_deviations() == {("CHN", "DEU", "steel"): pytest.approx(0.0)}


def test_penalty_below_cost_gap_is_paid_instead():
    model = _build_model({("CHN", "DEU", "steel"): (60.0, 100.0)})

    assert _flow(model, "CHN_supply") == pytest.approx(0.0, abs=LP_EPSILON)
    assert pyo.value(model.lp_model.historic_flow_under_variable["CHN", "DEU", "steel"]) == pytest.approx(60.0)
    assert model.get_historic_trade_flow_deviations() == {("CHN", "DEU", "steel"): pytest.approx(-60.0)}
    # Objective: 100 t at USD 100/t plus 60 t of shortfall at USD 100/t
    assert pyo.value(model.lp_model.objective) == pytest.approx(100 * 100 + 60 * 100)


def test_flow_above_the_reference_is_penalised_too():
    model = _build_model({("USA", "DEU", "steel"): (30.0, 1000.0)})

    assert _flow(model, "USA_supply") == pytest.approx(30.0)
    assert _flow(model, "CHN_supply") == pytest.approx(70.0)
    assert pyo.value(model.lp_model.historic_flow_over_variable["USA", "DEU", "steel"]) == pytest.approx(0.0)


def test_target_without_legal_route_is_dropped(caplog):
    with caplog.at_level(logging.WARNING):
        model = _build_model({("BRA", "DEU", "steel"): (60.0, 1000.0)})

    assert len(model.lp_model.historic_flow_constraints) == 0
    assert _flow(model, "USA_supply") == pytest.approx(100.0)
    assert "no legal allocation" in caplog.text


def test_targets_take_the_penalty_of_the_year():
    flows = [
        HistoricTradeFlows("CHN", "DEU", "Steel", 60.0, {Year(2025): 1000.0, Year(2026): 0.0}),
        HistoricTradeFlows("USA", "DEU", "steel", 30.0, {Year(2026): 500.0}),
    ]
    model = TradeLPModel()

    add_historic_trade_flows_to_lp(flows, year=Year(2025), lp_model=model)
    assert model.historic_trade_flow_targets == {("CHN", "DEU", "steel"): (60.0, 1000.0)}

    # A zero penalty leaves the route free; a blank one (USA in 2025) does too
    add_historic_trade_flows_to_lp(flows, year=Year(2026), lp_model=model)
    assert model.historic_trade_flow_targets == {("USA", "DEU", "steel"): (30.0, 500.0)}
