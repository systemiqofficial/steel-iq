from dataclasses import MISSING, dataclass, field, InitVar, fields, asdict
from pathlib import Path
from typing import Optional, Callable, Any, TYPE_CHECKING
import logging
import json
from collections import Counter
from datetime import datetime
import tempfile
import shutil
import time
import psutil

try:
    import resource
except ImportError:  # pragma: no cover - Windows compatibility
    resource = None  # type: ignore[assignment]
import sys

from steelo.simulation_types import TechSettingsMap, get_default_technology_settings
from steelo.utilities import energy_trace
from steelo.utilities.memory_profiling import MemoryTracker

from .capacity_policy.config import CapacityPolicyConfig
from .domain import Year, Plant, PlantGroup
from .domain.models import update_hot_metal_access
from .domain.constants import CONSTRUCTION_TIME_DEFAULT, RANDOM_SEED_DEFAULT
from .service_layer.message_bus import MessageBus
from .economic_models import EconomicModel, PlantAgentsModel, AllocationModel, GeospatialModel
from .domain.events import IterationOver
from .domain.datacollector import DataCollector
from .adapters.dataprocessing.postprocessing.post_process_datacollection import (
    extract_and_process_stored_dataCollection,
)
from .adapters.dataprocessing.postprocessing.generate_post_run_plots import generate_post_run_cap_prod_plots
from .viewer.extract import write_viewer_files
from .logging_config import LoggingConfig
from steelo.domain.constants import T_TO_KT, MT_TO_T, INITIAL_SCRAP_PRODUCTION_COST
from steelo.domain.calculate_costs import (
    collect_subsidies_for_geo,
    filter_subsidies_for_year,
    get_subsidised_energy_costs,
)
from .furnace_breakdown_logging_minimal import FurnaceBreakdownLogger
from .capacity_policy.handlers import flush_capacity_policy_outputs, record_motion_on_pipeline_group_operating
from .motions import flush_global_motions

if TYPE_CHECKING:
    from .adapters.repositories import Repository

# Initialize base logging configuration at module import
LoggingConfig.configure_base_loggers()

logger = logging.getLogger(__name__)


_MEMORY_BASELINE_RSS: float | None = None
_MEMORY_PEAK_RSS: float = 0.0


def _reset_memory_tracking() -> None:
    """Clear memory tracking globals so each simulation run starts fresh."""
    global _MEMORY_BASELINE_RSS, _MEMORY_PEAK_RSS
    _MEMORY_BASELINE_RSS = None
    _MEMORY_PEAK_RSS = 0.0


def _log_memory_usage(operation: str, **metadata: object) -> None:
    """Log detailed process memory metrics for the current worker."""

    def _safe_mb(value: float | None) -> float | None:
        if value is None:
            return None
        return value / (1024 * 1024)

    process = psutil.Process()

    # Collect memory metrics for the current process
    rss_bytes: float
    uss_bytes: float | None = None
    swap_bytes: float | None = None
    try:
        full_info = process.memory_full_info()
        rss_bytes = float(full_info.rss)
        uss_bytes = float(getattr(full_info, "uss", 0.0)) or None
        swap_bytes = float(getattr(full_info, "swap", 0.0)) or None
    except (psutil.AccessDenied, psutil.Error):
        mem_info = process.memory_info()
        rss_bytes = float(mem_info.rss)

    # Include memory used by child processes (e.g., solver workers)
    # Track baseline and peak usage for this process lifetime
    global _MEMORY_BASELINE_RSS, _MEMORY_PEAK_RSS
    if _MEMORY_BASELINE_RSS is None:
        _MEMORY_BASELINE_RSS = rss_bytes
    if rss_bytes > _MEMORY_PEAK_RSS:
        _MEMORY_PEAK_RSS = rss_bytes

    delta_from_start_bytes = rss_bytes - (_MEMORY_BASELINE_RSS or rss_bytes)

    # System-wide context
    virtual_memory = psutil.virtual_memory()
    system_total_mb = _safe_mb(float(virtual_memory.total))
    system_used_pct = virtual_memory.percent

    # High-water mark using resource module (platform dependent units)
    peak_rss_mb: float | None = None
    try:
        if resource is not None:
            ru = resource.getrusage(resource.RUSAGE_SELF)
            peak_raw = float(ru.ru_maxrss)
            if sys.platform == "darwin":  # ru_maxrss already bytes on macOS
                peak_rss_mb = peak_raw / (1024 * 1024)
            else:  # Linux returns kilobytes
                peak_rss_mb = peak_raw / 1024.0
    except Exception:
        peak_rss_mb = None

    parts = [f"operation={operation}"]
    for key in sorted(metadata):
        value = metadata[key]
        parts.append(f"{key}={value}")

    parts.extend(
        [
            f"rss_mb={_safe_mb(rss_bytes):.1f}",
            f"delta_from_start_mb={_safe_mb(delta_from_start_bytes):.1f}",
            f"peak_rss_mb={_safe_mb(_MEMORY_PEAK_RSS):.1f}",
            f"system_used_pct={system_used_pct:.1f}",
        ]
    )

    if system_total_mb is not None:
        parts.append(f"system_total_mb={system_total_mb:.0f}")
    if uss_bytes is not None:
        parts.append(f"uss_mb={_safe_mb(uss_bytes):.1f}")
    if swap_bytes is not None:
        parts.append(f"swap_mb={_safe_mb(swap_bytes):.1f}")
    if peak_rss_mb is not None:
        parts.append(f"ru_maxrss_mb={peak_rss_mb:.1f}")

    logger.info(" ".join(parts))


class Simulation:
    """
    A class to run a simulation using an economic model. The simulation
    uses a MessageBus to handle events and commands and uses the strategy
    pattern to run the economic model.
    """

    def __init__(self, *, bus: MessageBus, economic_model: EconomicModel) -> None:
        self.bus = bus
        self.economic_model = economic_model

    def run_simulation(self) -> None:
        # Use the LoggingConfig context manager with the model's class name
        model_name = self.economic_model.__class__.__name__
        with LoggingConfig.simulation_logging(model_name):
            self.economic_model.run(self.bus)


@dataclass
class GeoConfig:
    """
    Configuration for geospatial calculations and new plant candidate location selection.
    All geospatial parameters bundled together with sensible defaults.
    """

    # === Power and Hydrogen ===
    included_power_mix: str = "85% baseload + 15% grid"  # Options: "85% baseload + 15% grid", "90% baseload + 10% grid", "95% baseload + 5% grid", "Not included", "Grid only"
    hydrogen_ceiling_percentile: float = 100.0  # Percentile of a region's LCOH capping its hydrogen price; 100 = no cap
    hydrogen_lcoe_percentile: float = 50.0  # Percentile of an area's LCOE cells in existing plants' hydrogen price
    intraregional_trade_allowed: bool = False  # Whether linked regions (e.g., Africa and Western Europe) trade hydrogen
    long_dist_pipeline_transport_cost: float = 1.0  # USD/kgH2
    # Which regions trade with which ones? (to[from])
    intraregional_trade_matrix: dict[str, Optional[list[str]]] = field(
        default_factory=lambda: {
            "Africa": ["Western Europe"],
            "Australia": None,
            "Canada": ["United States of America"],
            "China": ["South Korea", "Former Soviet Union", "Other Developing Asia"],
            "Central and South America": None,
            "Eastern Europe": ["Western Europe", "Former Soviet Union", "Middle East"],
            "Former Soviet Union": [
                "China",
                "Eastern Europe",
                "Middle East",
                "Other Developing Asia",
                "South Korea",
                "Western Europe",
            ],
            "Rest of World": None,
            "India": ["Middle East"],
            "Japan": None,
            "Middle East": ["Eastern Europe", "Former Soviet Union", "India", "Other Developing Asia"],
            "Mexico": ["United States of America"],
            "Other Developing Asia": ["China", "Former Soviet Union", "Middle East"],
            "South Korea": ["China", "Former Soviet Union"],
            "United Kingdom": ["Western Europe"],
            "United States of America": ["Canada", "Mexico"],
            "Western Europe": ["Eastern Europe", "United Kingdom", "Africa", "Former Soviet Union"],
        }
    )

    # === Infrastructure and Transportation ===
    include_infrastructure_cost: bool = True  # Build new infrastructure to connect new plants
    include_transport_cost: bool = True  # Move iron ore and steel from supplier to demand
    # Commodity-specific transportation costs (USD/tonne/km)
    # Note: Scrap neglected for simplicity
    transportation_cost_per_km_per_ton: dict[str, float] = field(
        default_factory=lambda: {
            "iron_mine_to_plant": 0.013,  # iron ore and pellets
            "iron_to_steel_plant": 0.015,  # hot metal, pig iron, DRI, HBI
            "steel_to_demand": 0.019,  # liquid steel and steel products
        }
    )

    # === Feasibility and Land Cover ===
    # Feasibility mask parameters
    max_altitude: float = 1500.0  # meters
    max_slope: float = 2.0  # degrees
    max_latitude: float = 70.0  # degrees
    # Land Use Land Cover cost on -> building on a spot with forests is more expensive than on bare land
    include_lulc_cost: bool = True
    # Factor of CAPEX within [1,2]; the lower the more suitable for steel and iron production
    land_cover_factor: dict[str, float] = field(
        default_factory=lambda: {
            "Cropland": 1.1,
            "Cropland Herbaceous": 1.1,
            "Cropland Tree/Shrub": 2,
            "Mosaic Cropland": 1.1,
            "Mosaic Natural Vegetation": 1.2,
            "Tree Cover": 2,
            "Mosaic Tree and Shrubland": 1.5,
            "Mosaic Herbaceous": 1.1,
            "Shrubland": 1.2,
            "Grassland": 1.2,
            "Lichens and Mosses": 2,
            "Sparse Vegetation": 1,
            "Shrub Cover": 1.5,
            "Urban": 1.5,
            "Bare Areas": 1,
            "Water": 2,
            "Snow and Ice": 2,
        }
    )

    # === Outgoing cashflow estimate (to build a new plant at a certain location) ===
    pick_priority_sites_share: float = (
        0.05  # Fraction of global grid points selected as priority locations for business opportunities
    )
    iron_ore_steel_ratio: float = 1.6  # Amount of iron ore needed to produce 1 unit of steel
    share_iron_vs_steel: dict[str, dict[str, float]] = field(
        default_factory=lambda: {
            "iron": {
                "capex_share": 0.7,  # %
                "energy_consumption_per_t": 3.0,  # MWh/t
            },
            "steel": {
                "capex_share": 0.3,  # %
                "energy_consumption_per_t": 1.0,  # MWh/t
            },
        }
    )

    # === Technology scope ===
    # Technologies never considered for new greenfield plants; brownfield switching is unaffected
    excluded_greenfield_technologies: list[str] = field(default_factory=lambda: ["BOF"])

    # === Other ===
    random_seed: int = RANDOM_SEED_DEFAULT  # Seed for random number generation to ensure reproducibility


@dataclass
class SimulationConfig:
    """A pure, self-contained blueprint for a simulation run."""

    # === Core Parameters & Paths (NO DEFAULTS - must be explicitly provided) ===
    start_year: Year
    end_year: Year
    master_excel_path: Path
    output_dir: Path

    # Technology availability settings
    # Default to None for backward compatibility - will be auto-populated in __post_init__
    # After initialization, this will never be None
    technology_settings: Optional[TechSettingsMap] = None

    # === Trade Module Parameters ===
    # Solver configuration
    lp_epsilon: float = 1e-3  # LP solver epsilon
    # Trade LP solver backend: "highs" (default) or "gurobi". Gurobi needs your own license; use it
    # only as that license allows.
    optimization_solver: str = "highs"
    capacity_limit: float = 0.95
    soft_minimum_capacity_share: float = 0.6
    minimum_active_utilisation_rate: float = 0.01
    minimum_margin: float = 0.5
    hot_metal_radius: float = 5.0  # km - radius for allocation model
    # Products
    primary_products: list[str] = field(
        default_factory=lambda: [
            "steel",
            "iron",
            "dri_mid",
            "dri_high",
            "dri_low",
            "hbi_low",
            "hot_metal",
            "hbi_mid",
            "hbi_high",
            "pig_iron",
            "liquid_steel",
            "io_low",
            "io_mid",
            "io_high",
            "catalytic_sinter",
            "liquid_iron",
            "electrolytic_iron",
        ]
    )
    closely_allocated_products: list[str] = field(
        default_factory=lambda: [
            "dri_high",
            "dri_mid",
            "dri_low",
            "hot_metal",
            "liquid_iron",
        ]
    )
    distantly_allocated_products: list[str] = field(
        default_factory=lambda: ["hbi_high", "hbi_mid", "hbi_low", "pig_iron", "electrolytic_iron"]
    )

    # === Clustering Configuration ===
    enable_furnace_group_clustering: bool = True  # LP complexity reduction via clustering
    # Geographical scope for clustering FGs that consume/produce closely-allocated commodities.
    # Options: 'iso3' (country-level), 'plant_group' (corporate group), 'plant' (individual plant).
    # This determines the granularity of clustering while keeping cold/hot commodity substitution local.
    geographical_clustering_scope: str = "plant"

    # === Plant Agent Module Parameters ===
    probabilistic_agents: bool = True  # Probabilitstic (mimick human decision-making) vs deterministic approach
    plant_lifetime: int = 20  # Years

    # Statuses of furnace groups
    active_statuses: list[str] = field(
        default_factory=lambda: [
            "operating",
            "operating pre-retirement",
            "operating switching technology",
        ]
    )
    announced_statuses: list[str] = field(
        default_factory=lambda: ["announced", "construction", "construction switching technology"]
    )

    # Financial parameters
    equity_share: float = 0.2  # 20%
    global_risk_free_rate: float = 0.0209  # 2.09% risk-free rate

    # Multiplier on renovation cost used to seed initial plant balances
    opening_balance_multiplier: float = 1.0  # 1.0 = can afford one renovation per FG, 0.0 = disabled

    # Price increase when demand exceeds supply
    steel_price_buffer: float = 200.0  # USD/tonne - buffer above highest cost curve price when demand exceeds supply
    iron_price_buffer: float = 200.0  # USD/tonne - buffer above highest cost curve price when demand exceeds supply

    # Placeholder scrap production cost applied to every scrap supplier at bootstrap; the annual
    # repricing overwrites it from the second year onward and also uses it as the default when it
    # has no BOF cost data to price from
    initial_scrap_production_cost: float = INITIAL_SCRAP_PRODUCTION_COST  # USD/tonne

    # Fraction of total capacity that participates in market clearing; above this triggers shortage buffer
    # e.g. 0.95 truncates top 5% at price-extraction; 1.0 keeps the full curve
    steel_market_clearing_share: float = 0.95
    iron_market_clearing_share: float = 0.95

    # Iron price pegging configuration
    peg_iron_to_steel_price: bool = (
        False  # Whether to peg iron price to steel price (minimum of cost curve or % of steel)
    )
    iron_to_steel_price_ratio: float = 0.8  # Ratio of steel price for iron floor (80% default)

    # Capacity
    ## Furnace group capacity expansion size and initial capacity of new plants (in tonnes)
    expanded_capacity: float = 2.5 * MT_TO_T
    ## Capacity limits for switching and expanding existing furnace groups (in tonnes)
    capacity_limit_iron: float = 100 * MT_TO_T
    capacity_limit_steel: float = 100 * MT_TO_T
    ## Proportion of new capacity from new plants vs expansions of existing plants
    new_capacity_share_from_new_plants: float = 0.4  # 40% of new capacity comes from new plants, 60% from expansions

    # === Geospatial Module Parameters ===
    # Best locations for new plants
    geo_config: GeoConfig = field(default_factory=GeoConfig)

    # === China capacity-replacement policy ===
    # Dormant by default; data comes from the optional Capacity pool sheets
    capacity_policy: CapacityPolicyConfig = field(default_factory=CapacityPolicyConfig)
    # New plant opening
    consideration_time: int = (
        3  # Minimum number of years a considered business opportunity needs to be NPV-positive before being announced
    )
    construction_time: int = (
        CONSTRUCTION_TIME_DEFAULT  # Years it takes to construct a plant after it has been announced
    )
    # probability_of_construction, probability_of_announcement, calculate_npv_sites_share, and
    # geo_config.pick_priority_sites_share are all forced to deterministic values in
    # __post_init__ when probabilistic_agents is False.
    probability_of_construction: float = 0.9  # Probability of a plant being constructed after being announced
    probability_of_announcement: float = 0.7  # Probability of a plant being announced after being considered - given a history of positive NPVs of at least `consideration_time` years
    top_n_loctechs_as_business_op: int = 15  # Number of top location-technology combinations to consider as business
    # opportunities per product per year (e.g., 5 for steel and 5 for iron = 10 total)
    opportunity_pool_depth: int = 3  # Probabilistic draw eligibility: global top (depth * top_n) by NPV plus each
    # allowed technology's best `depth` sites, so no technology loses standing to a monoculture head
    calculate_npv_sites_share: float = 0.1  # Fraction of priority locations sampled each year for full NPV evaluation;
    # 0.1 is chosen purely to save computational time, not for model reasons
    co2_storage_reserved_discount_factor: float = (
        0.9  # Fraction of an announced CCS plant's CO2 need that counts toward the reserved storage bucket
    )

    # === Scenario and Policy Settings ===
    # Scenario names of the "Demand and scrap availability" sheet; the run reads their prepared files
    chosen_demand_scenario: str = "BAU"
    chosen_scrap_scenario: str = "BAU"
    chosen_grid_emissions_scenario: str = "Business As Usual"
    chosen_emissions_boundary_for_carbon_costs: str = "rs-inspired"
    use_iron_ore_premiums: bool = True
    green_steel_emissions_limit: float = 0.4  # in tCO2/tsteel
    # Use InitVar to accept but not store deprecated parameter for backward compatibility
    global_bf_ban: InitVar[bool] = None
    include_tariffs: bool = True  # Whether to include tariffs in trade modeling
    # Whether to steer the trade LP towards the master's historic trade flows (no effect without the sheet)
    include_historic_trade_flows: bool = True
    carbon_border_export_rebates: bool = (
        False  # Mirror the border charge as a rebate on exports leaving a priced region
    )
    plot_tm: bool = False  # Write the per-year trade maps under plots/TM
    plot_geo: bool = False  # Write the geospatial PNGs under plots/GEO

    # === Optional paths ===
    # Input data (for locating fixtures)
    data_dir: Optional[Path] = None  # If None, will use ./data as default
    # Outputs
    plots_dir: Optional[Path] = None  # If None, will be set to output_dir/plots
    geo_plots_dir: Optional[Path] = None  # If None, will be set to plots_dir/GEO
    pam_plots_dir: Optional[Path] = None  # If None, will be set to plots_dir/PAM
    tm_output_dir: Path | None = None  # Computed Trade Module attributes (set in __post_init__)
    policy_output_dir: Path | None = None  # If None, will be set to output_dir/data/policy
    # Geo Data Paths (for geospatial calculations) - only needed for specific geo calculations and provided by the
    # calling code when needed
    terrain_nc_path: Optional[Path] = None
    land_cover_tif_path: Optional[Path] = None
    rail_distance_nc_path: Optional[Path] = None
    countries_shapefile_dir: Optional[Path] = None
    disputed_areas_shapefile_dir: Optional[Path] = None
    landtype_percentage_nc_path: Optional[Path] = None
    feasibility_mask_path: Optional[Path] = None
    boa_run_dir: Optional[Path] = None  # Promoted BOA run pricing baseload power; None reads the prepared data's files

    # === Data Settings ===
    boa_run: Optional[str] = None  # Name of the BOA run in boa_run_dir; None for the prepared data's default files
    geo_data_version: Optional[str] = None  # Geo-data package the prepared data came from; None when not recorded
    use_master_excel: bool = False
    steel_plant_gem_data_year: int = 2025
    production_gem_data_years: list[int] = field(default_factory=lambda: list(range(2019, 2023)))
    excel_reader_start_year: int = 2020
    excel_reader_end_year: int = 2060
    demand_sheet_name: str = "Steel_Demand_Chris Bataille"

    # === Cost Model Settings ===
    # Physical output carriers where positive price = disposal cost (not revenue)
    # These carriers keep their raw Excel sign instead of being negated via -abs()
    disposal_cost_outputs: frozenset[str] = field(default_factory=lambda: frozenset({"steelmaking_slag"}))

    # === Randomness ===
    # Single seed shared by Plant Agent, Geospatial, and Trade LP modules.
    # Propagated to geo_config.random_seed in __post_init__.
    random_seed: int = RANDOM_SEED_DEFAULT

    # === Other ===
    # Human-readable run name shown in the interactive viewer titles (default: the output dir name)
    run_name: Optional[str] = None
    # Verbosity
    log_level: int = logging.DEBUG
    # Repository (lazy-loaded, not serialized)
    _repository: Optional["Repository"] = field(default=None, init=False, repr=False)
    _json_repository: Optional[Any] = field(default=None, init=False, repr=False)

    def __repr__(self):
        # Exclude _repository from repr to avoid circular references
        repr_dict = {k: v for k, v in self.__dict__.items() if not k.startswith("_")}
        return json.dumps(repr_dict, indent=4, default=str)

    @property
    def repository(self) -> "Repository":
        """Lazy-load repository based on data source."""
        if self._repository is None:
            self._repository = self._create_repository()
        return self._repository

    def _create_repository(self) -> "Repository":
        """Create repository based on available data sources."""
        from .adapters.repositories import JsonRepository, InMemoryRepository
        from .data.path_resolver import resolve_scenario_fixtures
        from .domain.models import PlantGroup

        if self.data_dir:
            # Load from prepared JSON data
            fixtures_dir = self.data_dir / "fixtures"
            if not fixtures_dir.exists():
                raise ValueError(f"Fixtures directory not found: {fixtures_dir}")

            logger.info(f"Loading repository from fixtures: {fixtures_dir}")
            demand_centers_path, suppliers_path = resolve_scenario_fixtures(
                fixtures_dir, self.chosen_demand_scenario, self.chosen_scrap_scenario
            )

            json_repo = JsonRepository(
                plant_lifetime=self.plant_lifetime,
                plants_path=fixtures_dir / "plants.json",
                demand_centers_path=demand_centers_path,
                suppliers_path=suppliers_path,
                plant_groups_path=fixtures_dir / "plant_groups.json",
                trade_tariffs_path=fixtures_dir / "tariffs.json",
                subsidies_path=fixtures_dir / "subsidies.json",
                carbon_costs_path=fixtures_dir / "carbon_costs.json",
                primary_feedstocks_path=fixtures_dir / "primary_feedstocks.json",
                input_costs_path=fixtures_dir / "input_costs.json",
                region_emissivity_path=fixtures_dir / "region_emissivity.json",
                capex_path=fixtures_dir / "capex.json",
                cost_of_capital_path=fixtures_dir / "cost_of_capital.json",
                legal_process_connectors_path=fixtures_dir / "legal_process_connectors.json",
                country_mappings_path=fixtures_dir / "country_mappings.json",
                hydrogen_efficiency_path=fixtures_dir / "hydrogen_efficiency.json",
                hydrogen_capex_opex_path=fixtures_dir / "hydrogen_capex_opex.json",
                railway_costs_path=fixtures_dir / "railway_costs.json",
                transport_emissions_path=fixtures_dir / "transport_emissions.json",
                biomass_availability_path=fixtures_dir / "biomass_availability.json",
                technology_emission_factors_path=fixtures_dir / "technology_emission_factors.json",
                willingness_to_pay_path=fixtures_dir / "willingness_to_pay.json",
                capacity_pool_provinces_path=fixtures_dir / "capacity_pool_provinces.json",
                capacity_pool_technologies_path=fixtures_dir / "capacity_pool_technologies.json",
                capacity_pool_opening_credits_path=fixtures_dir / "capacity_pool_opening_credits.json",
                historic_trade_flows_path=fixtures_dir / "historic_trade_flows.json",
                current_simulation_year=int(self.start_year),
            )

            # Create in-memory repository and populate from JSON
            repository = InMemoryRepository()
            repository.plants.add_list(json_repo.plants.list())
            repository.demand_centers.add_list(json_repo.demand_centers.list())
            repository.suppliers.add_list(json_repo.suppliers.list())

            # Plant groups setup
            plant_groups = []
            for pg in json_repo.plant_groups.list():
                plant_list = [repository.plants.get(p.plant_id) for p in pg.plants]
                plant_groups.append(PlantGroup(plant_group_id=pg.plant_group_id, plants=plant_list))
            repository.plant_groups.add_list(plant_groups)
            repository.plant_groups.add(PlantGroup(plant_group_id="indi", plants=[]))

            repository.trade_tariffs.add_list(json_repo.trade_tariffs.list())

            # Store the json_repo reference for later use
            self._json_repository = json_repo

            return repository

        elif self.master_excel_path:
            # TODO: Implement Excel-based repository creation
            # This would involve reading from the master Excel file
            # and creating an in-memory repository
            raise NotImplementedError("Excel-based repository creation not yet implemented")
        else:
            raise ValueError("Either data_dir or master_excel_path must be provided")

    def __post_init__(self, global_bf_ban: Optional[bool] = None):
        """Initialize derived paths and ensure directories exist."""
        # Ensure technology_settings is always available (required for the system to function)
        if self.technology_settings is None:
            self.technology_settings = get_default_technology_settings()

        # Single source of truth: propagate top-level seed into nested GeoConfig.
        self.geo_config.random_seed = self.random_seed

        # Deterministic agents: the announcement/construction draws must always pass, and
        # new-plant siting must evaluate NPV for every candidate location rather than a
        # random sample (with pick_priority_sites_share narrowed to keep the full-sampling
        # cost low).
        if not self.probabilistic_agents:
            self.probability_of_construction = 1.0
            self.probability_of_announcement = 1.0
            self.calculate_npv_sites_share = 1.0
            self.geo_config.pick_priority_sites_share = 0.005

        # Handle deprecated parameter - preserve semantics by translating to technology_settings
        if global_bf_ban is not None:
            import warnings

            warnings.warn(
                "global_bf_ban is deprecated and will be removed in a future version. "
                "Use technology_settings to control technology availability instead.",
                DeprecationWarning,
                stacklevel=2,
            )

            # Preserve semantics: translate global_bf_ban=True to technology_settings
            if global_bf_ban:
                # Ensure BF is disabled when global_bf_ban=True
                from steelo.simulation_types import TechnologySettings

                start_year_int = self.start_year.value if hasattr(self.start_year, "value") else self.start_year
                self.technology_settings["BF"] = TechnologySettings(
                    allowed=False, from_year=start_year_int, to_year=None
                )
                # Also disable BFBOF since it requires BF
                self.technology_settings["BFBOF"] = TechnologySettings(
                    allowed=False, from_year=start_year_int, to_year=None
                )

        if self.opening_balance_multiplier < 0:
            raise ValueError("opening_balance_multiplier must be >= 0.0")

        # Convert strings to Path objects if needed
        self.output_dir = Path(self.output_dir)
        self.master_excel_path = Path(self.master_excel_path)

        # Create output directory
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Set default plot directories if not provided
        if self.plots_dir is None:
            self.plots_dir = self.output_dir / "plots"
        else:
            self.plots_dir = Path(self.plots_dir)
        self.plots_dir.mkdir(parents=True, exist_ok=True)

        if self.geo_plots_dir is None and self.plot_geo:
            self.geo_plots_dir = self.plots_dir / "GEO"
        elif self.geo_plots_dir is not None:
            self.geo_plots_dir = Path(self.geo_plots_dir)
        if self.geo_plots_dir is not None:
            self.geo_plots_dir.mkdir(parents=True, exist_ok=True)

        if self.pam_plots_dir is None:
            self.pam_plots_dir = self.plots_dir / "PAM"
        else:
            self.pam_plots_dir = Path(self.pam_plots_dir)
        self.pam_plots_dir.mkdir(parents=True, exist_ok=True)

        # Create TM output directory
        self.tm_output_dir = self.output_dir / "TM"
        self.tm_output_dir.mkdir(parents=True, exist_ok=True)

        # Capacity-policy artefacts; created by the flush, so a policy-OFF run leaves no empty directory
        if self.policy_output_dir is None:
            self.policy_output_dir = self.output_dir / "data" / "policy"
        else:
            self.policy_output_dir = Path(self.policy_output_dir)

        # Convert optional geo paths to Path objects if provided
        if self.terrain_nc_path is not None:
            self.terrain_nc_path = Path(self.terrain_nc_path)
        if self.land_cover_tif_path is not None:
            self.land_cover_tif_path = Path(self.land_cover_tif_path)
        if self.rail_distance_nc_path is not None:
            self.rail_distance_nc_path = Path(self.rail_distance_nc_path)
        if self.countries_shapefile_dir is not None:
            self.countries_shapefile_dir = Path(self.countries_shapefile_dir)
        if self.disputed_areas_shapefile_dir is not None:
            self.disputed_areas_shapefile_dir = Path(self.disputed_areas_shapefile_dir)
        if self.landtype_percentage_nc_path is not None:
            self.landtype_percentage_nc_path = Path(self.landtype_percentage_nc_path)
        if self.boa_run_dir is not None:
            self.boa_run_dir = Path(self.boa_run_dir)

    @classmethod
    def from_data_directory(
        cls,
        *,
        start_year: Year,
        end_year: Year,
        data_dir: Path,
        output_dir: Path,
        master_excel_path: Optional[Path] = None,
        **kwargs: Any,
    ) -> "SimulationConfig":
        """
        Factory method to create a SimulationConfig with all default paths configured
        based on a data directory structure.

        This method automatically detects and sets up all geo data paths if the files exist,
        making it easy to use from CLI, notebooks, and Django without having to specify
        all individual file paths. It also reads the geo-data version the preparation wrote to
        ``geo_data_version.txt`` into ``geo_data_version``.

        Args:
            start_year: First year of simulation
            end_year: Last year of simulation
            data_dir: Directory containing the data files (e.g., /path/to/steel-model/data)
            output_dir: Directory where simulation outputs should be written
            master_excel_path: Path to master Excel file. If None, defaults to data_dir/master_input.xlsx
            **kwargs: Additional SimulationConfig parameters to override defaults

        Returns:
            Fully configured SimulationConfig instance

        Raises:
            ValueError: When the prepared data has no ``scenarios.json`` or lacks the config's demand or scrap scenario.
        """
        from .data.path_resolver import DataPathResolver, resolve_scenario_fixtures

        data_dir = Path(data_dir)
        output_dir = Path(output_dir)

        # Set default master excel path if not provided
        if master_excel_path is None:
            master_excel_path = data_dir / "master_input.xlsx"

        # Use DataPathResolver to get all the standard data paths
        path_resolver = DataPathResolver(data_directory=data_dir)

        # Validate that required files exist; the scenario pair is checked once the config holds it
        path_resolver.validate_required_files(["plants.json"])

        # Build the config with detected paths
        config_data: dict[str, Any] = {
            "start_year": start_year,
            "end_year": end_year,
            "master_excel_path": master_excel_path,
            "output_dir": output_dir,
            "data_dir": data_dir,
        }

        # Add geo data paths if the files exist
        if path_resolver.terrain_nc_path.exists():
            config_data["terrain_nc_path"] = path_resolver.terrain_nc_path

        if path_resolver.rail_distance_nc_path.exists():
            config_data["rail_distance_nc_path"] = path_resolver.rail_distance_nc_path

        if path_resolver.landtype_percentage_nc_path.exists():
            config_data["landtype_percentage_nc_path"] = path_resolver.landtype_percentage_nc_path

        if path_resolver.countries_shapefile_dir.exists():
            config_data["countries_shapefile_dir"] = path_resolver.countries_shapefile_dir

        # Check for disputed areas - might be ne_10m instead of ne_110m
        disputed_areas_110m = data_dir / "ne_110m_admin_0_disputed_areas"
        disputed_areas_10m = data_dir / "ne_10m_admin_0_disputed_areas"
        if disputed_areas_10m.exists():
            config_data["disputed_areas_shapefile_dir"] = disputed_areas_10m
        elif disputed_areas_110m.exists():
            config_data["disputed_areas_shapefile_dir"] = disputed_areas_110m

        if path_resolver.feasibility_mask_path.exists():
            config_data["feasibility_mask_path"] = path_resolver.feasibility_mask_path

        if path_resolver.geo_data_version_path.exists():
            config_data["geo_data_version"] = path_resolver.geo_data_version_path.read_text().strip()

        # Override with any additional kwargs
        config_data.update(kwargs)

        # Create a properly typed config dictionary
        typed_config: dict[str, Any] = {
            "start_year": start_year,  # Already a Year object
            "end_year": end_year,  # Already a Year object
            "master_excel_path": config_data["master_excel_path"],  # Already a Path
            "output_dir": config_data["output_dir"],  # Already a Path
        }

        # Add technology_settings if not provided in kwargs
        if "technology_settings" not in config_data:
            # Load from technologies.json instead of hardcoded defaults
            try:
                from steelo.adapters.repositories.technology_repository import TechnologyRepository
                from steelo.simulation_types import TechnologySettings

                # Load technologies from the prepared data
                tech_repo = TechnologyRepository(data_dir)
                technologies = tech_repo.load_technologies()

                # Convert to TechnologySettings map using defaults from Excel
                tech_settings = {}
                for slug, tech_data in technologies.items():
                    normalized_code = tech_data["normalized_code"]
                    tech_settings[normalized_code] = TechnologySettings(
                        allowed=tech_data.get("allowed", True),  # Use Excel default
                        from_year=tech_data.get("from_year", 2025),  # Use Excel default
                        to_year=tech_data.get("to_year"),  # Use Excel default (None if not specified)
                    )

                typed_config["technology_settings"] = tech_settings

            except Exception as e:
                # Log the error and provide minimal fallback
                import logging

                logger = logging.getLogger(__name__)
                logger.error(f"Failed to load technologies.json from {data_dir}: {e}")
                logger.warning("Falling back to minimal hardcoded technology settings")

                from steelo.simulation_types import TechnologySettings

                # Minimal fallback - just the most basic technologies
                typed_config["technology_settings"] = {
                    "BF": TechnologySettings(allowed=True, from_year=2025, to_year=None),
                    "BFBOF": TechnologySettings(allowed=True, from_year=2025, to_year=None),
                    "BOF": TechnologySettings(allowed=True, from_year=2025, to_year=None),
                    "EAF": TechnologySettings(allowed=True, from_year=2025, to_year=None),
                }

        # Add optional paths if they exist (they're already Path objects)
        if "data_dir" in config_data:
            typed_config["data_dir"] = config_data["data_dir"]
        if "terrain_nc_path" in config_data:
            typed_config["terrain_nc_path"] = config_data["terrain_nc_path"]
        if "rail_distance_nc_path" in config_data:
            typed_config["rail_distance_nc_path"] = config_data["rail_distance_nc_path"]
        if "landtype_percentage_nc_path" in config_data:
            typed_config["landtype_percentage_nc_path"] = config_data["landtype_percentage_nc_path"]
        if "countries_shapefile_dir" in config_data:
            typed_config["countries_shapefile_dir"] = config_data["countries_shapefile_dir"]
        if "disputed_areas_shapefile_dir" in config_data:
            typed_config["disputed_areas_shapefile_dir"] = config_data["disputed_areas_shapefile_dir"]

        # Add any other kwargs that were passed in
        for key, value in config_data.items():
            if key not in typed_config:
                typed_config[key] = value

        config = cls(**typed_config)
        resolve_scenario_fixtures(
            path_resolver.fixtures_dir, config.chosen_demand_scenario, config.chosen_scrap_scenario
        )
        return config

    @classmethod
    def for_testing(
        cls,
        repository: "Repository",
        start_year: Year = Year(2025),
        end_year: Year = Year(2027),
        output_dir: Optional[Path] = None,
        **kwargs: Any,
    ) -> "SimulationConfig":
        """
        Create config with injected repository for testing.

        This factory method allows tests to provide their own repository
        implementation with test data, bypassing the normal data loading.

        Args:
            repository: Pre-populated repository instance
            start_year: First year of simulation (default: 2025)
            end_year: Last year of simulation (default: 2027)
            output_dir: Output directory (default: ./test_output)
            **kwargs: Additional SimulationConfig parameters

        Returns:
            SimulationConfig instance with the injected repository
        """
        if output_dir is None:
            output_dir = Path("./test_output")

        # Create a minimal master excel path for compatibility
        master_excel_path = output_dir / "test_master.xlsx"

        # Provide default technology settings if not specified
        if "technology_settings" not in kwargs:
            kwargs["technology_settings"] = get_default_technology_settings()

        config = cls(
            start_year=start_year,
            end_year=end_year,
            output_dir=output_dir,
            master_excel_path=master_excel_path,
            **kwargs,
        )

        # Inject the test repository
        config._repository = repository

        return config

    @classmethod
    def from_master_excel(
        cls,
        master_excel_path: Path,
        output_dir: Path,
        start_year: Year,
        end_year: Year,
        **kwargs: Any,
    ) -> "SimulationConfig":
        """
        Create config from master Excel file.

        This factory method extracts data from the master Excel file into a temporary
        directory and then creates a configuration using from_data_directory.

        Args:
            master_excel_path: Path to master Excel file
            output_dir: Directory for simulation outputs
            start_year: First year of simulation
            end_year: Last year of simulation
            **kwargs: Additional SimulationConfig parameters

        Returns:
            SimulationConfig instance with data extracted from Excel
        """
        import tempfile
        from .adapters.dataprocessing.master_excel_reader import MasterExcelReader

        # Create temporary directory for prepared data
        temp_dir = Path(tempfile.mkdtemp(prefix="master_excel_data_"))

        try:
            # Extract data from master Excel
            with MasterExcelReader(master_excel_path, output_dir=temp_dir) as reader:
                output_paths = reader.get_output_paths()

            # Create fixtures directory for compatibility
            fixtures_dir = temp_dir / "fixtures"
            fixtures_dir.mkdir(exist_ok=True)

            # Create dummy required files to satisfy validation, the scenario files for the run's pair
            from .data.recreation_functions import scenario_fixture_path, write_scenario_index

            scenario_paths = {
                kind: {name: scenario_fixture_path(fixtures_dir, kind, name)}
                for kind, name in [
                    ("demand", kwargs.get("chosen_demand_scenario", config_default("chosen_demand_scenario"))),
                    ("scrap", kwargs.get("chosen_scrap_scenario", config_default("chosen_scrap_scenario"))),
                ]
            }
            write_scenario_index(fixtures_dir / "scenarios.json", scenario_paths)
            dummy_files = [
                fixtures_dir / "plants.json",
                *(path for paths in scenario_paths.values() for path in paths.values()),
            ]
            for dummy_path in dummy_files:
                if not dummy_path.exists():
                    # Create minimal valid JSON
                    import json

                    dummy_path.parent.mkdir(parents=True, exist_ok=True)
                    dummy_path.write_text(json.dumps([]))

            # Move extracted files to expected locations
            # This is a simplified approach - in production, you might want more sophisticated mapping
            import shutil

            for field_name, file_path in output_paths.items():
                # Map extraction results to expected file names
                if field_name == "steel_plants_csv_path":
                    # Keep the CSV for preprocessing
                    continue
                elif field_name == "tech_switches_csv_path":
                    target_path = fixtures_dir / "tech_switches_allowed.csv"
                    if file_path.exists():
                        shutil.copy2(file_path, target_path)
                elif field_name == "railway_costs_json_path":
                    target_path = fixtures_dir / "railway_costs.json"
                    if file_path.exists():
                        shutil.copy2(file_path, target_path)
                # Add more mappings as needed

            # Use from_data_directory to create the final config
            config = cls.from_data_directory(
                start_year=start_year,
                end_year=end_year,
                data_dir=temp_dir,
                output_dir=output_dir,
                master_excel_path=master_excel_path,
                **kwargs,
            )

            # Override any paths with extracted data
            for field_name, file_path in output_paths.items():
                if hasattr(config, field_name):
                    setattr(config, field_name, file_path)

            return config

        except Exception as e:
            # Cleanup temp directory on error
            import shutil

            if temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
            raise RuntimeError(f"Failed to create config from master Excel: {e}") from e


def config_default(name: str) -> Any:
    """The class default of one run setting, the one source the CLI and the app take their defaults from.

    Args:
        name: A ``SimulationConfig`` field name, or ``geo_config.<field>`` or ``capacity_policy.<field>`` for a
            field of the nested ``GeoConfig`` or ``CapacityPolicyConfig``.

    Returns:
        The field's default; a ``default_factory`` is called, so a mutable default comes back as a fresh copy.

    Raises:
        KeyError: When the name is no such field, or the field has no default (``start_year``, for one).
    """
    nested_classes: dict[str, type] = {"geo_config": GeoConfig, "capacity_policy": CapacityPolicyConfig}
    prefix, _, field_name = name.rpartition(".")
    config_class = nested_classes[prefix] if prefix else SimulationConfig
    config_field = {f.name: f for f in fields(config_class)}[field_name]
    if config_field.default is not MISSING:
        return config_field.default
    if config_field.default_factory is not MISSING:
        return config_field.default_factory()
    raise KeyError(f"{name} has no class default")


def config_as_json_dict(config: SimulationConfig) -> dict[str, Any]:
    """Return the run's configuration as the JSON-ready dict written to ``simulation_config.json``.

    Args:
        config: The run's configuration.

    Returns:
        One key per public ``SimulationConfig`` field, in declaration order. Paths become strings,
        ``geo_config`` and ``capacity_policy`` objects keyed by their field names, ``technology_settings`` one
        object per technology code and ``disposal_cost_outputs`` a sorted list; every other value is kept.

    Notes:
        Private fields (``_repository``, ``_json_repository``) are left out. A value that is not JSON makes
        ``json.dumps`` fail, so a new field type shows at the write instead of as a repr string.
    """
    result: dict[str, Any] = {}
    for config_field in fields(config):
        if config_field.name.startswith("_"):
            continue
        value = getattr(config, config_field.name)
        if isinstance(value, Path):
            value = str(value)
        elif config_field.name in ("geo_config", "capacity_policy"):
            value = asdict(value)
        elif config_field.name == "technology_settings":
            value = {code: settings.to_dict() for code, settings in value.items()}
        elif config_field.name == "disposal_cost_outputs":
            value = sorted(value)
        result[config_field.name] = value
    return result


def run_names_in_use(output_base: Path) -> set[str]:
    """The run names already taken by the run folders directly under one output base.

    Args:
        output_base: The folder holding the run folders, e.g. ``$STEELO_HOME/output``.

    Returns:
        Every non-null ``run_name`` in a ``<folder>/simulation_config.json``, trimmed; symlinks
        (``latest``) and folders without the file are skipped.

    Raises:
        json.JSONDecodeError: If a ``simulation_config.json`` does not parse.

    Notes:
        Both entry points write ``simulation_config.json`` at run start, so a run in progress holds
        its name. Two runs started in the same second can still take the same name.
    """
    names = set()
    for folder in output_base.iterdir():
        config_path = folder / "simulation_config.json"
        if folder.is_symlink() or not config_path.is_file():
            continue
        # Runs from before run_name was recorded have no key and no name
        name = json.loads(config_path.read_text()).get("run_name")
        if name is not None:
            names.add(name.strip())
    return names


def unique_run_name(name: str, in_use: set[str]) -> str:
    """The name trimmed, with the first free ``_2``, ``_3``, ... suffix when it is already taken.

    Args:
        name: The run name as given.
        in_use: The names already taken, e.g. :func:`run_names_in_use` output.

    Returns:
        The trimmed name when free, else ``<name>_<n>`` for the smallest free n from 2. Only an
        exact match counts as taken, so "BAU high" next to "BAU" keeps its name.
    """
    name = name.strip()
    if name not in in_use:
        return name
    suffix = 2
    while f"{name}_{suffix}" in in_use:
        suffix += 1
    return f"{name}_{suffix}"


def write_viewer_files_after_run(output_dir: Path) -> None:
    """Write the run's viewer files as the run's last step, logging a failure instead of raising it.

    Args:
        output_dir: The run folder.

    Notes:
        The model's outputs are on disk by now, so an error here must not fail the run.
        ``write_viewer_files`` writes ``run.json`` last, so a failed step leaves no ``run.json``
        and the viewer's catalogue skips the run.
    """
    try:
        write_viewer_files(output_dir)
    except Exception:
        logger.exception("viewer files incomplete for this run")


@dataclass
class Progress:
    start_year: Year | None = None
    end_year: Year | None = None
    current_year: Year | None = None


def _mark_announced_input_units_as_construction(plants: list[Plant]) -> int:
    """Turn the input data's announced furnace groups into groups under construction.

    Args:
        plants: The run's plants at the start of the simulation.

    Returns:
        The number of furnace groups renamed.

    Notes:
        An announced unit of the input data starts operating in its start year with
        certainty, unlike an announced greenfield opportunity, which can still be
        discarded. As a group under construction it is booked as a firm CO2 storage
        commitment and reads as committed capacity in every output. The status is
        assigned directly: the status-change command would reset the start year and
        count the capacity against the year's new-build limit.
    """
    renamed = 0
    for plant in plants:
        if plant.parent_gem_id.lower().startswith("indi_"):
            continue
        for fg in plant.furnace_groups:
            if fg.status.lower() == "announced" and not fg.created_by_PAM:
                fg.status = "construction"
                renamed += 1
    return renamed


def _seed_opening_balances(
    plant_groups: list,
    env: Any,
    multiplier: float,
    active_statuses: list[str],
) -> None:
    """Seed ``PlantGroup.balance`` for initial groups to represent pre-simulation capital.

    Aggregates the per-FG renovation-share-based opening across every plant in a group,
    then assigns the sum to ``pg.balance`` once per group. Indi_<iso3> groups created at
    runtime from greenfield routing are absent from the bootstrap input and therefore
    carry no seed here — they start at ``0.0`` and accrue from operational P&L.

    Args:
        plant_groups: All plant groups loaded from input data.
        env: Environment with CAPEX and renovation share data.
        multiplier: Fraction of renovation cost to seed. ``0.0`` = disabled, ``1.0`` = full.
        active_statuses: FG statuses eligible for inclusion.
    """
    seed_logger = logging.getLogger(f"{__name__}._seed_opening_balances")
    iso3_to_region = env.country_mappings.iso3_to_region()
    active_lower = [s.lower() for s in active_statuses]

    for pg in plant_groups:
        group_opening = 0.0
        num_fgs_seeded = 0
        for plant in pg.plants:
            for fg in plant.furnace_groups:
                if (
                    fg.created_by_PAM
                    or fg.capacity == 0
                    or fg.status.lower() not in active_lower
                    or fg.technology.name.lower() == "other"
                ):
                    continue

                region = iso3_to_region.get(plant.location.iso3)
                if region is None:
                    seed_logger.warning(
                        "[OPENING BALANCE] No region mapping for %s, skipping FG %s",
                        plant.location.iso3,
                        fg.furnace_group_id,
                    )
                    continue

                greenfield_capex = (
                    env.name_to_capex.get(
                        "greenfield",
                        {},
                    )
                    .get(region, {})
                    .get(fg.technology.name)
                )
                if greenfield_capex is None:
                    seed_logger.warning(
                        "[OPENING BALANCE] No greenfield CAPEX for %s in %s, skipping FG %s",
                        fg.technology.name,
                        region,
                        fg.furnace_group_id,
                    )
                    continue

                renovation_share = env.capex_renovation_share.get(fg.technology.name)
                if renovation_share is None:
                    seed_logger.warning(
                        "[OPENING BALANCE] No renovation share for %s, skipping FG %s",
                        fg.technology.name,
                        fg.furnace_group_id,
                    )
                    continue

                renovation_cost = greenfield_capex * renovation_share * fg.capacity * fg.equity_share
                opening = renovation_cost * multiplier
                group_opening += opening
                num_fgs_seeded += 1

                seed_logger.debug(
                    "[OPENING BALANCE] FG %s (%s): $%s (CAPEX=$%s/t x share=%.2f x cap=%st x equity=%.2f x mult=%s)",
                    fg.furnace_group_id,
                    fg.technology.name,
                    f"{opening:,.2f}",
                    f"{greenfield_capex:,.2f}",
                    renovation_share,
                    f"{fg.capacity:,.0f}",
                    fg.equity_share,
                    multiplier,
                )

        pg.balance = group_opening
        if group_opening > 0:
            seed_logger.info(
                "[OPENING BALANCE] Group %s num_fgs_seeded=%d total_opening=%.2f",
                pg.plant_group_id,
                num_fgs_seeded,
                group_opening,
            )


class SimulationRunner:
    """
    A class that orchestrates the full simulation process.
    This can be used from both CLI and Django interfaces.
    """

    temp_dir: Optional[Path] = None

    def __init__(
        self,
        config: SimulationConfig,
        bus: MessageBus,  # No longer optional
        progress_callback: Callable = lambda progress: None,
        modelrun_id: Optional[int] = None,
    ) -> None:
        self.config = config
        self.bus = bus  # Directly assign the provided bus
        self.progress_callback = progress_callback
        self.modelrun_id = modelrun_id
        self.temp_dir = Path(tempfile.mkdtemp(prefix="steel_sim_static_"))
        self._update_geo_paths_for_static_files()
        self.data_collector = DataCollector(
            world_plant_groups=self.bus.uow.plant_groups.list(), env=self.bus.env, output_dir=self.config.output_dir
        )
        # Initialize furnace breakdown logger for better debugging
        self.furnace_logger = FurnaceBreakdownLogger()

        # Note: Logging is now configured in bootstrap_simulation() before data loading

    def _update_geo_paths_for_static_files(self) -> None:
        """Update geo_paths to use temporary directory for static files."""
        if hasattr(self.bus.env, "geo_paths") and self.bus.env.geo_paths and self.temp_dir is not None:
            from dataclasses import replace

            self.bus.env.geo_paths = replace(self.bus.env.geo_paths, static_layers_dir=self.temp_dir)

    def _cleanup_temp_dir(self) -> None:
        """Clean up temporary directory and its contents."""
        if self.temp_dir and self.temp_dir.exists():
            try:
                shutil.rmtree(self.temp_dir)
                logger.info(f"Cleaned up temporary directory: {self.temp_dir}")
            except Exception as e:
                logger.warning(f"Failed to clean up temporary directory {self.temp_dir}: {e}")

    def run(self):
        bus = self.bus
        data_collector = self.data_collector
        commands = {}
        start_year = int(self.config.start_year)
        end_year = int(self.config.end_year)

        # Reset memory tracking for this simulation run
        _reset_memory_tracking()

        # Initialize memory profiler for leak detection
        memory_tracker = MemoryTracker()

        # Performance logging: simulation start
        simulation_start_time = time.time()
        if self.modelrun_id is not None:
            logger.info(f"operation=simulation_start model_run_id={self.modelrun_id}")
        else:
            logger.info("operation=simulation_start")
        _log_memory_usage("memory_snapshot", stage="simulation_start")
        memory_tracker.checkpoint("simulation_start")

        renamed = _mark_announced_input_units_as_construction(bus.uow.plants.list())
        logger.info("Marked %d announced furnace groups of the input data as under construction", renamed)

        plant_groups = {}
        for plant in bus.uow.plants.list():
            plant_groups[plant.ultimate_plant_group] = plant_groups.get(plant.ultimate_plant_group, []) + [plant]
        for pg_id, plants in plant_groups.items():
            new_plant_group = PlantGroup(plant_group_id=pg_id, plants=plants)
            bus.uow.plant_groups.add(new_plant_group)

        # Seed opening balances for initial plant groups
        if self.config.opening_balance_multiplier > 0:
            _seed_opening_balances(
                plant_groups=bus.uow.plant_groups.list(),
                env=bus.env,
                multiplier=self.config.opening_balance_multiplier,
                active_statuses=self.config.active_statuses,
            )

        # Report initial progress before processing any simulation year
        progress = Progress(start_year=start_year, end_year=end_year, current_year=start_year - 1)
        self.progress_callback(progress)

        for i in range(start_year, end_year + 1):
            # Performance logging: year start
            year_start_time = time.time()
            logger.info(f"operation=year_start year={i}")
            memory_tracker.checkpoint("year_start", year=i)

            # Check for cancellation if modelrun_id is provided
            if self.modelrun_id is not None:
                try:
                    # Import Django components only when needed
                    from steeloweb.models import ModelRun
                    from django.utils import timezone

                    modelrun = ModelRun.objects.get(pk=self.modelrun_id)
                    if modelrun.state in [ModelRun.RunState.CANCELLING, ModelRun.RunState.CANCELLED]:
                        # Simulation was cancelled - stop processing
                        if modelrun.state == ModelRun.RunState.CANCELLING:
                            # Update state to cancelled if still in cancelling
                            modelrun.state = ModelRun.RunState.CANCELLED
                            modelrun.finished_at = timezone.now()
                            modelrun.save()

                        # Return early with cancellation status
                        logger.info(f"operation=simulation_cancelled last_year={i - 1}")
                        return {"status": "cancelled", "last_year": i - 1}
                except Exception as e:
                    # If Django is not available or there's an error, continue without cancellation check
                    logging.info(f"Warning: Could not check for cancellation: {e}")

            # Report progress for this year
            progress = Progress(start_year=start_year, end_year=end_year, current_year=i)
            self.progress_callback(progress)

            # Set the environment year to match the loop iteration
            bus.env.year = Year(i)

            # Year-start baseline scan: rebuild CO2 storage counters (firm/reserved) before Allocation/PAM/GEO.
            bus.env.scan_co2_storage_counters(bus.uow)

            # Log plant group balance distribution in early years for opening balance verification
            if i <= start_year + 4:
                balances = [pg.balance for pg in bus.uow.plant_groups.list()]
                if balances:
                    logger.debug(
                        "[OPENING BALANCE] Year %d group balances: min=$%s, max=$%s, mean=$%s, positive=%d/%d",
                        i,
                        f"{min(balances):,.0f}",
                        f"{max(balances):,.0f}",
                        f"{sum(balances) / len(balances):,.0f}",
                        sum(1 for b in balances if b > 0),
                        len(balances),
                    )

            # Set demand and plant costs for the year
            bus.env.calculate_demand()
            bus.env.pass_fopex_for_iso3_to_plants(bus.uow.plants.list())
            # bus.env.set_capex_and_debt_in_furnace_groups(bus.uow.plants.list())  # no need for this because we are not using learning rate - capex and debt (with subsidy) set when fgs are renovated, changed or created
            bus.env.update_furnace_capex_renovation_share(bus.uow.plants.list())
            capped_hydrogen_cost_dict = bus.env.capped_hydrogen_costs_for_year(
                bus.env.year
            )  # Precomputed at bootstrap (iso3 -> cost); the series is fully exogenous
            logging.info(f"\n Steel demand in year {bus.env.year}: \t {bus.env.current_demand * T_TO_KT:,.0f} kt \n")

            # Initialise OPEX subsidies for Year 1 (subsequent years handled by finalise_iteration)
            if i == start_year:
                for plant in bus.uow.plants.list():
                    for fg in plant.furnace_groups:
                        all_opex_subs = collect_subsidies_for_geo(bus.env.opex_subsidies, plant.location.geo_key).get(
                            fg.technology.name, []
                        )
                        active_opex_subs = filter_subsidies_for_year(all_opex_subs, bus.env.year)
                        fg.applied_subsidies["opex"] = active_opex_subs

            for plant in bus.uow.plants.list():
                plant.update_furnace_tech_unit_fopex()
                plant.update_furnace_hydrogen_costs(capped_hydrogen_cost_dict)

                # Apply energy carrier subsidies to energy_costs (after H2 price update); opportunity
                # FGs are re-priced later this year by the geo refresh at their operating start year
                for fg in plant.furnace_groups:
                    active_energy_subs: dict[str, list] = {}
                    for carrier, carrier_subs in bus.env.energy_subsidies.items():
                        all_subs = collect_subsidies_for_geo(carrier_subs, plant.location.geo_key).get(
                            fg.technology.name, []
                        )
                        active = filter_subsidies_for_year(all_subs, bus.env.year)
                        if active:
                            active_energy_subs[carrier] = active

                    if active_energy_subs:
                        input_costs, output_costs, no_subsidy_prices = get_subsidised_energy_costs(
                            fg.energy_costs, active_energy_subs
                        )
                        fg.set_subsidised_energy_costs(
                            input_costs,
                            output_costs,
                            no_subsidy_prices,
                            active_energy_subs,
                        )
                        price_changes = ", ".join(
                            f"{c}: ${no_subsidy_prices[c]:.4f}->${input_costs.get(c, no_subsidy_prices[c]):.4f}"
                            for c in sorted(no_subsidy_prices)
                        )
                        logging.debug(
                            f"[ENERGY SUBS] {plant.location.iso3}/{fg.technology.name} "
                            f"FG:{fg.furnace_group_id} Year={bus.env.year} | {price_changes}"
                        )

                # Set carbon costs for the plant based on its location
                if plant.location.iso3 in bus.env.carbon_costs:
                    plant.set_carbon_cost_series(carbon_cost_series=bus.env.carbon_costs[plant.location.iso3])
                else:
                    # Use fallback carbon costs for missing ISO3 codes
                    fallback_iso3 = None
                    if plant.location.iso3 == "PRI":  # Puerto Rico -> USA
                        fallback_iso3 = "USA"

                    if fallback_iso3 and fallback_iso3 in bus.env.carbon_costs:
                        logging.info(
                            f"Warning: No carbon cost data for ISO3 code {plant.location.iso3}, using {fallback_iso3} as fallback"
                        )
                        plant.set_carbon_cost_series(carbon_cost_series=bus.env.carbon_costs[fallback_iso3])
                    else:
                        logging.info(
                            f"Warning: No carbon cost data for ISO3 code {plant.location.iso3}, using zero carbon costs"
                        )
                        plant.set_carbon_cost_series(carbon_cost_series={})

            # Transition furnace groups from construction to operating status when their start year arrives
            # This must happen BEFORE AllocationModel runs so that newly operational plants get their BOMs populated
            for plant in bus.uow.plants.list():
                for fg in plant.furnace_groups:
                    if (
                        bus.env.year == fg.lifetime.time_frame.start
                        and fg.status.lower() in bus.env.config.announced_statuses
                    ):
                        if fg.status.lower() != "construction switching technology":
                            fg.status = "operating"
                            # Records only data-born pipeline groups; model builds carry created_by_PAM
                            record_motion_on_pipeline_group_operating(plant, fg, bus.uow, bus.env)
                            logging.info(
                                f"Transitioned furnace group {fg.furnace_group_id} from construction to operating"
                            )
                            logging.debug(
                                "[OPERATING] FG %s now operating: "
                                "energy_costs=%s output_energy_costs=%s "
                                "energy_costs_no_subsidy=%s",
                                fg.furnace_group_id,
                                fg.energy_costs,
                                fg.output_energy_costs,
                                fg.energy_costs_no_subsidy,
                            )
            energy_trace.brownfield(
                bus.uow.plants,
                bus.env.year,
                bus.env.input_costs,
                capped_hydrogen_cost_dict,
                bus.env.config.active_statuses,
            )
            energy_trace.greenfield_operating(bus.uow.plants, bus.env.year, bus.env.config.active_statuses)
            env_config = bus.env.config
            update_hot_metal_access(
                bus.uow.plants.list(),
                env_config.hot_metal_radius,
                env_config.active_statuses,
                env_config.geographical_clustering_scope if env_config.enable_furnace_group_clustering else "plant",
            )
            Simulation(bus=bus, economic_model=AllocationModel()).run_simulation()
            Simulation(bus=bus, economic_model=PlantAgentsModel()).run_simulation()
            Simulation(bus=bus, economic_model=GeospatialModel()).run_simulation()
            energy_trace.greenfield_summary(bus.env.year)
            with LoggingConfig.simulation_logging("DebugLogging"):
                data_collector.collect(
                    world_plant_list=bus.uow.plants.list(),
                    world_plant_groups=bus.uow.plant_groups.list(),
                    year=bus.env.year,
                )

                # Collect market prices for iron and steel
                prices = data_collector.collect_market_iron_steel_price(
                    world_suppliers=bus.uow.repository.suppliers.list()
                )
                prices["steel_demand"] = float(bus.env.current_demand)
                data_collector.trace_price[bus.env.year] = prices
                logger.info(
                    f"Year {bus.env.year} prices - Steel: ${prices['steel']:.2f}/t, Iron: ${prices['iron']:.2f}/t"
                )

                # Collect international iron trade volumes
                if bus.env.trade_allocations is not None:
                    data_collector.collect_international_iron_trade(
                        year=bus.env.year, trade_allocations=bus.env.trade_allocations
                    )

            commands[bus.env.year] = bus.collect_commands()

            with LoggingConfig.simulation_logging("DebugLogging"):
                # The breakdown only writes INFO lines but reads every furnace group; skip it when INFO is off.
                if LoggingConfig.FURNACE_GROUP_BREAKDOWN and logging.getLogger().isEnabledFor(logging.INFO):
                    logging.info(f"========== FURNACE GROUP DEBUG - YEAR {bus.env.year} ==========\n")

                    # Use the new FurnaceBreakdownLogger for all plants
                    self.furnace_logger.log_all_furnace_groups(bus=bus, commands=commands)

                    logging.info(f"========== END DEBUG - YEAR {bus.env.year} ==========\n")

                if (event := IterationOver) is not None:
                    logging.info(f"Iron demand in year {bus.env.year}: \t {bus.env.iron_demand * T_TO_KT:,.0f} kt")

                    price = {
                        "steel": bus.env.extract_price_from_costcurve(demand=bus.env.current_demand, product="steel"),
                        "iron": bus.env.extract_price_from_costcurve(demand=bus.env.iron_demand, product="iron"),
                    }
                    logging.info(f"Price: {price}")

                    capacities = {
                        "steel": bus.env.cost_curve["steel"][-1],
                        "iron": bus.env.cost_curve["iron"][-1],
                    }
                    logging.info(f"Capacities: {capacities}")

                    # Check for duplicate furnace group names across all plants in the repository
                    furnace_group_names = []
                    for plant in bus.uow.plants.list():
                        for fg in plant.furnace_groups:
                            furnace_group_names.append(fg.furnace_group_id)
                    name_counts = Counter(furnace_group_names)
                    duplicates = {name: count for name, count in name_counts.items() if count > 1}
                    if duplicates:
                        duplicate_details = "\n".join(f"{name}: {count} times" for name, count in duplicates.items())
                        raise ValueError(f"Duplicate furnace group names found:\n{duplicate_details}")

                    # Increment year during the simulation period, not at the end
                    if bus.env.year == Year(self.config.end_year):
                        bus.handle(event(time_step_increment=0, iron_price=price["iron"]))
                    else:
                        bus.handle(event(time_step_increment=1, iron_price=price["iron"]))

            # Performance logging: year complete
            year_elapsed = time.time() - year_start_time
            logger.info(f"operation=year_complete year={i} duration_s={year_elapsed:.3f}")
            _log_memory_usage("memory_snapshot", stage="year_complete", year=i)
            memory_tracker.checkpoint("year_end", year=i)

        # Report completion once all years have been processed
        progress = Progress(start_year=start_year, end_year=end_year, current_year=end_year + 1)
        self.progress_callback(progress)

        # China capacity policy (nothing recorded if policy is OFF)
        flush_capacity_policy_outputs(self.config.policy_output_dir)
        # Global motions: all countries, every run
        flush_global_motions(self.config.output_dir / "data")
        # Per-year status snapshots of greenfield (GEO-origin) furnace groups
        data_collector.write_greenfield_status_csv(self.config.output_dir / "data")
        # One row per technology-switch decision, brownfield and greenfield
        data_collector.write_switch_decisions_csv(self.config.output_dir / "data")
        # One row per year and not-yet-operating furnace group of the existing fleet
        data_collector.write_pipeline_status_csv(self.config.output_dir / "data")

        # Postprocessing
        output_path = extract_and_process_stored_dataCollection(
            commands=commands,
            data_dir=self.config.output_dir / "TM",
            output_path=self.config.output_dir / f"post_processed_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.csv",
            store=True,
            cost_breakdown_columns=[f"cost_breakdown - {k}" for k in bus.env.cost_breakdown_keys],
            carbon_breakdown_columns=[f"carbon_breakdown - {k}" for k in bus.env.carbon_breakdown_keys],
            carbon_input_columns=[f"carbon_breakdown - {k}" for k in bus.env.carbon_input_keys],
            iso3_to_country_map=bus.env.country_mappings.code_to_country_map,
            iso3_to_region_map=bus.env.country_mappings.iso3_to_region(),
        )
        steel_demand_by_year = {
            year: float(prices["steel_demand"]) for year, prices in data_collector.trace_price.items()
        }
        generate_post_run_cap_prod_plots(
            file_path=output_path,
            capacity_limit=bus.env.config.capacity_limit,
            steel_demand=bus.env.current_demand,
            iron_demand=bus.env.iron_demand,
            steel_market_clearing_share=bus.env.config.steel_market_clearing_share,
            iron_market_clearing_share=bus.env.config.iron_market_clearing_share,
            steel_price_buffer=bus.env.config.steel_price_buffer,
            iron_price_buffer=bus.env.config.iron_price_buffer,
            plot_paths=bus.env.plot_paths,
            steel_demand_by_year=steel_demand_by_year,
        )

        # Generate plots using SteelPlotter class for consistent styling
        from steelo.utilities.steeliq_plotter import SteelPlotter, PlotConfig

        # Create plotter with default configuration
        plot_config = PlotConfig()
        plotter = SteelPlotter(config=plot_config, plot_paths=bus.env.plot_paths)

        # Capacity-pool policy charts (a policy-OFF run flushed no artefacts, so none are drawn)
        from steelo.capacity_policy.plotter import CapacityPoolPlotter

        capacity_pool_plotter = CapacityPoolPlotter(config=plot_config, plot_paths=bus.env.plot_paths)
        if capacity_pool_plotter.plot_all(self.config.policy_output_dir):
            logger.info("Generated capacity pool charts")

        # Greenfield (GEO-origin) plant status charts, maps, and plant-level CSV
        if data_collector.status_counts:
            plotter.plot_greenfield_plants_by_status(status_counts=data_collector.status_counts)
            logger.info("Generated greenfield plant status charts")
        if data_collector.new_plant_locations:
            plotter.plot_greenfield_plants_map(new_plant_locations=data_collector.new_plant_locations)
            logger.info("Generated greenfield plant maps")
        if data_collector.greenfield_plants:
            plotter.export_greenfield_plants_csv(data_collector.greenfield_plants)
            logger.info("Exported greenfield plants CSV")

        # Plot CAPEX investments by technology and year
        if data_collector.trace_capex:
            plotter.plot_capex_by_technology(trace_capex=data_collector.trace_capex)
            logger.info("Generated CAPEX investment plots")

        # Plot emissions stacked area charts (5 scope views per available boundary)
        if data_collector.trace_emissions:
            plotter.plot_emissions_by_technology(
                trace_emissions=data_collector.trace_emissions,
                trace_production_by_product=data_collector.trace_production_by_product,
            )
            logger.info("Generated emissions stacked area charts")

        # Plot iron ore consumption stacked area chart by quality
        if data_collector.trace_iron_ore:
            plotter.plot_iron_ore_by_quality(trace_iron_ore=data_collector.trace_iron_ore)
            logger.info("Generated iron ore consumption chart")

        # Plot metallic charges consumption stacked area chart
        if data_collector.trace_metallic_charges:
            plotter.plot_metallic_charges(trace_metallic_charges=data_collector.trace_metallic_charges)
            logger.info("Generated metallic charges consumption chart")

        # Steel production by steelmaking route (steel furnace + the iron it is charged with); built from the
        # post-processed production and the trade allocations, and shared by the PAM chart and the interactive viewer
        import pandas as pd
        from steelo.utilities.interactive import steel_routes

        try:
            steel_route_rows = steel_routes.steel_route_rows(
                pd.read_csv(Path(output_path), low_memory=False), self.config.output_dir / "TM"
            )
        except (ValueError, OSError) as exc:
            logger.warning("Could not build the steel routes: %s", exc)
            steel_route_rows = None
        if steel_route_rows is not None and not steel_route_rows.empty:
            plotter.plot_steel_routes(route_rows=steel_route_rows)
            logger.info("Generated steel production by route chart")

        # Plot international iron trade volumes stacked area chart
        if data_collector.trace_international_iron_trade:
            plotter.plot_international_iron_trade(
                trace_international_iron_trade=data_collector.trace_international_iron_trade
            )
            logger.info("Generated international iron trade wedge chart")

            # Export international iron trade data to CSV
            import pandas as pd

            trade_data = []
            for year, products in sorted(data_collector.trace_international_iron_trade.items()):
                for product, volume in products.items():
                    trade_data.append({"year": year, "iron_product": product, "volume_tonnes": volume})

            if trade_data:
                trade_df = pd.DataFrame(trade_data)
                data_dir = self.config.output_dir / "data"
                data_dir.mkdir(parents=True, exist_ok=True)
                trade_csv_path = data_dir / f"international_iron_trade_{start_year}_{end_year}.csv"
                trade_df.to_csv(trade_csv_path, index=False)
                logger.info(f"Saved international iron trade data to {trade_csv_path}")

        # Export market prices to CSV and plot
        if data_collector.trace_price:
            import pandas as pd

            price_data = []
            for year, prices in sorted(data_collector.trace_price.items()):
                row: dict = {
                    "year": year,
                    "steel_price_usd_per_t": prices.get("steel", 0.0),
                    "iron_price_usd_per_t": prices.get("iron", 0.0),
                    "steel_demand_t": prices["steel_demand"],
                }
                if "scrap" in prices:
                    row["scrap_price_usd_per_t"] = prices["scrap"]
                if "iron_weighted_avg" in prices:
                    row["iron_weighted_avg_cost_usd_per_t"] = prices["iron_weighted_avg"]
                price_data.append(row)

            price_df = pd.DataFrame(price_data)

            # Save CSV to output/data directory (for backward compatibility)
            data_dir = self.config.output_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            price_csv_path = data_dir / f"market_prices_{start_year}_{end_year}.csv"
            price_df.to_csv(price_csv_path, index=False)
            logger.info(f"Saved market prices to {price_csv_path}")

            price_plot_path = plotter.plot_market_prices(
                price_df=price_df,
                start_year=start_year,
                end_year=end_year,
            )
            if price_plot_path is not None:
                logger.info(f"Saved market prices plot to {price_plot_path}")

        # Interactive viewers (self-contained plotly HTML) under plots/interactive; after the
        # market-prices export so the cost curves can read the recorded steel demand
        from steelo.utilities.interactive import InteractivePlotter, clearing_config, run_display_title
        from .data.path_resolver import resolve_scenario_fixtures

        if self.config.plots_dir is not None:
            interactive = InteractivePlotter(
                plots_dir=self.config.plots_dir,
                country_mappings=bus.env.country_mappings.mappings,
                run_title=run_display_title(self.config.run_name, self.config.output_dir.name, Path(output_path)),
                geo_hierarchy_json=self.config.data_dir / "fixtures" / "geo_hierarchy.json"
                if self.config.data_dir
                else None,
            )
            fixtures_dir = self.config.data_dir / "fixtures" if self.config.data_dir else None
            demand_centers_json, suppliers_json = (
                resolve_scenario_fixtures(
                    fixtures_dir, self.config.chosen_demand_scenario, self.config.chosen_scrap_scenario
                )
                if fixtures_dir
                else (None, None)
            )
            interactive.plot_emissions(post_processed_csv=Path(output_path))
            interactive.plot_capacity_and_production(
                post_processed_csv=Path(output_path),
                demand_centers_json=demand_centers_json,
            )
            interactive.plot_cost_curves(
                post_processed_csv=Path(output_path),
                market_prices_csv=self.config.output_dir / "data" / f"market_prices_{start_year}_{end_year}.csv",
                clearing=clearing_config(
                    capacity_limit=bus.env.config.capacity_limit,
                    steel_share=bus.env.config.steel_market_clearing_share,
                    steel_buffer=bus.env.config.steel_price_buffer,
                    iron_share=bus.env.config.iron_market_clearing_share,
                    iron_buffer=bus.env.config.iron_price_buffer,
                ),
            )
            interactive.plot_decision_flows(motions_csv=self.config.output_dir / "data" / "pam_motions.csv")
            interactive.plot_trade_matrix(tm_dir=self.config.output_dir / "TM")
            interactive.plot_trade_network(tm_dir=self.config.output_dir / "TM")
            interactive.plot_supply_chain(tm_dir=self.config.output_dir / "TM")
            interactive.plot_trade_allocations(tm_dir=self.config.output_dir / "TM")
            interactive.plot_embedded_emissions_map(
                post_processed_csv=Path(output_path),
                tm_dir=self.config.output_dir / "TM",
                boundary=bus.env.config.chosen_emissions_boundary_for_carbon_costs,
            )
            interactive.plot_supply_demand(
                tm_dir=self.config.output_dir / "TM",
                suppliers_json=suppliers_json,
                biomass_availability_json=fixtures_dir / "biomass_availability.json" if fixtures_dir else None,
                demand_centers_json=demand_centers_json,
            )
            interactive.plot_reductant_use(
                post_processed_csv=Path(output_path),
                primary_feedstocks_json=fixtures_dir / "primary_feedstocks.json" if fixtures_dir else None,
            )
            interactive.plot_metallic_charge_use(
                post_processed_csv=Path(output_path),
                primary_feedstocks_json=fixtures_dir / "primary_feedstocks.json" if fixtures_dir else None,
                suppliers_json=suppliers_json,
            )
            if steel_route_rows is not None:
                interactive.plot_steel_routes(route_rows=steel_route_rows, post_processed_csv=Path(output_path))
            interactive.plot_greenfield_status(
                greenfield_status_csv=self.config.output_dir / "data" / "greenfield_status_timeseries.csv",
            )
            interactive.plot_greenfield_map(
                greenfield_status_csv=self.config.output_dir / "data" / "greenfield_status_timeseries.csv",
                post_processed_csv=Path(output_path),
                primary_feedstocks_json=fixtures_dir / "primary_feedstocks.json" if fixtures_dir else None,
            )
            capacity_map_inputs: dict[str, Any] = dict(
                post_processed_csv=Path(output_path),
                greenfield_status_csv=self.config.output_dir / "data" / "greenfield_status_timeseries.csv",
                switch_decisions_csv=self.config.output_dir / "data" / "pam_switch_decisions.csv",
                motions_csv=self.config.output_dir / "data" / "pam_motions.csv",
                pipeline_status_csv=self.config.output_dir / "data" / "pipeline_status_timeseries.csv",
                plants={
                    p.plant_id: {
                        "lat": p.location.lat,
                        "lon": p.location.lon,
                        "greenfield": p.parent_gem_id.lower().startswith("indi_"),
                    }
                    for p in bus.uow.plants.list()
                },
                plant_names=bus.env.plant_names,
                input_sources=bus.env.input_sources,
            )
            interactive.plot_capacity_world_map(**capacity_map_inputs)
            # the China map groups provinces by the capacity pool's regions on policy-ON runs only
            interactive.plot_capacity_china_map(
                **capacity_map_inputs,
                capacity_pool_provinces_json=fixtures_dir / "capacity_pool_provinces.json"
                if fixtures_dir and self.config.capacity_policy.enabled
                else None,
            )

        write_viewer_files_after_run(self.config.output_dir)

        # Clean up temporary directory
        self._cleanup_temp_dir()

        # Performance logging: simulation complete
        total_elapsed = time.time() - simulation_start_time
        if self.modelrun_id is not None:
            logger.info(
                f"operation=simulation_complete model_run_id={self.modelrun_id} total_duration_s={total_elapsed:.3f}"
            )
        else:
            logger.info(f"operation=simulation_complete total_duration_s={total_elapsed:.3f}")
        _log_memory_usage("memory_snapshot", stage="simulation_end")
        memory_tracker.checkpoint("simulation_end")

        # Return collected results
        return {
            "price": data_collector.trace_price,
            "cost": data_collector.cost_breakdown,
            "capacity": data_collector.trace_capacity,
            "production": data_collector.trace_production,
        }
