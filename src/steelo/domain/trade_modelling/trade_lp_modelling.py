from collections import Counter
from enum import Enum
from steelo.domain.models import Location
import pyomo.environ as pyo
from typing import Tuple, Any

# LP_EPSILON is now passed as a parameter to TradeLPModel
import gc
import logging
import os
import time
from pathlib import Path
import functools
from steelo.adapters.geospatial.geospatial_toolbox import haversine_distance

# Pyomo APPSI solver interface name and reproducibility-seed option name per supported backend.
_SOLVER_FACTORY_NAMES = {"highs": "appsi_highs", "gurobi": "appsi_gurobi"}
_SOLVER_SEED_OPTION_NAMES = {"highs": "random_seed", "gurobi": "Seed"}

# HiGHS 1.15 default tolerances, which the Gurobi defaults copy.
_HIGHS_PRIMAL_FEASIBILITY_TOL = 1e-7
_HIGHS_DUAL_FEASIBILITY_TOL = 1e-7
_HIGHS_IPM_OPTIMALITY_TOL = 1e-8


def _default_solver_options(solver: str) -> dict[str, Any]:
    """Default solver_options for the given backend.

    HiGHS and Gurobi don't share a tuning-option vocabulary (HiGHS: "solver"/"presolve"/
    "scaling"/"run_crossover"; Gurobi: "Method"/"Presolve"/...), so defaults -- and any
    overrides callers pass into TradeLPModel.solver_options -- are keyed per backend.
    """
    if solver == "highs":
        return {
            # Default to HiPO - HiGHS 1.15's interior-point solver (requires highspy[extras]).
            # Like IPM it does not support warm starts; keeps IPM's low memory footprint.
            # Override for A/B benchmarking via env var, e.g. STEELO_LP_SOLVER=simplex.
            "solver": os.environ.get("STEELO_LP_SOLVER", "hipo"),
            "presolve": "on",
            "scaling": "on",
            "run_crossover": "on",
            # Emit HiGHS logs so we can confirm which algorithm actually ran
            # (look for "Running HiPO" / "Using dual simplex solver" / "IPX version").
            "output_flag": "true",
            "log_to_console": "true",
        }
    if solver == "gurobi":
        return {
            "Method": 2,  # barrier, Gurobi's closest analog to HiGHS's IPM/HiPO default
            # One thread per run: Gurobi's default (0) uses every core, which oversubscribes
            # a node when several runs share it (a sweep gives each run one core).
            "Threads": 1,
            # Same tolerances as the HiGHS primary solve, so both backends accept the same
            # solutions. Gurobi's own defaults are looser (FeasibilityTol and OptimalityTol 1e-6).
            "FeasibilityTol": _HIGHS_PRIMAL_FEASIBILITY_TOL,
            "OptimalityTol": _HIGHS_DUAL_FEASIBILITY_TOL,
            "BarConvTol": _HIGHS_IPM_OPTIMALITY_TOL,
        }
    raise ValueError(f"Unsupported solver {solver!r}; must be one of {sorted(_SOLVER_FACTORY_NAMES)}")


def time_function(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        logger = logging.getLogger(f"{__name__}.{func.__name__}")
        start_time = time.time()
        result = func(*args, **kwargs)
        end_time = time.time()
        logger.info(f"{func.__name__} took {end_time - start_time:.4f} seconds")
        return result

    return wrapper


class MaterialParameters(Enum):
    # The ratio of the material in the product, so for example the amount of hot metal needed to produce 1 ton of steel
    INPUT_RATIO = "input_ratio"
    # The maximum ratio of the material in the product, for when dynamic business cases are used
    MAXIMUM_RATIO = "maximum_ratio"
    # Same as above, but for the minimum ratio
    MINIMUM_RATIO = "minimum_ratio"


class ProcessType(Enum):
    PRODUCTION = "production"
    SUPPLY = "supply"
    DEMAND = "demand"
    GATEWAY = "gateway"  # TRQ pass-through node; no BOM, enforced via flow conservation


class Commodity:
    """Represents a tradeable material in the steel value chain.

    Commodities include finished products (steel), semi-finished products (hot metal, pig iron),
    and raw materials (iron ore, coal, scrap). Names are automatically normalized to lowercase
    for consistent comparison.

    Attributes:
        name: Lowercase commodity name (e.g., "steel", "iron_ore", "hot_metal")
    """

    def __init__(self, name: str):
        if not isinstance(name, str):
            raise ValueError(f"Commodity name must be a string, not {type(name)}: {name}")
        self.name = name.lower()

    def __eq__(self, value):
        if type(value) is not Commodity:
            return False
        return self.name == value.name

    def __hash__(self):
        return hash(self.name)

    def __repr__(self):
        return self.name

    def __str__(self) -> str:
        return self.name


class TransportationCost:
    """Transportation cost class for location-dependent commodity transportation costs"""

    def __init__(self, from_iso3: str, to_iso3: str, commodity: str, cost_per_ton: float):
        """
        Initialize a transportation cost for a specific route and commodity.

        Args:
            from_iso3: Source country ISO3 code
            to_iso3: Destination country ISO3 code
            commodity: Commodity name (will be normalized to lowercase)
            cost_per_ton: Transportation cost per ton of product
        """
        self.from_iso3 = from_iso3
        self.to_iso3 = to_iso3
        self.commodity = commodity.lower()
        self.cost_per_ton = cost_per_ton

    def __eq__(self, other):
        if not isinstance(other, TransportationCost):
            return False
        return self.from_iso3 == other.from_iso3 and self.to_iso3 == other.to_iso3 and self.commodity == other.commodity

    def __hash__(self):
        return hash((self.from_iso3, self.to_iso3, self.commodity))

    def __repr__(self):
        return f"TransportationCost({self.from_iso3}->{self.to_iso3}, {self.commodity}, {self.cost_per_ton})"


class BOMElement:
    """Bill of Materials element defining input-output relationships in a production process.

    Each BOM element represents one input material (commodity) that can be used to produce
    one or more output commodities. Includes input ratios, min/max shares, dependent materials,
    and energy costs.

    Attributes:
        name: Unique identifier for this BOM element
        commodity: Input material consumed by this BOM element
        output_commodities: List of products that can be produced using this input
        parameters: Dict with MaterialParameters (INPUT_RATIO, MINIMUM_RATIO, MAXIMUM_RATIO)
        dependent_commodities: Secondary materials required when using this input (e.g., flux, energy)
        energy_cost: Energy cost per ton of input material
    """

    def __init__(
        self,
        name: str,
        commodity: Commodity,
        output_commodities: list[Commodity],
        parameters: dict[str, float | None],  # Changed to allow None values as used in practice
        dependent_commodities: dict[Commodity, float] | None = None,
        energy_cost: float = 0.0,
    ):
        self.name = name
        self.parameters = parameters
        self.commodity = commodity
        # dependent commodities or secondary feedstock are commodities that are needed when using the main commodity,
        # dict to express the quantity needed for each unit of the main commodity
        self.dependent_commodities = dependent_commodities
        self.output_commodities = output_commodities
        self.energy_cost = energy_cost


class Process:
    """Represents a technology or process type in the steel value chain.

    A Process defines how materials are transformed (PRODUCTION), supplied (SUPPLY),
    or consumed (DEMAND). Multiple ProcessCenters (facilities) can share the same Process
    definition — but facilities on different reductants need distinct BOMs. `name` is
    therefore unique per (technology, reductant) variant (e.g. "BF_coke" vs "BF_hydrogen"),
    while `technology` is the shared plain technology name ("BF") that connector wiring and
    aggregate-commodity constraints key off of. Most Process instances (demand, supply) have
    no reductant variance, so `technology` simply defaults to `name`.

    Attributes:
        name: Unique process name (e.g., "BF_coke", "EAF", "iron_ore_supply", "demand")
        technology: Shared technology name across reductant variants (e.g., "BF")
        type: ProcessType (PRODUCTION, SUPPLY, or DEMAND)
        bill_of_materials: List of BOMElement objects defining valid input-output combinations
        products: Property returning list of all commodities this process can produce
    """

    def __init__(
        self,
        name: str,
        type: ProcessType,
        bill_of_materials: list[BOMElement],
        technology: str | None = None,
    ):
        self.name = name
        self.technology = technology if technology is not None else name
        self.type = type
        self.bill_of_materials = bill_of_materials
        self._products_cache: list[Commodity] | None = None

    def __eq__(self, other):
        if not isinstance(other, Process):
            return False
        return self.name == other.name

    def __hash__(self):
        return hash(self.name)

    @property
    def products(self):
        """Returns unique list of all commodities producible by this process.

        Cached after first access — bill_of_materials is treated as immutable
        after Process construction.
        """
        if self._products_cache is None:
            self._products_cache = list(
                {commodity for bom in self.bill_of_materials for commodity in bom.output_commodities}
            )
        return self._products_cache


class ProcessCenter:
    """Represents a specific facility or location in the steel trade network.

    A ProcessCenter is a node in the LP network with a specific capacity, location, and cost.
    It uses a Process definition to specify what it can produce/supply/demand. Multiple
    ProcessCenters can share the same Process type (e.g., multiple BF-BOF plants).

    Attributes:
        name: Unique identifier (e.g., furnace_group_id, supplier_id, demand_center_id)
        process: Process definition specifying technology and bill of materials
        capacity: Maximum throughput (tons/year)
        location: Geographic location (for distance calculations)
        production_cost: Cost per ton to operate this facility; for producers the own-stage carbon
            cost in USD/t, for suppliers the raw-material price
        emission_intensity: Own-stage direct emissions in tCO2 per tonne of product (producers only)
        upstream_emission_intensity: Direct emissions embedded in last year's inputs, tCO2 per tonne
            of product
        upstream_carbon_cost_paid: Carbon cost already paid on last year's inputs, USD per tonne of
            product
        soft_minimum_capacity: Optional target minimum utilization (fraction, e.g., 0.5 for 50%)
        optimal_production: Set after solving, the optimal production quantity
        green_steel_eligible: Indicates if the facility is eligible for green steel production
    """

    def __init__(
        self,
        name: str,
        process: Process,
        capacity: float,
        location: Location,
        production_cost: float = 0.0,
        soft_minimum_capacity: float | None = None,
        green_steel_eligible: bool = False,
        energy_costs_per_input: dict[str, float] | None = None,
        emission_intensity: float = 0.0,
        upstream_emission_intensity: float = 0.0,
        upstream_carbon_cost_paid: float = 0.0,
    ):
        self.name = name
        self.process = process
        self.capacity = capacity
        self.location = location
        self.green_steel_eligible = green_steel_eligible
        self.production_cost = production_cost
        self.emission_intensity = emission_intensity
        self.upstream_emission_intensity = upstream_emission_intensity
        self.upstream_carbon_cost_paid = upstream_carbon_cost_paid
        self.soft_minimum_capacity = soft_minimum_capacity
        self.optimal_production: float | None = None
        # Facility-specific energy cost per ton of input, keyed by commodity name. Overrides
        # the shared Process's BOM-element energy_cost (which is baked in from whichever
        # furnace group first built that Process) when present. See add_bom_energy_costs_as_parameter_to_lp.
        self.energy_costs_per_input = energy_costs_per_input

    def distance_to_other_processcenter(self, other_processcenter) -> float:
        if (
            self.location.distance_to_other_iso3 is not None
            and other_processcenter.location.iso3 is not None
            and other_processcenter.location.iso3 in self.location.distance_to_other_iso3
        ):
            return self.location.distance_to_other_iso3[other_processcenter.location.iso3]
        else:
            return haversine_distance(
                [
                    self.location.lat,
                    self.location.lon,
                    other_processcenter.location.lat,
                    other_processcenter.location.lon,
                ]
            )

    def set_optimal_production(self, optimal_production: float, lp_epsilon: float = 1e-3):
        if optimal_production > self.capacity + lp_epsilon:
            raise ValueError(
                f"Optimal production of {optimal_production} is higher than capacity {self.capacity} for ProcessCenter {self.name}"
            )
        self.optimal_production = optimal_production


def potential_tariff_keys(from_iso3: str, to_iso3: str, commodity_name: str) -> list[Tuple[str, str, str]]:
    """Return the (from_iso3, to_iso3, commodity) tariff keys that apply to a flow.

    Covers the exact route, a wildcard source, a wildcard destination and a wildcard commodity.
    Iron products (hot_metal, pig_iron, dri_*, ...) also match tariffs set on the "iron" family,
    so a quota keyed on "iron" caps all iron products together. The wildcard-commodity key is not
    repeated for the family, since it already covers every commodity.
    """
    from steelo.domain.constants import IRON_PRODUCTS

    keys = [
        (from_iso3, to_iso3, commodity_name),
        ("*", to_iso3, commodity_name),
        (from_iso3, "*", commodity_name),
        (from_iso3, to_iso3, "*"),
    ]
    if commodity_name.lower() in IRON_PRODUCTS and commodity_name.lower() != "iron":
        keys += [
            (from_iso3, to_iso3, "iron"),
            ("*", to_iso3, "iron"),
            (from_iso3, "*", "iron"),
        ]
    return keys


class Allocations:
    """Stores optimal commodity flows and costs between process centers.

    After solving the LP model, this class holds the results: how much of each commodity
    flows from each source to each destination, and the associated costs.

    Attributes:
        allocations: Dict mapping (from, to, commodity) → flow quantity (tons/year)
        allocation_costs: Optional dict mapping (from, to, commodity) → total cost
        tariff_taxes: Optional dict mapping (from_iso3, to_iso3, commodity) → tariff cost per unit.
            Passed through to TM_PAM_connector so tariffs can be propagated into BOM material costs.
        carbon_border_charges: Optional dict mapping (from, to, commodity) → carbon border adjustment in
            USD/t for the arcs that carry one (negative = export rebate); booked like tariffs downstream.
    """

    def __init__(
        self,
        allocations: dict[Tuple[ProcessCenter, ProcessCenter, Commodity], float],
        allocation_costs: dict[Tuple[ProcessCenter, ProcessCenter, Commodity], float] | None = None,
        tariff_taxes: dict[tuple[str, str, str], float] | None = None,
        carbon_border_charges: dict[Tuple[ProcessCenter, ProcessCenter, Commodity], float] | None = None,
    ):
        self.allocations = allocations
        self.allocation_costs = allocation_costs
        self.tariff_taxes = tariff_taxes
        self.carbon_border_charges = carbon_border_charges

    def get_allocation(
        self, from_processcenter: ProcessCenter, to_processcenter: ProcessCenter, commodity: Commodity
    ) -> float:
        return self.allocations[(from_processcenter, to_processcenter, commodity)]

    def set_allocation(
        self, from_processcenter: ProcessCenter, to_processcenter: ProcessCenter, commodity: Commodity, amount: float
    ):
        self.allocations[(from_processcenter, to_processcenter, commodity)] = amount

    def get_total_allocation_to_processcenter(self, processcenter: ProcessCenter) -> float:
        return sum(
            self.allocations[(from_processcenter, to_processcenter, commodity)]
            for (from_processcenter, to_processcenter, commodity) in self.allocations
            if to_processcenter == processcenter
        )

    def get_allocation_cost(
        self, from_processcenter: ProcessCenter, to_processcenter: ProcessCenter, commodity: Commodity
    ):
        if self.allocation_costs is None:
            return 0.0
        return self.allocation_costs[(from_processcenter, to_processcenter, commodity)]

    def get_total_allocation_from_processcenter(self, processcenter: ProcessCenter) -> float:
        return sum(
            self.allocations[(from_processcenter, to_processcenter, commodity)]
            for (from_processcenter, to_processcenter, commodity) in self.allocations
            if from_processcenter == processcenter
        )

    def validate_allocations(self, lp_epsilon: float = 1e-3):
        # Gather all the unique from_processcenters
        unique_from_processcenters = {from_pc for (from_pc, _, commodity) in self.allocations.keys()}
        # Perform validation once per from_processcenter
        for from_pc in unique_from_processcenters:
            if from_pc is None or from_pc.capacity is None:
                continue
            total_allocation_from_pc = self.get_total_allocation_from_processcenter(from_pc)
            if total_allocation_from_pc > from_pc.capacity + lp_epsilon:
                raise ValueError(
                    f"Total allocation from {from_pc.name} is higher than capacity: {total_allocation_from_pc} > {from_pc.capacity}"
                )

    def __repr__(self):
        return f"{len(self.allocations)} allocations of which {len([all for all in self.allocations.values() if all > 0])} are positive."


class ProcessConnector:
    """Defines a valid material flow path between two process types.

    Process connectors specify which technology-to-technology flows are allowed in the model.
    For example, "BF-BOF → EAF" would allow flows from blast furnace to electric arc furnace.

    Attributes:
        from_process: Source process type (or None for wildcards)
        to_process: Destination process type (or None for wildcards)
        name: Auto-generated identifier "from_to"
    """

    def __init__(self, from_process: Process | None, to_process: Process | None):
        self.from_process = from_process
        self.to_process = to_process
        if from_process is None or to_process is None:
            self.name = "None"
        else:
            self.name = f"{from_process.name}_{to_process.name}"

    def __repr__(self):
        from_name = self.from_process.name if self.from_process else "None"
        to_name = self.to_process.name if self.to_process else "None"
        return f"ProcessConnector({from_name} -> {to_name})"


class TradeLPModel:
    """Linear programming model for optimizing global steel trade flows.

    This class builds and solves a linear programming optimization problem using Pyomo.
    It models the global steel value chain as a network of process centers (suppliers,
    production facilities, demand centers) connected by valid material flows, with the
    objective of minimizing total cost while satisfying demand and respecting constraints.

    Key Attributes:
        process_centers: List of facilities/locations in the network (nodes)
        process_connectors: List of valid technology-to-technology flows (edge rules)
        commodities: List of materials being modeled
        processes: List of technology definitions
        bom_elements: List of bill of materials elements
        lp_model: Pyomo ConcreteModel (the actual LP formulation)
        allocations: Optimal commodity flows after solving
        lp_epsilon: Solver tolerance (1e-3) for constraint validation
        solver: LP solver backend, "highs" (default) or "gurobi" (requires a Gurobi license)

    Constraint Support:
        tariff_quotas_by_iso3: Volume limits on cross-border flows
        tariff_taxes_by_iso3: Additional costs on cross-border flows
        secondary_feedstock_constraints: Regional scrap availability limits
        aggregated_commodity_constraints: Technology-level feedstock ratios
        transportation_costs: Location-specific transport costs

    Penalty Costs (for slack variables):
        demand_slack_cost: Very high cost for unmet demand (10M)
        soft_minimum_capacity_slack_cost: High cost for under-utilization (100k)
    """

    def __init__(
        self,
        lp_epsilon: float = 1e-3,
        distance_function=None,
        random_seed: int = 42,
        solver: str = "highs",
    ):
        if solver not in _SOLVER_FACTORY_NAMES:
            raise ValueError(f"Unsupported solver {solver!r}; must be one of {sorted(_SOLVER_FACTORY_NAMES)}")
        self.solver = solver
        self.process_centers: list[ProcessCenter] = []
        self.process_connectors: list[ProcessConnector] = []
        self.commodities: list[Commodity] = []
        self.processes: list[Process] = []
        self.bom_elements: list[BOMElement] = []
        self.lp_model = pyo.ConcreteModel()
        self.solution_status = None
        self.optimal_solution = None
        self.allocations: Allocations | None = None
        self.demand_slack_cost = 10000
        self.soft_minimum_capacity_slack_cost = 10000
        self.real_life_costs_normalization_factor = 1
        self.tariff_quotas_by_iso3: dict[Tuple[str, str, str], float] = {}
        self.tariff_taxes_by_iso3: dict[Tuple[str, str, str], float] = {}
        self.secondary_feedstock_constraints: dict[str, Any] = {}
        self.aggregated_commodity_constraints: dict[tuple[str, str], dict[str, float]] | None = None
        self.transportation_costs: list[TransportationCost] = []
        self._transportation_cost_lookup: dict[tuple[str, str, str], float] = {}
        self.lp_epsilon = lp_epsilon
        self.random_seed = random_seed

        # Store distance function for optimized lookups
        # If None, falls back to original implementation
        self._external_distance_function = distance_function
        self._pc_by_name: dict[str, ProcessCenter] | None = None

        # Solver options for performance tuning (OPT-4), defaulted per backend -- see
        # _default_solver_options(). Override with the target solver's own option names.
        self.solver_options: dict[str, Any] = _default_solver_options(solver)

        # Warm-start support (OPT-2) - previous year's solution for faster convergence
        self.previous_solution: dict[tuple[str, str, str], float] | None = None

        # TRQ gateway support — populated by enforce_trqs_via_gateways() before build_lp_model()
        self.trq_gateway_nodes: list = []  # list[TRQGatewayNode]
        # (from_iso3, to_iso3, commodity) → set of steel-type scopes covering the route
        self.trq_covered_routes: dict[tuple[str, str, str], set[str]] = {}
        self.gateway_arc_costs: dict[tuple[str, str, str], float] = {}
        # Where to write the LP (MPS) when the solve does not end optimal, for offline reproduction
        self.failure_dump_path: Path | None = None
        # Retried cold in order on a non-optimal solve; in HiGHS 1.15 "ipm" is HiPO again, legacy IPM is "ipx".
        self.fallback_solvers: list[str] = ["ipx", "simplex"]
        # Looser tolerances applied only to the fallback retries, so a hard year still gets a solution;
        # the primary solve keeps HiGHS's default (~1e-7) tolerances and results stay comparable across runs.
        self.fallback_solver_options: dict[str, Any] = {
            "ipm_optimality_tolerance": 1e-3,
            "primal_feasibility_tolerance": 1e-3,
            "dual_feasibility_tolerance": 1e-3,
            "kkt_tolerance": 1e-3,
        }

    def add_transportation_costs(self, transportation_costs: list[TransportationCost]) -> None:
        """Add transportation costs to the model."""
        self.transportation_costs.extend(transportation_costs)
        # Build a lookup dictionary for O(1) performance
        self._build_transportation_cost_lookup()

    def _build_transportation_cost_lookup(self) -> None:
        """Build a lookup dictionary for fast transportation cost retrieval."""
        self._transportation_cost_lookup = {}
        for tc in self.transportation_costs:
            key = (tc.from_iso3, tc.to_iso3, tc.commodity)
            self._transportation_cost_lookup[key] = tc.cost_per_ton

    def get_transportation_cost(self, from_iso3: str, to_iso3: str, commodity: str) -> float:
        """Get transportation cost for a specific route and commodity."""
        commodity_lower = commodity.lower()
        key = (from_iso3, to_iso3, commodity_lower)
        return self._transportation_cost_lookup.get(key, 0.0)

    def _build_pc_name_lookup(self) -> None:
        """Build a name → ProcessCenter lookup dict for O(1) access."""
        self._pc_by_name = {pc.name: pc for pc in self.process_centers}

    def get_distance(self, from_pc_name, to_pc_name, type="pref_economic"):
        """
        Get distance between two process centers.

        Performance optimized to use external distance function when available,
        and a name-based lookup dict as fallback.

        Args:
            from_pc_name: Source process center name
            to_pc_name: Destination process center name
            type: Distance type (ignored when using external function)

        Returns:
            Distance in km
        """
        # Fast path: Use external distance function if provided
        if self._external_distance_function is not None:
            return self._external_distance_function(from_pc_name, to_pc_name)

        # Fallback: O(1) dict lookup instead of O(n) linear scan
        if not hasattr(self, "_pc_by_name") or self._pc_by_name is None:
            self._build_pc_name_lookup()

        from_pc = self._pc_by_name.get(from_pc_name)
        to_pc = self._pc_by_name.get(to_pc_name)

        if from_pc is None or to_pc is None:
            return float("inf")

        if type == "haversine":
            return haversine_distance(
                [
                    from_pc.location.lat,
                    from_pc.location.lon,
                    to_pc.location.lat,
                    to_pc.location.lon,
                ]
            )
        elif type == "pref_economic":
            return from_pc.distance_to_other_processcenter(to_pc)
        else:
            raise ValueError(f"Unknown distance type: {type}")

    def add_tariff_information(
        self,
        quota_dict: dict[Tuple[str, str, str], float],
        tax_dict: dict[Tuple[str, str, str], float],
        exemptions_dict: dict[Tuple[str, str, str], float] | None = None,
    ):
        self.tariff_quotas_by_iso3 = quota_dict
        self.tariff_taxes_by_iso3 = tax_dict
        self.green_steel_exemptions = exemptions_dict if exemptions_dict is not None else {}

    def add_commodities(self, commodities: list[Commodity]):
        commodities = [commodity for commodity in commodities if commodity is not None]
        self.commodities = self.commodities + commodities

    def add_processes(self, processes: list[Process]):
        logger = logging.getLogger(f"{__name__}.add_processes")
        registered_names = {proc.name for proc in self.processes}
        for proc in processes:
            # A process registered twice duplicates every legal allocation built from it.
            if proc.name in registered_names:
                raise ValueError(f"Process '{proc.name}' is already registered in the trade LP model")
            registered_names.add(proc.name)
            if not proc.products == []:
                for product in proc.products:
                    if product not in self.commodities and product is not None:
                        logger.info(f"Commodity {product} implicitly added to commodities")
                        self.add_commodities([product])
        self.processes = self.processes + processes

    def add_process_centers(self, process_centers: list[ProcessCenter]):
        registered_names = {pc.name for pc in self.process_centers}
        for pc in process_centers:
            # A centre registered twice doubles its capacity and every constraint sum over its arcs.
            if pc.name in registered_names:
                raise ValueError(f"Process centre '{pc.name}' is already registered in the trade LP model")
            registered_names.add(pc.name)
        self.process_centers = self.process_centers + process_centers
        self._pc_by_name = None  # Invalidate lookup cache

    def add_process_connectors(self, process_connectors: list[ProcessConnector]):
        self.process_connectors = self.process_connectors + process_connectors

    def add_bom_elements(self, bom_elements: list[BOMElement]):
        logger = logging.getLogger(f"{__name__}.add_bom_elements")
        for element in bom_elements:
            if element.commodity not in self.commodities:
                logger.info(f"Commodity {element.commodity.name} implicitly added to commodities")
                self.add_commodities([element.commodity])
        self.bom_elements = self.bom_elements + bom_elements

    def get_commodity(self, commodity_name: str) -> Commodity:
        return next(commodity for commodity in self.commodities if commodity.name == commodity_name)

    def get_process(self, process_name: str) -> Process | None:
        try:
            return next(process for process in self.processes if process.name == process_name)
        except StopIteration:
            # logging.warning(f"Process {process_name} not found in processes")
            return None

    def get_bom_element(self, bom_element_name: str) -> BOMElement:
        return next(bom_element for bom_element in self.bom_elements if bom_element.name == bom_element_name)

    def generate_process_graph_for_reporting(self):
        """Generate a graph representing processes (not process centers) and their connections, for reporting purposes."""
        process_graph = {}
        for from_process in self.processes:
            for to_process in self.processes:
                if from_process == to_process:
                    continue

                # Collect all commodities accepted by the target process:
                # primary BOM commodities + dependent (secondary) commodities
                accepted_commodities = set()
                for bom_element in to_process.bill_of_materials:
                    accepted_commodities.add(bom_element.commodity)
                    if bom_element.dependent_commodities:
                        accepted_commodities.update(bom_element.dependent_commodities.keys())

                legal_pc = any(
                    conn.from_process == from_process and conn.to_process == to_process
                    for conn in self.process_connectors
                )

                for commodity in from_process.products:
                    if commodity is None:
                        continue
                    linking_commodity = commodity in accepted_commodities

                    if linking_commodity and legal_pc:
                        label = commodity.name
                    elif linking_commodity and not legal_pc:
                        label = f"{commodity.name} (no legal PC)"
                    elif not linking_commodity and legal_pc:
                        label = "no linking commodity"
                    else:
                        label = None

                    if label is not None:
                        if from_process not in process_graph:
                            process_graph[from_process] = {}
                        if to_process not in process_graph[from_process]:
                            process_graph[from_process][to_process] = []
                        if label not in process_graph[from_process][to_process]:
                            process_graph[from_process][to_process].append(label)

        self.process_graph_for_reporting = process_graph

    def calculate_process_utilization(self) -> dict[str, float]:
        """Calculate utilization percentage for each process by aggregating across all its process centers.

        Utilization is defined as total outflow / total capacity across all ProcessCenters
        that share the same Process. Requires that the LP has been solved and allocations exist.

        Returns:
            Dict mapping process name to utilization percentage (0-100).
            Processes with zero capacity are reported as 0.0.
        """
        if self.allocations is None:
            return {}

        # Single pass over allocations to sum outflow and inflow per ProcessCenter
        outflow_by_pc: dict[ProcessCenter, float] = {}
        inflow_by_pc: dict[ProcessCenter, float] = {}
        for (from_pc, to_pc, _commodity), volume in self.allocations.allocations.items():
            outflow_by_pc[from_pc] = outflow_by_pc.get(from_pc, 0.0) + volume
            inflow_by_pc[to_pc] = inflow_by_pc.get(to_pc, 0.0) + volume

        # Aggregate capacity and throughput per Process
        # Use inflow for DEMAND processes (% of demand met), outflow for all others
        capacity_by_process: dict[str, float] = {}
        allocation_by_process: dict[str, float] = {}
        for pc in self.process_centers:
            process_name = pc.process.name
            capacity_by_process[process_name] = capacity_by_process.get(process_name, 0.0) + pc.capacity
            if pc.process.type == ProcessType.DEMAND:
                throughput = inflow_by_pc.get(pc, 0.0)
            else:
                throughput = outflow_by_pc.get(pc, 0.0)
            allocation_by_process[process_name] = allocation_by_process.get(process_name, 0.0) + throughput

        utilization = {}
        for process_name in capacity_by_process:
            cap = capacity_by_process[process_name]
            if cap > 0:
                utilization[process_name] = (allocation_by_process.get(process_name, 0.0) / cap) * 100
            else:
                utilization[process_name] = 0.0

        return utilization

    def set_legal_allocations(self):
        # Pre-index: set of (from_process, to_process) pairs with a legal connector — O(1) lookup
        connector_set: set[tuple[Process, Process]] = {
            (conn.from_process, conn.to_process) for conn in self.process_connectors
        }

        # Pre-index: primary BOM commodities per process
        primary_commodities_by_process: dict[Process, set[Commodity]] = {}
        # Pre-index: dependent (secondary) commodities per process
        dependent_commodities_by_process: dict[Process, set[Commodity]] = {}
        for pc in self.process_centers:
            proc = pc.process
            if proc not in primary_commodities_by_process:
                primary = set()
                dependent = set()
                for bom_element in proc.bill_of_materials:
                    primary.add(bom_element.commodity)
                    if bom_element.dependent_commodities:
                        dependent.update(bom_element.dependent_commodities.keys())
                primary_commodities_by_process[proc] = primary
                dependent_commodities_by_process[proc] = dependent

        # Standard legal allocations for primary commodities (any non-DEMAND source)
        legal_allocations = [
            (from_pc, to_pc, commodity)
            for from_pc in self.process_centers
            if from_pc.process.type != ProcessType.DEMAND
            for to_pc in self.process_centers
            if (from_pc.process, to_pc.process) in connector_set
            for commodity in from_pc.process.products
            if commodity is not None and commodity in primary_commodities_by_process.get(to_pc.process, set())
        ]

        # Add legal allocations for dependent commodities (SUPPLY sources only → PRODUCTION destinations)
        for from_pc in self.process_centers:
            if from_pc.process.type != ProcessType.SUPPLY:
                continue
            for to_pc in self.process_centers:
                if to_pc.process.type != ProcessType.PRODUCTION:
                    continue
                if (from_pc.process, to_pc.process) not in connector_set:
                    continue
                dep_commodities = dependent_commodities_by_process.get(to_pc.process, set())
                for commodity in from_pc.process.products:
                    if commodity is not None and commodity in dep_commodities:
                        legal_allocations.append((from_pc, to_pc, commodity))

        # A repeated arc key is counted twice by every list-based constraint sum (caps, quotas).
        arc_key_counts = Counter(
            (from_pc.name, to_pc.name, commodity.name) for from_pc, to_pc, commodity in legal_allocations
        )
        duplicates = sorted(key for key, count in arc_key_counts.items() if count > 1)
        if duplicates:
            raise ValueError(f"Duplicate legal allocation keys in the trade LP model: {duplicates[:10]}")

        self.legal_allocations = legal_allocations

    @time_function
    def add_allocation_variables_to_lp(self):
        """Add the allocation variables to the LP model, the amount of a specific material allocated from one process center to another"""
        self.lp_model.allocation_variables = pyo.Var(
            [(from_pc.name, to_pc.name, commodity.name) for (from_pc, to_pc, commodity) in self.legal_allocations],
            domain=pyo.NonNegativeReals,
            initialize=0,
        )

    @time_function
    def add_production_constraints_to_lp(self):
        """Ensure that allocation from a production center is less than or equal to the capacity."""

        def production_rule(model, pc_name):
            idx_set = model.outbound_arcs[pc_name]
            # If it's empty, we skip the constraint so Pyomo won't see a trivial boolean
            if not idx_set:
                return pyo.Constraint.Skip
            # For each production center pc_name,
            # ensure the sum of flows *leaving* that center
            # does not exceed the capacity at that center
            return pyo.quicksum(model.allocation_variables[idx] for idx in idx_set) <= model.capacities[pc_name]

        self.lp_model.production_constraints = pyo.Constraint(
            [
                pc.name
                for pc in self.process_centers
                if pc.process.type in [ProcessType.PRODUCTION, ProcessType.SUPPLY, ProcessType.GATEWAY]
            ],
            rule=production_rule,
        )

    @time_function
    def add_soft_minimum_capacity_constraints_to_lp(self):
        """Add a soft constraint encouraging each process center to produce at least its soft minimum capacity."""

        def soft_min_rule(model, pc_name):
            idx_set = model.outbound_arcs[pc_name]
            # If it's empty, we skip the constraint so Pyomo won't see a trivial boolean
            if not idx_set:
                return pyo.Constraint.Skip
            # For each production center pc_name,
            # ensure the sum of flows *leaving* that center
            # is encouraged to be at least the soft minimum capacity, else we pay a penalty via the slack variable
            return (
                pyo.quicksum(model.allocation_variables[idx] for idx in idx_set)
                + model.minimum_capacity_slack_variable[pc_name]
                >= model.soft_minimum_capacities[pc_name] * model.capacities[pc_name]
            )

        self.lp_model.soft_minimum_capacity_constraints = pyo.Constraint(
            [pc_name for pc_name in self.lp_model.soft_minimum_capacities],
            rule=soft_min_rule,
        )

    @time_function
    def add_minimum_ratio_constraints_to_lp(self):
        """Ensure that the minimum ratio of a material in a product is met, if specified in the bill of materials"""

        def minimum_ratio_rule(model, pc, bom_c):
            if (
                not model.allocations_that_produce_same_outputs[pc, bom_c]
                or not model.allocations_of_bom_commodity[pc, bom_c]
            ):
                return pyo.Constraint.Skip
            # direct summation
            total_same_output = pyo.quicksum(
                model.allocation_variables[idx] for idx in model.allocations_that_produce_same_outputs[pc, bom_c]
            )
            total_bom_commodity = pyo.quicksum(
                model.allocation_variables[idx] for idx in model.allocations_of_bom_commodity[pc, bom_c]
            )
            return (
                total_bom_commodity
                - total_same_output * model.bom_parameters[pc, bom_c, MaterialParameters.MINIMUM_RATIO.value]
                >= 0
            )

        self.lp_model.minimum_ratio_constraints = pyo.Constraint(
            [
                (pc.name, bom.commodity.name)
                for pc in self.process_centers
                for bom in pc.process.bill_of_materials
                if MaterialParameters.MINIMUM_RATIO.value in bom.parameters
                and bom.parameters[MaterialParameters.MINIMUM_RATIO.value] is not None
                # and self.lp_model.process_center_has_incoming_allocations_for_bom[pc] # Ioana 20.05.: taking this out, having furnace groups that materialize stuff out of thin air
            ],
            rule=minimum_ratio_rule,
        )

    @time_function
    def add_maximum_ratio_constraints_to_lp(self):
        """Ensure that the maximum ratio of a material in a product is met, if specified in the bill of materials"""

        def maximum_ratio_rule(model, pc, bom_c):
            if (
                not model.allocations_that_produce_same_outputs[pc, bom_c]
                or not model.allocations_of_bom_commodity[pc, bom_c]
            ):
                return pyo.Constraint.Skip
            # direct summation
            total_same_output = pyo.quicksum(
                model.allocation_variables[idx] for idx in model.allocations_that_produce_same_outputs[pc, bom_c]
            )
            total_bom_commodity = pyo.quicksum(
                model.allocation_variables[idx] for idx in model.allocations_of_bom_commodity[pc, bom_c]
            )
            return (
                total_bom_commodity
                - total_same_output * model.bom_parameters[pc, bom_c, MaterialParameters.MAXIMUM_RATIO.value]
                <= 0
            )

        self.lp_model.maximum_ratio_constraints = pyo.Constraint(
            [
                (pc.name, bom.commodity.name)
                for pc in self.process_centers
                for bom in pc.process.bill_of_materials
                if MaterialParameters.MAXIMUM_RATIO.value in bom.parameters
                and bom.parameters[MaterialParameters.MAXIMUM_RATIO.value] is not None
                # and self.lp_model.process_center_has_incoming_allocations_for_bom[pc] # Ioana 20.05.: taking this out, having furnace groups that materialize stuff out of thin air
            ],
            rule=maximum_ratio_rule,
        )

    @time_function
    def add_allocation_maps_to_parameters(self):
        """
        Build dictionaries to quickly look up inbound arcs and feedstock outputs.
        """
        inbound_arcs = {}  # dict of t -> list of (f, t, c)
        from_allocation_index = self.lp_model.allocation_variables.index_set()

        # 1) Precompute inbound arcs to each 't' (process center)
        from collections import defaultdict

        inbound_arcs = defaultdict(list)
        outbound_arcs = defaultdict(list)
        for f, t, c in from_allocation_index:
            inbound_arcs[t].append((f, t, c))
            outbound_arcs[f].append((f, t, c))

        # 2) Precompute feedstock outputs in a dict: feedstock_outputs[t][c] = output_commodities
        feedstock_outputs = defaultdict(dict)
        for (t, c), out_commodities in self.lp_model.primary_outputs_of_feedstock.items():
            feedstock_outputs[t][c] = out_commodities

        self.lp_model.inbound_arcs = inbound_arcs
        self.lp_model.feedstock_outputs = feedstock_outputs
        self.lp_model.outbound_arcs = outbound_arcs

    def return_potential_tariff_keys(self, from_pc_iso3, to_pc_iso3, commodity_name):
        """Return the potential keys for tariff taxes and quotas"""
        return potential_tariff_keys(from_pc_iso3, to_pc_iso3, commodity_name)

    @time_function
    def add_allocation_keys_subject_to_sf_constraints_as_parameters_to_lp(self):
        self.lp_model.secondary_feestock_constraints_allocations = {}
        for from_pc, to_pc, commodity in self.legal_allocations:
            # Check if the commodity is a secondary feedstock subject to a constraint
            if commodity.name in self.secondary_feedstock_constraints:
                for iso3_touple in self.secondary_feedstock_constraints[commodity.name]:
                    if to_pc.location.iso3 in iso3_touple:
                        # If the to_pc's iso3 is in the tuple, it means this allocation is subject to the constraint
                        # We need to add the allocation key to the parameters
                        if commodity.name not in self.lp_model.secondary_feestock_constraints_allocations:
                            self.lp_model.secondary_feestock_constraints_allocations[commodity.name] = {}

                        if iso3_touple not in self.lp_model.secondary_feestock_constraints_allocations[commodity.name]:
                            self.lp_model.secondary_feestock_constraints_allocations[commodity.name][iso3_touple] = []

                        self.lp_model.secondary_feestock_constraints_allocations[commodity.name][iso3_touple].append(
                            (from_pc.name, to_pc.name, commodity.name)
                        )

    @time_function
    def add_secondary_feedstock_constraints_to_lp(self):
        """Add constraints for certain secondary feedstocks for certain regions"""

        def secondary_feedstock_rule(model, commodity_name, iso3_key):
            allocations = model.secondary_feestock_constraints_allocations.get(commodity_name, {}).get(iso3_key, [])
            if not allocations:
                return pyo.Constraint.Skip
            total_allocation = pyo.quicksum(model.allocation_variables[allocation] for allocation in allocations)
            max_allocation = model.max_secondary_feedstock_allocation[commodity_name, iso3_key]
            return total_allocation <= max_allocation

        self.lp_model.secondary_feedstock_index_set = pyo.Set(
            initialize=[
                (commodity_name, iso3_touple)
                for commodity_name in self.secondary_feedstock_constraints
                for iso3_touple in self.secondary_feedstock_constraints[commodity_name]
            ],
            dimen=2,
        )

        self.lp_model.max_secondary_feedstock_allocation = pyo.Param(
            self.lp_model.secondary_feedstock_index_set,
            initialize={
                (commodity_name, iso3_key): self.secondary_feedstock_constraints[commodity_name][iso3_key]
                for commodity_name in self.secondary_feedstock_constraints
                for iso3_key in self.secondary_feedstock_constraints[commodity_name]
            },
            mutable=False,
        )

        self.lp_model.secondary_feedstock_constraints = pyo.Constraint(
            self.lp_model.secondary_feedstock_index_set, rule=secondary_feedstock_rule
        )

    @time_function
    def add_tariff_quotas_and_tax_as_parameters(self):
        """Add the tariff quotas as parameters to the LP model. Needed for the quota constraints."""
        self.lp_model.tariff_tax = {}
        self.lp_model.quota_allocations = {}
        for from_pc, to_pc, commodity in self.legal_allocations:
            ## TARIFF TAXES:
            # initiate at 0:
            self.lp_model.tariff_tax[from_pc.name, to_pc.name, commodity.name] = 0
            # Taxes - these will be extra allocation costs:
            potential_tariff_keys = self.return_potential_tariff_keys(
                from_pc.location.iso3, to_pc.location.iso3, commodity.name
            )
            for key in potential_tariff_keys:
                if key in self.tariff_taxes_by_iso3:  # if the potential key is in the tariff taxes
                    base_tariff = self.tariff_taxes_by_iso3[key]

                    # Check if green steel exemption applies (only for steel, only if from_pc is eligible)
                    exemption_fraction = 1.0  # Default: apply full tariff (100%)
                    if (
                        commodity.name == "steel"
                        and from_pc.green_steel_eligible
                        and key in self.green_steel_exemptions
                    ):
                        exemption_fraction = self.green_steel_exemptions[key]
                        logging.debug(
                            f"[GREEN STEEL EXEMPTION] {from_pc.name} → {to_pc.name} (steel): "
                            f"Base tariff: ${base_tariff:.2f}/t, Exemption: {exemption_fraction * 100:.0f}%, "
                            f"Effective: ${base_tariff * exemption_fraction:.2f}/t"
                        )

                    # Apply exemption: exemption_fraction is what % of tariff to apply
                    # 0.0 = no tariff, 1.0 = full tariff
                    effective_tariff = base_tariff * exemption_fraction

                    # Add the effective tariff to the allocation cost
                    self.lp_model.tariff_tax[from_pc.name, to_pc.name, commodity.name] += effective_tariff

            # QUOTAS - these will be constraints on a sum of allocations. We need to find all allocations subject to the quota:
            # TODO: We can't do quotas on regions yet
            for key in potential_tariff_keys:
                if key in self.tariff_quotas_by_iso3:
                    if key not in self.lp_model.quota_allocations:
                        self.lp_model.quota_allocations[key] = []
                    self.lp_model.quota_allocations[key].append((from_pc.name, to_pc.name, commodity.name))

    @time_function
    def add_minimum_and_maximum_ratio_constraints_to_lp(self):
        """
        Example re-implementation, showing how to speed up the sets:
        1) Build inbound_arcs and feedstock_outputs one time.
        2) Use them to quickly fill same_output_set and bom_commodity_set.
        """
        self.lp_model.allocations_that_produce_same_outputs = {}
        self.lp_model.allocations_of_bom_commodity = {}

        inbound_arcs = self.lp_model.inbound_arcs
        feedstock_outputs = self.lp_model.feedstock_outputs

        for pc in self.process_centers:
            # skip if not production
            if pc.process.type != ProcessType.PRODUCTION:
                continue

            pc_name = pc.name

            # For quick lookups, store a short variable
            # feedstock_outputs_for_pc is a dict: c -> primary_outputs_of_feedstock[pc_name, c]
            feedstock_outputs_for_pc = feedstock_outputs[pc_name]

            # arcs_into_pc is the list of (f, t, c) that come into pc_name
            arcs_into_pc = inbound_arcs[pc_name]

            for bom in pc.process.bill_of_materials:
                bom_c = bom.commodity.name
                same_output_set = set()
                bom_commodity_set = set()

                # Get the "target output commodity" for bom_c on this PC
                # (may be None if (pc_name, bom_c) not in feedstock_outputs_for_pc)
                reference_outputs = feedstock_outputs_for_pc.get(bom_c, None)

                # Loop only over arcs leading into pc_name
                for f, t, c in arcs_into_pc:
                    # same_output_set: feedstock that yields the same "primary output" as bom_c
                    if c in feedstock_outputs_for_pc and feedstock_outputs_for_pc[c] == reference_outputs:
                        same_output_set.add((f, t, c))

                    # bom_commodity_set: arcs for which c == bom_c
                    if c == bom_c:
                        bom_commodity_set.add((f, t, c))

                self.lp_model.allocations_that_produce_same_outputs[pc_name, bom_c] = same_output_set
                self.lp_model.allocations_of_bom_commodity[pc_name, bom_c] = bom_commodity_set

        # After building these sets, call max/min ratio constraints
        self.add_maximum_ratio_constraints_to_lp()
        self.add_minimum_ratio_constraints_to_lp()

    @time_function
    def add_bom_energy_costs_as_parameter_to_lp(self):
        """Add the energy costs as parameters to the LP model. Needed for the objective function."""
        self.lp_model.bom_energy_costs = {}
        for process_center in self.process_centers:
            process = process_center.process
            if process is not None and process.type == ProcessType.PRODUCTION:
                own_costs = process_center.energy_costs_per_input or {}
                for bom_element in process_center.process.bill_of_materials:
                    commodity_name = bom_element.commodity.name
                    if commodity_name in own_costs:
                        # Facility-specific energy cost — the shared Process's BOM was built
                        # from whichever furnace group created it first, so its energy_cost
                        # doesn't reflect this particular facility.
                        self.lp_model.bom_energy_costs[process_center.name, commodity_name] = own_costs[commodity_name]
                    elif bom_element.energy_cost is not None:
                        self.lp_model.bom_energy_costs[process_center.name, commodity_name] = bom_element.energy_cost

    @time_function
    def add_allocation_costs_as_parameters_to_lp(self):
        """Add the allocation costs as parameters to the LP model. Needed for the objective function."""
        logger = logging.getLogger(f"{__name__}.add_allocation_costs_as_parameters_to_lp")
        self.lp_model.allocation_costs = {}
        self.lp_model.carbon_border_charge = {}
        for from_pc, to_pc, commodity in self.legal_allocations:
            # Get location-specific transportation cost
            transportation_cost = self.get_transportation_cost(
                from_pc.location.iso3, to_pc.location.iso3, commodity.name
            )

            # Get willingness to pay for this destination and commodity
            wtp_key = (to_pc.location.iso3, commodity.name)
            willingness_to_pay_value = self.lp_model.willingness_to_pay.get(wtp_key, 0)

            self.lp_model.allocation_costs[from_pc.name, to_pc.name, commodity.name] = (
                transportation_cost  # Location-specific transportation cost per ton
                + self.lp_model.bom_energy_costs.get((to_pc.name, commodity.name), 0)
                + self.lp_model.tariff_tax[from_pc.name, to_pc.name, commodity.name]
                + from_pc.production_cost  # Production cost (carbon cost) at the source process center
                - willingness_to_pay_value  # Reduce cost for high-WTP destinations
            )
        # add a check to ensure allocation costs aren't insane:
        for key in self.lp_model.allocation_costs:
            if self.lp_model.allocation_costs[key] >= (
                self.demand_slack_cost * 0.2
            ):  # if higher than 20% of demand slack
                logger.warning(
                    f"High allocation cost {self.lp_model.allocation_costs[key]} for allocation {key}, "
                    f"higher than 20% of demand slack cost {self.demand_slack_cost}. "
                    "Automatically setting demand slack cost higher."
                )

    @time_function
    def add_willingness_to_pay_as_parameters_to_lp(self, willingness_to_pay_list):
        """
        Add willingness to pay as parameters to the LP model.

        Creates a lookup dictionary mapping (iso3, commodity) to willingness to pay value.
        This will be used when calculating allocation costs to reduce the cost of sending
        commodities to regions/countries that have a high willingness to pay.

        Args:
            willingness_to_pay_list: List of WillingnessToPay objects from the environment
        """
        # Build lookup dictionary: (iso3, commodity) -> value
        self.lp_model.willingness_to_pay = {}
        for wtp in willingness_to_pay_list:
            key = (wtp.region_or_iso3, wtp.commodity.lower())
            self.lp_model.willingness_to_pay[key] = wtp.value

    @time_function
    def add_objective_function_to_lp(self):
        """Add the objective function to the LP model, i.e. the sum of production costs and transport costs"""
        allocation_cost_values = list(self.lp_model.allocation_costs.values())
        largest_allocation_cost = max(allocation_cost_values) if allocation_cost_values else 1.0
        demand_slack_cost_adjusted = max(self.demand_slack_cost, largest_allocation_cost * 5)
        self.lp_model.objective = pyo.Objective(
            expr=sum(
                self.lp_model.allocation_variables[from_pc, to_pc, commodity]
                * (
                    self.lp_model.allocation_costs[from_pc, to_pc, commodity]
                    / self.real_life_costs_normalization_factor
                )
                for (from_pc, to_pc, commodity) in self.lp_model.allocation_variables
            )
            + sum(
                self.lp_model.demand_slack_variable[dc.name] * demand_slack_cost_adjusted
                for dc in self.process_centers
                if dc.process.type == ProcessType.DEMAND
            )
            + sum(
                self.lp_model.minimum_capacity_slack_variable[pc_name] * self.soft_minimum_capacity_slack_cost
                for pc_name in self.lp_model.soft_minimum_capacities
            ),
            sense=pyo.minimize,
        )

    def add_bool_if_process_has_incoming_connections(self):
        """Check if a process has incoming connections through the process_connectors logic"""
        self.lp_model.process_has_incoming_connections = {}
        for process in self.processes:
            self.lp_model.process_has_incoming_connections[process] = any(
                conn.to_process == process for conn in self.process_connectors
            )

    def add_bool_if_process_center_has_incoming_allocations_for_bom_to_params(self):
        """Check if a process has incoming allocations for the bill of materials it needs to produce"""
        # Pre-index: group allocation variable commodities by their destination PC name.
        # Avoids re-scanning all allocation variables for every process center.
        incoming_commodities_by_pc_name: dict[str, list[str]] = {}
        for _from_pc_name, to_pc_name, commodity_name in self.lp_model.allocation_variables:
            incoming_commodities_by_pc_name.setdefault(to_pc_name, []).append(commodity_name)

        bom_params = self.lp_model.bom_parameters
        input_ratio_key = MaterialParameters.INPUT_RATIO.value

        self.lp_model.process_center_has_incoming_allocations_for_bom = {}
        for process_center in self.process_centers:
            pc_name = process_center.name
            self.lp_model.process_center_has_incoming_allocations_for_bom[process_center] = any(
                (pc_name, commodity_name, input_ratio_key) in bom_params
                for commodity_name in incoming_commodities_by_pc_name.get(pc_name, [])
            )

    @time_function
    def add_bom_inflow_constraints_to_lp(self):
        """
        Ensure that every process center gets the inflow of material needed to produce
        the output products, as specified by input ratios in the bill of materials.
        """
        import pyomo.environ as pyo
        from collections import defaultdict

        m = self.lp_model  # short reference

        # Common constants/aliases (fewer attribute lookups in hot paths)
        INPUT = MaterialParameters.INPUT_RATIO.value
        PROD = ProcessType.PRODUCTION.value

        allocation_index = m.allocation_variables.index_set()
        product_pc = m.product_of_process_center
        bom_params = m.bom_parameters
        primary_outputs = m.primary_outputs_of_feedstock
        outbound_arcs = m.outbound_arcs
        pc_type = m.process_center_type

        # ---------- Pass 0: pre-index outbound arcs by (pc, commodity) ----------
        # outbound_by_pc_and_commodity[pc][commodity] -> list[(from_pc, to_pc, commodity)]
        outbound_by_pc_and_commodity = {}
        for pc, arcs in outbound_arcs.items():
            d = defaultdict(list)
            # arcs are tuples (from_pc, to_pc, commodity)
            for arc in arcs:
                # arc[2] is commodity
                d[arc[2]].append(arc)
            outbound_by_pc_and_commodity[pc] = d

        # ---------- Pass 1: group inbound allocations by (pc, outputs_group) ----------
        # Use frozenset for outputs_group to avoid sorting/joining strings.
        incoming_by_key = defaultdict(list)  # (pc, outputs_group) -> list[(f, t, c)]
        outputs_group_cache = {}  # (t, c) -> frozenset(outputs)
        ratio_inv = {}  # (t, c) -> 1 / bom_params[t, c, INPUT]

        # Iterate once over all (from_pc, to_pc, commodity) in the allocation variable index
        for f, t, c in allocation_index:
            # Quick filters match your original logic
            if f not in product_pc:
                continue
            if (t, c, INPUT) not in bom_params:
                continue
            if (t, c) not in primary_outputs:
                continue

            # Cache outputs group per (t, c)
            outs = outputs_group_cache.get((t, c))
            if outs is None:
                outs = frozenset(primary_outputs[t, c])
                outputs_group_cache[(t, c)] = outs

            # Cache reciprocal coefficient per (t, c)
            if (t, c) not in ratio_inv:
                ratio_inv[(t, c)] = 1.0 / bom_params[t, c, INPUT]

            incoming_by_key[(t, outs)].append((f, t, c))

        # Expose for debugging parity with the original attribute names
        m.allocations_incoming_ingredients = incoming_by_key
        m._bom_ratio_inv = ratio_inv

        # ---------- Pass 2: build outgoing sets once per (pc, outputs_group) ----------
        outgoing_by_key = {}
        for pc, outs_group in incoming_by_key.keys():
            # Gather all outbound arcs of 'pc' whose commodity is in outs_group
            arcs_by_comm = outbound_by_pc_and_commodity.get(pc, {})
            if not arcs_by_comm:
                outgoing_by_key[(pc, outs_group)] = []
                continue

            # Union the per-commodity arc lists without scanning the entire arc list each time
            bucket = []
            for comm in outs_group:
                lst = arcs_by_comm.get(comm)
                if lst:
                    bucket.extend(lst)
            outgoing_by_key[(pc, outs_group)] = bucket

        m.allocations_outgoing_product = outgoing_by_key

        # ---------- Constraint rule ----------
        def bom_inflow_rule(model, pc, outs_group):
            incoming_set = model.allocations_incoming_ingredients.get((pc, outs_group), ())
            outgoing_set = model.allocations_outgoing_product.get((pc, outs_group), ())

            # Preserve original skip behavior
            if not incoming_set and not outgoing_set:
                return pyo.Constraint.Skip

            produced = pyo.quicksum(
                model.allocation_variables[f, t, c] * model._bom_ratio_inv[t, c] for (f, t, c) in incoming_set
            )
            sent_out = pyo.quicksum(model.allocation_variables[f, t, c] for (f, t, c) in outgoing_set)
            return produced - sent_out == 0

        # ---------- Index and build constraint ----------
        constraint_keys = [(pc, outs_group) for (pc, outs_group) in incoming_by_key.keys() if pc_type[pc] == PROD]

        m.bom_inflow_constraints = pyo.Constraint(constraint_keys, rule=bom_inflow_rule)

    @time_function
    def add_dependent_commodities_consistency_constraints_to_lp(self):
        """Add constraints ensuring dependent materials flow in correct ratios with primary inputs.

        Enforces that secondary materials (like limestone, flux, olivine) flow into process centers
        in the exact ratios required by their primary inputs (like iron ore). For example, if a BOM
        specifies that iron ore requires 0.2 tons of limestone per ton of iron ore, this constraint
        ensures exactly that amount of limestone flows in.

        Constraint formulation:
            For each (process_center, dependent_commodity):
                sum(incoming_dependent_commodity) - sum(ratio * incoming_primary_input) == 0

        Important behavior:
            - Skips constraints where the dependent commodity has NO suppliers/sources
            - This prevents infeasibility when dependent materials are defined in BOMs but unavailable
            - Logs warnings for each skipped constraint (no suppliers found)
            - Only creates constraints for process centers with incoming allocations

        Example:
            BF requires iron ore (primary) + 0.2 tons limestone (dependent) per ton of iron ore
            If 150 tons iron ore flows in, exactly 30 tons limestone must flow in
            If limestone has no suppliers, constraint is skipped with warning

        Notes:
            - Dependent commodities are defined in BOMElement.dependent_commodities dict
            - Constraint is equality (==), not inequality, requiring exact ratios
            - Multiple primary inputs can share the same dependent commodity
            - Process centers with no incoming connections are still checked (per Ioana's 20.05 note)
        """
        logger = logging.getLogger(f"{__name__}.add_dependent_commodities_consistency_constraints_to_lp")
        model = self.lp_model

        # 1) Create dictionaries of sets
        model.allocations_of_dependent_commodities_to_pc = {}
        model.allocations_of_boms_that_need_dependent_commodity_to_pc = {}
        # model.boms_dependent_on_commodity_at_pc = {}

        for pc in self.process_centers:
            for bom_e in pc.process.bill_of_materials:
                if bom_e.dependent_commodities is None:
                    continue
                for dep_com in bom_e.dependent_commodities:
                    dep_com_name = dep_com.name
                    bom_c_name = bom_e.commodity.name
                    pc_name = pc.name

                    # Only build sets if the constraints are relevant.
                    if (
                        pc.process.type == ProcessType.PRODUCTION
                    ):  # model.process_has_incoming_connections[pc.process] and #Ioana 20.05.: taking this out, having furnace groups that materialize stuff out of thin air
                        in_dep_set = set()
                        in_bom_set = set()

                        # Loop once over all possible (f, t, c) in the model
                        for f, t, c in model.inbound_arcs[pc_name]:
                            # Subset #1: allocations that send out 'dep_com_name' to 'pc_name'
                            #   to_pc_name == pc_name
                            #   commodity_name == dep_com_name
                            if c == dep_com_name:
                                in_dep_set.add((f, t, c))
                            # Subset #2: allocations that send out 'bom_c_name' to 'pc_name'
                            #   to_pc_name == pc_name
                            #   commodity_name == bom_c_name
                            if c == bom_c_name:
                                in_bom_set.add((f, t, c))

                        # Store them on the model
                        model.allocations_of_dependent_commodities_to_pc[pc_name, dep_com_name] = in_dep_set
                        if (
                            pc_name,
                            dep_com_name,
                        ) not in model.allocations_of_boms_that_need_dependent_commodity_to_pc:
                            model.allocations_of_boms_that_need_dependent_commodity_to_pc[pc_name, dep_com_name] = (
                                in_bom_set
                            )
                        else:
                            model.allocations_of_boms_that_need_dependent_commodity_to_pc[pc_name, dep_com_name] |= (
                                in_bom_set
                            )

        def dependent_commodities_rule(model, pc_name, dep_com_name):
            # Skip if there are no possible sources for the dependent commodity
            possible_sources = model.allocations_of_dependent_commodities_to_pc.get((pc_name, dep_com_name), [])
            if not possible_sources:
                return pyo.Constraint.Skip

            # Summation over all (f, t, c) in the produce-output set
            amount_of_needed_dependent_commodity = pyo.quicksum(
                [
                    model.dependent_commodities[pc_name, c, dep_com_name] * model.allocation_variables[f, t, c]
                    for (f, t, c) in model.allocations_of_boms_that_need_dependent_commodity_to_pc.get(
                        (pc_name, dep_com_name), []
                    )
                    if (pc_name, c, dep_com_name) in model.dependent_commodities
                    # if c in model.boms_dependent_on_commodity_at_pc.get((pc_name, dep_com_name), [])
                ]
            )
            amount_of_dependent_commodity_flowing_into_pc = pyo.quicksum(
                [model.allocation_variables[f, t, c] for (f, t, c) in possible_sources]
            )
            return amount_of_dependent_commodity_flowing_into_pc - amount_of_needed_dependent_commodity == 0

        # Build constraint index
        constraint_index = [
            (pc.name, dep_com.name)
            for pc in self.process_centers
            for bom in pc.process.bill_of_materials
            # Filter out BOMs that have None for dependent_commodities:
            if bom.dependent_commodities is not None
            for dep_com in bom.dependent_commodities
            if dep_com is not None
            and bom.commodity is not None
            # and self.lp_model.process_center_has_incoming_allocations_for_bom[pc] #Ioana 20.05.: taking this out, having furnace groups that materialize stuff out of thin air
            and (pc.name, bom.commodity.name, dep_com.name) in model.dependent_commodities
        ]

        logger.info(f"Creating {len(constraint_index)} dependent commodity constraints")

        # Count how many will actually be enforced (have sources)
        enforced_count = sum(
            1
            for pc_name, dep_com_name in constraint_index
            if model.allocations_of_dependent_commodities_to_pc.get((pc_name, dep_com_name), [])
        )
        skipped_count = len(constraint_index) - enforced_count

        logger.info(f"  {enforced_count} will be enforced (have suppliers)")
        if skipped_count > 0:
            logger.warning(f"  {skipped_count} will be skipped (no suppliers for dependent commodity)")

        model.dependent_commodities_constraints = pyo.Constraint(
            constraint_index,
            rule=dependent_commodities_rule,
        )

    @time_function
    def add_dependent_commodities_as_parameters_to_lp(self):
        """Add the dependent commodities as parameters to the LP model. Needed for the dependent commodities constraints."""
        self.lp_model.dependent_commodities = {}
        for pc in self.process_centers:
            for bom_e in pc.process.bill_of_materials:
                if bom_e.dependent_commodities is not None:
                    for dep_com in bom_e.dependent_commodities:
                        self.lp_model.dependent_commodities[pc.name, bom_e.commodity.name, dep_com.name] = (
                            bom_e.dependent_commodities[dep_com]
                        )

    @time_function
    def add_bom_parameters_as_parameters_to_lp(self):
        """Add the input ratios of the bill of materials as parameters to the LP model. Needed for add_bom_inflow_constraints_to_lp."""
        self.lp_model.bom_parameters = {}
        for process_center in self.process_centers:
            process = process_center.process
            for bom_element in process.bill_of_materials:
                for parameter_type in MaterialParameters:
                    if (
                        parameter_type.value in bom_element.parameters
                        and bom_element.parameters[parameter_type.value] is not None
                    ):
                        self.lp_model.bom_parameters[
                            process_center.name, bom_element.commodity.name, parameter_type.value
                        ] = bom_element.parameters[parameter_type.value]

    @time_function
    def add_product_of_process_center_as_parameter_to_lp(self):
        """Add the producta of the process center as a parameter to the LP model. Needed for the demand constraint."""
        self.lp_model.product_of_process_center = {}
        for pc in self.process_centers:
            if not pc.process.products == []:
                self.lp_model.product_of_process_center[pc.name] = [
                    prod.name for prod in pc.process.products if prod is not None
                ]

    @time_function
    def add_check_if_commodity_is_producable_as_parameter_to_lp(self):
        """Add a parameter to the LP model that checks if a commodity can be produced at a process center as one of its product"""
        self.lp_model.commodity_is_producable = {}
        for commodity in self.commodities:
            if commodity is not None:
                self.lp_model.commodity_is_producable[commodity.name] = any(
                    commodity in pc.process.products for pc in self.process_centers
                )

    @time_function
    def add_demand_slack_variables_to_lp(self):
        """Add the slack variables to the LP model, the amount of material that is not allocated to a demand center to make demand fulfillment
        a soft constraint and avoid infeasibilities."""
        self.lp_model.demand_slack_variable = pyo.Var(
            [
                dc.name
                for dc in self.process_centers
                if dc.process.type == ProcessType.DEMAND and dc.capacity is not None
            ],
            domain=pyo.NonNegativeReals,
            initialize=0,
        )

    @time_function
    def add_minimum_capacity_slack_variables_to_lp(self):
        """Add the slack variables to the LP model, the amount of material that is not allocated to a demand center to make demand fulfillment
        a soft constraint and avoid infeasibilities."""
        self.lp_model.minimum_capacity_slack_variable = pyo.Var(
            [
                pc.name
                for pc in self.process_centers
                if pc.process.type == ProcessType.PRODUCTION and pc.soft_minimum_capacity is not None
            ],
            domain=pyo.NonNegativeReals,
            initialize=0,
        )

    @time_function
    def add_demand_constraint_to_lp(self):
        """Add the demand constraint to the LP model, i.e. the sum of allocations to a demand center must equal the capacity (=demand) of the demand center"""

        def demand_rule(model, pc_name):
            # Only count allocations where the commodity has an INPUT_RATIO defined in the demand center's BOM
            # This ensures we only sum commodities that are actually demanded (not dependent/secondary commodities)
            return (
                sum(
                    model.allocation_variables[idx]
                    for idx in model.inbound_arcs[pc_name]
                    # if (pc_name, idx[2], MaterialParameters.INPUT_RATIO.value) in model.bom_parameters
                    if idx[2] == "steel"
                )
                + model.demand_slack_variable[pc_name]
                == model.capacities[pc_name]
            )

        self.lp_model.demand_constraints = pyo.Constraint(
            [
                pc.name
                for pc in self.process_centers
                if pc.process.type == ProcessType.DEMAND and pc.capacity is not None
            ],
            rule=demand_rule,
        )

    @time_function
    def add_trade_quota_constraints_to_lp(self):
        """Add the trade quota constraints to the LP model. The sum of allocations from one iso3 to another iso3 must not exceed the quota."""

        def trade_quota_rule(model, *tariff_key):
            return (
                sum(
                    model.allocation_variables[from_pc_name, to_pc_name, commodity]
                    for from_pc_name, to_pc_name, commodity in model.quota_allocations[tariff_key]
                )
                <= self.tariff_quotas_by_iso3[tariff_key]
            )

        self.lp_model.trade_quota_constraints = pyo.Constraint(
            self.lp_model.quota_allocations.keys(),
            rule=trade_quota_rule,
        )

    @time_function
    def add_primary_outputs_of_feedstock_as_parameter_to_lp(self):
        """Add the primary output of the feedstock as a parameter to the LP model. Needed for the bom flow constraints above."""
        self.lp_model.primary_outputs_of_feedstock = {}
        for pc in self.process_centers:
            for bom in pc.process.bill_of_materials:
                if (
                    bom.commodity in self.commodities
                    and bom.commodity is not None
                    and bom.output_commodities is not None
                ):
                    self.lp_model.primary_outputs_of_feedstock[pc.name, bom.commodity.name] = [
                        comm.name for comm in bom.output_commodities
                    ]

    @time_function
    def add_aggregate_commodity_constraint_parameters(self):
        """Add the aggregate commodity constraints parameters to the LP model. Needed for the aggregate commodity constraints."""
        logger = logging.getLogger(f"{__name__}.add_aggregate_commodity_constraint_parameters")

        self.tech_to_process_centers = {}
        for pc in self.process_centers:
            if pc.process.type == ProcessType.PRODUCTION:
                tech = pc.process.technology
                if tech not in self.tech_to_process_centers:
                    self.tech_to_process_centers[tech] = []
                self.tech_to_process_centers[tech].append(pc.name)

        logger.info(f"Technologies found in process centers: {list(self.tech_to_process_centers.keys())}")

        self.lp_model.minimum_aggregate_commodity_constraints_params = {}
        self.lp_model.maximum_aggregate_commodity_constraints_params = {}

        if not self.aggregated_commodity_constraints:
            logger.warning("No aggregated commodity constraints to process")
            return

        logger.info(f"Processing {len(self.aggregated_commodity_constraints)} aggregated commodity constraints")

        for tech, commodity_mask in self.aggregated_commodity_constraints:
            logger.debug(f"Processing constraint for tech={tech}, pattern={commodity_mask}")

            if tech not in self.tech_to_process_centers:
                logger.warning(
                    f"Technology '{tech}' from constraint not found in process centers (available: {list(self.tech_to_process_centers.keys())})"
                )
                continue

            if "minimum" in self.aggregated_commodity_constraints[(tech, commodity_mask)]:
                for pc_name in self.tech_to_process_centers[tech]:
                    self.lp_model.minimum_aggregate_commodity_constraints_params[pc_name, commodity_mask] = (
                        self.aggregated_commodity_constraints[(tech, commodity_mask)]["minimum"]
                    )
                logger.debug(
                    f"  Added min constraint for {len(self.tech_to_process_centers[tech])} {tech} process centers"
                )

            if "maximum" in self.aggregated_commodity_constraints[(tech, commodity_mask)]:
                for pc_name in self.tech_to_process_centers[tech]:
                    self.lp_model.maximum_aggregate_commodity_constraints_params[pc_name, commodity_mask] = (
                        self.aggregated_commodity_constraints[(tech, commodity_mask)]["maximum"]
                    )
                logger.debug(
                    f"  Added max constraint for {len(self.tech_to_process_centers[tech])} {tech} process centers"
                )

    @time_function
    def add_aggregate_commodity_constraints_to_lp(self):
        """Add the aggregate commodity constraints to the LP model. Enforces min/max ratios for aggregated commodities."""
        self.lp_model.all_inbound_allocations_agg = {}
        self.lp_model.allocations_of_bom_commodity_agg = {}

        logger = logging.getLogger(f"{__name__}.add_aggregate_commodity_constraints_to_lp")

        inbound_arcs = self.lp_model.inbound_arcs

        for pc in self.process_centers:
            # skip if not production
            if pc.process.type != ProcessType.PRODUCTION:
                continue

            pc_name = pc.name
            pc_technology = pc.process.technology  # Get the technology name (e.g., "BOF", "EAF")

            # arcs_into_pc is the list of (f, t, c) that come into pc_name
            arcs_into_pc = inbound_arcs[pc_name]

            # Check each aggregated commodity constraint
            for tech, commodity_mask in self.aggregated_commodity_constraints:
                # Only apply constraints to matching technology
                if tech != pc_technology:
                    continue

                # Collect all incoming allocations (denominator for ratio)
                all_inbound_set = set(arcs_into_pc)  # All incoming allocations

                # Collect allocations matching the commodity mask (numerator for ratio)
                bom_commodity_set = set()

                # Loop only over arcs leading into pc_name
                mask_lower = commodity_mask.lower()
                for f, t, c in arcs_into_pc:
                    # Case-insensitive prefix match (masks come from Excel and may be
                    # uppercase, e.g. "DRI"; commodity names are always lowercase) —
                    # same semantics as AggregatedMetallicChargeConstraint.matches_feedstock
                    if c.lower().startswith(mask_lower):
                        bom_commodity_set.add((f, t, c))

                # Store the sets for this process center and commodity mask
                self.lp_model.all_inbound_allocations_agg[pc_name, commodity_mask] = all_inbound_set
                self.lp_model.allocations_of_bom_commodity_agg[pc_name, commodity_mask] = bom_commodity_set

                # Log what we found
                if bom_commodity_set:
                    logger.debug(
                        f"Found {len(bom_commodity_set)} allocations matching pattern '{commodity_mask}' "
                        f"out of {len(all_inbound_set)} total for {pc_technology} process center {pc_name}"
                    )

        def agg_maximum_ratio_rule(model, pc, comm_mask):
            # Skip if no allocations exist for this process center and commodity mask
            if (pc, comm_mask) not in model.all_inbound_allocations_agg:
                return pyo.Constraint.Skip

            if not model.all_inbound_allocations_agg.get(
                (pc, comm_mask), set()
            ) or not model.allocations_of_bom_commodity_agg.get((pc, comm_mask), set()):
                return pyo.Constraint.Skip

            # Total of ALL incoming allocations (denominator)
            total_all_inbound = pyo.quicksum(
                model.allocation_variables[idx] for idx in model.all_inbound_allocations_agg[pc, comm_mask]
            )

            # Total of allocations matching the commodity mask (numerator)
            total_bom_commodity = pyo.quicksum(
                model.allocation_variables[idx] for idx in model.allocations_of_bom_commodity_agg[pc, comm_mask]
            )

            # Constraint: bom_commodity / all_inbound <= maximum_ratio
            # Rearranged: bom_commodity - maximum_ratio * all_inbound <= 0
            return (
                total_bom_commodity
                - total_all_inbound * model.maximum_aggregate_commodity_constraints_params[pc, comm_mask]
                <= 0
            )

        def agg_minimum_ratio_rule(model, pc, comm_mask):
            # Skip if no allocations exist for this process center and commodity mask
            if (pc, comm_mask) not in model.all_inbound_allocations_agg:
                return pyo.Constraint.Skip

            if not model.all_inbound_allocations_agg.get(
                (pc, comm_mask), set()
            ) or not model.allocations_of_bom_commodity_agg.get((pc, comm_mask), set()):
                return pyo.Constraint.Skip

            # Total of ALL incoming allocations (denominator)
            total_all_inbound = pyo.quicksum(
                model.allocation_variables[idx] for idx in model.all_inbound_allocations_agg[pc, comm_mask]
            )

            # Total of allocations matching the commodity mask (numerator)
            total_bom_commodity = pyo.quicksum(
                model.allocation_variables[idx] for idx in model.allocations_of_bom_commodity_agg[pc, comm_mask]
            )

            # Constraint: bom_commodity / all_inbound >= minimum_ratio
            # Rearranged: bom_commodity - minimum_ratio * all_inbound >= 0
            return (
                total_bom_commodity
                - total_all_inbound * model.minimum_aggregate_commodity_constraints_params[pc, comm_mask]
                >= 0
            )

        # Log how many constraints we're creating
        max_constraints = list(self.lp_model.maximum_aggregate_commodity_constraints_params.keys())
        min_constraints = list(self.lp_model.minimum_aggregate_commodity_constraints_params.keys())

        if max_constraints:
            logger.info(f"Creating {len(max_constraints)} aggregate maximum ratio constraints")
        if min_constraints:
            logger.info(f"Creating {len(min_constraints)} aggregate minimum ratio constraints")
            for pc_name, comm_mask in min_constraints[:5]:  # Log first 5 for debugging
                logger.debug(
                    f"  Min constraint for {pc_name}, pattern '{comm_mask}': {self.lp_model.minimum_aggregate_commodity_constraints_params[pc_name, comm_mask]}"
                )

        self.lp_model.aggregate_commodity_maximum_ratio_constraints = pyo.Constraint(
            max_constraints,
            rule=agg_maximum_ratio_rule,
        )

        self.lp_model.aggregate_commodity_minimum_ratio_constraints = pyo.Constraint(
            min_constraints,
            rule=agg_minimum_ratio_rule,
        )

    @time_function
    def add_capacities_as_parameter_to_lp(self):
        """Add the capacities of the process centers as a parameter to the LP model. Needed for the production constraints above."""
        self.lp_model.capacities = {}
        for pc in self.process_centers:
            self.lp_model.capacities[pc.name] = pc.capacity

    @time_function
    def add_soft_minimum_capacities_as_parameter_to_lp(self):
        """Add the soft minimum capacity percentages of the process centers as a parameter to the LP model. Needed for the soft minimum capacity constraint."""
        self.lp_model.soft_minimum_capacities = {}
        for pc in self.process_centers:
            if pc.soft_minimum_capacity is not None:
                self.lp_model.soft_minimum_capacities[pc.name] = pc.soft_minimum_capacity

    @time_function
    def add_process_center_type_as_parameter_to_lp(self):
        """Add the type of the process centers as a parameter to the LP model. Needed for various constraints."""
        self.lp_model.process_center_type = {}
        for pc in self.process_centers:
            self.lp_model.process_center_type[pc.name] = pc.process.type.value

    # ------------------------------------------------------------------
    # TRQ gateway injection helpers
    # ------------------------------------------------------------------

    def _inject_trq_gateway_arcs(self) -> None:
        """Extend legal_allocations with gateway arcs and remove covered direct arcs.

        Called inside build_lp_model() after set_legal_allocations() and before
        add_allocation_variables_to_lp().  Modifies self.legal_allocations in-place.
        """
        if not self.trq_gateway_nodes:
            return

        from steelo.domain.trade_modelling.trq_gateway import trq_steel_type_applies_to_plant

        logger_local = logging.getLogger(f"{__name__}._inject_trq_gateway_arcs")

        # Build fast lookups from existing process centers
        pc_by_name: dict[str, ProcessCenter] = {pc.name: pc for pc in self.process_centers}
        prod_pcs_by_iso3: dict[str, list[ProcessCenter]] = {}
        demand_pcs_by_iso3: dict[str, list[ProcessCenter]] = {}
        for pc in self.process_centers:
            iso3 = pc.location.iso3 if pc.location else None
            if iso3 is None or iso3 == "__GWY__":
                continue
            if pc.process.type == ProcessType.PRODUCTION:
                prod_pcs_by_iso3.setdefault(iso3, []).append(pc)
            elif pc.process.type == ProcessType.DEMAND:
                demand_pcs_by_iso3.setdefault(iso3, []).append(pc)

        # Log which ISO3 codes the TRQ to_iso3s expect vs. what demand PCs exist
        all_trq_to_iso3s: set[str] = set()
        for gw in self.trq_gateway_nodes:
            all_trq_to_iso3s.update(gw.to_iso3s)
        demand_dc_iso3s = set(demand_pcs_by_iso3.keys())
        trq_to_without_dc = all_trq_to_iso3s - demand_dc_iso3s
        if trq_to_without_dc:
            logger_local.warning(
                f"[TRQ] {len(trq_to_without_dc)} TRQ to_iso3s have no demand PC "
                f"(pre-check): {sorted(trq_to_without_dc)}"
            )
        logger_local.info(
            f"[TRQ] TRQ to_iso3s: {sorted(all_trq_to_iso3s)}; demand PCs available for: {sorted(demand_dc_iso3s)}"
        )

        # Remove direct plant → DC arcs for TRQ-covered routes. Coverage is steel-type aware:
        # an arc is only removed if at least one covering scope applies to that specific plant
        # (e.g. a conventional-steel TRQ does not capture a green-steel-eligible plant, which
        # stays fully exempt and keeps its direct arc).
        filtered: list[tuple[ProcessCenter, ProcessCenter, Commodity]] = []
        removed = 0
        for from_pc, to_pc, commodity in self.legal_allocations:
            key = (from_pc.location.iso3, to_pc.location.iso3, commodity.name)
            covering_types = self.trq_covered_routes.get(key)
            if covering_types and any(
                trq_steel_type_applies_to_plant(st, from_pc.green_steel_eligible) for st in covering_types
            ):
                removed += 1
                continue
            filtered.append((from_pc, to_pc, commodity))
        self.legal_allocations = filtered
        logger_local.info(f"Removed {removed} direct plant→DC arcs covered by TRQ gateways")

        # Add gateway arcs
        added = 0
        dc_arcs_by_iso3: dict[str, int] = {}  # diagnostic: gateway→DC arc count per import country
        missing_dc_iso3s: set[str] = set()  # to_iso3s with no demand PC
        # Diagnostic + guard: only plants that actually PRODUCE the gateway's commodity may
        # supply it. set_legal_allocations() enforces `commodity in from_pc.process.products`
        # for every direct plant→DC arc; without the same check here a plant producing only
        # intermediates (e.g. BF hot metal, DRI) gets wired to a "steel" gateway and, after
        # collapse_gateway_arcs(), surfaces as a "steel" flow whose source_tech is BF/DRI.
        # We skip those arcs and log how many were dropped so the suppression is auditable.
        commodity_mismatches: dict[tuple[str, str], int] = {}  # (gateway_commodity, plant_product_set) → count
        for gw in self.trq_gateway_nodes:
            gw_pc = pc_by_name.get(gw.node_id)
            if gw_pc is None:
                logger_local.warning(f"Gateway process center {gw.node_id} not found; skipping")
                continue
            commodity = Commodity(gw.commodity)
            # Plant → gateway
            for from_iso3 in gw.from_iso3s:
                for plant_pc in prod_pcs_by_iso3.get(from_iso3, []):
                    # Steel-type scope: skip plants the TRQ does not apply to (they stay exempt,
                    # served by their direct plant→DC arc). Checked before the commodity-mismatch
                    # diagnostic so non-subject plants are not flagged as mismatches.
                    if not trq_steel_type_applies_to_plant(gw.steel_type, plant_pc.green_steel_eligible):
                        continue
                    if commodity not in plant_pc.process.products:
                        product_names = ",".join(sorted(p.name for p in plant_pc.process.products)) or "<none>"
                        commodity_mismatches[(commodity.name, product_names)] = (
                            commodity_mismatches.get((commodity.name, product_names), 0) + 1
                        )
                        logger_local.debug(
                            f"[TRQ] Skipping plant '{plant_pc.name}' ({from_iso3}) → gateway "
                            f"'{gw.node_id}': process produces [{product_names}], not "
                            f"'{commodity.name}'. Would otherwise mislabel a '{commodity.name}' flow."
                        )
                        continue
                    self.legal_allocations.append((plant_pc, gw_pc, commodity))
                    added += 1
            # Gateway → demand center
            for to_iso3 in gw.to_iso3s:
                dcs = demand_pcs_by_iso3.get(to_iso3, [])
                if dcs:
                    for dc_pc in dcs:
                        self.legal_allocations.append((gw_pc, dc_pc, commodity))
                        added += 1
                        dc_arcs_by_iso3[to_iso3] = dc_arcs_by_iso3.get(to_iso3, 0) + 1
                else:
                    missing_dc_iso3s.add(to_iso3)

        logger_local.info(f"Injected {added} TRQ gateway arcs into legal_allocations")
        if commodity_mismatches:
            total_mismatched = sum(commodity_mismatches.values())
            logger_local.warning(
                f"[TRQ] Skipped {total_mismatched} plant→gateway arc(s) where the plant does NOT "
                f"produce the gateway commodity. Creating them would report the gateway commodity "
                f"with a source_tech from the plant's real furnace group (e.g. 'steel' flow with "
                f"BF/DRI source_tech). Breakdown (gateway_commodity ← plant_products: count): "
                + "; ".join(
                    f"{gw_comm} ← [{prods}]: {n}" for (gw_comm, prods), n in sorted(commodity_mismatches.items())
                )
            )
        if missing_dc_iso3s:
            logger_local.warning(
                f"[TRQ] {len(missing_dc_iso3s)} TRQ to_iso3s had no demand process center "
                f"(gateway→DC arcs NOT created): {sorted(missing_dc_iso3s)}"
            )
        if dc_arcs_by_iso3:
            logger_local.info(
                f"[TRQ] Gateway→DC arc counts by import country "
                f"({sum(dc_arcs_by_iso3.values())} total): "
                + ", ".join(f"{iso3}={n}" for iso3, n in sorted(dc_arcs_by_iso3.items()))
            )

    def _override_gateway_arc_costs(self) -> None:
        """Replace allocation_costs for all gateway arcs with pre-computed values.

        Called inside build_lp_model() after add_allocation_costs_as_parameters_to_lp().
        Standard cost computation doesn't know about gateway semantics, so we overwrite.

        For plant→tier-0 (duty-free) arcs, a small ordering nudge
        (1e-3 × (production_cost + BOM energy cost)) is added to lp_model.allocation_costs so
        the LP prefers the cheapest-to-produce plants (lowest carbon + feedstock energy) for the
        duty-free quota when capacity allows.

        For gateway→demand-center arcs, the destination's willingness-to-pay credit is added
        (matching add_allocation_costs_as_parameters_to_lp's `- willingness_to_pay_value` term
        on direct arcs) so gateway routes are cost-comparable to direct routes to the same
        destination — otherwise gateway arcs are structurally penalized by the full WTP value
        relative to any surviving direct route, regardless of tariff/transport savings.

        gateway_arc_costs itself is left untouched so that collapse_gateway_arcs() and PAM
        always see the real tariff and transport costs.
        """
        if not self.gateway_arc_costs:
            return
        tier0_ids = {gw.node_id for gw in self.trq_gateway_nodes if gw.tier_index == 0}
        gateway_ids = {gw.node_id for gw in self.trq_gateway_nodes}
        pc_by_name = {pc.name: pc for pc in self.process_centers}
        # Per-plant BOM energy cost: bom_energy_costs is keyed by (plant_name, commodity); sum a
        # plant's entries to a single scalar comparable to production_cost (carbon).
        bom_cost_by_plant: dict[str, float] = {}
        for (pc_name, _comm), energy_cost in self.lp_model.bom_energy_costs.items():
            bom_cost_by_plant[pc_name] = bom_cost_by_plant.get(pc_name, 0.0) + energy_cost
        overridden = 0
        for key, cost in self.gateway_arc_costs.items():
            if key in self.lp_model.allocation_costs:
                from_name, to_name, commodity = key
                adjustment = 0.0
                if to_name in tier0_ids:
                    plant_pc = pc_by_name.get(from_name)
                    if plant_pc is not None:
                        production_economics = plant_pc.production_cost + bom_cost_by_plant.get(from_name, 0.0)
                        # Negative nudge: incentivize cheaper plants by making tier_0 routes slightly cheaper
                        # This reverses the original nudge direction and makes gateways more attractive
                        adjustment = -1e-3 * production_economics
                elif from_name in gateway_ids:
                    # Gateway → demand-center leg: apply the same WTP credit a direct arc to this
                    # destination would get.
                    to_pc = pc_by_name.get(to_name)
                    if to_pc is not None and to_pc.location is not None:
                        wtp_key = (to_pc.location.iso3, commodity)
                        adjustment = -self.lp_model.willingness_to_pay.get(wtp_key, 0)
                self.lp_model.allocation_costs[key] = cost + adjustment
                overridden += 1
        logging.getLogger(f"{__name__}._override_gateway_arc_costs").info(
            f"Overrode costs for {overridden} gateway arcs"
        )

    def _add_gateway_flow_conservation_constraints(self) -> None:
        """Enforce flow conservation at every gateway node: inflow == outflow.

        Without this constraint, the LP could route steel into a gateway
        without distributing it onward, or supply demand centres from a gateway
        that received nothing.  Called inside build_lp_model() after
        add_production_constraints_to_lp().
        """
        if not self.trq_gateway_nodes:
            return

        gateway_names = {gw.node_id for gw in self.trq_gateway_nodes}
        inbound_arcs = self.lp_model.inbound_arcs
        outbound_arcs = self.lp_model.outbound_arcs

        logger_local = logging.getLogger(f"{__name__}._add_gateway_flow_conservation_constraints")

        # Warn about gateways with no inbound arcs — they would be unconstrained sources
        # unless we explicitly force their outbound to zero.
        for gw_name in gateway_names:
            if not inbound_arcs.get(gw_name) and outbound_arcs.get(gw_name):
                logger_local.warning(
                    f"[TRQ] Gateway {gw_name} has no inbound arcs (no active plants from its "
                    f"from_iso3s). Forcing all outbound arcs to 0 to prevent phantom supply."
                )

        def gateway_conservation_rule(model, gw_name):
            in_arcs = inbound_arcs.get(gw_name, [])
            out_arcs = outbound_arcs.get(gw_name, [])
            if not out_arcs:
                # No outbound arcs at all — nothing to constrain.
                return pyo.Constraint.Skip
            if not in_arcs:
                # Gateway exists but has no supplying plants: force all outbound to zero
                # to prevent it from acting as a phantom (unconstrained) supply source.
                return pyo.quicksum(model.allocation_variables[arc] for arc in out_arcs) == 0
            return pyo.quicksum(model.allocation_variables[arc] for arc in in_arcs) == pyo.quicksum(
                model.allocation_variables[arc] for arc in out_arcs
            )

        self.lp_model.gateway_flow_conservation = pyo.Constraint(list(gateway_names), rule=gateway_conservation_rule)
        logger_local.info(f"Added flow-conservation constraints for {len(gateway_names)} gateway nodes")

    def build_lp_model(
        self,
        willingness_to_pay_list=None,
        carbon_border_mechanisms=None,
        country_mappings=None,
        year=None,
        destination_prices=None,
        carbon_border_export_rebates=False,
    ):
        """Build the complete Pyomo LP model with all variables, parameters, and constraints.

        This orchestrates the construction of the optimization problem by calling all the
        component-building methods in the correct order. Must be called after adding all
        process centers, processes, commodities, and connectors to the model.

        Args:
            willingness_to_pay_list: List of WillingnessToPay objects (optional, defaults to empty list)
            carbon_border_mechanisms: List of CarbonBorderMechanism objects (optional, defaults to None)
            country_mappings: Dictionary mapping ISO3 codes to CountryMapping objects (optional, defaults to None)
            year: Current simulation year for mechanism activation check (optional, defaults to None)
            destination_prices: ISO3 -> carbon price each border is priced at (optional, defaults to None)
            carbon_border_export_rebates: Also rebate exports leaving a carbon-border region (defaults to False)

        Steps:
            1. Determine legal allocations (valid flows based on process connectors)
            2. Add decision variables (allocation quantities, slack variables)
            3. Add parameters (capacities, costs, ratios, etc.)
            4. Add constraints (capacity, demand, BOM, ratios, tariffs, etc.)
            5. Apply carbon border mechanisms to costs (if provided) — BEFORE objective
            6. Add objective function (minimize total cost)

        After calling this method, the model is ready to solve with solve_lp_model().
        """
        if willingness_to_pay_list is None:
            willingness_to_pay_list = []
        self.set_legal_allocations()
        self._inject_trq_gateway_arcs()  # removes covered direct arcs, adds gateway arcs
        # Add variables:
        self.add_allocation_variables_to_lp()

        self.add_demand_slack_variables_to_lp()
        self.add_minimum_capacity_slack_variables_to_lp()
        # Add parameters:
        self.add_bom_parameters_as_parameters_to_lp()
        self.add_willingness_to_pay_as_parameters_to_lp(willingness_to_pay_list)
        self.add_primary_outputs_of_feedstock_as_parameter_to_lp()
        self.add_allocation_maps_to_parameters()
        self.add_allocation_keys_subject_to_sf_constraints_as_parameters_to_lp()
        # self.add_bool_if_process_center_has_incoming_allocations_for_bom_to_params()
        # self.add_bool_if_process_has_incoming_connections()
        self.add_capacities_as_parameter_to_lp()
        self.add_soft_minimum_capacities_as_parameter_to_lp()
        self.add_product_of_process_center_as_parameter_to_lp()
        self.add_check_if_commodity_is_producable_as_parameter_to_lp()
        self.add_dependent_commodities_as_parameters_to_lp()
        self.add_tariff_quotas_and_tax_as_parameters()
        self.add_bom_energy_costs_as_parameter_to_lp()
        self.add_allocation_costs_as_parameters_to_lp()
        self._override_gateway_arc_costs()  # replace standard costs with TRQ-aware costs
        self.add_process_center_type_as_parameter_to_lp()
        # Add constraints:
        if self.aggregated_commodity_constraints is not None:
            self.add_aggregate_commodity_constraint_parameters()
            self.add_aggregate_commodity_constraints_to_lp()
        self.add_production_constraints_to_lp()
        self._add_gateway_flow_conservation_constraints()  # inflow == outflow at gateways
        self.add_demand_constraint_to_lp()
        self.add_bom_inflow_constraints_to_lp()
        self.add_minimum_and_maximum_ratio_constraints_to_lp()
        self.add_trade_quota_constraints_to_lp()
        self.add_soft_minimum_capacity_constraints_to_lp()
        self.add_secondary_feedstock_constraints_to_lp()
        self.add_dependent_commodities_consistency_constraints_to_lp()
        # Apply carbon border mechanisms BEFORE building objective (so adjustments are included in optimization)
        if carbon_border_mechanisms and country_mappings and year is not None:
            from steelo.domain.trade_modelling.set_up_steel_trade_lp import (
                adapt_allocation_costs_for_carbon_border_mechanisms,
            )

            adapt_allocation_costs_for_carbon_border_mechanisms(
                trade_lp=self,
                carbon_border_mechanisms=carbon_border_mechanisms,
                country_mappings=country_mappings,
                year=year,
                destination_prices=destination_prices if destination_prices is not None else {},
                export_rebates=carbon_border_export_rebates,
            )
        # Add objective function:
        self.add_objective_function_to_lp()

    def _solver_supports_warm_start(self) -> bool:
        """Whether the current solver_options select an algorithm that can be warm-started
        from a previous solution's basis. Simplex-family methods can; interior-point/barrier
        methods (HiGHS "ipm"/"hipo", Gurobi Method=2) start from a fresh interior point each
        time and ignore warm starts."""
        if self.solver == "highs":
            return self.solver_options.get("solver", "hipo") == "simplex"
        if self.solver == "gurobi":
            return self.solver_options.get("Method", 2) in (0, 1)  # 0=primal simplex, 1=dual simplex
        return False

    def solve_lp_model(self):
        """Solve the LP optimization problem using the configured solver (HiGHS or Gurobi).

        Solves the built LP model using configurable solver options with warm-start support.
        Returns solver results including termination condition and solution status.

        Returns:
            Pyomo solver result object with attributes:
                - solver.status: Solver status (ok, warning, error, etc.)
                - solver.termination_condition: Why solver stopped (optimal, infeasible, etc.)

        Notes:
            - Solver backend selected by self.solver ("highs" or "gurobi", set at construction)
            - Uses solver_options for configuration (HiGHS default: HiPO interior point with crossover;
              Gurobi default: barrier); option names are solver-specific, see _default_solver_options()
            - HiGHS only: a non-optimal primary solve is retried cold with each of fallback_solvers in turn,
              under the looser fallback_solver_options tolerances
            - Supports warm-starting from previous_solution (simplex-family methods only)
            - Random seed from SimulationConfig.random_seed for reproducibility
            - Does not automatically load solution (call extract_solution() after)
            - Logs detailed diagnostics if model is infeasible
        """
        logger = logging.getLogger(f"{__name__}.solve_lp_model")

        # Warm-start from previous year's solution if available (OPT-2)
        # NOTE: only simplex-family methods support warm starts -- see _solver_supports_warm_start().
        warm_start_enabled = False
        n_vars = self.lp_model.nvariables()

        if hasattr(self, "previous_solution") and self.previous_solution is not None:
            if self._solver_supports_warm_start():
                warm_start_count = 0
                for (from_pc, to_pc, comm), value in self.previous_solution.items():
                    # Only set values for variables that exist in this year's model
                    if (from_pc, to_pc, comm) in self.lp_model.allocation_variables:
                        self.lp_model.allocation_variables[(from_pc, to_pc, comm)].set_value(value)
                        warm_start_count += 1
                if warm_start_count > 0:
                    warm_start_enabled = True
                    logger.info(
                        f"operation=warm_start variables_initialized={warm_start_count} "
                        f"coverage={(warm_start_count / n_vars) * 100:.1f}%"
                    )
            else:
                logger.info(
                    f"operation=warm_start status=skipped reason='{self.solver} configuration "
                    "does not support warm starts'"
                )

        primary_algorithm = self.solver_options.get("solver", "hipo") if self.solver == "highs" else self.solver
        solver, result = self._run_solver(primary_algorithm, warm_start_enabled, logger)

        if result.solver.termination_condition != pyo.TerminationCondition.optimal:
            self._log_solver_failure(solver, result.solver.termination_condition, logger, dump_lp=True)
            # The retry chain and its relaxed tolerances are HiGHS options; Gurobi gets a single solve.
            # A fresh instance per retry so HiGHS cannot warm-start from the failed iterate.
            for fallback in self.fallback_solvers if self.solver == "highs" else []:
                if fallback == primary_algorithm:
                    continue
                logger.warning(f"operation=trade_optimization status=retry solver={fallback} after={primary_algorithm}")
                del solver
                gc.collect()
                solver, result = self._run_solver(fallback, False, logger, relaxed_tolerances=True)
                if result.solver.termination_condition == pyo.TerminationCondition.optimal:
                    break
                self._log_solver_failure(solver, result.solver.termination_condition, logger, dump_lp=False)

        self.solution_status = result.solver.status

        # Check if solution was found
        if result.solver.termination_condition == pyo.TerminationCondition.infeasible:
            logger.error("\n=== LP SOLVER DIAGNOSTICS ===")
            logger.error(f"Termination condition: {result.solver.termination_condition}")
            logger.error(f"Solver status: {result.solver.status}")
            logger.error("\nModel statistics:")
            logger.error(f"- Variables: {self.lp_model.nvariables()}")
            logger.error(f"- Constraints: {self.lp_model.nconstraints()}")
            logger.error(f"- Process centers: {len(self.process_centers)}")

            # Check for dependent commodities constraints
            if hasattr(self.lp_model, "dependent_commodities_constraints"):
                dep_constraints = len(self.lp_model.dependent_commodities_constraints)
                logger.error(f"- Dependent commodity constraints: {dep_constraints}")
                if dep_constraints > 0:
                    logger.error("  WARNING: Dependent commodities constraints are active!")
                    logger.error("  Check if all dependent commodities have suppliers defined")

            logger.error("\nThe model is infeasible - no solution exists that satisfies all constraints.")
            logger.error("Possible causes:")
            logger.error("  1. Demand exceeds available supply chain capacity")
            logger.error("  2. Missing process connectors prevent required flows")
            logger.error("  3. Dependent commodities (e.g., limestone) have no suppliers")
            logger.error("  4. Trade quotas/tariffs block necessary routes")
        elif result.solver.termination_condition == pyo.TerminationCondition.optimal:
            # Load the solution if optimal
            self.lp_model.solutions.load_from(result)

            # Report objective function value (total cost)
            obj_value = pyo.value(self.lp_model.objective)
            logger.info(f"LP Solution: Objective function (total cost) = ${obj_value:,.2f}")

            # Calculate and report unfulfilled demand percentage
            total_demand = 0
            total_unfulfilled = 0
            for dc in self.process_centers:
                if dc.process.type == ProcessType.DEMAND and dc.capacity is not None:
                    demand = dc.capacity
                    slack = pyo.value(self.lp_model.demand_slack_variable[dc.name])
                    total_demand += demand
                    total_unfulfilled += slack

            if total_demand > 0:
                unfulfilled_pct = (total_unfulfilled / total_demand) * 100
                logger.info(
                    f"LP Solution: {unfulfilled_pct:.2f}% of demand remains unfulfilled ({total_unfulfilled:,.0f} / {total_demand:,.0f} tons)"
                )
            else:
                logger.info("LP Solution: No demand centers found")

        return result

    def _run_solver(
        self, solver_name: str, warm_start: bool, logger: logging.Logger, relaxed_tolerances: bool = False
    ) -> tuple[Any, Any]:
        """Solve the built LP with a fresh solver instance of the configured backend.

        Args:
            solver_name: HiGHS `solver` option value (hipo, ipx or simplex); only a label for Gurobi,
                whose algorithm comes from solver_options["Method"]
            warm_start: Pass the variable values already set on the model as a starting basis (simplex only)
            logger: Logger for the timing line
            relaxed_tolerances: Apply fallback_solver_options on top of solver_options (fallback retries only)

        Returns:
            Tuple of (appsi solver instance, Pyomo result object)
        """
        start_time = time.time()
        solver = pyo.SolverFactory(_SOLVER_FACTORY_NAMES[self.solver])
        solver.options[_SOLVER_SEED_OPTION_NAMES[self.solver]] = self.random_seed
        solver.options.update(self.solver_options)
        if self.solver == "highs":
            solver.options["solver"] = solver_name
            if relaxed_tolerances:
                solver.options.update(self.fallback_solver_options)
                logger.warning(
                    f"operation=trade_optimization solver={solver_name} "
                    f"relaxed_tolerances={self.fallback_solver_options}"
                )
        solver.config.load_solution = False  # Don't try to load infeasible solution
        # The solver's log reaches the run log via the pyomo appsi logger; tee=True also mirrors it to stdout.
        highs_log = os.environ.get("STEELO_HIGHS_LOG", "").lower() in {"1", "true", "yes"}
        result = solver.solve(self.lp_model, load_solutions=False, warmstart=warm_start, tee=highs_log)
        logger.info(f"operation=trade_optimization duration_s={time.time() - start_time:.3f} solver={solver_name}")
        return solver, result

    def _log_solver_failure(self, solver, termination_condition, logger: logging.Logger, dump_lp: bool) -> None:
        """Log the solver's own account of a non-optimal solve and optionally dump the LP for offline reproduction.

        Args:
            solver: The appsi_highs or appsi_gurobi solver instance that just ran
            termination_condition: Pyomo termination condition of the failed solve
            logger: Logger to write the diagnostics to
            dump_lp: Write the LP to failure_dump_path (the LP is identical across retries, so once is enough)

        Notes:
            - Pyomo folds HiGHS's load/model/presolve/solve/postsolve errors into a single
              TerminationCondition.error; the raw HiGHS status and iteration counts are the
              only way to tell a HiPO divergence from a crossover or postsolve failure.
            - The MPS file (written only when failure_dump_path is set) lets the exact failing
              LP be re-solved with highspy under different options without re-running the simulation.
        """
        if self.solver == "gurobi":
            gurobi_model = solver._solver_model  # appsi keeps the gurobipy.Model handle here
            logger.error(
                f"operation=trade_optimization termination={termination_condition} "
                f"gurobi_status={gurobi_model.Status} iterations={gurobi_model.IterCount} "
                f"barrier_iterations={gurobi_model.BarIterCount}"
            )
            if dump_lp and self.failure_dump_path is not None:
                self.failure_dump_path.parent.mkdir(parents=True, exist_ok=True)
                gurobi_model.write(str(self.failure_dump_path))
                logger.error(f"Failed LP written to {self.failure_dump_path} for offline reproduction")
            return
        highs = solver._solver_model  # appsi keeps the highspy.Highs handle here
        info = highs.getInfo()
        logger.error(
            f"operation=trade_optimization termination={termination_condition} "
            f"highs_status='{highs.modelStatusToString(highs.getModelStatus())}' "
            f"ipm_iterations={info.ipm_iteration_count} crossover_iterations={info.crossover_iteration_count} "
            f"simplex_iterations={info.simplex_iteration_count} "
            f"primal_status='{highs.solutionStatusToString(info.primal_solution_status)}' "
            f"dual_status='{highs.solutionStatusToString(info.dual_solution_status)}'"
        )
        if dump_lp and self.failure_dump_path is not None:
            self.failure_dump_path.parent.mkdir(parents=True, exist_ok=True)
            highs.writeModel(str(self.failure_dump_path))
            logger.error(f"Failed LP written to {self.failure_dump_path} for offline reproduction")

    def extract_solution(self):
        """Extract optimal allocation values from solved LP model.

        Reads the Pyomo variable values from the solved model and populates the
        allocations attribute with Allocations object containing flows and costs.
        Also sets optimal_production on each ProcessCenter.

        Raises:
            ValueError: If solver status is not 'ok' (no optimal solution)

        Notes:
            - Only extracts allocations >= lp_epsilon (filters negligible flows)
            - Creates Allocations object mapping (from, to, commodity) → volume and cost
            - Sets optimal_production attribute on production process centers
            - Must be called after solve_lp_model() with optimal solution
        """
        if self.solution_status != pyo.SolverStatus.ok:
            raise ValueError("No optimal solution found.")

        allocations = {}
        allocation_costs = {}
        carbon_border_charges = {}
        for (from_pc_name, to_pc_name, commodity_name), var in self.lp_model.allocation_variables.items():
            volume = pyo.value(var)
            if volume >= self.lp_epsilon:
                from_pc = next(pc for pc in self.process_centers if pc.name == from_pc_name)
                to_pc = next(pc for pc in self.process_centers if pc.name == to_pc_name)
                comm = next(comm for comm in self.commodities if comm.name == commodity_name)
                allocations[(from_pc, to_pc, comm)] = volume
                allocation_costs[(from_pc, to_pc, comm)] = self.lp_model.allocation_costs[
                    from_pc_name, to_pc_name, commodity_name
                ]
                name_key = (from_pc_name, to_pc_name, commodity_name)
                if name_key in self.lp_model.carbon_border_charge:
                    carbon_border_charges[(from_pc, to_pc, comm)] = self.lp_model.carbon_border_charge[name_key]

        self.allocations = Allocations(
            allocations=allocations,
            allocation_costs=allocation_costs,
            tariff_taxes=dict(self.tariff_taxes_by_iso3) if self.tariff_taxes_by_iso3 else None,
            carbon_border_charges=carbon_border_charges or None,
        )
        # self.allocations.validate_allocations()

    def get_solution_for_warm_start(self) -> dict[tuple[str, str, str], float]:
        """Extract current solution values in a format suitable for warm-starting next year's LP.

        Returns dict mapping (from_pc_name, to_pc_name, commodity_name) to allocation volumes.
        Only stores non-zero allocations to minimize memory usage.

        Returns:
            Dictionary with allocation variable values for warm-starting future solves
        """
        solution = {}
        for (from_pc, to_pc, comm), var in self.lp_model.allocation_variables.items():
            value = pyo.value(var)
            if value >= self.lp_epsilon:
                solution[(from_pc, to_pc, comm)] = value
        return solution
