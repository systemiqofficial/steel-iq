import logging
from contextlib import contextmanager

import pytest
import pyomo.environ as pyo

# --- Pytest fixtures to patch the module under test ---
#
from steelo.domain import Volumes
from steelo.domain.trade_modelling.set_up_steel_trade_lp import (
    create_process_from_furnace_group,
    add_furnace_groups_as_process_centers,
    add_demand_centers_as_process_centers,
    add_suppliers_as_process_centers,
    set_up_steel_trade_lp,
    solve_steel_trade_lp_and_return_commodity_allocations,
)

# --- Dummy implementations for dependencies ---

# Dummy constants (patch these in your module if needed)
CAPACITY_LIMIT = 0.95
ACTIVE_STATUSES = {"operating"}
PRIMARY_PRODUCTS = ["steel"]
SOFT_MINIMUM_CAPACITY_PERCENTAGE = 0.6


# Dummy domain classes for trade LP modelling (simulate tlp)
class DummyCommodity:
    def __init__(self, name):
        self.name = name


class DummyBOMElement:
    def __init__(self, name, commodity, output_commodities, parameters, dependent_commodities=None, energy_cost=0):
        self.name = name
        self.commodity = commodity
        self.output_commodities = output_commodities
        self.parameters = parameters
        self.dependent_commodities = dependent_commodities or {}
        self.energy_cost = energy_cost


class DummyProcess:
    def __init__(self, name, type, bill_of_materials, products=None, technology=None):
        self.name = name
        self.type = type
        self.bill_of_materials = bill_of_materials
        self.products = products or []
        self.technology = technology if technology is not None else name


class DummyProcessCenter:
    def __init__(
        self,
        name,
        process,
        capacity,
        location,
        production_cost=0.1,
        soft_minimum_capacity=0.0,
        green_steel_eligible=False,
        energy_costs_per_input=None,
        emission_intensity=0.0,
        upstream_emission_intensity=0.0,
        upstream_carbon_cost_paid=0.0,
    ):
        self.production_cost = production_cost
        self.emission_intensity = emission_intensity
        self.upstream_emission_intensity = upstream_emission_intensity
        self.upstream_carbon_cost_paid = upstream_carbon_cost_paid
        self.name = name
        self.process = process
        self.capacity = capacity
        self.location = location
        self.soft_minimum_capacity = soft_minimum_capacity
        self.green_steel_eligible = green_steel_eligible
        self.energy_costs_per_input = energy_costs_per_input


class DummyProcessConnector:
    def __init__(self, from_process, to_process):
        self.from_process = from_process
        self.to_process = to_process


class DummyProcessType:
    PRODUCTION = "PRODUCTION"
    DEMAND = "DEMAND"
    SUPPLY = "SUPPLY"
    GATEWAY = "GATEWAY"


class DummyMaterialParameters:
    INPUT_RATIO = type("Enum", (), {"value": "input_ratio"})
    MAXIMUM_RATIO = type("Enum", (), {"value": "maximum_ratio"})
    MINIMUM_RATIO = type("Enum", (), {"value": "minimum_ratio"})


# Dummy allocations container
class DummyAllocations:
    def __init__(self):
        self.allocations = {}  # keys: (from_pc, to_pc, commodity), value: allocation (float)

    def get_allocation_cost(self, from_pc, to_pc, comm):
        # FIXME - is this correct? 2025-05-02 Jochen
        return 0


# Dummy allocation variables and lp_model
class DummyAllocationVariables:
    def __init__(self):
        self.data = {}

    def __iter__(self):
        return iter(self.data.keys())

    def __getitem__(self, key):
        return self.data.get(key, DummyVariable())

    def __setitem__(self, key, value):
        self.data[key] = value

    def items(self):
        return self.data.items()


class DummyVariable:
    def fix(self, value):
        pass


class DummyConstraintCollection:
    def __init__(self):
        self.data = []

    def add(self, item):
        self.data.append(item)

    def pprint(self):
        # No-op for tests
        pass

    def __len__(self):
        return len(self.data)


class DummyLPModel:
    def __init__(self):
        self.allocation_variables = DummyAllocationVariables()
        self.carbon_border_charge = {}
        self.secondary_feedstock_constraints = DummyConstraintCollection()
        self.max_secondary_feedstock_allocation = {}
        self.secondary_feedstock_index_set = set()


# Dummy TradeLPModel that stores processes, bom_elements, process centers, connectors, etc.
class DummyTradeLPModel:
    def __init__(self, lp_epsilon=1e-3, year=None, solver_options=None, random_seed=42, **kwargs):
        self._processes = {}
        self.process_centers = []
        self.bom_elements = {}
        self.commodities = []
        self.allocations = DummyAllocations()
        self.connectors = []
        self.lp_model = DummyLPModel()
        self.lp_epsilon = lp_epsilon
        self.year = year
        self.solver_options = solver_options or {}
        self.transportation_costs = []
        self.trq_covered_routes: set = set()
        self.trq_gateway_nodes: list = []
        self.gateway_arc_costs: dict = {}

    @property
    def processes(self):
        """Return processes as a list for iteration."""
        return list(self._processes.values())

    def get_bom_element(self, name):
        if name in self.bom_elements:
            return self.bom_elements[name]
        raise StopIteration

    def add_bom_elements(self, boms):
        for bom in boms:
            self.bom_elements[bom.name] = bom

    def get_process(self, name):
        if name in self._processes:
            return self._processes[name]
        return None

    def add_processes(self, processes):
        for process in processes:
            self._processes[process.name] = process

    def add_process_centers(self, centers):
        self.process_centers.extend(centers)

    def add_process_connectors(self, connectors):
        self.connectors.extend(connectors)

    def build_lp_model(
        self,
        willingness_to_pay_list=None,
        carbon_border_mechanisms=None,
        country_mappings=None,
        year=None,
        destination_prices=None,
        carbon_border_export_rebates=False,
    ):
        pass

    def solve_lp_model(self):
        # Return a mock result with optimal termination
        class MockResult:
            class MockSolver:
                termination_condition = pyo.TerminationCondition.optimal

            solver = MockSolver()

        return MockResult()

    def extract_solution(self):
        pass

    def add_commodities(self, commodities):
        self.commodities.extend(commodities)

    def get_distance(self, from_pc, to_pc):
        """Mock distance calculation"""
        return 100.0  # Return a dummy distance

    def add_tariff_information(self, quota_dict=None, tax_dict=None, exemptions_dict=None):
        """Mock tariff information addition"""
        self.quota_dict = quota_dict
        self.tax_dict = tax_dict

    def add_transportation_costs(self, costs):
        """Mock transportation costs addition"""
        self.transportation_costs.extend(costs)


# Save the original __init__ to use in tests that require the unpatched version.
ORIGINAL_DUMMY_TRADE_LP_MODEL_INIT = DummyTradeLPModel.__init__


# Dummy commodity allocation class
class DummyCommodityAllocations:
    def __init__(self, commodity, allocations):
        self.commodity = commodity
        self.allocations = allocations
        self.records = []

    def add_allocation(self, source, destination, volume):
        self.records.append((source, destination, volume))


# --- Dummy repository and related objects ---


class DummyContainer:
    def __init__(self):
        self.data = {}
        self.items = []

    def list(self):
        return self.items

    def get(self, key):
        return self.data[key]

    def add(self, obj):
        """Mimic repository add semantics for tests."""
        self.data[getattr(obj, "supplier_id", getattr(obj, "plant_id", getattr(obj, "demand_center_id", None)))] = obj
        self.items.append(obj)


class DummyRepository:
    def __init__(self):
        self.plants = DummyContainer()
        self.demand_centers = DummyContainer()
        self.suppliers = DummyContainer()

    def get(self, key):
        # Search among plants, demand_centers, and suppliers
        for container in (self.plants, self.demand_centers, self.suppliers):
            if key in container.data:
                return container.data[key]
        raise KeyError(f"Key {key} not found.")


class DummyPlant:
    def __init__(self, plant_id, furnace_groups, location="plant_location"):
        self.plant_id = plant_id
        self.furnace_groups = furnace_groups
        self.location = location
        self.furnace_group_dict = {fg.furnace_group_id: fg for fg in furnace_groups}

    def get_furnace_group(self, furnace_group_id):
        return self.furnace_group_dict[furnace_group_id]


class DummyFurnaceGroup:
    def __init__(
        self,
        furnace_group_id,
        technology,
        status,
        capacity,
        unit_fopex=1,
        chosen_reductant="",
        trade_carbon_cost_per_unit=0.0,
    ):
        self.furnace_group_id = furnace_group_id
        self.technology = technology
        self.status = status
        self.capacity = capacity
        self.unit_fopex = unit_fopex
        self.energy_vopex_by_input = {}
        self.chosen_reductant = chosen_reductant
        self.trade_carbon_cost_per_unit = trade_carbon_cost_per_unit
        self.trade_emission_intensity = 0.0
        self.upstream_emission_intensity = 0.0
        self.upstream_carbon_cost_paid = 0.0

    @property
    def effective_primary_feedstocks(self):
        """Returns the effective primary feedstocks as a list, similar to the real FurnaceGroup class."""
        if self.technology.dynamic_business_case is None:
            return []
        if not self.chosen_reductant:
            return self.technology.dynamic_business_case
        return [fs for fs in self.technology.dynamic_business_case if fs.reductant == self.chosen_reductant]

    def get_green_steel_grade(self, environment):
        """Mock green steel grade - always returns None for test furnace groups."""
        return None


class DummyTechnology:
    def __init__(self, name, dynamic_business_case, product="steel"):
        self.name = name
        self.dynamic_business_case = dynamic_business_case
        self.product = product


class DummyFeedstock:
    def __init__(
        self,
        name,
        metallic_charge,
        required_quantity,
        maximum_share,
        minimum_share,
        secondary_feedstock,
        outputs,
        carbon_outputs=None,
        energy_requirements=None,
        reductant="",
    ):
        self.name = name
        self.metallic_charge = metallic_charge
        self.required_quantity_per_ton_of_product = required_quantity
        self.maximum_share_in_product = maximum_share
        self.minimum_share_in_product = minimum_share
        self.secondary_feedstock = secondary_feedstock
        self.outputs = outputs
        self.carbon_outputs = carbon_outputs or {}
        self.energy_requirements = energy_requirements or {}
        self.reductant = reductant

    def get_primary_outputs(self, primary_products: list[str] | None = None):
        return self.outputs


class DummyDemandCenter:
    def __init__(self, demand_center_id, demand_by_year, center_of_gravity="demand_location"):
        self.demand_center_id = demand_center_id
        self.demand_by_year = demand_by_year
        self.center_of_gravity = center_of_gravity


class DummySupplier:
    def __init__(
        self, supplier_id, commodity, capacity_by_year, location="supplier_location", production_cost_by_year=None
    ):
        # Support both old-style single production_cost and new-style production_cost_by_year for compatibility
        if production_cost_by_year is None:
            # Create a default production_cost_by_year dictionary with value 0.1 for all years
            from steelo.domain import Year

            production_cost_by_year = {Year(year): 0.1 for year in range(2020, 2051)}
        self.production_cost_by_year = production_cost_by_year
        self.supplier_id = supplier_id
        self.commodity = commodity
        self.capacity_by_year = capacity_by_year
        self.location = location
        self.mine_cost_by_year = {}
        self.mine_price_by_year = {}


class DummyUoW:
    def __init__(self, repository):
        self.repository = repository


class DummyEnvironment:
    def __init__(self):
        self.year = 2025  # Default year for testing
        self.legal_process_connectors = []
        self.dynamic_feedstocks = {}  # Empty feedstocks for testing
        self.carbon_costs = {}

    def carbon_price_for_year(self, iso3, year):
        """Mirror Environment.carbon_price_for_year: clamp to the last covered year, 0.0 without a series."""
        series = self.carbon_costs.get(iso3)
        if not series:
            return 0.0
        return series[min(year, max(series))]


class DummyMessageBus:
    def __init__(self, repository):
        self.uow = DummyUoW(repository)
        self.env = DummyEnvironment()  # Mock environment, if needed


@pytest.fixture(autouse=True)
def patch_dependencies(monkeypatch):
    # Patch the tlp module within your module
    import steelo as my_module

    monkeypatch.setattr(
        my_module.domain.trade_modelling.trade_lp_modelling,
        "Commodity",
        DummyCommodity,
    )
    monkeypatch.setattr(
        my_module.domain.trade_modelling.trade_lp_modelling,
        "BOMElement",
        DummyBOMElement,
    )
    monkeypatch.setattr(
        my_module.domain.trade_modelling.trade_lp_modelling,
        "Process",
        DummyProcess,
    )
    monkeypatch.setattr(
        my_module.domain.trade_modelling.trade_lp_modelling,
        "ProcessCenter",
        DummyProcessCenter,
    )
    monkeypatch.setattr(
        my_module.domain.trade_modelling.trade_lp_modelling,
        "ProcessConnector",
        DummyProcessConnector,
    )
    monkeypatch.setattr(
        my_module.domain.trade_modelling.trade_lp_modelling,
        "TradeLPModel",
        DummyTradeLPModel,
    )
    monkeypatch.setattr(
        my_module.domain.trade_modelling.trade_lp_modelling,
        "ProcessType",
        DummyProcessType,
    )
    monkeypatch.setattr(
        my_module.domain.trade_modelling.trade_lp_modelling,
        "MaterialParameters",
        DummyMaterialParameters,
    )

    # Patch CommodityAllocations to our dummy version
    monkeypatch.setattr(my_module.domain.models, "CommodityAllocations", DummyCommodityAllocations)


@pytest.fixture(autouse=True)
def patch_exit(monkeypatch):
    """Prevent set_up_steel_trade_lp from terminating the test run via exit()."""
    monkeypatch.setattr("builtins.exit", lambda *args, **kwargs: None)


# --- Tests ---
def create_mock_config():
    """Create a mock config for testing."""
    from dataclasses import dataclass, field
    from steelo.domain import Year

    @dataclass
    class MockConfig:
        primary_products: list[str] = field(default_factory=lambda: ["steel"])
        active_statuses: list[str] = field(default_factory=lambda: ["operating"])
        capacity_limit: float = 0.95
        soft_minimum_capacity_share: float = 0.6
        enable_trqs: bool = True
        hot_metal_radius: float = 5.0
        closely_allocated_products: list[str] = field(default_factory=lambda: ["hot_metal"])
        distantly_allocated_products: list[str] = field(default_factory=lambda: ["pig_iron"])
        lp_epsilon: float = 1e-3
        optimization_solver: str = "highs"
        random_seed: int = 42
        start_year: Year = Year(2025)
        end_year: Year = Year(2060)
        carbon_border_export_rebates: bool = False

    return MockConfig()


def test_create_process_from_furnace_group_empty_list():
    # Test branch when technology.dynamic_business_case is an empty list.
    tech = DummyTechnology(name="EAF", dynamic_business_case=[])
    furnace_group = DummyFurnaceGroup(furnace_group_id="plant1_fg1", technology=tech, status="operating", capacity=100)
    lp_model = DummyTradeLPModel()
    config = create_mock_config()
    process = create_process_from_furnace_group(furnace_group, lp_model, config)
    assert process.name == "EAF"
    assert process.type == DummyProcessType.PRODUCTION
    assert process.bill_of_materials == []


def test_create_process_from_furnace_group_feedstock():
    # Test branch when dynamic_business_case is a list of feedstocks.
    # Create a feedstock that will cause lp_model.get_bom_element() to raise StopIteration.
    outputs = {"steel": 1}
    feedstock = DummyFeedstock(
        name="HS",
        metallic_charge="Fe",  # not a float so it will not be skipped
        required_quantity=1.0,
        maximum_share=0.5,
        minimum_share=0.1,
        secondary_feedstock={"slag": 0.05},
        outputs=outputs,
    )
    tech = DummyTechnology(name="BOF", dynamic_business_case=[feedstock])
    furnace_group = DummyFurnaceGroup(furnace_group_id="plant1_fg2", technology=tech, status="operating", capacity=150)
    lp_model = DummyTradeLPModel()
    config = create_mock_config()
    process = create_process_from_furnace_group(furnace_group, lp_model, config)
    # Should have created a BOMElement and added it to lp_model.bom_elements
    assert process.name == "BOF"
    assert process.type == DummyProcessType.PRODUCTION
    assert len(process.bill_of_materials) == 1
    assert "HS" in lp_model.bom_elements


def test_create_process_from_furnace_group_carbon_outputs_bridged_to_dependent_commodities():
    """CCS carbon_outputs are added to BOM dependent_commodities with per-input unit conversion."""
    required_quantity = 1.05  # t hot_metal input per t steel output
    feedstock = DummyFeedstock(
        name="BF_CCS_HS",
        metallic_charge="hot_metal",
        required_quantity=required_quantity,
        maximum_share=1.0,
        minimum_share=0.0,
        secondary_feedstock={},
        outputs={"steel": 1},
        carbon_outputs={"co2_stored": 2.7, "co2_slip": 0.13},
    )
    tech = DummyTechnology(name="BF+CCS", dynamic_business_case=[feedstock])
    furnace_group = DummyFurnaceGroup(
        furnace_group_id="plant_ccs_fg1", technology=tech, status="operating", capacity=100
    )
    lp_model = DummyTradeLPModel()
    config = create_mock_config()

    process = create_process_from_furnace_group(furnace_group, lp_model, config)

    assert len(process.bill_of_materials) == 1
    bom = process.bill_of_materials[0]

    # dependent_commodities keys are real tlp.Commodity objects — look up by name
    dep_by_name = {c.name: v for c, v in bom.dependent_commodities.items()}

    assert "co2_stored" in dep_by_name, "co2_stored should be bridged into dependent_commodities"
    assert "co2_slip" in dep_by_name, "co2_slip should be bridged into dependent_commodities"

    # Values are converted: tCO2/t-product-output → tCO2/t-primary-input
    assert dep_by_name["co2_stored"] == pytest.approx(2.7 / required_quantity)
    assert dep_by_name["co2_slip"] == pytest.approx(0.13 / required_quantity)


def _per_product_feedstock():
    """Feedstock authored per tonne of product: 1.4565 t input, 0.45 t bio-PCI and 0.45 MWh per tonne of product."""
    return DummyFeedstock(
        name="BF_IO_LOW",
        metallic_charge="io_low",
        required_quantity=1.4565,
        maximum_share=1.0,
        minimum_share=0.0,
        secondary_feedstock={"bio_pci": 0.45},
        outputs={"steel": 1},
        energy_requirements={"electricity": 0.45},
    )


def test_create_process_from_furnace_group_books_energy_and_secondary_feedstock_per_tonne_of_input():
    """Secondary feedstock and energy ratios are divided by the required input quantity like carbon outputs."""
    tech = DummyTechnology(name="BF", dynamic_business_case=[_per_product_feedstock()])
    furnace_group = DummyFurnaceGroup(
        furnace_group_id="plant_bf_fg1", technology=tech, status="operating", capacity=100
    )

    process = create_process_from_furnace_group(furnace_group, DummyTradeLPModel(), create_mock_config())

    dep_by_name = {c.name: v for c, v in process.bill_of_materials[0].dependent_commodities.items()}
    assert dep_by_name["bio_pci"] == pytest.approx(0.45 / 1.4565)
    assert dep_by_name["electricity"] == pytest.approx(0.45 / 1.4565)


def test_create_process_from_meta_furnace_group_books_energy_and_secondary_feedstock_per_tonne_of_input():
    """The meta-furnace-group builder applies the same per-input conversion."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import create_process_from_meta_furnace_group

    meta_fg = DummyMetaFurnaceGroup(
        meta_furnace_group_id="cluster_BF_CHN",
        technology_name="BF",
        chosen_reductant="",
        location="plant_location",
        total_capacity=Volumes(100.0),
        weighted_avg_carbon_cost=0.0,
        dynamic_business_case=[_per_product_feedstock()],
    )

    process = create_process_from_meta_furnace_group(meta_fg, DummyTradeLPModel(), create_mock_config())

    dep_by_name = {c.name: v for c, v in process.bill_of_materials[0].dependent_commodities.items()}
    assert dep_by_name["bio_pci"] == pytest.approx(0.45 / 1.4565)
    assert dep_by_name["electricity"] == pytest.approx(0.45 / 1.4565)


def test_create_process_from_furnace_group_zero_carbon_output_excluded():
    """Zero-valued carbon outputs are excluded from dependent_commodities (no LP effect, avoids noise)."""
    feedstock = DummyFeedstock(
        name="BF_CCS_HS2",
        metallic_charge="hot_metal",
        required_quantity=1.0,
        maximum_share=1.0,
        minimum_share=0.0,
        secondary_feedstock={},
        outputs={"steel": 1},
        carbon_outputs={"co2_stored": 2.7, "co2_utilised": 0.0},
    )
    tech = DummyTechnology(name="BF+CCS2", dynamic_business_case=[feedstock])
    furnace_group = DummyFurnaceGroup(
        furnace_group_id="plant_ccs_fg2", technology=tech, status="operating", capacity=100
    )
    lp_model = DummyTradeLPModel()
    config = create_mock_config()

    process = create_process_from_furnace_group(furnace_group, lp_model, config)
    bom = process.bill_of_materials[0]
    dep_by_name = {c.name: v for c, v in bom.dependent_commodities.items()}

    assert "co2_stored" in dep_by_name
    assert "co2_utilised" not in dep_by_name, "zero-valued carbon output should be excluded"


def test_add_furnace_groups_as_process_centers():
    # Create a dummy plant with one active furnace group.
    tech = DummyTechnology(name="EAF", dynamic_business_case=[])
    furnace_group = DummyFurnaceGroup(furnace_group_id="plant2_fg1", technology=tech, status="operating", capacity=50)
    plant = DummyPlant(plant_id="plant2", furnace_groups=[furnace_group])
    repo = DummyRepository()
    repo.plants.items = [plant]
    repo.plants.data = {"plant2": plant}
    lp_model = DummyTradeLPModel()
    config = create_mock_config()

    # Pass modelled_products as required.
    add_furnace_groups_as_process_centers(repo, lp_model, config)
    # Check that a process center was added
    assert len(lp_model.process_centers) == 1
    pc = lp_model.process_centers[0]
    expected_capacity = config.capacity_limit * furnace_group.capacity
    assert pc.capacity == expected_capacity
    # Also check that the process is now in the lp_model processes
    assert "EAF" in lp_model._processes


def test_add_furnace_groups_as_process_centers_uses_trade_carbon_cost():
    """The process centre's production cost is the furnace group's utilisation-independent trade carbon cost."""
    tech = DummyTechnology(name="EAF", dynamic_business_case=[])
    furnace_group = DummyFurnaceGroup(
        furnace_group_id="plant2_fg1",
        technology=tech,
        status="operating",
        capacity=50,
        trade_carbon_cost_per_unit=42.5,
    )
    plant = DummyPlant(plant_id="plant2", furnace_groups=[furnace_group])
    repo = DummyRepository()
    repo.plants.items = [plant]
    repo.plants.data = {"plant2": plant}
    lp_model = DummyTradeLPModel()

    add_furnace_groups_as_process_centers(repo, lp_model, create_mock_config())

    assert lp_model.process_centers[0].production_cost == 42.5


def test_add_furnace_groups_as_process_centers_passes_embedded_carbon_fields():
    """Own intensity and last year's upstream intensity and carbon paid reach the process centre on both paths."""
    tech = DummyTechnology(name="EAF", dynamic_business_case=[])
    furnace_group = DummyFurnaceGroup(furnace_group_id="plant2_fg1", technology=tech, status="operating", capacity=50)
    furnace_group.trade_emission_intensity = 1.8
    furnace_group.upstream_emission_intensity = 0.4
    furnace_group.upstream_carbon_cost_paid = 12.0
    plant = DummyPlant(plant_id="plant2", furnace_groups=[furnace_group])
    repo = DummyRepository()
    repo.plants.items = [plant]
    repo.plants.data = {"plant2": plant}
    lp_model = DummyTradeLPModel()
    add_furnace_groups_as_process_centers(repo, lp_model, create_mock_config())
    pc = lp_model.process_centers[0]
    assert (pc.emission_intensity, pc.upstream_emission_intensity, pc.upstream_carbon_cost_paid) == (1.8, 0.4, 12.0)

    meta_fg = DummyMetaFurnaceGroup(
        meta_furnace_group_id="cluster_EAF_CHN",
        technology_name="EAF",
        chosen_reductant="",
        location="plant_location",
        total_capacity=Volumes(100.0),
        weighted_avg_carbon_cost=30.0,
        dynamic_business_case=[],
        weighted_avg_emission_intensity=0.2,
        weighted_avg_upstream_emission_intensity=1.5,
        weighted_avg_upstream_carbon_cost_paid=45.0,
    )
    lp_model = DummyTradeLPModel()
    add_furnace_groups_as_process_centers(
        DummyRepository(), lp_model, create_mock_config(), furnace_groups_override=[meta_fg]
    )
    pc = lp_model.process_centers[0]
    assert (pc.emission_intensity, pc.upstream_emission_intensity, pc.upstream_carbon_cost_paid) == (0.2, 1.5, 45.0)


def test_add_furnace_groups_as_process_centers_energy_costs_are_facility_specific():
    """Two furnace groups sharing a technology reuse the same Process/BOM (built from
    whichever FG came first), but must each carry their own energy cost override so the
    LP objective isn't priced on the first FG's energy costs fleet-wide."""
    feedstock = DummyFeedstock(
        name="scrap_feed",
        metallic_charge="scrap",
        required_quantity=1.0,
        maximum_share=1.0,
        minimum_share=0.0,
        secondary_feedstock={},
        outputs={"steel": 1.0},
    )
    tech = DummyTechnology(name="EAF", dynamic_business_case=[feedstock])

    fg1 = DummyFurnaceGroup(furnace_group_id="fg1", technology=tech, status="operating", capacity=50)
    fg1.energy_vopex_by_input = {"scrap": 10.0}
    fg2 = DummyFurnaceGroup(furnace_group_id="fg2", technology=tech, status="operating", capacity=80)
    fg2.energy_vopex_by_input = {"scrap": 40.0}

    plant1 = DummyPlant(plant_id="plant1", furnace_groups=[fg1])
    plant2 = DummyPlant(plant_id="plant2", furnace_groups=[fg2])
    repo = DummyRepository()
    repo.plants.items = [plant1, plant2]
    repo.plants.data = {"plant1": plant1, "plant2": plant2}

    lp_model = DummyTradeLPModel()
    config = create_mock_config()

    add_furnace_groups_as_process_centers(repo, lp_model, config)

    pc1 = next(pc for pc in lp_model.process_centers if pc.name == "fg1")
    pc2 = next(pc for pc in lp_model.process_centers if pc.name == "fg2")

    # Both furnace groups reuse the same (first-built) shared Process/BOM...
    assert pc1.process is pc2.process
    # ...but each ProcessCenter carries its own facility-specific energy cost override.
    assert pc1.energy_costs_per_input["scrap"] == pytest.approx(10.0)
    assert pc2.energy_costs_per_input["scrap"] == pytest.approx(40.0)


def test_add_furnace_groups_as_process_centers_reductant_variants_get_distinct_bom():
    """Two furnace groups of the same technology but different chosen_reductant must NOT
    share a Process/BOM — each reductant's feedstock (input ratio, energy cost) is different,
    and baking one reductant's BOM in fleet-wide would misprice/mislegalize every facility on
    the other reductant."""
    coke_feed = DummyFeedstock(
        name="bf_iron_ore_coke",
        metallic_charge="iron_ore",
        required_quantity=1.6,
        maximum_share=1.0,
        minimum_share=0.0,
        secondary_feedstock={},
        outputs={"steel": 1.0},
        reductant="coke",
    )
    hydrogen_feed = DummyFeedstock(
        name="bf_iron_ore_hydrogen",
        metallic_charge="iron_ore",
        required_quantity=1.4,
        maximum_share=1.0,
        minimum_share=0.0,
        secondary_feedstock={},
        outputs={"steel": 1.0},
        reductant="hydrogen",
    )
    tech = DummyTechnology(name="BF", dynamic_business_case=[coke_feed, hydrogen_feed])

    fg_coke = DummyFurnaceGroup(
        furnace_group_id="fg_coke", technology=tech, status="operating", capacity=50, chosen_reductant="coke"
    )
    fg_coke.energy_vopex_by_input = {"iron_ore": 16.0}
    fg_hydrogen = DummyFurnaceGroup(
        furnace_group_id="fg_hydrogen", technology=tech, status="operating", capacity=80, chosen_reductant="hydrogen"
    )
    fg_hydrogen.energy_vopex_by_input = {"iron_ore": 56.0}

    plant1 = DummyPlant(plant_id="plant1", furnace_groups=[fg_coke])
    plant2 = DummyPlant(plant_id="plant2", furnace_groups=[fg_hydrogen])
    repo = DummyRepository()
    repo.plants.items = [plant1, plant2]
    repo.plants.data = {"plant1": plant1, "plant2": plant2}

    lp_model = DummyTradeLPModel()
    config = create_mock_config()

    add_furnace_groups_as_process_centers(repo, lp_model, config)

    pc_coke = next(pc for pc in lp_model.process_centers if pc.name == "fg_coke")
    pc_hydrogen = next(pc for pc in lp_model.process_centers if pc.name == "fg_hydrogen")

    # Distinct Process objects (different reductants), but grouped under the same technology.
    assert pc_coke.process is not pc_hydrogen.process
    assert pc_coke.process.technology == "BF"
    assert pc_hydrogen.process.technology == "BF"
    assert pc_coke.process.name != pc_hydrogen.process.name

    # Each Process's own BOM reflects only that reductant's feedstock/input ratio.
    coke_boms = pc_coke.process.bill_of_materials
    hydrogen_boms = pc_hydrogen.process.bill_of_materials
    assert len(coke_boms) == 1
    assert len(hydrogen_boms) == 1
    assert coke_boms[0].parameters["input_ratio"] == pytest.approx(1.6)
    assert hydrogen_boms[0].parameters["input_ratio"] == pytest.approx(1.4)
    # Energy cost is per ton of input: energy_vopex_by_input / required_quantity_per_ton_of_product.
    assert coke_boms[0].energy_cost == pytest.approx(16.0 / 1.6)
    assert hydrogen_boms[0].energy_cost == pytest.approx(56.0 / 1.4)


def test_add_demand_centers_as_process_centers():
    # Create a dummy demand center.
    year = 2025
    demand_center = DummyDemandCenter(demand_center_id="demand1", demand_by_year={year: 200})
    repo = DummyRepository()
    repo.demand_centers.items = [demand_center]
    repo.demand_centers.data = {"demand1": demand_center}
    lp_model = DummyTradeLPModel()

    add_demand_centers_as_process_centers(repo, lp_model, year)
    # Check that the "demand" process is added.
    assert "demand" in lp_model._processes
    # Check that a process center was added with capacity equal to the demand.
    pc = lp_model.process_centers[0]
    assert pc.capacity == 200
    assert pc.location == demand_center.center_of_gravity


def test_add_suppliers_as_process_centers():
    # Create a dummy supplier.
    year = 2025
    supplier = DummySupplier(supplier_id="sup1", commodity="scrap", capacity_by_year={year: 300})
    repo = DummyRepository()
    repo.suppliers.items = [supplier]
    repo.suppliers.data = {"sup1": supplier}
    lp_model = DummyTradeLPModel()
    config = create_mock_config()

    add_suppliers_as_process_centers(repo, lp_model, year, config)
    # Check that a supply process for the commodity is created.
    supply_process_name = "scrap_supply"
    assert supply_process_name in lp_model._processes
    # Check that a process center was added for the supplier.
    assert any(pc.name == "sup1" for pc in lp_model.process_centers)
    # Also check that the capacity is set correctly.
    pc = next(pc for pc in lp_model.process_centers if pc.name == "sup1")
    assert pc.capacity == 300


def test_set_up_steel_trade_lp(monkeypatch):
    # For this test we need a repository with plants, demand centers, and suppliers.
    year = 2025

    # Create a dummy furnace group and plant.
    tech = DummyTechnology(name="EAF", dynamic_business_case=None)
    furnace_group = DummyFurnaceGroup(furnace_group_id="plant3_fg1", technology=tech, status="operating", capacity=75)
    plant = DummyPlant(plant_id="plant3", furnace_groups=[furnace_group])
    repo = DummyRepository()
    repo.plants.items = [plant]
    repo.plants.data = {"plant3": plant}

    # Create a dummy demand center.
    demand_center = DummyDemandCenter(demand_center_id="demand2", demand_by_year={year: 150})
    repo.demand_centers.items = [demand_center]
    repo.demand_centers.data = {"demand2": demand_center}

    # Create a dummy supplier.
    supplier = DummySupplier(supplier_id="sup2", commodity="scrap", capacity_by_year={year: 250})
    repo.suppliers.items = [supplier]
    repo.suppliers.data = {"sup2": supplier}

    # Patch DummyTradeLPModel.__init__ using monkeypatch.
    orig_init = ORIGINAL_DUMMY_TRADE_LP_MODEL_INIT

    def init_with_processes(self, lp_epsilon=1e-3, year=None, solver_options=None, random_seed=42, **kwargs):
        orig_init(self, lp_epsilon, year, solver_options)
        for proc_name in [
            "BF",
            "DRI",
            "EAF",
            "BOF",
            "demand",
            "scrap_supply",
            "Prep Sinter",
            "io_high_supply",
            "io_mid_supply",
            "io_low_supply",
            "pellets_high_supply",
            "pellets_mid_supply",
        ]:
            self._processes[proc_name] = DummyProcess(proc_name, DummyProcessType.PRODUCTION, [])

    monkeypatch.setattr(DummyTradeLPModel, "__init__", init_with_processes)

    mock_config = create_mock_config()
    message_bus = DummyMessageBus(repo)
    lp_model = set_up_steel_trade_lp(
        message_bus=message_bus, year=year, config=mock_config, legal_process_connectors=[]
    )
    # Check that the legal connector processes are present.
    process_names = [p.name for p in lp_model.processes]
    for key in [
        "BF",
        "DRI",
        "EAF",
        "BOF",
        "demand",
        "scrap_supply",
        "Prep Sinter",
        "io_high_supply",
        "io_mid_supply",
        "io_low_supply",
        "pellets_high_supply",
        "pellets_mid_supply",
    ]:
        assert key in process_names
    # Check that some process centers were added from the furnace groups, demand centers, and suppliers.
    assert len(lp_model.process_centers) >= 3


def test_set_up_steel_trade_lp_connector_wiring_covers_all_reductant_variants(monkeypatch):
    """A LegalProcessConnector names a technology (e.g. "BF" -> "BOF"), which may resolve to
    several reductant-variant Process objects. Connector wiring must expand to every
    combination, so a coke-BF facility and a hydrogen-BF facility both connect to BOF —
    connectivity stays technology-level even though BOM content is now variant-level."""
    from steelo.domain.models import LegalProcessConnector

    year = 2025

    coke_feed = DummyFeedstock(
        name="bf_iron_ore_coke",
        metallic_charge="iron_ore",
        required_quantity=1.6,
        maximum_share=1.0,
        minimum_share=0.0,
        secondary_feedstock={},
        outputs={"hot_metal": 1.0},
        reductant="coke",
    )
    hydrogen_feed = DummyFeedstock(
        name="bf_iron_ore_hydrogen",
        metallic_charge="iron_ore",
        required_quantity=1.4,
        maximum_share=1.0,
        minimum_share=0.0,
        secondary_feedstock={},
        outputs={"hot_metal": 1.0},
        reductant="hydrogen",
    )
    tech = DummyTechnology(name="BF", dynamic_business_case=[coke_feed, hydrogen_feed], product="hot_metal")

    fg_coke = DummyFurnaceGroup(
        furnace_group_id="fg_coke", technology=tech, status="operating", capacity=50, chosen_reductant="coke"
    )
    fg_hydrogen = DummyFurnaceGroup(
        furnace_group_id="fg_hydrogen", technology=tech, status="operating", capacity=80, chosen_reductant="hydrogen"
    )
    plant1 = DummyPlant(plant_id="plant1", furnace_groups=[fg_coke])
    plant2 = DummyPlant(plant_id="plant2", furnace_groups=[fg_hydrogen])
    repo = DummyRepository()
    repo.plants.items = [plant1, plant2]
    repo.plants.data = {"plant1": plant1, "plant2": plant2}

    # Pre-register a downstream "BOF" process (as the existing test above does), since it's
    # not built from a furnace group in this test.
    orig_init = ORIGINAL_DUMMY_TRADE_LP_MODEL_INIT

    def init_with_bof_process(self, lp_epsilon=1e-3, year=None, solver_options=None, random_seed=42, **kwargs):
        orig_init(self, lp_epsilon, year, solver_options)
        self._processes["BOF"] = DummyProcess("BOF", DummyProcessType.PRODUCTION, [])

    monkeypatch.setattr(DummyTradeLPModel, "__init__", init_with_bof_process)

    mock_config = create_mock_config()
    message_bus = DummyMessageBus(repo)
    lp_model = set_up_steel_trade_lp(
        message_bus=message_bus,
        year=year,
        config=mock_config,
        legal_process_connectors=[LegalProcessConnector(from_technology_name="BF", to_technology_name="BOF")],
    )

    bf_processes = {p.name: p for p in lp_model.processes if p.technology == "BF"}
    assert set(bf_processes.keys()) == {"BF_coke", "BF_hydrogen"}
    bof_process = next(p for p in lp_model.processes if p.name == "BOF")

    wired_pairs = {(conn.from_process.name, conn.to_process.name) for conn in lp_model.connectors}
    assert ("BF_coke", "BOF") in wired_pairs
    assert ("BF_hydrogen", "BOF") in wired_pairs
    assert all(conn.to_process is bof_process for conn in lp_model.connectors if conn.from_process.technology == "BF")


def test_solve_steel_trade_lp_and_return_commodity_allocations(monkeypatch):
    # Ensure DummyTradeLPModel.__init__ is the original one.
    monkeyatch_init = ORIGINAL_DUMMY_TRADE_LP_MODEL_INIT
    monkeypatch.setattr(DummyTradeLPModel, "__init__", monkeyatch_init)

    # Create a dummy LP model and repository.
    repo = DummyRepository()
    year = 2025

    # For testing allocations, create a supplier and a demand center.
    supplier = DummySupplier(supplier_id="sup3", commodity="scrap", capacity_by_year={year: 400})
    repo.suppliers.items = [supplier]
    repo.suppliers.data = {"sup3": supplier}

    demand_center = DummyDemandCenter(demand_center_id="demand3", demand_by_year={year: 350})
    repo.demand_centers.items = [demand_center]
    repo.demand_centers.data = {"demand3": demand_center}

    # Also create a plant with a furnace group for the non-supplier branch.
    tech = DummyTechnology(name="EAF", dynamic_business_case=None)
    furnace_group = DummyFurnaceGroup(furnace_group_id="plant4_fg1", technology=tech, status="operating", capacity=60)
    plant = DummyPlant(plant_id="plant4", furnace_groups=[furnace_group])
    repo.plants.items = [plant]
    repo.plants.data = {"plant4": plant}

    lp_model = DummyTradeLPModel()
    # Populate lp_model with a commodity.
    commodity = DummyCommodity("steel")
    lp_model.commodities.append(commodity)
    # Pre-create dummy processes for supplier and demand.
    supplier_process = DummyProcess("sup3_supply", DummyProcessType.SUPPLY, [])
    demand_process = DummyProcess("demand", DummyProcessType.DEMAND, [])
    lp_model._processes["sup3_supply"] = supplier_process
    lp_model._processes["demand"] = demand_process

    # Create dummy process centers for allocation:
    from_pc = DummyProcessCenter("sup3", supplier_process, 400, supplier.location)
    to_pc = DummyProcessCenter("demand3", demand_process, 350, demand_center.center_of_gravity)
    # Add a positive allocation to the LP model's allocations dictionary.
    lp_model.allocations.allocations[(from_pc, to_pc, commodity)] = 100.0

    allocations = solve_steel_trade_lp_and_return_commodity_allocations(lp_model, repo)
    # Check that the returned dict has an entry for "steel"
    assert "steel" in allocations
    # And that our dummy allocation was recorded.
    alloc_obj = allocations["steel"]
    # Our dummy add_allocation appends to a records list.
    assert alloc_obj.allocations[supplier][demand_center] == 100.0


# --- Tests for enforce_trade_tariffs_on_allocations ---


class DummyTradeTariff:
    """Mock TradeTariff for testing."""

    def __init__(
        self,
        tariff_name,
        from_iso3,
        to_iso3,
        commodity=None,
        quota=None,
        tax_absolute=None,
        tax_percentage=None,
        green_steel_exemption=None,
    ):
        self.tariff_name = tariff_name
        self.from_iso3 = from_iso3
        self.to_iso3 = to_iso3
        self.commodity = commodity
        self.quota = quota
        self.tax_absolute = tax_absolute
        self.tax_percentage = tax_percentage
        self.green_steel_exemption = green_steel_exemption


def test_enforce_trade_tariffs_with_quota():
    """Test that quotas are correctly applied to allocations."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import enforce_trade_tariffs_on_allocations

    lp_model = DummyTradeLPModel()
    message_bus = DummyMessageBus(DummyRepository())
    message_bus.env.average_commodity_price_per_region = {}

    tariffs = [
        DummyTradeTariff(tariff_name="quota_tariff", from_iso3="USA", to_iso3="CHN", commodity="steel", quota=1000.0)
    ]

    enforce_trade_tariffs_on_allocations(message_bus, tariffs, lp_model)

    # Verify quota was added - the function should call add_tariff_information
    # Since we mocked add_tariff_information, we can't directly verify but we ensure no errors


def test_enforce_trade_tariffs_with_absolute_tax():
    """Test that absolute taxes are correctly applied."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import enforce_trade_tariffs_on_allocations

    lp_model = DummyTradeLPModel()
    message_bus = DummyMessageBus(DummyRepository())
    message_bus.env.average_commodity_price_per_region = {}

    tariffs = [
        DummyTradeTariff(tariff_name="abs_tax", from_iso3="USA", to_iso3="CHN", commodity="steel", tax_absolute=50.0)
    ]

    enforce_trade_tariffs_on_allocations(message_bus, tariffs, lp_model)
    # Should complete without errors


def test_enforce_trade_tariffs_with_percentage_tax():
    """Test that percentage taxes are correctly converted to absolute values."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import enforce_trade_tariffs_on_allocations

    lp_model = DummyTradeLPModel()
    message_bus = DummyMessageBus(DummyRepository())
    # Set up average prices for percentage calculation
    message_bus.env.average_commodity_price_per_region = {("steel", "USA"): 1000.0}

    tariffs = [
        DummyTradeTariff(tariff_name="pct_tax", from_iso3="USA", to_iso3="CHN", commodity="steel", tax_percentage=0.1)
    ]

    enforce_trade_tariffs_on_allocations(message_bus, tariffs, lp_model)
    # Should calculate tax as 0.1 * 1000.0 = 100.0


def test_enforce_trade_tariffs_with_wildcard_from():
    """Test that wildcard from_iso3='*' applies to all source countries."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import enforce_trade_tariffs_on_allocations

    lp_model = DummyTradeLPModel()
    message_bus = DummyMessageBus(DummyRepository())
    # Set up prices for multiple countries
    message_bus.env.average_commodity_price_per_region = {
        ("steel", "USA"): 1000.0,
        ("steel", "CHN"): 900.0,
        ("steel", "DEU"): 1100.0,
    }

    tariffs = [
        DummyTradeTariff(
            tariff_name="wildcard_from", from_iso3="*", to_iso3="EUR", commodity="steel", tax_percentage=0.05
        )
    ]

    enforce_trade_tariffs_on_allocations(message_bus, tariffs, lp_model)
    # Should apply to USA, CHN, and DEU to EUR


def test_enforce_trade_tariffs_with_wildcard_to():
    """Test that wildcard to_iso3='*' applies to all destination countries."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import enforce_trade_tariffs_on_allocations

    lp_model = DummyTradeLPModel()
    message_bus = DummyMessageBus(DummyRepository())
    message_bus.env.average_commodity_price_per_region = {
        ("steel", "USA"): 1000.0,
        ("steel", "CHN"): 900.0,
        ("steel", "DEU"): 1100.0,
    }

    tariffs = [
        DummyTradeTariff(
            tariff_name="wildcard_to", from_iso3="USA", to_iso3="*", commodity="steel", tax_percentage=0.05
        )
    ]

    enforce_trade_tariffs_on_allocations(message_bus, tariffs, lp_model)
    # Should apply from USA to all other countries


def test_enforce_trade_tariffs_with_nan_values():
    """Test that NaN values in quota/tax are properly skipped."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import enforce_trade_tariffs_on_allocations
    import math

    lp_model = DummyTradeLPModel()
    message_bus = DummyMessageBus(DummyRepository())
    message_bus.env.average_commodity_price_per_region = {}

    tariffs = [
        DummyTradeTariff(tariff_name="nan_quota", from_iso3="USA", to_iso3="CHN", commodity="steel", quota=math.nan),
        DummyTradeTariff(
            tariff_name="nan_tax", from_iso3="USA", to_iso3="CHN", commodity="steel", tax_absolute=math.nan
        ),
    ]

    enforce_trade_tariffs_on_allocations(message_bus, tariffs, lp_model)
    # Should complete without errors, skipping NaN values


def test_enforce_trade_tariffs_iron_products_mapping():
    """Test that iron products are correctly mapped to 'iron' commodity."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import enforce_trade_tariffs_on_allocations

    lp_model = DummyTradeLPModel()
    message_bus = DummyMessageBus(DummyRepository())
    message_bus.env.average_commodity_price_per_region = {("iron", "USA"): 800.0}

    # Test with various iron products
    for iron_product in ["pig iron", "dri", "hbi"]:
        tariffs = [
            DummyTradeTariff(
                tariff_name="iron_tax",
                from_iso3="USA",
                to_iso3="CHN",
                commodity=iron_product,
                tax_percentage=0.1,
            )
        ]
        enforce_trade_tariffs_on_allocations(message_bus, tariffs, lp_model)
        # Should map to iron commodity


def test_enforce_trade_tariffs_wildcard_from_iron_product_keyed_by_traded_commodity():
    """Test that a wildcard-exporter tariff on an iron product is keyed by that product, not by 'iron'."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import enforce_trade_tariffs_on_allocations

    lp_model = DummyTradeLPModel()
    message_bus = DummyMessageBus(DummyRepository())
    message_bus.env.average_commodity_price_per_region = {
        ("iron", "USA"): 400.0,
        ("iron", "BRA"): 300.0,
        ("steel", "USA"): 1000.0,
    }

    tariffs = [
        DummyTradeTariff(
            tariff_name="wildcard_from_pig_iron", from_iso3="*", to_iso3="DEU", commodity="pig_iron", tax_percentage=0.1
        )
    ]

    enforce_trade_tariffs_on_allocations(message_bus, tariffs, lp_model)

    # Priced at each exporter's average iron price, keyed by the traded commodity the LP edges carry
    assert lp_model.tax_dict == {
        ("USA", "DEU", "pig_iron"): pytest.approx(40.0),
        ("BRA", "DEU", "pig_iron"): pytest.approx(30.0),
    }


def test_enforce_trade_tariffs_wildcard_commodity_keyed_by_price_family():
    """Test that a wildcard-commodity tariff is priced and keyed per price family ('iron', 'steel')."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import enforce_trade_tariffs_on_allocations

    lp_model = DummyTradeLPModel()
    message_bus = DummyMessageBus(DummyRepository())
    message_bus.env.average_commodity_price_per_region = {
        ("iron", "USA"): 400.0,
        ("steel", "USA"): 1000.0,
        ("steel", "CHN"): 900.0,
    }

    tariffs = [
        DummyTradeTariff(tariff_name="all_goods", from_iso3="USA", to_iso3="DEU", commodity="*", tax_percentage=0.1)
    ]

    enforce_trade_tariffs_on_allocations(message_bus, tariffs, lp_model)

    # The "iron" key reaches hot_metal, pig_iron, dri_* etc. through potential_tariff_keys
    assert lp_model.tax_dict == {
        ("USA", "DEU", "iron"): pytest.approx(40.0),
        ("USA", "DEU", "steel"): pytest.approx(100.0),
    }


def test_potential_tariff_keys_iron_products_match_iron_family():
    """Test that iron products also match tariffs set on the 'iron' family, without a duplicate wildcard key."""
    from steelo.domain.trade_modelling.trade_lp_modelling import potential_tariff_keys

    hot_metal_keys = potential_tariff_keys("USA", "DEU", "hot_metal")
    assert ("USA", "DEU", "iron") in hot_metal_keys
    assert ("*", "DEU", "iron") in hot_metal_keys
    assert ("USA", "*", "iron") in hot_metal_keys
    # The wildcard-commodity key covers every commodity once, so it must not be repeated
    assert hot_metal_keys.count(("USA", "DEU", "*")) == 1
    assert len(hot_metal_keys) == len(set(hot_metal_keys))

    # Non-iron commodities and the family itself keep the four base keys
    assert potential_tariff_keys("USA", "DEU", "steel") == [
        ("USA", "DEU", "steel"),
        ("*", "DEU", "steel"),
        ("USA", "*", "steel"),
        ("USA", "DEU", "*"),
    ]
    assert len(potential_tariff_keys("USA", "DEU", "iron")) == 4


def test_tm_pam_connector_tariff_cost_includes_iron_family():
    """Test that TM_PAM_connector adds 'iron' family tariffs to iron-product edges, as the LP does."""
    from types import SimpleNamespace

    from steelo.domain.trade_modelling.TM_PAM_connector import TM_PAM_connector

    connector = SimpleNamespace(
        tariff_taxes={
            ("USA", "DEU", "iron"): 40.0,
            ("USA", "DEU", "pig_iron"): 5.0,
            ("USA", "DEU", "steel"): 100.0,
        }
    )

    assert TM_PAM_connector.get_tariff_cost(connector, "USA", "DEU", "pig_iron") == pytest.approx(45.0)
    assert TM_PAM_connector.get_tariff_cost(connector, "USA", "DEU", "hot_metal") == pytest.approx(40.0)
    assert TM_PAM_connector.get_tariff_cost(connector, "USA", "DEU", "steel") == pytest.approx(100.0)


# --- Tests for fix_to_zero_allocations_where_distance_doesnt_match_commodity ---


class DummyLocation:
    def __init__(self, iso3):
        self.iso3 = iso3


def test_fix_allocations_hot_metal_short_distance():
    """Test that hot metal allocations are allowed within hot_metal_radius."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import (
        fix_to_zero_allocations_where_distance_doesnt_match_commodity,
    )

    lp_model = DummyTradeLPModel()
    config = create_mock_config()
    config.hot_metal_radius = 10.0
    config.closely_allocated_products = ["hot_metal"]

    # Create allocation variables
    DummyProcessCenter("pc1", DummyProcess("p1", DummyProcessType.PRODUCTION, []), 100, DummyLocation("USA"))
    DummyProcessCenter("pc2", DummyProcess("p2", DummyProcessType.PRODUCTION, []), 100, DummyLocation("USA"))

    # Add allocation variable
    var = DummyVariable()
    lp_model.lp_model.allocation_variables[("pc1", "pc2", "hot_metal")] = var

    # Mock get_distance to return short distance

    def mock_get_distance(from_pc, to_pc):
        return 5.0  # Within hot metal radius

    lp_model.get_distance = mock_get_distance

    result = fix_to_zero_allocations_where_distance_doesnt_match_commodity(lp_model, config)

    # Hot metal should be allowed at short distance
    assert result is not None


def test_fix_allocations_pig_iron_long_distance():
    """Test that pig iron allocations are allowed over long distances."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import (
        fix_to_zero_allocations_where_distance_doesnt_match_commodity,
    )

    lp_model = DummyTradeLPModel()
    config = create_mock_config()
    config.hot_metal_radius = 10.0
    config.distantly_allocated_products = ["pig_iron"]

    var = DummyVariable()
    lp_model.lp_model.allocation_variables[("pc1", "pc2", "pig_iron")] = var

    def mock_get_distance(from_pc, to_pc):
        return 1000.0  # Long distance

    lp_model.get_distance = mock_get_distance

    result = fix_to_zero_allocations_where_distance_doesnt_match_commodity(lp_model, config)

    # Pig iron should be allowed at long distance
    assert result is not None


# --- Tests for adapt_allocation_costs_for_carbon_border_mechanisms ---


class DummyCountryMapping:
    def __init__(self, iso3, **bloc_flags):
        self.iso3 = iso3
        for column, member in bloc_flags.items():
            setattr(self, column, member)


class DummyCarbonBorderMechanism:
    def __init__(self, mechanism_name, applying_region_column, start_year, end_year=None, common_carbon_cost=False):
        self.mechanism_name = mechanism_name
        self.applying_region_column = applying_region_column
        self.start_year = start_year
        self.end_year = end_year
        self.common_carbon_cost = common_carbon_cost

    def is_active(self, year):
        if year < self.start_year:
            return False
        if self.end_year is not None and year > self.end_year:
            return False
        return True

    def get_applying_region_countries(self, country_mappings):
        return {
            iso3 for iso3, mapping in country_mappings.items() if getattr(mapping, self.applying_region_column, False)
        }


BORDER_COUNTRY_MAPPINGS = {
    "DEU": DummyCountryMapping("DEU", EFTA_EUCU=True),
    "FRA": DummyCountryMapping("FRA", EFTA_EUCU=True),
    "NOR": DummyCountryMapping("NOR", EFTA_EUCU=True),
    "CHE": DummyCountryMapping("CHE", EFTA_EUCU=True, Switzerland=True),
    "CHN": DummyCountryMapping("CHN", China=True),
    "KOR": DummyCountryMapping("KOR"),
    "IND": DummyCountryMapping("IND"),
    "USA": DummyCountryMapping("USA"),
}
BORDER_PRICES = {"DEU": 50.0, "FRA": 50.0, "NOR": 50.0, "CHE": 50.0, "CHN": 13.9, "KOR": 7.6}
EFTA_EUCU = DummyCarbonBorderMechanism("EFTA/EUCU", "EFTA_EUCU", start_year=2026)
CHINA = DummyCarbonBorderMechanism("China", "China", start_year=2025)
SWITZERLAND = DummyCarbonBorderMechanism("Switzerland", "Switzerland", start_year=2025)


def _border_producer(name, iso3, own_intensity=1.5, upstream_intensity=0.5, own_paid=20.0, upstream_paid=5.0):
    """Production centre with E = 2.0 tCO2/t and 25 USD/t already paid by default."""
    return DummyProcessCenter(
        name,
        DummyProcess(f"process_{name}", DummyProcessType.PRODUCTION, []),
        100,
        DummyLocation(iso3),
        production_cost=own_paid,
        emission_intensity=own_intensity,
        upstream_emission_intensity=upstream_intensity,
        upstream_carbon_cost_paid=upstream_paid,
    )


def _border_demand(name, iso3):
    return DummyProcessCenter(
        name, DummyProcess(f"process_{name}", DummyProcessType.DEMAND, []), 100, DummyLocation(iso3)
    )


@contextmanager
def _collect_logs(logger_name, level):
    """Handler on the function logger itself: caplog relies on propagation, which the project
    logging config (installed by other tests) can disable."""
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger(logger_name)
    collector = _Collector(level=level)
    previous_level = logger.level
    logger.setLevel(level)
    logger.addHandler(collector)
    try:
        yield records
    finally:
        logger.removeHandler(collector)
        logger.setLevel(previous_level)


ADJUST_LOGGER = (
    "steelo.domain.trade_modelling.set_up_steel_trade_lp.adapt_allocation_costs_for_carbon_border_mechanisms"
)
OUTCOMES_LOGGER = "steelo.domain.trade_modelling.set_up_steel_trade_lp.log_carbon_border_outcomes"


def _border_lp(arcs):
    """Dummy trade LP with the given (from, to, commodity) arcs, every allocation cost starting at 10.0."""
    lp_model = DummyTradeLPModel()
    lp_model.legal_allocations = list(arcs)
    lp_model.lp_model.allocation_costs = {(f.name, t.name, c.name): 10.0 for f, t, c in arcs}
    return lp_model


def _adjust(lp_model, mechanisms, year=2026, export_rebates=False, prices=None):
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import (
        adapt_allocation_costs_for_carbon_border_mechanisms,
    )

    adapt_allocation_costs_for_carbon_border_mechanisms(
        trade_lp=lp_model,
        carbon_border_mechanisms=mechanisms,
        country_mappings=BORDER_COUNTRY_MAPPINGS,
        year=year,
        destination_prices=BORDER_PRICES if prices is None else prices,
        export_rebates=export_rebates,
    )


def test_carbon_border_import_charge_on_embedded_emissions_net_of_carbon_paid():
    """Charge = (E_own + E_up) x P_d - (paid_own + paid_up) = 2.0 x 50 - 25 = 75 on the arc into the bloc."""
    steel = DummyCommodity("steel")
    arc = (_border_producer("chn_bof", "CHN"), _border_producer("deu_bof", "DEU"), steel)
    lp_model = _border_lp([arc])

    _adjust(lp_model, [EFTA_EUCU])

    assert lp_model.lp_model.allocation_costs[("chn_bof", "deu_bof", "steel")] == pytest.approx(10.0 + 75.0)
    assert lp_model.lp_model.carbon_border_charge == {("chn_bof", "deu_bof", "steel"): pytest.approx(75.0)}


def test_carbon_border_charge_floors_at_zero_and_no_rebate_by_default():
    """Carbon paid above the destination's price gives no charge, and no rebate unless enabled."""
    steel = DummyCommodity("steel")
    # DEU exporter paid 25 USD/t; KOR prices 2.0 x 7.6 = 15.2, so the difference is negative
    into_kor = (_border_producer("deu_bof", "DEU"), _border_producer("kor_bof", "KOR"), steel)
    into_ind = (_border_producer("deu_bof2", "DEU"), _border_producer("ind_bof", "IND"), steel)
    lp_model = _border_lp([into_kor, into_ind])

    _adjust(lp_model, [EFTA_EUCU])

    assert lp_model.lp_model.allocation_costs[("deu_bof", "kor_bof", "steel")] == 10.0
    assert lp_model.lp_model.allocation_costs[("deu_bof2", "ind_bof", "steel")] == 10.0
    assert lp_model.lp_model.carbon_border_charge == {}


def test_carbon_border_export_rebate_when_enabled():
    """With the toggle on, an export from the bloc to an unpriced country is rebated the carbon paid (-25)."""
    steel = DummyCommodity("steel")
    arc = (_border_producer("deu_bof", "DEU"), _border_producer("ind_bof", "IND"), steel)
    lp_model = _border_lp([arc])

    _adjust(lp_model, [EFTA_EUCU], export_rebates=True)

    assert lp_model.lp_model.allocation_costs[("deu_bof", "ind_bof", "steel")] == pytest.approx(10.0 - 25.0)
    assert lp_model.lp_model.carbon_border_charge[("deu_bof", "ind_bof", "steel")] == pytest.approx(-25.0)


def test_carbon_border_charge_applies_into_demand_centres():
    """Finished-steel imports into a demand centre inside the bloc are charged like plant imports."""
    steel = DummyCommodity("steel")
    arc = (_border_producer("chn_bof", "CHN"), _border_demand("deu_demand", "DEU"), steel)
    lp_model = _border_lp([arc])

    _adjust(lp_model, [EFTA_EUCU])

    assert lp_model.lp_model.allocation_costs[("chn_bof", "deu_demand", "steel")] == pytest.approx(10.0 + 75.0)


def test_carbon_border_skips_supplier_sources():
    """A supplier's production cost is a raw-material price, so supply arcs are never adjusted."""
    scrap = DummyCommodity("scrap")
    supplier = DummyProcessCenter(
        "chn_scrap",
        DummyProcess("scrap_supply", DummyProcessType.SUPPLY, []),
        100,
        DummyLocation("CHN"),
        production_cost=300.0,
    )
    lp_model = _border_lp([(supplier, _border_producer("deu_eaf", "DEU"), scrap)])

    _adjust(lp_model, [EFTA_EUCU])

    assert lp_model.lp_model.allocation_costs[("chn_scrap", "deu_eaf", "scrap")] == 10.0
    assert lp_model.lp_model.carbon_border_charge == {}


def test_carbon_border_intra_bloc_arcs_unchanged():
    """DEU -> FRA sit in one applying set and never adjust each other, toggle on or off."""
    steel = DummyCommodity("steel")
    for export_rebates in (False, True):
        lp_model = _border_lp(
            [
                (
                    _border_producer("deu_bof", "DEU", own_paid=0.0, upstream_paid=0.0),
                    _border_producer("fra_bof", "FRA"),
                    steel,
                )
            ]
        )
        _adjust(lp_model, [EFTA_EUCU], export_rebates=export_rebates)
        assert lp_model.lp_model.allocation_costs[("deu_bof", "fra_bof", "steel")] == 10.0


def test_carbon_border_shared_set_rule_beats_destination_single_country_mechanism():
    """NOR -> CHE stays unadjusted although CHE is also its own mechanism, toggle on or off."""
    steel = DummyCommodity("steel")
    for export_rebates in (False, True):
        lp_model = _border_lp(
            [
                (
                    _border_producer("nor_bof", "NOR", own_paid=0.0, upstream_paid=0.0),
                    _border_producer("che_bof", "CHE"),
                    steel,
                )
            ]
        )
        _adjust(lp_model, [EFTA_EUCU, SWITZERLAND], export_rebates=export_rebates)
        assert lp_model.lp_model.allocation_costs[("nor_bof", "che_bof", "steel")] == 10.0
        assert lp_model.lp_model.carbon_border_charge == {}


def test_carbon_border_adjustment_is_independent_of_mechanism_order():
    """EFTA/EUCU and China in either order give the same costs, toggle on or off."""
    steel = DummyCommodity("steel")

    def arcs():
        return [
            (_border_producer("chn_bof", "CHN"), _border_producer("deu_bof", "DEU"), steel),
            (_border_producer("deu_bof2", "DEU"), _border_producer("chn_bof2", "CHN"), steel),
            (_border_producer("kor_bof", "KOR"), _border_producer("chn_bof3", "CHN"), steel),
            (_border_producer("chn_bof4", "CHN"), _border_producer("ind_bof", "IND"), steel),
        ]

    for export_rebates in (False, True):
        results = []
        for mechanisms in ([EFTA_EUCU, CHINA], [CHINA, EFTA_EUCU]):
            lp_model = _border_lp(arcs())
            _adjust(lp_model, mechanisms, export_rebates=export_rebates)
            results.append(dict(lp_model.lp_model.allocation_costs))
        assert results[0] == results[1]
        # CHN -> DEU: 2.0 x 50 - 25 = 75; KOR -> CHN: 2.0 x 13.9 - 25 = 2.8; DEU -> CHN: 27.8 - 25 = 2.8
        assert results[0][("chn_bof", "deu_bof", "steel")] == pytest.approx(85.0)
        assert results[0][("kor_bof", "chn_bof3", "steel")] == pytest.approx(12.8)
        assert results[0][("deu_bof2", "chn_bof2", "steel")] == pytest.approx(12.8)
        # CHN -> IND: no charge; with rebates the exporter gets back the 25 USD/t paid
        assert results[0][("chn_bof4", "ind_bof", "steel")] == pytest.approx(10.0 - 25.0 if export_rebates else 10.0)


def test_carbon_border_inactive_year_unchanged():
    """A mechanism that has not started leaves every arc as it was."""
    steel = DummyCommodity("steel")
    lp_model = _border_lp([(_border_producer("chn_bof", "CHN"), _border_producer("deu_bof", "DEU"), steel)])

    _adjust(lp_model, [EFTA_EUCU], year=2025)

    assert lp_model.lp_model.allocation_costs[("chn_bof", "deu_bof", "steel")] == 10.0


def test_carbon_border_destination_without_price_series_warns_and_charges_nothing():
    """A covered destination with no carbon price series has no policy: one warning, no charge."""
    steel = DummyCommodity("steel")
    lp_model = _border_lp([(_border_producer("chn_bof", "CHN"), _border_producer("deu_bof", "DEU"), steel)])

    with _collect_logs(ADJUST_LOGGER, logging.WARNING) as records:
        _adjust(lp_model, [EFTA_EUCU], prices={"CHN": 13.9})

    assert lp_model.lp_model.allocation_costs[("chn_bof", "deu_bof", "steel")] == 10.0
    messages = [record.getMessage() for record in records]
    assert sum("DEU" in message and "no carbon price series" in message for message in messages) == 1


def test_carbon_border_memberless_mechanism_warns():
    """A mechanism whose region column matches no country is dropped with a warning."""
    steel = DummyCommodity("steel")
    lp_model = _border_lp([(_border_producer("chn_bof", "CHN"), _border_producer("deu_bof", "DEU"), steel)])

    with _collect_logs(ADJUST_LOGGER, logging.WARNING) as records:
        _adjust(lp_model, [DummyCarbonBorderMechanism("Nowhere", "NOWHERE", start_year=2025)])

    assert lp_model.lp_model.allocation_costs[("chn_bof", "deu_bof", "steel")] == 10.0
    assert any("no countries match region column 'NOWHERE'" in record.getMessage() for record in records)


def test_set_up_steel_trade_lp_passes_destination_prices_and_rebate_flag(monkeypatch):
    """Set-up resolves the destination prices and hands them and the config toggle to build_lp_model."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import set_up_steel_trade_lp

    captured = {}

    def capture_build(self, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(DummyTradeLPModel, "build_lp_model", capture_build)

    repo = DummyRepository()
    message_bus = DummyMessageBus(repo)
    message_bus.env.carbon_border_mechanisms = [EFTA_EUCU]
    message_bus.env.country_mappings = type("Service", (), {"_mappings": BORDER_COUNTRY_MAPPINGS})()
    message_bus.env.carbon_costs = {"DEU": {2025: 40.0, 2026: 50.0}, "CHN": {2025: 12.0, 2026: 13.9}}
    config = create_mock_config()
    config.carbon_border_export_rebates = True

    set_up_steel_trade_lp(message_bus=message_bus, year=2026, config=config, legal_process_connectors=[])

    assert captured["destination_prices"] == {"DEU": 50.0, "CHN": 13.9}
    assert captured["carbon_border_export_rebates"] is True
    assert captured["carbon_border_mechanisms"] == [EFTA_EUCU]


def test_resolve_destination_carbon_prices_returns_national_prices():
    """Every country with a series is priced at its national price for the year, clamped to the last year."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import resolve_destination_carbon_prices

    env = DummyEnvironment()
    env.carbon_costs = {"DEU": {2025: 40.0, 2026: 50.0}, "CHN": {2025: 12.0}}

    assert resolve_destination_carbon_prices(env, [EFTA_EUCU], BORDER_COUNTRY_MAPPINGS, 2026) == {
        "DEU": 50.0,
        "CHN": 12.0,
    }


def test_resolve_destination_carbon_prices_uses_bloc_series_for_common_price_mechanism():
    """Members of a common-price bloc are priced at the bloc's series, even above their national price."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import resolve_destination_carbon_prices

    env = DummyEnvironment()
    env.carbon_costs = {"DEU": {2026: 60.0}, "NOR": {2026: 40.0}, "EFTA_EUCU": {2026: 29.7}, "CHN": {2026: 13.9}}
    common_bloc = DummyCarbonBorderMechanism("EFTA/EUCU", "EFTA_EUCU", start_year=2026, common_carbon_cost=True)

    prices = resolve_destination_carbon_prices(env, [common_bloc], BORDER_COUNTRY_MAPPINGS, 2026)

    assert prices["DEU"] == 29.7
    assert prices["NOR"] == 29.7
    assert prices["CHN"] == 13.9
    assert "EFTA_EUCU" not in prices


def test_resolve_destination_carbon_prices_uses_national_series_for_single_country_mechanism():
    """A mechanism without the flag prices its members at their national series and ignores its bloc row."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import resolve_destination_carbon_prices

    env = DummyEnvironment()
    env.carbon_costs = {"CHN": {2026: 13.9}, "China": {2026: 0.0}, "DEU": {2026: 50.0}}

    prices = resolve_destination_carbon_prices(env, [CHINA], BORDER_COUNTRY_MAPPINGS, 2026)

    assert prices == {"CHN": 13.9, "DEU": 50.0}


def test_resolve_destination_carbon_prices_takes_max_across_covering_mechanisms():
    """CHE inside the common bloc and its own national mechanism is priced at the higher of the two."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import resolve_destination_carbon_prices

    env = DummyEnvironment()
    env.carbon_costs = {"CHE": {2026: 50.0}, "NOR": {2026: 40.0}, "EFTA_EUCU": {2026: 29.7}}
    common_bloc = DummyCarbonBorderMechanism("EFTA/EUCU", "EFTA_EUCU", start_year=2026, common_carbon_cost=True)

    prices = resolve_destination_carbon_prices(env, [common_bloc, SWITZERLAND], BORDER_COUNTRY_MAPPINGS, 2026)

    assert prices["CHE"] == 50.0
    assert prices["NOR"] == 29.7


def test_log_carbon_border_outcomes_summarises_charged_flows():
    """The [CBAM] line reports charged and rebated arcs, tonnage, money and the top destinations."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import log_carbon_border_outcomes

    steel = DummyCommodity("steel")
    chn_to_deu = (_border_producer("chn_bof", "CHN"), _border_demand("deu_demand", "DEU"), steel)
    chn_to_fra = (_border_producer("chn_bof2", "CHN"), _border_demand("fra_demand", "FRA"), steel)
    deu_to_ind = (_border_producer("deu_bof", "DEU"), _border_demand("ind_demand", "IND"), steel)
    allocations = DummyAllocations()
    allocations.allocations = {chn_to_deu: 2_000_000.0, chn_to_fra: 500_000.0, deu_to_ind: 100_000.0}
    allocations.carbon_border_charges = {chn_to_deu: 75.0, chn_to_fra: 75.0, deu_to_ind: -25.0}

    with _collect_logs(OUTCOMES_LOGGER, logging.INFO) as records:
        log_carbon_border_outcomes(allocations, 2026)

    summary = next(record.getMessage() for record in records if record.getMessage().startswith("[CBAM]"))
    assert "year=2026 charged_arcs=2 charged_kt=2500.0 charges_musd=187.50 rebated_arcs=1 rebates_musd=-2.50" in summary
    assert "top_destinations=DEU:2000.0kt/150.00musd,FRA:500.0kt/37.50musd" in summary


# --- Tests for identify_bottlenecks ---


def test_identify_bottlenecks_empty_allocations():
    """Test bottleneck analysis with empty allocations."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import check_if_bottlenecks_identified
    from steelo.domain.models import CommodityAllocations

    year = 2025

    # Use dummy repository and environment
    repo = DummyRepository()
    repo.suppliers.items = []
    repo.plants.items = []

    # Create a dummy environment
    env = DummyEnvironment()
    config = create_mock_config()
    env.config = config

    # Create empty allocations
    iron_allocations = CommodityAllocations(commodity="iron", allocations={})
    commodity_allocations = {"iron": iron_allocations}

    # Should run without errors
    check_if_bottlenecks_identified(commodity_allocations, repo, env, year)


def test_identify_bottlenecks_skip_scrap():
    """Test that scrap commodity is skipped in bottleneck analysis."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import check_if_bottlenecks_identified
    from steelo.domain.models import CommodityAllocations

    year = 2025

    repo = DummyRepository()
    repo.suppliers.items = []
    repo.plants.items = []

    env = DummyEnvironment()
    config = create_mock_config()
    env.config = config

    # Scrap allocations should be skipped
    scrap_allocations = CommodityAllocations(commodity="scrap", allocations={})
    commodity_allocations = {"scrap": scrap_allocations}

    # Should complete without analyzing scrap (the function skips scrap)
    check_if_bottlenecks_identified(commodity_allocations, repo, env, year)


# --- Tests for transportation costs (transport_kpis) ---


class DummyTransportKPI:
    """Mock TransportKPI for testing."""

    def __init__(self, reporter_iso, partner_iso, commodity, transportation_cost, ghg_factor=0.05):
        self.reporter_iso = reporter_iso
        self.partner_iso = partner_iso
        self.commodity = commodity
        self.transportation_cost = transportation_cost
        self.ghg_factor = ghg_factor


def test_set_up_steel_trade_lp_with_transport_kpis(monkeypatch):
    """Test that transportation costs are added from TransportKPI objects."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import set_up_steel_trade_lp

    year = 2025

    # Create repository
    tech = DummyTechnology(name="EAF", dynamic_business_case=None)
    furnace_group = DummyFurnaceGroup(furnace_group_id="plant5_fg1", technology=tech, status="operating", capacity=100)
    plant = DummyPlant(plant_id="plant5", furnace_groups=[furnace_group])
    repo = DummyRepository()
    repo.plants.items = [plant]
    repo.plants.data = {"plant5": plant}

    demand_center = DummyDemandCenter(demand_center_id="demand5", demand_by_year={year: 200})
    repo.demand_centers.items = [demand_center]
    repo.demand_centers.data = {"demand5": demand_center}

    supplier = DummySupplier(supplier_id="sup5", commodity="scrap", capacity_by_year={year: 300})
    repo.suppliers.items = [supplier]
    repo.suppliers.data = {"sup5": supplier}

    # Create transport KPIs
    transport_kpis = [
        DummyTransportKPI(reporter_iso="USA", partner_iso="CHN", commodity="steel", transportation_cost=25.0),
        DummyTransportKPI(reporter_iso="DEU", partner_iso="FRA", commodity="steel", transportation_cost=15.0),
    ]

    # Patch DummyTradeLPModel to track if add_transportation_costs was called
    orig_init = ORIGINAL_DUMMY_TRADE_LP_MODEL_INIT
    transport_costs_added = []

    def init_with_tracking(self, lp_epsilon=1e-3, year=None, solver_options=None, random_seed=42, **kwargs):
        orig_init(self, lp_epsilon, year, solver_options, random_seed=random_seed, **kwargs)
        original_add = self.add_transportation_costs

        def track_add_transportation_costs(costs):
            transport_costs_added.extend(costs)
            if hasattr(original_add, "__call__"):
                return original_add(costs)

        self.add_transportation_costs = track_add_transportation_costs

        # Add required processes
        for proc_name in ["BF", "DRI", "EAF", "BOF", "demand", "scrap_supply"]:
            self._processes[proc_name] = DummyProcess(proc_name, DummyProcessType.PRODUCTION, [])

    monkeypatch.setattr(DummyTradeLPModel, "__init__", init_with_tracking)

    mock_config = create_mock_config()
    message_bus = DummyMessageBus(repo)

    set_up_steel_trade_lp(
        message_bus=message_bus,
        year=year,
        config=mock_config,
        legal_process_connectors=[],
        transport_kpis=transport_kpis,
    )

    # Verify transportation costs were added
    assert len(transport_costs_added) == 2
    assert transport_costs_added[0].from_iso3 == "USA"
    assert transport_costs_added[0].to_iso3 == "CHN"
    assert transport_costs_added[0].cost_per_ton == 25.0


# --- Tests for aggregated metallic charge constraints ---


class DummyAggregatedMetallicChargeConstraint:
    """Mock AggregatedMetallicChargeConstraint for testing."""

    def __init__(self, technology_name, feedstock_pattern, minimum_share=None, maximum_share=None):
        self.technology_name = technology_name
        self.feedstock_pattern = feedstock_pattern
        self.minimum_share = minimum_share
        self.maximum_share = maximum_share


def test_set_up_steel_trade_lp_with_aggregated_constraints(monkeypatch):
    """Test that aggregated metallic charge constraints are converted and applied."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import set_up_steel_trade_lp

    year = 2025

    # Create repository
    tech = DummyTechnology(name="EAF", dynamic_business_case=None)
    furnace_group = DummyFurnaceGroup(furnace_group_id="plant6_fg1", technology=tech, status="operating", capacity=100)
    plant = DummyPlant(plant_id="plant6", furnace_groups=[furnace_group])
    repo = DummyRepository()
    repo.plants.items = [plant]
    repo.plants.data = {"plant6": plant}

    demand_center = DummyDemandCenter(demand_center_id="demand6", demand_by_year={year: 200})
    repo.demand_centers.items = [demand_center]
    repo.demand_centers.data = {"demand6": demand_center}

    # Create aggregated constraints
    constraints = [
        DummyAggregatedMetallicChargeConstraint(
            technology_name="EAF", feedstock_pattern="scrap*", minimum_share=0.3, maximum_share=0.8
        ),
        DummyAggregatedMetallicChargeConstraint(technology_name="BOF", feedstock_pattern="iron*", minimum_share=0.7),
    ]

    # Patch to track constraint setting
    orig_init = ORIGINAL_DUMMY_TRADE_LP_MODEL_INIT
    constraints_set = {}

    def init_with_constraint_tracking(self, lp_epsilon=1e-3, year=None, solver_options=None, random_seed=42, **kwargs):
        orig_init(self, lp_epsilon, year, solver_options, random_seed=random_seed, **kwargs)
        self.aggregated_commodity_constraints = {}

        def track_constraints(value):
            constraints_set.update(value)

        # Override the property setter
        type(self).aggregated_commodity_constraints = property(
            lambda s: constraints_set, lambda s, v: track_constraints(v)
        )

        # Add required processes
        for proc_name in ["BF", "DRI", "EAF", "BOF", "demand"]:
            self._processes[proc_name] = DummyProcess(proc_name, DummyProcessType.PRODUCTION, [])

    monkeypatch.setattr(DummyTradeLPModel, "__init__", init_with_constraint_tracking)

    mock_config = create_mock_config()
    message_bus = DummyMessageBus(repo)

    set_up_steel_trade_lp(
        message_bus=message_bus,
        year=year,
        config=mock_config,
        legal_process_connectors=[],
        aggregated_metallic_charge_constraints=constraints,
    )

    # Verify constraints were converted correctly
    assert ("EAF", "scrap*") in constraints_set
    assert constraints_set[("EAF", "scrap*")]["minimum"] == 0.3
    assert constraints_set[("EAF", "scrap*")]["maximum"] == 0.8
    assert ("BOF", "iron*") in constraints_set
    assert constraints_set[("BOF", "iron*")]["minimum"] == 0.7


# --- Tests for secondary feedstock constraints ---


def test_set_up_steel_trade_lp_with_secondary_feedstock_constraints(monkeypatch):
    """Test that secondary feedstock constraints create dummy processes and centers."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import set_up_steel_trade_lp

    year = 2025

    # Create repository
    tech = DummyTechnology(name="EAF", dynamic_business_case=None)
    furnace_group = DummyFurnaceGroup(furnace_group_id="plant7_fg1", technology=tech, status="operating", capacity=100)
    plant = DummyPlant(plant_id="plant7", furnace_groups=[furnace_group])
    repo = DummyRepository()
    repo.plants.items = [plant]
    repo.plants.data = {"plant7": plant}

    demand_center = DummyDemandCenter(demand_center_id="demand7", demand_by_year={year: 200})
    repo.demand_centers.items = [demand_center]
    repo.demand_centers.data = {"demand7": demand_center}

    # Create secondary feedstock constraints
    secondary_feedstock_constraints = {"hydrogen": {("DEU", "FRA"): 1000.0, ("USA", "CHN"): 2000.0}}

    # Patch to track processes and centers
    orig_init = ORIGINAL_DUMMY_TRADE_LP_MODEL_INIT
    processes_added = []
    centers_added = []

    def init_with_tracking(self, lp_epsilon=1e-3, year=None, solver_options=None, random_seed=42, **kwargs):
        orig_init(self, lp_epsilon, year, solver_options)
        original_add_processes = self.add_processes
        original_add_centers = self.add_process_centers

        def track_add_processes(procs):
            processes_added.extend(procs)
            return original_add_processes(procs)

        def track_add_centers(centers):
            centers_added.extend(centers)
            return original_add_centers(centers)

        self.add_processes = track_add_processes
        self.add_process_centers = track_add_centers

        # Add required processes
        for proc_name in ["BF", "DRI", "EAF", "BOF", "demand"]:
            self._processes[proc_name] = DummyProcess(proc_name, DummyProcessType.PRODUCTION, [])

    monkeypatch.setattr(DummyTradeLPModel, "__init__", init_with_tracking)

    mock_config = create_mock_config()
    message_bus = DummyMessageBus(repo)

    set_up_steel_trade_lp(
        message_bus=message_bus,
        year=year,
        config=mock_config,
        legal_process_connectors=[],
        secondary_feedstock_constraints=secondary_feedstock_constraints,
    )

    # The synthetic hydrogen_supply process and centre are registered exactly once, via the supplier path
    hydrogen_processes = [p for p in processes_added if p.name == "hydrogen_supply"]
    assert len(hydrogen_processes) == 1
    assert hydrogen_processes[0].type == DummyProcessType.SUPPLY

    hydrogen_centers = [c for c in centers_added if c.name == "hydrogen_supply_process_center"]
    assert len(hydrogen_centers) == 1
    # Centre capacity is the summed regional cap; the regional caps themselves bind in the LP
    assert hydrogen_centers[0].capacity == 3000.0


def test_secondary_feedstock_supplier_capacity_updated_each_year(monkeypatch):
    from steelo.domain import Year

    repo = DummyRepository()
    year = Year(2026)
    mock_config = create_mock_config()
    message_bus = DummyMessageBus(repo)

    secondary_feedstock_constraints = {"bio_pci": {("USA",): 150.0}}

    set_up_steel_trade_lp(
        message_bus=message_bus,
        year=year,
        config=mock_config,
        legal_process_connectors=[],
        secondary_feedstock_constraints=secondary_feedstock_constraints,
    )

    supplier = repo.suppliers.get("bio_pci_supply_process_center")
    assert supplier.capacity_by_year[year] == Volumes(150.0)


# --- Tests for non-optimal solver results ---


def test_solve_steel_trade_lp_non_optimal_result(monkeypatch):
    """Test handling of non-optimal solver results."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import (
        solve_steel_trade_lp_and_return_commodity_allocations,
    )
    import pyomo.environ as pyo

    repo = DummyRepository()
    year = 2025

    supplier = DummySupplier(supplier_id="sup_fail", commodity="scrap", capacity_by_year={year: 400})
    repo.suppliers.items = [supplier]
    repo.suppliers.data = {"sup_fail": supplier}

    lp_model = DummyTradeLPModel()
    commodity = DummyCommodity("steel")
    lp_model.commodities.append(commodity)

    # Mock solve_lp_model to return non-optimal result
    class MockNonOptimalResult:
        class MockSolver:
            termination_condition = pyo.TerminationCondition.infeasible

        solver = MockSolver()

    lp_model.solve_lp_model = lambda: MockNonOptimalResult()

    allocations = solve_steel_trade_lp_and_return_commodity_allocations(lp_model, repo)

    # Should return empty allocations for non-optimal solution
    assert "steel" in allocations
    assert len(allocations["steel"].allocations) == 0


def test_solve_steel_trade_lp_no_allocations(monkeypatch):
    """Test handling when LP model has no allocations."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import (
        solve_steel_trade_lp_and_return_commodity_allocations,
    )

    repo = DummyRepository()
    lp_model = DummyTradeLPModel()
    commodity = DummyCommodity("steel")
    lp_model.commodities.append(commodity)

    # Set allocations to None to test that branch
    lp_model.allocations = None

    allocations = solve_steel_trade_lp_and_return_commodity_allocations(lp_model, repo)

    # Should return empty allocations
    assert "steel" in allocations
    assert len(allocations["steel"].allocations) == 0


# --- Tests for allocation extraction edge cases ---


def test_solve_steel_trade_lp_plant_to_plant_allocation(monkeypatch):
    """Test allocation from plant furnace group to another plant."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import (
        solve_steel_trade_lp_and_return_commodity_allocations,
    )

    monkeyatch_init = ORIGINAL_DUMMY_TRADE_LP_MODEL_INIT
    monkeypatch.setattr(DummyTradeLPModel, "__init__", monkeyatch_init)

    repo = DummyRepository()

    # Create two plants with furnace groups
    tech1 = DummyTechnology(name="BF", dynamic_business_case=None)
    fg1 = DummyFurnaceGroup(furnace_group_id="plant8_fg1", technology=tech1, status="operating", capacity=100)
    plant1 = DummyPlant(plant_id="plant8", furnace_groups=[fg1])

    tech2 = DummyTechnology(name="BOF", dynamic_business_case=None)
    fg2 = DummyFurnaceGroup(furnace_group_id="plant9_fg1", technology=tech2, status="operating", capacity=200)
    plant2 = DummyPlant(plant_id="plant9", furnace_groups=[fg2])

    repo.plants.items = [plant1, plant2]
    repo.plants.data = {"plant8": plant1, "plant9": plant2}

    lp_model = DummyTradeLPModel()
    commodity = DummyCommodity("iron")
    lp_model.commodities.append(commodity)

    # Create processes for production
    from_process = DummyProcess("BF", DummyProcessType.PRODUCTION, [])
    to_process = DummyProcess("BOF", DummyProcessType.PRODUCTION, [])
    lp_model._processes["BF"] = from_process
    lp_model._processes["BOF"] = to_process

    # Create process centers for plant-to-plant allocation
    from_pc = DummyProcessCenter("plant8_fg1", from_process, 100, "location1")
    to_pc = DummyProcessCenter("plant9_fg1", to_process, 200, "location2")

    # Add allocation (plant to plant) with value > LP_TOLERANCE
    lp_model.allocations.allocations[(from_pc, to_pc, commodity)] = 75.0

    allocations = solve_steel_trade_lp_and_return_commodity_allocations(lp_model, repo)

    # Verify allocation was recorded
    assert "iron" in allocations
    iron_alloc = allocations["iron"]
    # Check that allocations dict has entries (real CommodityAllocations uses .allocations dict)
    assert len(iron_alloc.allocations) > 0


# --- Tests for meta-furnace group clustering integration ---


class DummyMetaFurnaceGroup:
    """Mock MetaFurnaceGroup for testing."""

    def __init__(
        self,
        meta_furnace_group_id,
        technology_name,
        chosen_reductant,
        location,
        total_capacity,
        weighted_avg_carbon_cost,
        dynamic_business_case,
        weighted_avg_energy_costs=None,
        capacity_shares=None,
        constituent_locations=None,
        weighted_avg_emission_intensity=0.0,
        weighted_avg_upstream_emission_intensity=0.0,
        weighted_avg_upstream_carbon_cost_paid=0.0,
    ):
        self.weighted_avg_emission_intensity = weighted_avg_emission_intensity
        self.weighted_avg_upstream_emission_intensity = weighted_avg_upstream_emission_intensity
        self.weighted_avg_upstream_carbon_cost_paid = weighted_avg_upstream_carbon_cost_paid
        self.meta_furnace_group_id = meta_furnace_group_id
        self.technology_name = technology_name
        self.chosen_reductant = chosen_reductant
        self.location = location
        self.total_capacity = total_capacity
        self.weighted_avg_carbon_cost = weighted_avg_carbon_cost
        self.dynamic_business_case = dynamic_business_case
        self.weighted_avg_energy_costs = weighted_avg_energy_costs or {}
        self.capacity_shares = capacity_shares or {}
        self.constituent_locations = constituent_locations or {}


def test_add_furnace_groups_as_process_centers_with_meta_furnace_groups():
    """Test that meta-furnace groups are correctly processed into process centers."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import add_furnace_groups_as_process_centers

    # Create dummy location for meta-FG (capacity-weighted centroid)
    class MockLocation:
        def __init__(self, lat, lon, iso3="USA"):
            self.lat = lat
            self.lon = lon
            self.iso3 = iso3

    centroid_location = MockLocation(lat=40.5, lon=101.5)

    # Create a meta-furnace group representing 2 clustered BF-coke furnaces
    meta_fg = DummyMetaFurnaceGroup(
        meta_furnace_group_id="cluster_BF_coke_USA",
        technology_name="BF",
        chosen_reductant="coke",
        location=centroid_location,
        total_capacity=Volumes(4000.0),  # Combined capacity
        weighted_avg_carbon_cost=90.0,  # Weighted average
        dynamic_business_case=[],
        weighted_avg_energy_costs={"hot_metal": 25.5, "pig_iron": 30.0},
        capacity_shares={"plant1_fg0": 0.25, "plant2_fg0": 0.75},
    )

    repo = DummyRepository()
    lp_model = DummyTradeLPModel()
    config = create_mock_config()

    # Pass meta-furnace group via furnace_groups_override
    add_furnace_groups_as_process_centers(repo, lp_model, config, furnace_groups_override=[meta_fg])

    # Verify that a process center was created
    assert len(lp_model.process_centers) == 1
    pc = lp_model.process_centers[0]

    # Check process center properties
    assert pc.name == "cluster_BF_coke_USA"
    assert pc.capacity == config.capacity_limit * meta_fg.total_capacity
    assert pc.location == centroid_location
    assert pc.production_cost == 90.0  # Weighted average carbon cost

    # Verify the process was created/retrieved, keyed by the (technology, reductant) variant name
    assert "BF_coke" in lp_model._processes
    assert pc.process.technology == "BF"


def test_set_up_steel_trade_lp_with_meta_furnace_groups(monkeypatch):
    """Integration test: set up LP with meta-furnace groups instead of raw furnace groups."""
    from steelo.domain.trade_modelling.set_up_steel_trade_lp import set_up_steel_trade_lp

    year = 2025

    # Create empty repository (no plants, since we're using meta-FGs)
    repo = DummyRepository()
    repo.plants.items = []
    repo.demand_centers.items = []
    repo.suppliers.items = []

    # Create demand center
    demand_center = DummyDemandCenter(demand_center_id="demand_cluster", demand_by_year={year: 5000})
    repo.demand_centers.items = [demand_center]
    repo.demand_centers.data = {"demand_cluster": demand_center}

    # Create supplier
    supplier = DummySupplier(supplier_id="sup_cluster", commodity="scrap", capacity_by_year={year: 3000})
    repo.suppliers.items = [supplier]
    repo.suppliers.data = {"sup_cluster": supplier}

    # Create mock location
    class MockLocation:
        def __init__(self, lat, lon, iso3="CHN"):
            self.lat = lat
            self.lon = lon
            self.iso3 = iso3

    # Create meta-furnace groups
    meta_fg1 = DummyMetaFurnaceGroup(
        meta_furnace_group_id="cluster_BF_coke_CHN",
        technology_name="BF",
        chosen_reductant="coke",
        location=MockLocation(lat=35.0, lon=110.0),
        total_capacity=Volumes(10000.0),
        weighted_avg_carbon_cost=85.0,
        dynamic_business_case=[],
        weighted_avg_energy_costs={"hot_metal": 28.0},
    )

    meta_fg2 = DummyMetaFurnaceGroup(
        meta_furnace_group_id="cluster_EAF_electricity_CHN",
        technology_name="EAF",
        chosen_reductant="electricity",
        location=MockLocation(lat=36.0, lon=112.0),
        total_capacity=Volumes(5000.0),
        weighted_avg_carbon_cost=45.0,
        dynamic_business_case=[],
        weighted_avg_energy_costs={"scrap": 15.0},
    )

    # Patch DummyTradeLPModel to have required processes
    orig_init = ORIGINAL_DUMMY_TRADE_LP_MODEL_INIT

    def init_with_processes(self, lp_epsilon=1e-3, year=None, solver_options=None, random_seed=42, **kwargs):
        orig_init(self, lp_epsilon, year, solver_options, random_seed=random_seed, **kwargs)
        for proc_name in ["BF", "EAF", "demand", "scrap_supply"]:
            self._processes[proc_name] = DummyProcess(proc_name, DummyProcessType.PRODUCTION, [])

    monkeypatch.setattr(DummyTradeLPModel, "__init__", init_with_processes)

    mock_config = create_mock_config()
    message_bus = DummyMessageBus(repo)

    # Call set_up_steel_trade_lp with meta-furnace groups
    lp_model = set_up_steel_trade_lp(
        message_bus=message_bus,
        year=year,
        config=mock_config,
        legal_process_connectors=[],
        furnace_groups_override=[meta_fg1, meta_fg2],
    )

    # Verify that process centers were created for meta-furnace groups
    meta_fg_centers = [pc for pc in lp_model.process_centers if pc.name.startswith("cluster_")]
    assert len(meta_fg_centers) == 2

    # Check that capacities are correct
    bf_center = next(pc for pc in meta_fg_centers if "BF" in pc.name)
    assert bf_center.capacity == mock_config.capacity_limit * Volumes(10000.0)
    assert bf_center.production_cost == 85.0

    eaf_center = next(pc for pc in meta_fg_centers if "EAF" in pc.name)
    assert eaf_center.capacity == mock_config.capacity_limit * Volumes(5000.0)
    assert eaf_center.production_cost == 45.0

    # Verify demand and supplier centers were also created
    demand_centers = [pc for pc in lp_model.process_centers if pc.name == "demand_cluster"]
    assert len(demand_centers) == 1

    supplier_centers = [pc for pc in lp_model.process_centers if pc.name == "sup_cluster"]
    assert len(supplier_centers) == 1
