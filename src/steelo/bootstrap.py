import inspect
import logging
import random

from pathlib import Path
from typing import Optional, TYPE_CHECKING

import numpy as np
from .service_layer import handlers, UnitOfWork, MessageBus, SimulationCheckpoint
from .domain.constants import Commodities
from .domain.models import Environment, PlantGroup, Supplier
from .adapters.repositories import JsonRepository, InMemoryRepository, Repository
from .capacity_policy.bootstrap import configure_capacity_policy
from .data.path_resolver import DataPathResolver, resolve_scenario_fixtures
from .motions import bind_global_motions
from .utilities import energy_trace

if TYPE_CHECKING:
    from .simulation import SimulationConfig, SimulationRunner

logger = logging.getLogger(__name__)
# Set matplotlib font manager to only show errors
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)


def validate_plant_lifetime_compatibility(config: "SimulationConfig", repository_json: "JsonRepository") -> None:
    """
    Validate that simulation configuration is compatible with dataset metadata.

    Logs informational messages about metadata usage and warns about potential issues.
    Raises ValueError if trying to use non-default lifetime with legacy data.
    """
    if hasattr(repository_json.plants, "metadata") and repository_json.plants.metadata:
        # Metadata exists - reconstruction is available
        metadata = repository_json.plants.metadata
        prep_lifetime = metadata.get_plant_lifetime_used()
        data_ref_year = metadata.get_data_reference_year()

        # Always log what we're doing
        logger.info(f"Dataset prepared with plant_lifetime={prep_lifetime}, data_reference_year={data_ref_year}")
        logger.info(
            f"Simulation configured with plant_lifetime={config.plant_lifetime}, start_year={config.start_year}"
        )

        # Warn if using different lifetime (expected and allowed)
        if config.plant_lifetime != prep_lifetime:
            logger.warning(
                f"Using plant_lifetime={config.plant_lifetime} "
                f"(dataset prepared with {prep_lifetime}). "
                f"Cycles will be recalculated from canonical age data."
            )

        # Info: data_reference_year vs simulation start is OK
        if int(config.start_year) != data_ref_year:
            years_offset = int(config.start_year) - data_ref_year
            logger.info(
                f"Simulation starts at {config.start_year} "
                f"(dataset reference year: {data_ref_year}). "
                f"Ages will be offset by {years_offset} years."
            )

        logger.info("✓ Metadata-based lifecycle reconstruction enabled")

    else:
        # Legacy data without metadata
        if config.plant_lifetime != 20:
            raise ValueError(
                f"Legacy data (no metadata) requires plant_lifetime=20. "
                f"Requested: {config.plant_lifetime}. "
                f"To use different lifetimes, regenerate data with metadata support."
            )
        logger.warning(
            "Using legacy data without metadata (plant_lifetime=20 only). "
            "Regenerate data to enable variable plant lifetime."
        )


def inject_dependencies(handler, dependencies):
    params = inspect.signature(handler).parameters
    deps = {name: dependency for name, dependency in dependencies.items() if name in params}
    return lambda message: handler(message, **deps)


def bootstrap(
    uow: UnitOfWork | None = None,
    env: Environment | None = None,
    cost_of_x_csv=None,  # Deprecated, kept for backward compatibility
    tech_switches_csv=None,
    config=None,
    checkpoint_dir: str = "checkpoints",
) -> MessageBus:
    """Creates a new MessageBus instance with all dependencies injected."""
    if not uow:
        uow = UnitOfWork()
    if not env:
        # Always use config-based initialization
        env = Environment(config=config, tech_switches_csv=tech_switches_csv)

    # Create checkpoint system
    checkpoint_system = SimulationCheckpoint(checkpoint_dir)

    dependencies = {"uow": uow, "env": env, "checkpoint_system": checkpoint_system}
    injected_event_handlers = {
        event_type: [inject_dependencies(handler, dependencies) for handler in event_handlers]
        for event_type, event_handlers in handlers.EVENT_HANDLERS.items()
    }
    injected_command_handlers = {
        command_type: inject_dependencies(handler, dependencies)
        for command_type, handler in handlers.COMMAND_HANDLERS.items()
    }
    return MessageBus(
        uow=uow, env=env, event_handlers=injected_event_handlers, command_handlers=injected_command_handlers
    )


def _load_aggregated_metallic_charge_constraints(env, fixtures_dir):
    """Load aggregated metallic charge constraints from JSON file if available."""
    import logging
    import json
    from .domain.models import AggregatedMetallicChargeConstraint

    logger = logging.getLogger(__name__)
    constraints = []

    if fixtures_dir:
        constraints_path = fixtures_dir / "aggregated_metallic_charge_constraints.json"
        if constraints_path.exists():
            try:
                with open(constraints_path, "r") as f:
                    constraints_data = json.load(f)

                for c in constraints_data:
                    constraint = AggregatedMetallicChargeConstraint(
                        technology_name=c["technology_name"],
                        feedstock_pattern=c["feedstock_pattern"],
                        minimum_share=c.get("minimum_share"),
                        maximum_share=c.get("maximum_share"),
                    )
                    constraints.append(constraint)

                logger.info(f"Loaded {len(constraints)} aggregated metallic charge constraints from {constraints_path}")
            except Exception as e:
                logger.warning(f"Failed to load aggregated metallic charge constraints: {e}")

    env.initiate_aggregated_metallic_charge_constraints(constraints)
    if not constraints:
        logger.info("No aggregated metallic charge constraints available, using empty list")
    else:
        logger.info(f"Total {len(constraints)} aggregated metallic charge constraints loaded")


def _load_trqs(env, master_excel_path, country_mappings):
    """Read TRQs directly from the master Excel and populate env.all_trqs / env.active_trqs."""
    from .adapters.dataprocessing.excel_reader import read_trqs

    try:
        trqs = read_trqs(master_excel_path, country_mappings=country_mappings)
        env.set_trqs(trqs)
        logger.info(f"Loaded {len(trqs)} TRQ(s) from master Excel")
    except Exception as e:
        logger.warning(f"Could not load TRQs from master Excel (sheet 'TRQs' may be absent): {e}")


def _check_common_carbon_cost_series(mechanisms, carbon_costs: dict) -> None:
    """Fail on a common-price mechanism without a bloc series; warn when that series is all zeros.

    Args:
        mechanisms: The loaded carbon border mechanisms.
        carbon_costs: Bloc name or ISO3 -> year -> price, as loaded from the Carbon cost sheet.

    Raises:
        ValueError: If a mechanism carries the common-price flag but the sheet has no row for its bloc.

    Notes:
        Every bloc row except EU and EFTA/EUCU is zero in the current masters, so a mis-set flag
        would otherwise price a border silently at 0.
    """
    import logging

    logger = logging.getLogger(__name__)
    for mechanism in mechanisms:
        if not mechanism.common_carbon_cost:
            continue
        series = carbon_costs.get(mechanism.applying_region_column)
        if not series:
            raise ValueError(
                f"Carbon border mechanism '{mechanism.mechanism_name}' prices at a common bloc carbon cost but the "
                f"Carbon cost sheet has no '{mechanism.applying_region_column}' row"
            )
        if not any(series.values()):
            logger.warning(
                f"Carbon border mechanism '{mechanism.mechanism_name}' prices at the common bloc series "
                f"'{mechanism.applying_region_column}', which is all zeros: imports into the bloc are not charged"
            )


def _load_secondary_feedstock_constraints(env, repository_json):
    """Load secondary feedstock constraints from biomass availability data (includes CO2 storage)."""
    import logging
    from .domain.models import SecondaryFeedstockConstraint
    from .domain import Year
    from .utilities.utils import normalize_name

    logger = logging.getLogger(__name__)
    constraints = []

    # Check if biomass availability data is available
    if hasattr(repository_json, "biomass_availability") and repository_json.biomass_availability:
        # Get country mapping for region-to-ISO3 conversion
        country_mapping = None
        if hasattr(repository_json, "country_mappings") and repository_json.country_mappings:
            mappings = repository_json.country_mappings.get_all()
            if mappings:
                # Create CountryMappingService from the list of mappings
                from .domain.models import CountryMappingService

                country_mapping = CountryMappingService(mappings)

        # Get all unique years from biomass data
        all_years = set()
        for item in repository_json.biomass_availability.list():
            all_years.add(item.year)

        # Aggregate constraints across all years
        aggregated_constraints = {}
        for year in sorted(all_years):
            year_constraints = repository_json.biomass_availability.get_constraints_for_year(year, country_mapping)
            for commodity, region_data in year_constraints.items():
                if commodity not in aggregated_constraints:
                    aggregated_constraints[commodity] = {}
                for region_tuple, year_dict in region_data.items():
                    if region_tuple not in aggregated_constraints[commodity]:
                        aggregated_constraints[commodity][region_tuple] = {}
                    aggregated_constraints[commodity][region_tuple].update(year_dict)

        # Convert to SecondaryFeedstockConstraint objects
        for commodity, regions in aggregated_constraints.items():
            for region_tuple, year_constraints in regions.items():
                constraint = SecondaryFeedstockConstraint(
                    secondary_feedstock_name=normalize_name(commodity),
                    region_iso3s=list(region_tuple),
                    maximum_constraint_per_year={Year(y): v for y, v in year_constraints.items()},
                )
                constraints.append(constraint)

        # Log breakdown of constraint types
        biomass_constraints = [c for c in constraints if "bio_pci" == c.secondary_feedstock_name]
        co2_constraints = [c for c in constraints if "co2_stored" == c.secondary_feedstock_name]

        logger.info(f"Loaded {len(biomass_constraints)} biomass secondary feedstock constraints")
        logger.info(f"Loaded {len(co2_constraints)} CO2 storage secondary feedstock constraints")

    # Initialize environment with constraints (empty list if none found)
    env.initiate_secondary_feedstock_constraints(constraints)
    if not constraints:
        logger.info("No secondary feedstock constraints available, using empty list")
    else:
        logger.info(f"Total {len(constraints)} secondary feedstock constraints loaded")


def apply_supplier_cost_config(suppliers: list[Supplier], config: "SimulationConfig") -> None:
    """Apply the configured cost choices to the loaded suppliers' production costs.

    Args:
        suppliers: The suppliers loaded from the prepared fixtures.
        config: The simulation configuration.

    Notes:
        Mines get mine_price_by_year (with iron ore premiums) or mine_cost_by_year (without),
        per config.use_iron_ore_premiums. Scrap suppliers (empty mine dictionaries) get
        config.initial_scrap_production_cost for every year, replacing the placeholder written
        at data preparation; the annual repricing in handlers.py overwrites it from the second
        year onward.
    """
    for supplier in suppliers:
        if supplier.commodity == Commodities.SCRAP.value:
            supplier.production_cost_by_year = {
                year: config.initial_scrap_production_cost for year in supplier.production_cost_by_year
            }
        elif config.use_iron_ore_premiums and supplier.mine_price_by_year:
            supplier.production_cost_by_year = supplier.mine_price_by_year.copy()
        elif not config.use_iron_ore_premiums and supplier.mine_cost_by_year:
            supplier.production_cost_by_year = supplier.mine_cost_by_year.copy()


def check_baseload_lcoe_file(config: "SimulationConfig", lcoe_dir: Path) -> Optional[Path]:
    """
    Pick and open the baseload LCOE file a run's power mix needs, once, before the first year.

    Args:
        config: The run's configuration; ``boa_run_dir`` says whether ``lcoe_dir`` is a named run.
        lcoe_dir: The folder the run reads LCOE files from.

    Returns:
        The file, or None when the power mix has no baseload share and needs none.

    Raises:
        FileNotFoundError, ValueError: As ``boa_lcoe.pick_lcoe_file`` and ``boa_lcoe.open_lcoe_file``, so a
            missing or refused file stops the run before its first year.

    Notes:
        Logs the file with its BOA run and version at INFO, and traces it as the ``lcoe_source`` stage.
    """
    from .adapters.geospatial import boa_lcoe
    from .adapters.geospatial.geospatial_calculations import get_baseload_coverage

    baseload_coverage = get_baseload_coverage(config.geo_config.included_power_mix)
    if baseload_coverage == 0:
        return None
    lcoe_file = boa_lcoe.pick_lcoe_file(lcoe_dir, baseload_coverage, default_folder=config.boa_run_dir is None)
    with boa_lcoe.open_lcoe_file(lcoe_file, baseload_coverage) as lcoe_ds:
        logger.info(
            f"Baseload LCOE: {lcoe_file} (run {lcoe_ds.attrs.get('run', 'not stated')}, "
            f"BOA {lcoe_ds.attrs.get('boa_version', 'not stated')})"
        )
        energy_trace.lcoe_source(config.start_year, lcoe_file, lcoe_ds)
    return lcoe_file


def bootstrap_simulation(
    config: "SimulationConfig",
    repository: Optional[Repository] = None,  # Allow injecting a repository for testing
) -> "SimulationRunner":
    """
    Sets up the entire simulation environment from a configuration object.

    This factory is the single entry point for creating a runnable simulation,
    encapsulating all data loading, repository population, and dependency injection.
    """
    from .simulation import SimulationRunner
    from .logging_config import LoggingConfig

    # Configure logging from YAML early (before data loading emits logs)
    yaml_path = Path(__file__).parent.parent.parent / "logging_config.yaml"
    if yaml_path.exists():
        LoggingConfig.configure_from_yaml(str(yaml_path), config.log_level)
    else:
        LoggingConfig.configure_base_loggers()
    # Once per run, so a second run in the same process keeps nothing of the first
    energy_trace.configure(
        LoggingConfig.ENERGY_TRACE,
        LoggingConfig.ENERGY_TRACE_COUNTRIES,
        LoggingConfig.ENERGY_TRACE_PLANTS,
        config.output_dir,
    )

    # Seed Python and NumPy global RNGs. LP solver reads the same seed at solve time.
    random.seed(config.random_seed)
    np.random.seed(config.random_seed)
    logger.info(f"Random seed = {config.random_seed}")

    # If no repository is provided, create one from JSON files (production behavior)
    repository_json = None
    fixtures_dir = None  # Initialize to None

    if repository is None:
        # Use data_dir if provided, otherwise default to ./data
        data_dir = config.data_dir if config.data_dir else Path("./data")
        fixtures_dir = data_dir / "fixtures"

        if not fixtures_dir.exists():
            raise FileNotFoundError(f"Fixtures directory not found: {fixtures_dir}")

        logger.info(f"Using fixtures directory: {fixtures_dir}")
        demand_centers_path, suppliers_path = resolve_scenario_fixtures(
            fixtures_dir, config.chosen_demand_scenario, config.chosen_scrap_scenario
        )

        repository_json = JsonRepository(
            plant_lifetime=config.plant_lifetime,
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
            railway_costs_path=data_dir / "railway_costs.json",
            transport_emissions_path=fixtures_dir / "transport_emissions.json",
            biomass_availability_path=fixtures_dir / "biomass_availability.json",
            technology_emission_factors_path=fixtures_dir / "technology_emission_factors.json",
            fopex_path=fixtures_dir / "fopex.json",
            carbon_border_mechanisms_path=fixtures_dir / "carbon_border_mechanisms.json",
            fallback_material_costs_path=fixtures_dir / "fallback_material_costs.json",
            willingness_to_pay_path=fixtures_dir / "willingness_to_pay.json",
            capacity_pool_provinces_path=fixtures_dir / "capacity_pool_provinces.json",
            capacity_pool_technologies_path=fixtures_dir / "capacity_pool_technologies.json",
            capacity_pool_opening_credits_path=fixtures_dir / "capacity_pool_opening_credits.json",
            current_simulation_year=int(config.start_year),
        )

        # Validate metadata compatibility and log configuration
        validate_plant_lifetime_compatibility(config, repository_json)

        repository = InMemoryRepository()
        repository.plants.add_list(repository_json.plants.list())
        repository.demand_centers.add_list(repository_json.demand_centers.list())
        repository.suppliers.add_list(repository_json.suppliers.list())

        # Apply the iron-ore-premium choice and the initial scrap cost to supplier costs
        apply_supplier_cost_config(repository.suppliers.list(), config)

        # Plant groups setup from SimulationRunner.setup()
        plant_groups = []
        for pg in repository_json.plant_groups.list():
            plant_list = [repository.plants.get(p.plant_id) for p in pg.plants]
            plant_groups.append(PlantGroup(plant_group_id=pg.plant_group_id, plants=plant_list))
        repository.plant_groups.add_list(plant_groups)
        repository.plant_groups.add(PlantGroup(plant_group_id="indi", plants=[]))

        repository.trade_tariffs.add_list(repository_json.trade_tariffs.list())

    # China capacity policy: unbind any state a previous run in this process left,
    # then bind a fresh evaluator and pool when the config enables the policy
    configure_capacity_policy(config.capacity_policy, repository_json, start_year=int(config.start_year))
    # Global motions record every run, policy or not: always a fresh recorder
    bind_global_motions()

    # Create UoW
    uow = UnitOfWork(repository=repository)

    # Create Environment with basic constructor (let it initialize itself)
    if fixtures_dir:
        tech_switches_path = fixtures_dir / "tech_switches_allowed.csv"
    elif config.data_dir:
        # When repository is provided but we still need tech_switches
        tech_switches_path = config.data_dir / "fixtures" / "tech_switches_allowed.csv"
    else:
        tech_switches_path = None
    env = Environment(config=config, tech_switches_csv=tech_switches_path)
    # The new-site stages check prices against the run's inputs, which this environment holds
    energy_trace.attach_environment(env)

    # Initialise GeoDataPaths if data_dir is available, before the data loads: the hydrogen precompute reads the
    # baseload LCOE file checked here
    baseload_lcoe_file: Optional[Path] = None
    if config.data_dir:
        from .domain.models import GeoDataPaths

        # Use DataPathResolver to get actual paths
        path_resolver = DataPathResolver(data_directory=config.data_dir)

        # Check what actually exists and set paths accordingly
        terrain_path = (
            path_resolver.terrain_nc_path if path_resolver.terrain_nc_path.exists() else config.data_dir / "terrain.nc"
        )
        rail_distance_path = (
            path_resolver.rail_distance_nc_path
            if path_resolver.rail_distance_nc_path.exists()
            else config.data_dir / "rail_distance.nc"
        )

        env.geo_paths = GeoDataPaths(
            data_dir=config.data_dir,
            geo_plots_dir=(
                config.output_dir / "plots" / "GEO"
                if config.output_dir
                else config.data_dir / "output" / "plots" / "GEO"
            )
            if config.plot_geo
            else None,
            terrain_nc_path=terrain_path,
            rail_distance_nc_path=rail_distance_path,
            railway_capex_csv_path=config.data_dir / "railway_capex.csv",
            lcoh_capex_csv_path=config.data_dir / "lcoh_capex.csv",
            regional_energy_prices_xlsx=config.data_dir / "regional_energy_prices.xlsx",
            countries_shapefile_dir=path_resolver.countries_shapefile_dir,
            disputed_areas_shapefile_dir=config.data_dir / "ne_10m_admin_0_disputed_areas",
            admin1_shapefile_dir=path_resolver.admin1_shapefile_dir,
            baseload_lcoe_dir=config.boa_run_dir if config.boa_run_dir is not None else path_resolver.baseload_lcoe_dir,
            static_layers_dir=config.data_dir / "outputs" / "GEO",  # Use outputs/GEO for static layers
            landtype_percentage_path=path_resolver.landtype_percentage_nc_path
            if path_resolver.landtype_percentage_nc_path.exists()
            else config.data_dir / "landtype_percentage.nc",
        )
        baseload_lcoe_file = check_baseload_lcoe_file(config, env.geo_paths.baseload_lcoe_dir)

    # Load all the data into the environment using the initiate methods
    if repository_json:
        # Initialize country mappings first as it's needed by other methods
        env.initiate_country_mappings(country_mappings=repository_json.country_mappings.get_all())

        env.initiate_fopex(repository_json.fopex.list())
        env.initiate_demand_dicts(repository.demand_centers.list())
        env.initiate_carbon_costs(carbon_costs=repository_json.carbon_costs.list())
        from .domain.constants import Year

        def _normalise_cost_series(series):
            data = series.carbon_cost if hasattr(series, "carbon_cost") else series
            normalised = {}
            for key, value in data.items():
                try:
                    year_key = Year(int(key))
                except (TypeError, ValueError):
                    year_key = key
                normalised[year_key] = float(value)
            return normalised

        env.carbon_costs = {iso3: _normalise_cost_series(series) for iso3, series in env.carbon_costs.items()}
        env.initiate_input_costs(input_costs_list=repository_json.input_costs.list())
        env.initiate_dynamic_feedstocks(feedstocks=repository_json.primary_feedstocks.list())
        env.validate_reductant_material_invariance()
        env.initiate_techno_economic_details(capex_list=repository_json.capex.list())
        env.initiate_capex_subsidies(subsidies=repository_json.subsidies.list())
        env.initiate_opex_subsidies(subsidies=repository_json.subsidies.list())
        env.initiate_debt_subsidies(subsidies=repository_json.subsidies.list())
        env.initiate_energy_subsidies(subsidies=repository_json.subsidies.list())
        env.initiate_cost_of_capital(repository_json.cost_of_capital.list())
        env.initiate_grid_emissivity(emissivities=repository_json.region_emissivity.list())
        env.initiate_gas_coke_emissivity(emissivities=repository_json.region_emissivity.list())
        env.set_trade_tariffs(trade_tariffs=repository_json.trade_tariffs.list())
        _load_trqs(env, config.master_excel_path, repository_json.country_mappings.get_all())
        env.set_legal_process_connectors(legal_process_connectors=repository_json.legal_process_connectors.list())
        env.carbon_border_mechanisms = repository_json.carbon_border_mechanisms.list()
        _check_common_carbon_cost_series(env.carbon_border_mechanisms, env.carbon_costs)
        env.willingness_to_pay = repository_json.willingness_to_pay.list()
        env.railway_costs = repository_json.railway_costs.list()
        env.transport_emissions = repository_json.transport_emissions.list()
        env.transport_kpis = repository_json.transport_emissions.list()
        env.fallback_material_costs = repository_json.fallback_material_costs.list()
        env.propagate_grid_emissivity_to_furnace_groups(plants=repository.plants.list())

        # Validate fallback material costs were loaded - fail fast if missing
        if len(env.fallback_material_costs) == 0:
            raise ValueError(
                "No fallback material costs loaded from fixtures. "
                "Cannot run simulation - technology evaluations will be invalid. "
                "Ensure the master Excel file contains a 'Fallback material cost' sheet, "
                "or that fallback_material_costs.json is populated in the fixtures directory."
            )
        logger.info(f"Loaded {len(env.fallback_material_costs)} fallback material costs")

        env.default_metallic_charge_per_technology = _load_default_metallic_charge_per_technology(
            config_master_excel_path=config.master_excel_path,
            fixtures_dir=fixtures_dir,
        )
        # only the capacity map viewers read these, so a run without plots skips the workbook read
        if config.plots_dir is not None:
            env.plant_names, env.input_sources = _load_plant_names_and_sources(
                config_master_excel_path=config.master_excel_path,
                fixtures_dir=fixtures_dir,
            )
        env.initiate_hydrogen_efficiency(repository_json.hydrogen_efficiency.list())
        env.initiate_hydrogen_capex_opex(repository_json.hydrogen_capex_opex.list())
        from .adapters.geospatial import boa_lcoe, hydrogen_lcoe
        from .adapters.geospatial.geospatial_calculations import get_baseload_coverage

        baseload_coverage = get_baseload_coverage(config.geo_config.included_power_mix)
        if baseload_coverage > 0:
            if baseload_lcoe_file is None or env.geo_paths is None:
                raise ValueError(
                    f"Power mix '{config.geo_config.included_power_mix}' prices existing plants' hydrogen off the "
                    "baseload LCOE file, which needs config.data_dir"
                )
            # New sites lock the LCOE of their construction-start year, read from this grid
            env.initiate_baseload_lcoe_grid(boa_lcoe.load_lcoe_grid(baseload_lcoe_file, baseload_coverage))
            env.initiate_baseload_lcoe_by_geo_key(
                hydrogen_lcoe.baseload_lcoe_by_geo_key_series(
                    lcoe_file=baseload_lcoe_file,
                    coverage=baseload_coverage,
                    percentile=config.geo_config.hydrogen_lcoe_percentile,
                    years=env.hydrogen_price_years(),
                    geo_keys=[geo_key for geo_key in env.input_costs if geo_key is not None],
                    geo_paths=env.geo_paths,
                )
            )
        env.initiate_capped_hydrogen_costs_by_year()
        from .adapters.geospatial.geospatial_statistics import LCOH_EXISTING_PLANTS_FILE

        env.export_lcoh_existing_plants(config.output_dir / "data" / "LCOH" / LCOH_EXISTING_PLANTS_FILE)
        env.initiate_technology_emission_factors(repository_json.technology_emission_factors.list())

        # Load secondary feedstock constraints from biomass availability data
        _load_secondary_feedstock_constraints(env, repository_json)
        _load_aggregated_metallic_charge_constraints(env, fixtures_dir)

        # Initialize virgin iron demand (required for PlantAgentsModel)
        env.initialize_virgin_iron_demand(
            world_suppliers_list=repository_json.suppliers.list(), steel_demand_dict=env.demand_dict
        )

        # Load green steel grades if available
        if fixtures_dir is not None:
            green_steel_path = fixtures_dir / "green_steel_grades.json"
        else:
            green_steel_path = None

        if green_steel_path is not None and green_steel_path.exists():
            logger.info(f"[BOOTSTRAP] Loading green steel grades from {green_steel_path}")
            import json
            from steelo.domain.models import GreenSteelGrade

            with open(green_steel_path, "r") as f:
                grades_data = json.load(f)
                green_steel_grades = {}
                for level_str, grade_dict in grades_data.items():
                    level = int(level_str)
                    green_steel_grades[level] = GreenSteelGrade(
                        level=grade_dict["level"], name=grade_dict["name"], b=grade_dict["b"], m=grade_dict["m"]
                    )
                env.initiate_green_steel_grades(green_steel_grades)
                logger.info(f"[BOOTSTRAP] Loaded {len(green_steel_grades)} green steel grade definitions")
        else:
            logger.info(f"[BOOTSTRAP] No green steel grades file found at {green_steel_path}")
    else:
        # For test repositories, initialize country mappings if provided
        if hasattr(repository, "country_mappings") and repository.country_mappings:
            env.initiate_country_mappings(country_mappings=repository.country_mappings)
        # Initialize cost of capital if provided
        if hasattr(repository, "cost_of_capital") and repository.cost_of_capital:
            env.initiate_cost_of_capital(repository.cost_of_capital)
        # Initialize empty secondary feedstock constraints for test repositories
        env.initiate_secondary_feedstock_constraints([])
        env.initiate_aggregated_metallic_charge_constraints([])

    # Set configuration attributes
    # Note: global_bf_ban removed - now handled via allowed_techs system
    env.output_dir = config.output_dir

    # Initialize plot paths
    if config.output_dir:
        from .domain.models import PlotPaths

        plots_dir = config.output_dir / "plots"
        pam_plots_dir = plots_dir / "PAM"
        geo_plots_dir = plots_dir / "GEO" if config.plot_geo else None
        tm_plots_dir = plots_dir / "TM" if config.plot_tm else None

        # Create the directories
        plots_dir.mkdir(parents=True, exist_ok=True)
        pam_plots_dir.mkdir(parents=True, exist_ok=True)
        if geo_plots_dir is not None:
            geo_plots_dir.mkdir(parents=True, exist_ok=True)
        if tm_plots_dir is not None:
            tm_plots_dir.mkdir(parents=True, exist_ok=True)

        env.plot_paths = PlotPaths(
            plots_dir=plots_dir,
            pam_plots_dir=pam_plots_dir,
            geo_plots_dir=geo_plots_dir,
            tm_plots_dir=tm_plots_dir,
        )

    # Calculate initial state using Environment methods
    env.calculate_demand()
    env.update_regional_capacity(repository.plants.list())
    env.update_capex_reduction_ratios()
    # Only update capex if we have capex data initialized
    if env.name_to_capex:
        env.update_capex()

    # set cost of debt in furnace groups
    for plant in repository.plants.list():
        for furnace_group in plant.furnace_groups:
            tech_name = furnace_group.technology.name
            cost_of_debt = env.cost_of_debt_by_tech.get(plant.location.iso3, {}).get(tech_name)
            if cost_of_debt is None:
                # For test repositories only (InMemoryRepository), use a default cost of debt if not initialized
                if isinstance(repository, InMemoryRepository):
                    cost_of_debt = 0.05  # Default 5% cost of debt for tests
                else:
                    raise ValueError(f"Cost of debt not found for ISO3/tech: {plant.location.iso3}/{tech_name}")
            furnace_group.set_cost_of_debt(cost_of_debt=cost_of_debt, cost_of_debt_no_subsidy=cost_of_debt)

    # Set CAPEX in furnace groups (existing logic from current bootstrap)
    iso3_to_region_mapping = env.country_mappings.iso3_to_region() if env.country_mappings else {}
    # Only update capex in furnace groups if we have capex data
    if env.name_to_capex and "greenfield" in env.name_to_capex:
        for plant in repository.plants.list():
            for furnace_group in plant.furnace_groups:
                if furnace_group.technology.product.lower() in set(env.technology_to_product.values()):
                    if plant.location.iso3 not in iso3_to_region_mapping:
                        logger.warning(
                            f"ISO3 code {plant.location.iso3} not found in mapping "
                            f"for plant {plant.plant_id}, skipping capex update"
                        )
                        continue
                    region = iso3_to_region_mapping[plant.location.iso3]
                    tech_name = furnace_group.technology.name

                    if (
                        region in env.name_to_capex["greenfield"]
                        and tech_name in env.name_to_capex["greenfield"][region]
                    ):
                        capex = env.name_to_capex["greenfield"][region][tech_name]
                        if furnace_group.technology.capex_type == "brownfield":
                            capex *= env.capex_renovation_share[tech_name]
                        furnace_group.set_technology_capex(capex=capex, capex_no_subsidy=capex)

    # Set input costs and feedstocks in furnace groups
    env.set_input_cost_in_furnace_groups(world_plants=repository.plants.list())
    if env.dynamic_feedstocks:
        env.set_primary_feedstocks_in_furnace_groups(world_plants=repository.plants.list())

    # Create message bus
    bus = bootstrap(uow=uow, env=env, config=config)

    # Create simulation runner
    return SimulationRunner(bus=bus, config=config)


def _resolve_fallback_bom_excel_path(
    *,
    config_master_excel_path: Path | str | None,
    fixtures_dir: Path | None,
) -> Path | None:
    """Resolve the Excel workbook used to load fallback BOM definitions.

    Prefer the explicitly configured master Excel path. Fall back to discovery
    in the prepared-data directory to preserve backwards compatibility.
    """
    if config_master_excel_path:
        configured = Path(config_master_excel_path)
        if configured.exists():
            return configured

    if fixtures_dir:
        resolver = DataPathResolver(fixtures_dir.parent)
        discovered = resolver.fallback_bom_excel_path
        if discovered.exists():
            return discovered

        logger.warning(
            "Master workbook for fallback BOM definitions not found at %s. Default metallic charges will remain empty.",
            discovered,
        )
        return None

    logger.warning(
        "No fixtures directory available to resolve fallback BOM workbook. Default metallic charges will remain empty."
    )
    return None


def _load_default_metallic_charge_per_technology(
    *,
    config_master_excel_path: Path | str | None,
    fixtures_dir: Path | None,
) -> dict[str, str]:
    """Load default metallic charge mappings from the fallback BOM definitions sheet."""
    master_excel_path = _resolve_fallback_bom_excel_path(
        config_master_excel_path=config_master_excel_path,
        fixtures_dir=fixtures_dir,
    )
    if master_excel_path is None:
        return {}

    from .adapters.dataprocessing.excel_reader import read_fallback_bom_definitions

    logger.info("Loading fallback BOM definitions from: %s", master_excel_path)
    try:
        mapping = read_fallback_bom_definitions(master_excel_path)
    except Exception as exc:
        logger.warning(
            "Could not load fallback BOM definitions from %s: %s. "
            "New technologies such as MOE or E-WIN will rely on hardcoded averages (no energy costs).",
            master_excel_path,
            exc,
        )
        return {}

    logger.info("Loaded default metallic charge mapping entries: %d", len(mapping))
    return mapping


def _load_plant_names_and_sources(
    *,
    config_master_excel_path: Path | str | None,
    fixtures_dir: Path | None,
) -> tuple[dict[str, str], list[str]]:
    """Load plant names and the input data sources from the master's Furnace units sheet.

    Args:
        config_master_excel_path: The configured master Excel path, if any.
        fixtures_dir: The prepared fixtures directory, used to discover the workbook
            when no configured path exists.

    Returns:
        ``(plant_names, input_sources)``: ``{plant_id: plant_name}`` and the distinct
        values of the sheet's ``source`` column, most rows first. ``({}, [])`` (with
        a warning) when the workbook, the sheet or one of the columns is missing.

    Notes:
        Only the capacity map viewers use these, for their plant labels and source
        line, so a missing sheet must not stop the run. The workbook is resolved at
        start-up, so it can differ from the one a cached data preparation was built
        from; that affects labels only, never the model.
    """
    master_excel_path = _resolve_fallback_bom_excel_path(
        config_master_excel_path=config_master_excel_path,
        fixtures_dir=fixtures_dir,
    )
    if master_excel_path is None:
        logger.warning("No master workbook to read plant names from. The capacity maps will label plants by id.")
        return {}, []

    import pandas as pd

    try:
        units = pd.read_excel(
            master_excel_path, sheet_name="Furnace units", usecols=["plant_id", "plant_name", "source"]
        )
    except Exception as exc:
        logger.warning(
            "Could not load plant names from the Furnace units sheet of %s: %s. "
            "The capacity maps will label plants by id.",
            master_excel_path,
            exc,
        )
        return {}, []

    named = units.dropna(subset=["plant_name"])
    plant_names = {str(plant_id): str(name) for plant_id, name in zip(named["plant_id"], named["plant_name"])}
    input_sources = [str(source) for source in units["source"].value_counts().index]
    logger.info("Loaded %d plant names and input sources %s", len(plant_names), input_sources)
    return plant_names, input_sources
