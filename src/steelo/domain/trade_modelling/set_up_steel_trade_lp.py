from typing import Any, TYPE_CHECKING
import logging
import math
from steelo.adapters.repositories import InMemoryRepository, Repository
from steelo.domain.models import (
    Year,
    Location,
    FurnaceGroup,
    CommodityAllocations,
    TradeTariff,
    HistoricTradeFlows,
    LegalProcessConnector,
    AggregatedMetallicChargeConstraint,
    CountryMapping,
    Volumes,
    TransportKPI,
    Environment,
    Supplier,
)
import steelo.domain.trade_modelling.trade_lp_modelling as tlp
from steelo.service_layer.message_bus import MessageBus
from steelo.adapters.geospatial.geospatial_toolbox import haversine_distance

if TYPE_CHECKING:
    from steelo.simulation import SimulationConfig
from collections import Counter, defaultdict
import pyomo.environ as pyo
from steelo.domain.constants import LP_TOLERANCE, PLACEHOLDER_SUPPLIER_ISO3, T_TO_KT


def _ensure_secondary_feedstock_supplier(
    repository: Repository,
    *,
    supplier_id: str,
    commodity: str,
    location: Location,
    capacity: float,
    year: Year,
) -> Supplier:
    """
    Guarantee that a synthetic supplier exists for secondary feedstock constraints.

    The LP injects virtual supply process centers (e.g. ``bio_pci_supply_process_center``) so the
    constraint can be enforced. Downstream, those nodes must map to Supplier objects when
    allocations are translated back into domain entities. We therefore create (or update) an
    in-memory Supplier with the matching identifier and per-year capacity.
    """
    capacity_as_volume = Volumes(capacity)
    try:
        supplier = repository.suppliers.get(supplier_id)
    except KeyError:
        # Create constant production cost dictionary for all years in simulation horizon
        # Synthetic source: no additional cost beyond LP allocation costs
        from steelo.adapters.dataprocessing.excel_reader import EXCEL_READER_START_YEAR, EXCEL_READER_END_YEAR

        production_cost_by_year = {Year(y): 0.0 for y in range(EXCEL_READER_START_YEAR, EXCEL_READER_END_YEAR + 1)}

        supplier = Supplier(
            supplier_id=supplier_id,
            location=location,
            commodity=commodity,
            capacity_by_year={year: capacity_as_volume},
            production_cost_by_year=production_cost_by_year,
            mine_cost_by_year={},
            mine_price_by_year={},
        )
        add_method = getattr(repository.suppliers, "add", None)
        if callable(add_method):
            add_method(supplier)
        else:
            if hasattr(repository.suppliers, "data"):
                repository.suppliers.data[supplier_id] = supplier
            if hasattr(repository.suppliers, "items"):
                repository.suppliers.items.append(supplier)
    else:
        supplier.capacity_by_year[year] = capacity_as_volume
    return supplier


def _process_variant_name(technology_name: str, chosen_reductant: str) -> str:
    """Unique Process name per (technology, reductant).

    Falls back to the plain technology name when no reductant distinguishes this FG,
    matching today's behavior for technologies without reductant variance.
    """
    return f"{technology_name}_{chosen_reductant}" if chosen_reductant else technology_name


def get_relevant_feedstocks_for_meta_fg(meta_fg) -> list:
    """Feedstocks of a meta-furnace-group's dynamic business case that match its chosen reductant.

    No filtering is applied when chosen_reductant is unset or "unknown".
    """
    if meta_fg.dynamic_business_case is None:
        return []
    if meta_fg.chosen_reductant and meta_fg.chosen_reductant != "unknown":
        return [fs for fs in meta_fg.dynamic_business_case if fs.reductant == meta_fg.chosen_reductant]
    return meta_fg.dynamic_business_case


def build_energy_costs_per_input(furnace_group: FurnaceGroup) -> dict[str, float]:
    """Per-facility energy cost per ton of *input*, keyed by metallic charge commodity name.

    Used to override the shared technology-wide Process BOM's energy_cost (which is baked in
    from whichever furnace group first built that Process) with this specific furnace group's
    own energy costs.
    """
    fg_energy = furnace_group.energy_vopex_by_input
    return {
        pf.metallic_charge: fg_energy[pf.metallic_charge] / pf.required_quantity_per_ton_of_product
        for pf in furnace_group.effective_primary_feedstocks
        if isinstance(pf.metallic_charge, str)
        and pf.metallic_charge in fg_energy
        and pf.required_quantity_per_ton_of_product
    }


def build_energy_costs_per_input_for_meta_fg(meta_fg) -> dict[str, float]:
    """Capacity-weighted-average analogue of build_energy_costs_per_input for a clustered MetaFurnaceGroup."""
    energy_costs = meta_fg.weighted_avg_energy_costs
    return {
        pf.metallic_charge: energy_costs[pf.metallic_charge] / pf.required_quantity_per_ton_of_product
        for pf in get_relevant_feedstocks_for_meta_fg(meta_fg)
        if isinstance(pf.metallic_charge, str)
        and pf.metallic_charge in energy_costs
        and pf.required_quantity_per_ton_of_product
    }


def create_process_from_furnace_group(
    furnace_group: FurnaceGroup, lp_model: tlp.TradeLPModel, config: "SimulationConfig"
) -> tlp.Process:
    """Create a production process from a furnace group for the LP model.

    Converts a furnace group's technology and feedstock specifications into a Process object
    with a bill of materials (BOM). Each primary feedstock becomes a BOMElement with input ratios,
    minimum/maximum shares, secondary feedstocks, and energy costs.

    Args:
        furnace_group: The furnace group containing technology and feedstock specifications
        lp_model: The trade LP model to add BOM elements to (reuses existing BOMs if found)
        config: Simulation configuration containing primary products list

    Returns:
        Process object of type PRODUCTION with bill of materials for the technology

    Notes:
        - Returns empty process if furnace group has no dynamic business case
        - Skips feedstocks with NaN metallic charge values
        - Logs warnings for feedstocks with no primary outputs
        - Raises ValueError if required_quantity_per_ton_of_product is None
        - Adds new BOMElements to lp_model for reuse across furnace groups
    """
    logger = logging.getLogger(f"{__name__}.create_process_from_furnace_group")
    boms = []
    if furnace_group.technology.dynamic_business_case is None:
        return tlp.Process(
            name=_process_variant_name(furnace_group.technology.name, furnace_group.chosen_reductant),
            technology=furnace_group.technology.name,
            type=tlp.ProcessType.PRODUCTION,
            bill_of_materials=[],
        )
    for primary_feedstock in furnace_group.effective_primary_feedstocks:
        try:
            bom = lp_model.get_bom_element(primary_feedstock.name)
        except StopIteration:
            # having issues with nan values in the dynamic business cases feedstock, have to filter them out
            if type(primary_feedstock.metallic_charge) is float:
                continue
            primary_commodities = list(primary_feedstock.get_primary_outputs(config.primary_products).keys())
            # Log warning and skip this feedstock if it has no primary outputs
            if len(primary_commodities) == 0:
                logger.warning(
                    f"WARNING: Feedstock {primary_feedstock.name} has no primary outputs. "
                    f"Outputs: {list(primary_feedstock.outputs.keys())}, "
                    f"Primary products considered: {config.primary_products}. "
                    "Skipping this feedstock."
                )
                continue
            else:
                logger.info(
                    f"Feedstock {primary_feedstock.name} has primary outputs: {primary_commodities} "
                    f"(from total outputs: {list(primary_feedstock.outputs.keys())})"
                )
            if primary_feedstock.required_quantity_per_ton_of_product is None:
                raise ValueError(
                    f"Required quantity per ton of product is None for feedstock {primary_feedstock.name}. It's outputs are: {primary_feedstock.outputs.keys()}"
                )
            req_qty = primary_feedstock.required_quantity_per_ton_of_product
            # The sheet states secondary feedstocks, energy and carbon outputs per tonne of PRODUCT; the LP's
            # dependent-commodity constraint multiplies the ratio by the primary INPUT flow, so divide by req_qty
            dependent_commodities = {}
            for sec_feedstock, amount in primary_feedstock.secondary_feedstock.items():
                dependent_commodities[tlp.Commodity(name=sec_feedstock)] = amount / req_qty
            for en_req, amount in primary_feedstock.energy_requirements.items():
                dependent_commodities[tlp.Commodity(name=en_req)] = amount / req_qty
            # A carbon output without a supply process (no constraint configured) gets no allocation
            # variable, so its equality constraint is skipped harmlessly
            for co_key, co_amount in (primary_feedstock.carbon_outputs or {}).items():
                if co_amount:  # skip zero-valued outputs — no LP effect and avoids noisy warnings
                    dependent_commodities[tlp.Commodity(name=co_key)] = co_amount / req_qty

            output_commodities = [tlp.Commodity(name=oc) for oc in primary_commodities]

            # energy_vopex_by_input is calculated as $ per ton of OUTPUT (from dynamic business case)
            # but we need $ per ton of INPUT for the trade model edges (which flow in input commodity units)
            # So we divide by required_quantity_per_ton_of_product to convert from per-ton-output to per-ton-input
            energy_cost_per_ton_output = (
                furnace_group.energy_vopex_by_input[primary_feedstock.metallic_charge]
                if primary_feedstock.metallic_charge in furnace_group.energy_vopex_by_input
                else 0
            )
            energy_cost_per_ton_input = (
                energy_cost_per_ton_output / primary_feedstock.required_quantity_per_ton_of_product
            )

            bom = tlp.BOMElement(
                name=primary_feedstock.name,
                commodity=tlp.Commodity(name=primary_feedstock.metallic_charge),
                output_commodities=output_commodities,
                parameters={
                    tlp.MaterialParameters.INPUT_RATIO.value: primary_feedstock.required_quantity_per_ton_of_product,
                    tlp.MaterialParameters.MAXIMUM_RATIO.value: primary_feedstock.maximum_share_in_product
                    if primary_feedstock.maximum_share_in_product != 1.0
                    else None,  # Only set max ratio if it's less than 100% to avoid redundant constraints
                    tlp.MaterialParameters.MINIMUM_RATIO.value: primary_feedstock.minimum_share_in_product
                    if primary_feedstock.minimum_share_in_product != 0.0
                    else None,  # Only set min ratio if it's greater than 0% to avoid redundant constraints
                },
                dependent_commodities=dependent_commodities,
                energy_cost=energy_cost_per_ton_input,
            )
            lp_model.add_bom_elements([bom])
        boms.append(bom)
    process = tlp.Process(
        name=_process_variant_name(furnace_group.technology.name, furnace_group.chosen_reductant),
        technology=furnace_group.technology.name,
        type=tlp.ProcessType.PRODUCTION,
        bill_of_materials=boms,
    )
    return process


def create_process_from_meta_furnace_group(
    meta_fg, lp_model: tlp.TradeLPModel, config: "SimulationConfig"
) -> tlp.Process:
    """Create a production process from a meta-furnace group for the LP model.

    Similar to create_process_from_furnace_group but adapted for clustered MetaFurnaceGroup objects.
    Uses the dynamic business case from the cluster (should be identical across all constituent FGs)
    and capacity-weighted average energy costs.

    Args:
        meta_fg: MetaFurnaceGroup containing aggregated technology and feedstock specifications
        lp_model: The trade LP model to add BOM elements to (reuses existing BOMs if found)
        config: Simulation configuration containing primary products list

    Returns:
        Process object of type PRODUCTION with bill of materials for the technology

    Notes:
        - Returns empty process if meta_fg has no dynamic business case
        - Skips feedstocks with NaN metallic charge values
        - Logs warnings for feedstocks with no primary outputs
        - Raises ValueError if required_quantity_per_ton_of_product is None
        - Uses capacity-weighted average energy costs from meta_fg.weighted_avg_energy_costs
        - All constituent FGs in cluster should have identical dynamic_business_case structure
    """
    logger = logging.getLogger(f"{__name__}.create_process_from_meta_furnace_group")
    boms = []

    if meta_fg.dynamic_business_case is None:
        return tlp.Process(
            name=_process_variant_name(meta_fg.technology_name, meta_fg.chosen_reductant),
            technology=meta_fg.technology_name,
            type=tlp.ProcessType.PRODUCTION,
            bill_of_materials=[],
        )

    relevant_feedstocks = get_relevant_feedstocks_for_meta_fg(meta_fg)

    for primary_feedstock in relevant_feedstocks:
        try:
            bom = lp_model.get_bom_element(primary_feedstock.name)
        except StopIteration:
            # Filter out NaN metallic charge values
            if type(primary_feedstock.metallic_charge) is float:
                continue

            primary_commodities = list(primary_feedstock.get_primary_outputs(config.primary_products).keys())

            # Log warning and skip this feedstock if it has no primary outputs
            if len(primary_commodities) == 0:
                logger.warning(
                    f"WARNING: Feedstock {primary_feedstock.name} has no primary outputs. "
                    f"Outputs: {list(primary_feedstock.outputs.keys())}, "
                    f"Primary products considered: {config.primary_products}. "
                    "Skipping this feedstock."
                )
                continue
            else:
                logger.info(
                    f"Feedstock {primary_feedstock.name} has primary outputs: {primary_commodities} "
                    f"(from total outputs: {list(primary_feedstock.outputs.keys())})"
                )

            if primary_feedstock.required_quantity_per_ton_of_product is None:
                raise ValueError(
                    f"Required quantity per ton of product is None for feedstock {primary_feedstock.name}. "
                    f"Its outputs are: {primary_feedstock.outputs.keys()}"
                )
            req_qty = primary_feedstock.required_quantity_per_ton_of_product
            # The sheet states secondary feedstocks, energy and carbon outputs per tonne of PRODUCT; the LP's
            # dependent-commodity constraint multiplies the ratio by the primary INPUT flow, so divide by req_qty
            dependent_commodities = {}
            for sec_feedstock, amount in primary_feedstock.secondary_feedstock.items():
                dependent_commodities[tlp.Commodity(name=sec_feedstock)] = amount / req_qty
            for en_req, amount in primary_feedstock.energy_requirements.items():
                dependent_commodities[tlp.Commodity(name=en_req)] = amount / req_qty
            # A carbon output without a supply process (no constraint configured) gets no allocation
            # variable, so its equality constraint is skipped harmlessly
            for co_key, co_amount in (primary_feedstock.carbon_outputs or {}).items():
                if co_amount:  # skip zero-valued outputs — no LP effect and avoids noisy warnings
                    dependent_commodities[tlp.Commodity(name=co_key)] = co_amount / req_qty

            output_commodities = [tlp.Commodity(name=oc) for oc in primary_commodities]

            # Get capacity-weighted average energy cost for this metallic charge
            # energy_vopex_by_input is in $ per ton of OUTPUT
            # need to convert to $ per ton of INPUT by dividing by required_quantity_per_ton_of_product
            energy_cost_per_ton_output = meta_fg.weighted_avg_energy_costs.get(primary_feedstock.metallic_charge, 0.0)
            energy_cost_per_ton_input = (
                energy_cost_per_ton_output / primary_feedstock.required_quantity_per_ton_of_product
            )

            bom = tlp.BOMElement(
                name=primary_feedstock.name,
                commodity=tlp.Commodity(name=primary_feedstock.metallic_charge),
                output_commodities=output_commodities,
                parameters={
                    tlp.MaterialParameters.INPUT_RATIO.value: primary_feedstock.required_quantity_per_ton_of_product,
                    tlp.MaterialParameters.MAXIMUM_RATIO.value: primary_feedstock.maximum_share_in_product
                    if primary_feedstock.maximum_share_in_product != 1.0
                    else None,
                    tlp.MaterialParameters.MINIMUM_RATIO.value: primary_feedstock.minimum_share_in_product
                    if primary_feedstock.minimum_share_in_product != 0.0
                    else None,
                },
                dependent_commodities=dependent_commodities,
                energy_cost=energy_cost_per_ton_input,
            )
            lp_model.add_bom_elements([bom])
        boms.append(bom)

    process = tlp.Process(
        name=_process_variant_name(meta_fg.technology_name, meta_fg.chosen_reductant),
        technology=meta_fg.technology_name,
        type=tlp.ProcessType.PRODUCTION,
        bill_of_materials=boms,
    )
    return process


def add_furnace_groups_as_process_centers(
    repository, lp_model: tlp.TradeLPModel, config: "SimulationConfig", furnace_groups_override: list[Any] | None = None
):
    """Convert steel furnace groups into production process centers for the LP model.

    Creates ProcessCenter objects for each active furnace group in the repository. Each process
    center represents a production facility with its technology, capacity, location, and costs.
    Can accept either individual FurnaceGroup objects or clustered MetaFurnaceGroup objects.

    Args:
        repository: Repository containing plants with furnace groups
        lp_model: The trade LP model to add process centers to
        config: Simulation configuration with:
            - active_statuses: List of furnace statuses to include
            - capacity_limit: Safety factor to scale capacities (typically 0.95)
            - soft_minimum_capacity_share: Target minimum utilization
            - primary_products: List of primary products for BOM creation
        furnace_groups_override: Optional list of MetaFurnaceGroup objects to use instead
            of extracting from repository. When provided, uses clustered furnace groups.

    Notes:
        - Only includes furnace groups with status in config.active_statuses (when using repository)
        - Reuses Process objects across furnace groups with the same technology
        - Capacity is scaled by config.capacity_limit (e.g., 0.95 for 95% availability)
        - Production cost is the utilisation-independent trade carbon cost per tonne:
          furnace_group.trade_carbon_cost_per_unit or meta_fg.weighted_avg_carbon_cost
        - Creates new processes on-the-fly using create_process_from_furnace_group()
        - MetaFurnaceGroup objects use capacity-weighted centroid locations
    """
    process_centers = []

    if furnace_groups_override is not None:
        # Use provided meta-furnace groups
        logger = logging.getLogger(f"{__name__}.add_furnace_groups_as_process_centers")
        logger.info(f"Using {len(furnace_groups_override)} meta-furnace groups (clustered mode)")

        for meta_fg in furnace_groups_override:
            # Get or create process for this (technology, reductant) variant
            process = lp_model.get_process(_process_variant_name(meta_fg.technology_name, meta_fg.chosen_reductant))
            if process is None:
                logger.info(
                    f"Creating new process for technology: {meta_fg.technology_name}, dynamic_business_case: {meta_fg.dynamic_business_case}"
                )
                process = create_process_from_meta_furnace_group(meta_fg=meta_fg, lp_model=lp_model, config=config)
                logger.info(f"Created process {process.name} with {len(process.bill_of_materials)} BOMs")
                lp_model.add_processes([process])
            else:
                logger.info(f"Reusing existing process for technology: {meta_fg.technology_name}")

            process_center = tlp.ProcessCenter(
                name=meta_fg.meta_furnace_group_id,
                process=process,
                capacity=config.capacity_limit * meta_fg.total_capacity,
                location=meta_fg.location,  # This is the capacity-weighted centroid
                production_cost=meta_fg.weighted_avg_carbon_cost,
                soft_minimum_capacity=config.soft_minimum_capacity_share,
                energy_costs_per_input=build_energy_costs_per_input_for_meta_fg(meta_fg),
                emission_intensity=meta_fg.weighted_avg_emission_intensity,
                upstream_emission_intensity=meta_fg.weighted_avg_upstream_emission_intensity,
                upstream_carbon_cost_paid=meta_fg.weighted_avg_upstream_carbon_cost_paid,
            )
            logger.info(
                f"Created ProcessCenter {process_center.name} with capacity {process_center.capacity} and {len(process.bill_of_materials)} BOMs"
            )
            process_centers.append(process_center)
    else:
        # Original behavior: extract from repository
        for plant in repository.plants.list():
            for furnace_group in plant.furnace_groups:
                if furnace_group.status.lower() not in config.active_statuses:
                    continue

                process = lp_model.get_process(
                    _process_variant_name(furnace_group.technology.name, furnace_group.chosen_reductant)
                )
                if process is None:
                    process = create_process_from_furnace_group(
                        furnace_group=furnace_group, lp_model=lp_model, config=config
                    )
                    lp_model.add_processes([process])

                process_center = tlp.ProcessCenter(
                    name=furnace_group.furnace_group_id,
                    process=process,
                    capacity=config.capacity_limit * furnace_group.capacity,
                    location=plant.location,
                    production_cost=furnace_group.trade_carbon_cost_per_unit,
                    soft_minimum_capacity=config.soft_minimum_capacity_share,
                    energy_costs_per_input=build_energy_costs_per_input(furnace_group),
                    emission_intensity=furnace_group.trade_emission_intensity,
                    upstream_emission_intensity=furnace_group.upstream_emission_intensity,
                    upstream_carbon_cost_paid=furnace_group.upstream_carbon_cost_paid,
                )
                process_centers.append(process_center)

    lp_model.add_process_centers(process_centers)


def add_demand_centers_as_process_centers(repository, lp_model: tlp.TradeLPModel, year: Year):
    """Convert demand centers into demand process centers for the LP model.

    Creates a single shared demand Process and individual ProcessCenter objects for each
    demand center in the repository. The capacity of each process center equals the regional
    demand for the specified year.

    Args:
        repository: Repository containing demand centers
        lp_model: The trade LP model to add process centers to
        year: The year for which to retrieve demand quantities

    Notes:
        - Creates a single "demand" Process shared by all demand centers
        - Each demand center becomes a separate ProcessCenter
        - Capacity is set to demand_center.demand_by_year[year]
        - Location is set to demand_center.center_of_gravity
        - BOM contains steel demand commodity (steel → steel identity mapping)
    """
    demand_process_centers = []
    steel_demand_bom_element = tlp.BOMElement(
        name="steel_demand",
        commodity=tlp.Commodity(name="steel"),
        parameters={},
        output_commodities=[tlp.Commodity(name="steel")],
    )
    demand_process = tlp.Process(
        name="demand", type=tlp.ProcessType.DEMAND, bill_of_materials=[steel_demand_bom_element]
    )
    lp_model.add_processes([demand_process])
    for demand_center in repository.demand_centers.list():
        process_center = tlp.ProcessCenter(
            name=demand_center.demand_center_id,
            process=demand_process,
            capacity=demand_center.demand_by_year[year],
            location=demand_center.center_of_gravity,
        )
        demand_process_centers.append(process_center)

    lp_model.add_process_centers(demand_process_centers)


def add_suppliers_as_process_centers(repository, lp_model: tlp.TradeLPModel, year: Year, config: "SimulationConfig"):
    """Convert suppliers into supply process centers for the LP model.

    Creates one supply Process per commodity type and individual ProcessCenter objects for each
    supplier location. Handles both string and enum commodity types.

    Args:
        repository: Repository containing suppliers
        lp_model: The trade LP model to add process centers to
        year: The year for which to retrieve supply capacities
        config: Simulation configuration (currently unused but kept for consistency)

    Notes:
        - Creates one Process per commodity (e.g., "iron_ore_supply", "coal_supply")
        - Each supplier becomes a separate ProcessCenter
        - Capacity is set to supplier.capacity_by_year[year]
        - Production cost is set to supplier.production_cost_by_year[year]
        - Handles both string and enum commodity types via isinstance checks
        - Skips suppliers if their commodity's supply process is not found
    """
    logger = logging.getLogger(f"{__name__}.add_suppliers_as_process_centers")
    supply_process_centers = []
    supply_processes = []
    supplied_commodities = set([sup.commodity for sup in repository.suppliers.list()])
    # logger.debug(f"Suppliers found for commodities: {supplied_commodities}")

    for commodity in supplied_commodities:
        # Handle both string and enum types
        if isinstance(commodity, str):
            commodity_name = commodity
        else:
            commodity_name = commodity.value

        supply_com_bom_element = tlp.BOMElement(
            name=f"{commodity_name}_supply",
            commodity=tlp.Commodity(name=commodity_name),
            parameters={},
            output_commodities=[tlp.Commodity(name=commodity_name)],
        )
        supply_process = tlp.Process(
            name=f"{commodity_name}_supply",
            type=tlp.ProcessType.SUPPLY,
            bill_of_materials=[supply_com_bom_element],
        )
        supply_processes.append(supply_process)

    lp_model.add_processes(supply_processes)
    for supplier in repository.suppliers.list():
        # Handle both string and enum types for commodity
        if isinstance(supplier.commodity, str):
            commodity_name = supplier.commodity
        else:
            commodity_name = supplier.commodity.value
        supplier_process: tlp.Process | None = lp_model.get_process(f"{commodity_name}_supply")
        if supplier_process is None:
            continue
        capacity = supplier.capacity_by_year.get(year)
        if capacity is None:
            logger.warning(
                "Skipping supplier %s for year %s because no capacity is defined",
                supplier.supplier_id,
                year,
            )
            continue
        # Get production cost for this year, fallback to 0 if not defined
        production_cost = supplier.production_cost_by_year.get(year, 0.0)
        process_center = tlp.ProcessCenter(
            name=supplier.supplier_id,
            process=supplier_process,
            capacity=capacity,
            location=supplier.location,
            production_cost=production_cost,
        )
        supply_process_centers.append(process_center)

    lp_model.add_process_centers(supply_process_centers)


def enforce_trade_tariffs_on_allocations(
    message_bus: MessageBus, active_trade_tariffs: list[TradeTariff], lp_model: tlp.TradeLPModel
):
    """Apply trade tariffs (quotas and taxes) to the LP model allocations.

    Processes TradeTariff objects and converts them into quota and tax dictionaries that
    are added to the LP model. Supports absolute taxes, percentage-based taxes, and volume quotas.
    Handles wildcard countries and iron product mappings.

    Args:
        message_bus: Message bus with access to environment data (average_commodity_price_per_region)
        active_trade_tariffs: List of TradeTariff objects containing:
            - from_iso3: Source country code (or "*" for all)
            - to_iso3: Destination country code (or "*" for all)
            - commodity: Commodity name
            - quota: Volume limit (tons/year) or NaN
            - tax_absolute: Absolute tax ($/ton) or NaN
            - tax_percentage: Percentage tax (fraction) or NaN
        lp_model: The trade LP model to apply tariffs to

    Notes:
        - Iron products (hot_metal, pig_iron, dri) are mapped to "iron" for tariff lookup
        - Wildcards "*" expand to all relevant countries
        - Multiple tariffs on same route: quotas use minimum, taxes are summed
        - Percentage taxes calculated from average_commodity_price_per_region
        - NaN values are skipped
        - Tariff data added via lp_model.add_tariff_information(quota_dict, tax_dict)
    """
    logger = logging.getLogger(f"{__name__}.enforce_trade_tariffs_on_allocations")
    from steelo.domain.constants import IRON_PRODUCTS

    quota_dict: dict[tuple[str, str, str], float] = {}
    tax_dict: dict[tuple[str, str, str], float] = {}
    average_commodity_price_per_region = message_bus.env.average_commodity_price_per_region
    for trade_tariff in active_trade_tariffs:
        if trade_tariff.commodity is not None and trade_tariff.commodity.lower() in IRON_PRODUCTS:
            cost_commodity = "iron"
        else:
            cost_commodity = trade_tariff.commodity if trade_tariff.commodity is not None else ""
        if isinstance(trade_tariff.quota, float) and not (
            math.isnan(trade_tariff.quota) or trade_tariff.quota != trade_tariff.quota
        ):
            if (
                trade_tariff.from_iso3 or "unknown",
                trade_tariff.to_iso3 or "unknown",
                trade_tariff.commodity.lower() if trade_tariff.commodity is not None else "unknown",
            ) in quota_dict and quota_dict[
                (
                    trade_tariff.from_iso3 or "unknown",
                    trade_tariff.to_iso3 or "unknown",
                    trade_tariff.commodity.lower() if trade_tariff.commodity is not None else "unknown",
                )
            ] < trade_tariff.quota:
                continue  # Skip if the quota is already set and is less than the new one
            if trade_tariff.commodity is not None:
                quota_dict[
                    (
                        trade_tariff.from_iso3 or "unknown",
                        trade_tariff.to_iso3 or "unknown",
                        trade_tariff.commodity.lower(),
                    )
                ] = trade_tariff.quota
        if isinstance(trade_tariff.tax_absolute, float) and not (
            math.isnan(trade_tariff.tax_absolute) or trade_tariff.tax_absolute != trade_tariff.tax_absolute
        ):
            if (
                trade_tariff.from_iso3 or "unknown",
                trade_tariff.to_iso3 or "unknown",
                trade_tariff.commodity.lower() if trade_tariff.commodity is not None else "unknown",
            ) in tax_dict:
                # If the tax is already set, add the new tax to the existing one
                if trade_tariff.commodity is not None:
                    tax_dict[
                        (
                            trade_tariff.from_iso3 or "unknown",
                            trade_tariff.to_iso3 or "unknown",
                            trade_tariff.commodity.lower(),
                        )
                    ] += trade_tariff.tax_absolute
            else:
                # If the tax is not set, set it to the trade tariff tax
                if trade_tariff.commodity is not None:
                    tax_dict[
                        (
                            trade_tariff.from_iso3 or "unknown",
                            trade_tariff.to_iso3 or "unknown",
                            trade_tariff.commodity.lower(),
                        )
                    ] = trade_tariff.tax_absolute
        if isinstance(trade_tariff.tax_percentage, float) and not (
            math.isnan(trade_tariff.tax_percentage) or trade_tariff.tax_percentage != trade_tariff.tax_percentage
        ):
            if (cost_commodity, trade_tariff.from_iso3 or "unknown") in average_commodity_price_per_region:
                average_price = average_commodity_price_per_region[
                    (cost_commodity, trade_tariff.from_iso3 or "unknown")
                ]
                tax_dict[
                    (
                        trade_tariff.from_iso3 or "unknown",
                        trade_tariff.to_iso3 or "unknown",
                        trade_tariff.commodity.lower() if trade_tariff.commodity is not None else "unknown",
                    )
                ] = trade_tariff.tax_percentage * average_price
            elif trade_tariff.from_iso3 == "*":
                keys_of_region = [
                    (comm, iso3) for (comm, iso3) in average_commodity_price_per_region.keys() if comm == cost_commodity
                ]
                if len(keys_of_region) == 0:
                    logger.warning(f"cannot find average prices for {cost_commodity}")
                    continue
                else:
                    # Key by the tariff's own commodity, not the price family: a "pig_iron" tariff
                    # keyed as "iron" would also hit every other iron product
                    tariff_commodity = trade_tariff.commodity.lower() if trade_tariff.commodity is not None else ""
                    for comm, iso3 in keys_of_region:
                        tax_dict[(iso3 or "unknown", trade_tariff.to_iso3 or "unknown", tariff_commodity)] = (
                            trade_tariff.tax_percentage * average_commodity_price_per_region[(comm, iso3)]
                        )
            elif trade_tariff.to_iso3 == "*":
                # Universal export tariffs from specific country to all destinations
                if (cost_commodity, trade_tariff.from_iso3 or "unknown") in average_commodity_price_per_region:
                    average_price = average_commodity_price_per_region[
                        (cost_commodity, trade_tariff.from_iso3 or "unknown")
                    ]
                    # Apply tariff to exports from from_iso3 to all other countries
                    all_destination_countries = set()
                    for comm, iso3 in average_commodity_price_per_region.keys():
                        if comm == cost_commodity:
                            all_destination_countries.add(iso3)

                    for dest_iso3 in all_destination_countries:
                        if dest_iso3 != (trade_tariff.from_iso3 or "unknown"):  # Don't apply to domestic trade
                            tax_dict[
                                (
                                    trade_tariff.from_iso3 or "unknown",
                                    dest_iso3,
                                    trade_tariff.commodity.lower() if trade_tariff.commodity is not None else "unknown",
                                )
                            ] = trade_tariff.tax_percentage * average_price
                else:
                    logger.warning(
                        f"cannot find average price for {cost_commodity} in {trade_tariff.from_iso3 or 'unknown'}"
                    )
            elif cost_commodity == "*":
                keys_of_region = [
                    (comm, iso3)
                    for (comm, iso3) in average_commodity_price_per_region.keys()
                    if iso3 == (trade_tariff.from_iso3 or "unknown")
                ]
                if len(keys_of_region) == 0:
                    logger.warning(f"cannot find average prices for {trade_tariff.from_iso3 or 'unknown'}")
                    continue
                else:
                    # Keys use the price family ("iron", "steel"); potential_tariff_keys matches
                    # "iron" to every iron product on lookup
                    for comm, iso3 in keys_of_region:
                        tax_dict[(trade_tariff.from_iso3 or "unknown", trade_tariff.to_iso3 or "unknown", comm)] = (
                            trade_tariff.tax_percentage * average_commodity_price_per_region[(comm, iso3)]
                        )
    # Remove entries from tax_dict where the value is NaN or infinity
    tax_dict = {key: value for key, value in tax_dict.items() if not (math.isnan(value) or math.isinf(value))}
    lp_model.add_tariff_information(quota_dict=quota_dict, tax_dict=tax_dict)


def fix_to_zero_allocations_where_distance_doesnt_match_commodity(
    trade_lp: tlp.TradeLPModel, config: "SimulationConfig", env=None
):
    """Fix allocation variables to zero based on commodity-specific distance constraints.

    When clustering is enabled, hot commodities stay local according to
    ``geographical_clustering_scope``; cold commodities can be allocated anywhere:
        - ``iso3``: hot flows stay within a country; the radius is applied during disaggregation
        - ``plant_group``: hot flows stay within one cluster location key (the plant group, or
          the iso3 for owner-less clusters); no country check, radius applied during disaggregation
        - ``plant``: hot flows must lie within ``hot_metal_radius`` (no country check), so a
          BOF can draw from a BF at a neighbouring plant

    When clustering is disabled (backwards compatibility):
        - Applies distance-based restrictions for both hot and cold commodities
        - Hot metal can only travel short distances, cold products travel long distances

    Args:
        trade_lp: The trade LP model with allocation variables to constrain
        config: Simulation configuration with:
            - hot_metal_radius: Maximum distance for hot metal transport (km)
            - closely_allocated_products: Products limited to short distances (e.g., ["hot_metal"])
            - distantly_allocated_products: Products requiring longer distances (e.g., ["pig_iron", "steel"])
            - enable_furnace_group_clustering: Whether clustering is enabled (optional)

    Notes:
        - Variables are fixed using pyomo's .fix(0) method
        - This must be called after allocation variables are created but before solving
    """
    logger = logging.getLogger(f"{__name__}.fix_to_zero_allocations_where_distance_doesnt_match_commodity")

    # Check if clustering is enabled (defaults to False for backwards compatibility)
    enable_clustering = getattr(config, "enable_furnace_group_clustering", False)

    if enable_clustering:
        # Hot commodities stay local by clustering scope (see docstring); cold commodities go anywhere.
        clustering_scope = getattr(config, "geographical_clustering_scope", "iso3")
        pc_location_by_name = {pc.name: pc.location for pc in trade_lp.process_centers}

        # Under plant_group scope, map each meta-FG to its cluster location key: the plant group,
        # or the iso3 for clusters without one (unknown owner, or techs not affected by the radius)
        pc_name_to_location_key: dict[str, str] = {}
        if clustering_scope == "plant_group":
            meta_fgs = getattr(env, "meta_furnace_groups", None) if env is not None else None
            if meta_fgs:
                for mfg in meta_fgs:
                    pc_name_to_location_key[mfg.meta_furnace_group_id] = mfg.cluster_key.location_key

        blocked: Counter[str] = Counter()
        for from_pc_name, to_pc_name, comm in trade_lp.lp_model.allocation_variables:
            if comm not in config.closely_allocated_products:
                continue
            from_loc = pc_location_by_name.get(from_pc_name)
            to_loc = pc_location_by_name.get(to_pc_name)

            if clustering_scope == "plant":
                # Plant-keyed meta-FGs sit at their plant, so the radius applies directly
                if from_loc is None or to_loc is None:
                    reason = "missing-location"
                elif not (
                    haversine_distance([from_loc.lat, from_loc.lon, to_loc.lat, to_loc.lon]) <= config.hot_metal_radius
                ):
                    reason = "beyond-radius"
                else:
                    continue
            elif clustering_scope == "plant_group":
                # Hot flows stay inside one cluster location key; no radius, no country check
                from_key = pc_name_to_location_key.get(from_pc_name)
                to_key = pc_name_to_location_key.get(to_pc_name)
                if from_key is None or to_key is None:
                    reason = "missing-cluster-key"
                elif from_key != to_key:
                    reason = "cross-plant-group"
                else:
                    continue
            else:
                # iso3 scope: block when either country is unknown, or the flow crosses a border
                from_iso3 = from_loc.iso3 if from_loc is not None else None
                to_iso3 = to_loc.iso3 if to_loc is not None else None
                if from_iso3 is None or to_iso3 is None:
                    reason = "missing-iso3"
                elif from_iso3 != to_iso3:
                    reason = "cross-country"
                else:
                    continue

            trade_lp.lp_model.allocation_variables[(from_pc_name, to_pc_name, comm)].fix(0)
            blocked[reason] += 1

        logger.info(
            f"[LP HOT-METAL] Fixed to zero (clustering_scope={clustering_scope}, "
            f"radius={config.hot_metal_radius:.0f} km): {dict(blocked) or 'none'}"
        )

    else:
        # OLD BEHAVIOR: Distance-based fixing for backwards compatibility

        # Pre-compute distances if environment available for massive speedup
        hot_metal_pairs = None
        if hasattr(env, "precompute_distances_for_hot_metal_check"):
            hot_metal_pairs = env.precompute_distances_for_hot_metal_check(
                trade_lp.process_centers, config.hot_metal_radius
            )

        for from_pc, to_pc, comm in trade_lp.lp_model.allocation_variables:
            if hot_metal_pairs is not None:
                # Fast path: O(1) set membership check
                is_within_radius = (from_pc, to_pc) in hot_metal_pairs
            else:
                # Fallback: Original distance calculation
                distance = trade_lp.get_distance(from_pc, to_pc)
                is_within_radius = distance <= config.hot_metal_radius

            # if the distance is within our hot metal radius
            if is_within_radius:
                # and if the commodity is one that is usually transported over long distances
                if comm in config.distantly_allocated_products:
                    # Set the allocation to zero
                    trade_lp.lp_model.allocation_variables[(from_pc, to_pc, comm)].fix(0)
            else:  # if the distance is outside our hot metal radius
                # and the commodity can only be transported over short distances
                if comm in config.closely_allocated_products:
                    # Set the allocation to zero
                    trade_lp.lp_model.allocation_variables[(from_pc, to_pc, comm)].fix(0)

    return trade_lp


def resolve_destination_carbon_prices(
    env, mechanisms: list, country_mappings: dict[str, CountryMapping], year: int
) -> dict[str, float]:
    """Carbon price each destination country's border is priced at.

    Every country with a national series starts at that price. Each active mechanism prices the
    countries it covers at its bloc's series when it carries the common-price flag, else at their
    national series; a country covered by several mechanisms takes the highest of those. A member of
    a common-price bloc is therefore priced at the bloc's series even when its national price is higher.

    Args:
        env: Environment carrying the national and bloc carbon-price series.
        mechanisms: Carbon border mechanisms; inactive ones are ignored.
        country_mappings: ISO3 -> CountryMapping, used to resolve each mechanism's members.
        year: Simulation year.

    Returns:
        ISO3 -> price; a country without a series and without a common-price mechanism has no
        carbon policy and is absent.
    """
    logger = logging.getLogger(f"{__name__}.resolve_destination_carbon_prices")
    # Bloc rows share the series dict with the countries; only ISO3 codes are destinations
    prices = {code: env.carbon_price_for_year(code, Year(year)) for code in env.carbon_costs if len(code) == 3}
    covered: dict[str, float] = {}
    sources: list[str] = []
    for mechanism in mechanisms:
        if not mechanism.is_active(year):
            continue
        members = mechanism.get_applying_region_countries(country_mappings)
        if mechanism.common_carbon_cost:
            bloc_price = env.carbon_price_for_year(mechanism.applying_region_column, Year(year))
            candidates = {iso3: bloc_price for iso3 in members}
            sources.append(f"{mechanism.mechanism_name}=bloc:{mechanism.applying_region_column}")
        else:
            candidates = {iso3: prices[iso3] for iso3 in members if iso3 in prices}
            sources.append(f"{mechanism.mechanism_name}=national")
        for iso3, candidate in candidates.items():
            covered[iso3] = max(covered.get(iso3, candidate), candidate)
    prices.update(covered)
    logger.info(
        f"Carbon border price sources in {year}: {', '.join(sources) or 'none'}; P_d "
        + ", ".join(f"{iso3}={prices[iso3]:.2f}" for iso3 in ("DEU", "GBR", "CHN", "NOR") if iso3 in prices)
    )
    return prices


def adapt_allocation_costs_for_carbon_border_mechanisms(
    trade_lp: tlp.TradeLPModel,
    carbon_border_mechanisms: list,
    country_mappings: dict[str, CountryMapping],
    year: int,
    destination_prices: dict[str, float],
    export_rebates: bool = False,
) -> None:
    """Charge imports into carbon-border regions on embedded emissions at the destination carbon price.

    For each legal arc from a PRODUCTION centre the adjustment is ``max(0, E_s * P_d - C_s)`` when the
    destination sits in an active mechanism's applying set, where ``E_s`` is the source's own plus
    upstream direct emission intensity, ``C_s`` the carbon already paid on it and ``P_d`` the
    destination's price. With ``export_rebates`` the mirror ``min(0, E_s * P_d - C_s)`` is added when
    the source sits in an applying set. Both terms are evaluated on every arc and summed, so the result
    is independent of mechanism order.

    Args:
        trade_lp: The trade LP model whose allocation costs are adjusted in place.
        carbon_border_mechanisms: CarbonBorderMechanism objects; inactive ones are ignored.
        country_mappings: ISO3 -> CountryMapping, used to resolve each mechanism's applying set.
        year: Simulation year.
        destination_prices: ISO3 -> price the border is priced at, from resolve_destination_carbon_prices.
        export_rebates: Also rebate exports leaving an applying set; off by default.

    Notes:
        Two countries inside one applying set never adjust each other's flows, whatever other mechanisms
        cover either of them. Supplier sources are skipped: their production cost is a raw-material price.
        A destination without a price series has no policy and charges nothing. Non-zero adjustments are
        recorded in ``trade_lp.lp_model.carbon_border_charge`` for extraction onto Allocations.
    """
    logger = logging.getLogger(f"{__name__}.adapt_allocation_costs_for_carbon_border_mechanisms")
    applying_sets: list[set[str]] = []
    for mechanism in carbon_border_mechanisms:
        if not mechanism.is_active(year):
            continue
        applying_countries = mechanism.get_applying_region_countries(country_mappings)
        if not applying_countries:
            logger.warning(
                f"Mechanism {mechanism.mechanism_name}: no countries match region column "
                f"'{mechanism.applying_region_column}' — it adjusts nothing"
            )
            continue
        applying_sets.append(applying_countries)
    covered_countries: set[str] = set().union(*applying_sets) if applying_sets else set()

    charges: list[tuple[float, tuple[str, str, str], float, float, float]] = []
    rebates: list[tuple[float, tuple[str, str, str], float, float, float]] = []
    charged_per_destination: Counter[str] = Counter()
    unpriced_destinations: set[str] = set()
    for from_pc, to_pc, comm in trade_lp.legal_allocations:
        if from_pc.process.type == tlp.ProcessType.SUPPLY:
            continue
        from_iso3 = from_pc.location.iso3
        to_iso3 = to_pc.location.iso3
        if from_iso3 == to_iso3 or any(from_iso3 in members and to_iso3 in members for members in applying_sets):
            continue
        if to_iso3 in covered_countries and to_iso3 not in destination_prices:
            unpriced_destinations.add(to_iso3)
        # A destination without a price series has no carbon policy
        price = destination_prices.get(to_iso3, 0.0)
        embedded = from_pc.emission_intensity + from_pc.upstream_emission_intensity
        paid = from_pc.production_cost + from_pc.upstream_carbon_cost_paid
        diff = embedded * price - paid
        adjustment = 0.0
        if to_iso3 in covered_countries:
            adjustment += max(0.0, diff)
        if export_rebates and from_iso3 in covered_countries:
            adjustment += min(0.0, diff)
        if adjustment == 0.0:
            continue
        key = (from_pc.name, to_pc.name, comm.name)
        trade_lp.lp_model.allocation_costs[key] += adjustment
        trade_lp.lp_model.carbon_border_charge[key] = adjustment
        if adjustment > 0:
            charges.append((adjustment, key, embedded, paid, price))
            charged_per_destination[to_iso3] += 1
        else:
            rebates.append((adjustment, key, embedded, paid, price))

    for iso3 in sorted(unpriced_destinations):
        logger.warning(
            f"Destination {iso3} is inside a carbon border mechanism but has no carbon price series; imports are not charged"
        )
    for label, sample in (("charge", sorted(charges, reverse=True)[:20]), ("rebate", sorted(rebates)[:20])):
        for adjustment, key, embedded, paid, price in sample:
            logger.debug(
                f"{label} from={key[0]} to={key[1]} comm={key[2]} E={embedded:.3f} paid={paid:.2f} P_d={price:.2f} adjustment={adjustment:.2f}"
            )
    if charged_per_destination:
        logger.debug(f"charged arcs per destination: {dict(charged_per_destination.most_common())}")
    charge_values = [charge for charge, *_ in charges]
    logger.info(
        f"operation=carbon_border_adjustment year={year} mechanisms={len(applying_sets)} arcs_charged={len(charges)} "
        f"mean_charge_usd_t={(sum(charge_values) / len(charge_values)) if charge_values else 0.0:.2f} "
        f"max_charge_usd_t={max(charge_values) if charge_values else 0.0:.2f} arcs_rebated={len(rebates)} "
        f"export_rebates={export_rebates}"
    )


def log_carbon_border_outcomes(allocations: "tlp.Allocations", year: int) -> None:
    """Summarise the carbon border charges the solved allocations actually carry.

    Args:
        allocations: Solved LP-level allocations with ``carbon_border_charges``; imports into demand
            centres are therefore counted.
        year: Simulation year.
    """
    logger = logging.getLogger(f"{__name__}.log_carbon_border_outcomes")
    charges = allocations.carbon_border_charges or {}
    charged_arcs = rebated_arcs = 0
    charged_kt = charges_musd = rebates_musd = 0.0
    per_destination: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for key, charge in charges.items():
        volume = allocations.allocations[key]
        money_musd = charge * volume / 1e6
        if charge > 0:
            charged_arcs += 1
            charged_kt += volume * T_TO_KT
            charges_musd += money_musd
            per_destination[key[1].location.iso3][0] += volume * T_TO_KT
            per_destination[key[1].location.iso3][1] += money_musd
        else:
            rebated_arcs += 1
            rebates_musd += money_musd
    top = sorted(per_destination.items(), key=lambda item: -item[1][1])[:5]
    logger.info(
        f"[CBAM] year={year} charged_arcs={charged_arcs} charged_kt={charged_kt:.1f} charges_musd={charges_musd:.2f} "
        f"rebated_arcs={rebated_arcs} rebates_musd={rebates_musd:.2f} top_destinations="
        + ",".join(f"{iso3}:{kt:.1f}kt/{musd:.2f}musd" for iso3, (kt, musd) in top)
    )


def add_historic_trade_flows_to_lp(
    historic_trade_flows: list[HistoricTradeFlows], year: Year, lp_model: tlp.TradeLPModel
) -> None:
    """Pass the historic trade flows that carry a penalty in this year to the LP model as soft targets.

    A blank or zero penalty means the route is left free this year, so it gets no constraint at all.

    Args:
        historic_trade_flows: HistoricTradeFlows from the environment.
        year: Current simulation year, selecting each route's penalty.
        lp_model: The trade LP model to add the targets to.
    """
    logger = logging.getLogger(f"{__name__}.add_historic_trade_flows_to_lp")
    targets: dict[tuple[str, str, str], tuple[float, float]] = {}
    for flow in historic_trade_flows:
        penalty = flow.get_penalty(year)
        if penalty is None or penalty <= 0:
            continue
        targets[(flow.from_iso3, flow.to_iso3, flow.commodity.lower())] = (flow.reference_volume, penalty)
    logger.info(f"Year {year}: {len(targets)} of {len(historic_trade_flows)} historic trade flows carry a penalty")
    lp_model.add_historic_trade_flow_targets(targets)


def set_up_steel_trade_lp(
    message_bus: MessageBus,
    year: Year,
    config: "SimulationConfig",
    legal_process_connectors: list[LegalProcessConnector],
    active_trade_tariffs: list[TradeTariff] | None = None,
    secondary_feedstock_constraints: dict[Any, Any] | None = None,
    aggregated_metallic_charge_constraints: list[AggregatedMetallicChargeConstraint] | None = None,
    transport_kpis: list[TransportKPI] | None = None,
    furnace_groups_override: list[Any] | None = None,
    historic_trade_flows: list[HistoricTradeFlows] | None = None,
) -> tlp.TradeLPModel:
    """Set up the linear programming model for steel trade optimization.

    Builds a complete trade network model including raw material suppliers, production facilities
    (furnace groups), and demand centers. Applies various constraints including tariffs, distance
    limits, and feedstock ratios. The model minimizes total cost while satisfying demand and
    respecting capacity constraints.

    Args:
        message_bus: Message bus providing access to:
            - repository: Contains plants, suppliers, demand_centers
            - env: Environment with average_commodity_price_per_region
        year: The simulation year for demand and supply capacities
        config: SimulationConfig with:
            - primary_products: List of commodities (e.g., ["steel", "iron"])
            - lp_epsilon: LP solver tolerance (e.g., 1e-3)
            - optimization_solver: LP solver backend, "highs" (default) or "gurobi"
            - capacity_limit: Production capacity safety factor (typically 0.95)
            - soft_minimum_capacity_share: Target minimum utilization
            - active_statuses: Furnace statuses to include (e.g., ["operating"])
            - hot_metal_radius: Max distance for hot metal (km)
            - closely_allocated_products: Short-distance products
            - distantly_allocated_products: Long-distance products
        legal_process_connectors: List of LegalProcessConnector objects defining valid
            technology-to-technology material flows
        active_trade_tariffs: Optional list of TradeTariff objects with quotas and taxes
        secondary_feedstock_constraints: Optional dict of regional scrap availability limits
        aggregated_metallic_charge_constraints: Optional list of technology-level feedstock
            ratio constraints (e.g., minimum scrap share in EAF)
        transport_kpis: Optional list of TransportKPI objects with location-specific costs
            and emissions per country-commodity pair
        furnace_groups_override: Optional list of MetaFurnaceGroup objects to use instead of
            extracting furnace groups from repository. When provided, uses clustered meta-furnace
            groups for reduced LP complexity. If None, extracts individual furnace groups from
            all plants in the repository.
        historic_trade_flows: Optional list of HistoricTradeFlows. Routes with a positive penalty in
            ``year`` become soft constraints pulling the flow towards its reference volume.

    Returns:
        TradeLPModel: Configured LP model ready for solving with:
            - All process centers (supply, production, demand)
            - Process connectors (valid material flows)
            - Commodities and BOMs
            - All constraints applied (tariffs, distances, ratios)
            - Transportation costs added

    Notes:
        - Model is not solved by this function - call solve_steel_trade_lp_and_return_commodity_allocations()
        - Distance constraints and tariffs are applied before model building
        - Process centers reuse Process objects when multiple furnaces have same technology
        - When using furnace_groups_override with MetaFurnaceGroup objects, the LP will use
          capacity-weighted centroids for distance calculations
    """
    logger = logging.getLogger(f"{__name__}.set_up_steel_trade_lp")
    repository = message_bus.uow.repository

    # Build distance function if environment available
    distance_function = None
    if hasattr(message_bus, "env") and message_bus.env is not None:
        # We'll update this after process centers are added
        distance_function = None  # Placeholder for now

    lp_model = tlp.TradeLPModel(
        lp_epsilon=config.lp_epsilon,
        distance_function=distance_function,
        random_seed=config.random_seed,
        solver=config.optimization_solver,
    )
    modelled_products = config.primary_products

    logger.info(f"Setting up LP model with PRIMARY_PRODUCTS: {modelled_products}")
    for commodity in modelled_products:
        lp_model.add_commodities([tlp.Commodity(name=commodity)])

    add_furnace_groups_as_process_centers(
        repository=repository, lp_model=lp_model, config=config, furnace_groups_override=furnace_groups_override
    )
    add_demand_centers_as_process_centers(repository=repository, lp_model=lp_model, year=year)
    if secondary_feedstock_constraints:
        for commodity in secondary_feedstock_constraints:
            total_capacity = sum(
                secondary_feedstock_constraints[commodity][iso_3_tuple]
                for iso_3_tuple in secondary_feedstock_constraints[commodity]
            )
            location = tlp.Location(
                lat=52.22,
                lon=-4.53,
                country="dummy country",
                iso3=PLACEHOLDER_SUPPLIER_ISO3,
                region="dummy region",
            )
            _ensure_secondary_feedstock_supplier(
                repository,
                supplier_id=f"{commodity}_supply_process_center",
                commodity=commodity,
                location=location,
                capacity=total_capacity,
                year=year,
            )

    add_suppliers_as_process_centers(repository=repository, lp_model=lp_model, year=year, config=config)

    # Now that all process centers are added, update the distance function with the actual list
    if hasattr(message_bus, "env") and hasattr(
        getattr(message_bus, "env", None), "build_distance_function_for_trade_lp"
    ):
        lp_model._external_distance_function = message_bus.env.build_distance_function_for_trade_lp(
            lp_model.process_centers
        )
        logger.info(f"Distance function updated with {len(lp_model.process_centers)} process centers")

    # Add location-specific transportation costs
    if transport_kpis is not None:
        transportation_costs = []
        for kpi in transport_kpis:
            # Create TransportationCost objects from TransportKPI data
            transport_cost = tlp.TransportationCost(
                from_iso3=kpi.reporter_iso,
                to_iso3=kpi.partner_iso,
                commodity=kpi.commodity,
                cost_per_ton=kpi.transportation_cost,
            )
            transportation_costs.append(transport_cost)

        lp_model.add_transportation_costs(transportation_costs)

    if active_trade_tariffs is not None:
        enforce_trade_tariffs_on_allocations(message_bus, active_trade_tariffs, lp_model=lp_model)

    if historic_trade_flows:
        add_historic_trade_flows_to_lp(historic_trade_flows, year=year, lp_model=lp_model)

    # Convert new format aggregated constraints to old format for LP model
    if aggregated_metallic_charge_constraints and len(aggregated_metallic_charge_constraints) > 0:
        converted_constraints: dict[tuple[str, str], dict[str, float]] = {}
        logger.info(
            f"Converting {len(aggregated_metallic_charge_constraints)} aggregated metallic charge constraints for LP model"
        )
        for constraint in aggregated_metallic_charge_constraints:
            key = (constraint.technology_name, constraint.feedstock_pattern)
            converted_constraints[key] = {}
            if constraint.minimum_share is not None:
                converted_constraints[key]["minimum"] = constraint.minimum_share
            if constraint.maximum_share is not None:
                converted_constraints[key]["maximum"] = constraint.maximum_share
            logger.debug(
                f"  Converted constraint: {constraint.technology_name} {constraint.feedstock_pattern} min={constraint.minimum_share} max={constraint.maximum_share}"
            )
        lp_model.aggregated_commodity_constraints = converted_constraints
        logger.info(f"Set {len(converted_constraints)} aggregated commodity constraints on LP model")
    else:
        logger.warning("No aggregated metallic charge constraints provided to set_up_steel_trade_lp")

    new_sf_constraints: defaultdict[Any, dict[Any, Any]] = defaultdict(dict)
    if secondary_feedstock_constraints:
        for commodity in secondary_feedstock_constraints:
            for iso_3_tuple in secondary_feedstock_constraints[commodity]:
                new_iso3_key = "-".join(sorted(iso_3_tuple))
                new_sf_constraints[commodity][new_iso3_key] = secondary_feedstock_constraints[commodity][iso_3_tuple]
    # Add secondary feedstock constraints to the LP model
    if secondary_feedstock_constraints is not None:
        lp_model.secondary_feedstock_constraints = new_sf_constraints

    # Group processes by their shared technology name — a technology may resolve to several
    # reductant-variant Process instances (see _process_variant_name), and a connector must
    # wire every combination so connectivity stays technology-level while BOM content stays
    # variant-level.
    processes_by_technology: dict[str, list[tlp.Process]] = defaultdict(list)
    for p in lp_model.processes:
        processes_by_technology[p.technology].append(p)

    all_process_connectors = []

    # Create process connectors based on repository data
    for connector in legal_process_connectors:
        from_processes = processes_by_technology.get(connector.from_technology_name, [])
        to_processes = processes_by_technology.get(connector.to_technology_name, [])

        if from_processes and to_processes:
            for from_process in from_processes:
                for to_process in to_processes:
                    process_connector = tlp.ProcessConnector(from_process=from_process, to_process=to_process)
                    all_process_connectors.append(process_connector)
        else:
            if not from_processes:
                logger.debug(f"Debug: Process '{connector.from_technology_name}' not found in LP model")
            if not to_processes:
                logger.debug(f"Debug: Process '{connector.to_technology_name}' not found in LP model")

    # The synthetic supply process and centre for each constrained secondary feedstock were registered
    # once via the repository supplier; only the connectors are missing because the Legal Process
    # connectors sheet carries no rows for synthetic suppliers.
    if secondary_feedstock_constraints:
        connector_counts: dict[str, int] = {}
        for commodity in secondary_feedstock_constraints:
            supply_process = lp_model.get_process(f"{commodity}_supply")
            if supply_process is None:
                raise ValueError(f"Synthetic supply process '{commodity}_supply' was not registered in the LP model")
            connector_counts[f"{commodity}_supply_process_center"] = 0
            for process in lp_model.processes:
                if process.type == tlp.ProcessType.PRODUCTION:
                    all_process_connectors.append(tlp.ProcessConnector(from_process=supply_process, to_process=process))
                    connector_counts[f"{commodity}_supply_process_center"] += 1
        logger.info(
            "Synthetic secondary-feedstock supply centres registered once: "
            + ", ".join(f"{name} ({count} production connectors)" for name, count in connector_counts.items())
        )

    # Validate process network connectivity before building LP model
    logger.info("🔍 Starting process network validation...")
    try:
        from .process_network_validator import validate_process_network_connectivity

        logger.info("✅ Successfully imported process network validator")

        validation_results = validate_process_network_connectivity(
            repository=repository,  # type: ignore[arg-type]
            legal_process_connectors=legal_process_connectors,
            config=config,
            current_year=year,
            verbose=True,
        )
        logger.info("✅ Process network validation completed")

        # Log critical issues
        if validation_results["isolated_technologies"]:
            logger.debug(
                f"Found {len(validation_results['isolated_technologies'])} isolated technologies in trade network"
            )
        if validation_results["missing_inputs"]:
            logger.debug(
                f"Found {len(validation_results['missing_inputs'])} technologies with missing input connections: {validation_results['missing_inputs']}"
            )

        if not validation_results["isolated_technologies"] and not validation_results["missing_inputs"]:
            logger.info("✅ No critical connectivity issues found in process network")
    except Exception as e:
        logger.error(f"❌ Process network validation failed: {e}")
        import traceback

        logger.error(f"Traceback: {traceback.format_exc()}")

    valid_process_connectors = [
        pc
        for pc in all_process_connectors
        if pc is not None and pc.from_process is not None and pc.to_process is not None
    ]
    lp_model.add_process_connectors(valid_process_connectors)

    # Get willingness to pay from environment
    willingness_to_pay_list = getattr(message_bus.env, "willingness_to_pay", [])

    # Prepare carbon border mechanism parameters
    carbon_border_mechanisms = None
    country_mappings_dict = None
    destination_prices = None
    if (
        hasattr(message_bus.env, "carbon_border_mechanisms")
        and message_bus.env.carbon_border_mechanisms
        and message_bus.env.country_mappings is not None
    ):
        active_mechanisms = [m for m in message_bus.env.carbon_border_mechanisms if m.is_active(year)]
        if active_mechanisms:
            carbon_border_mechanisms = message_bus.env.carbon_border_mechanisms
            country_mappings_dict = {
                mapping.iso3: mapping for mapping in message_bus.env.country_mappings._mappings.values()
            }
            destination_prices = resolve_destination_carbon_prices(
                message_bus.env, active_mechanisms, country_mappings_dict, year
            )
            logger.info(
                f"Will apply carbon border adjustments for {len(active_mechanisms)} active mechanisms in year {year}"
            )
        else:
            logger.info(f"No active carbon border mechanisms for year {year}, skipping adjustments")
    else:
        logger.info("No carbon border mechanisms defined in environment, skipping adjustments")

    lp_model.build_lp_model(
        willingness_to_pay_list=willingness_to_pay_list,
        carbon_border_mechanisms=carbon_border_mechanisms,
        country_mappings=country_mappings_dict,
        year=year,
        destination_prices=destination_prices,
        carbon_border_export_rebates=config.carbon_border_export_rebates,
    )
    lp_model = fix_to_zero_allocations_where_distance_doesnt_match_commodity(
        trade_lp=lp_model, config=config, env=message_bus.env if hasattr(message_bus, "env") else None
    )

    # Log distance cache statistics if available
    if hasattr(getattr(message_bus, "env", None), "log_distance_cache_stats"):
        message_bus.env.log_distance_cache_stats()

    return lp_model


def create_commodity_allocations_from_allocations(
    allocations: "tlp.Allocations", repository: InMemoryRepository, commodities: list["tlp.Commodity"]
) -> dict[str, CommodityAllocations]:
    """Convert raw Allocations to CommodityAllocations by mapping to domain objects.

    Takes an Allocations object (typically after disaggregation) and creates
    CommodityAllocations by looking up Plants, FurnaceGroups, Suppliers, and
    DemandCenters from the repository.

    Args:
        allocations: Raw allocations from LP (with individual FG ProcessCenters)
        repository: Repository for looking up domain objects
        commodities: List of commodities from the LP model

    Returns:
        dict[str, CommodityAllocations]: Dictionary mapping commodity names to allocations
    """
    logger = logging.getLogger(f"{__name__}.create_commodity_allocations_from_allocations")

    commodity_allocations = {}
    for commodity in commodities:
        commodity_allocations[commodity.name] = CommodityAllocations(
            commodity=commodity.name, allocations={}, allocation_costs={}
        )

    if allocations is None or len(allocations.allocations) == 0:
        logger.warning("No allocations to convert to CommodityAllocations")
        return commodity_allocations

    logger.info(f"Converting {len(allocations.allocations)} raw allocations to CommodityAllocations")

    # Iterate over all allocations
    for (from_pc, to_pc, comm), alloc_value in allocations.allocations.items():
        if alloc_value <= LP_TOLERANCE:
            continue  # Skip zero or negative allocations

        # Map source
        if from_pc.process.type == tlp.ProcessType.SUPPLY:
            supplier = repository.suppliers.get(from_pc.name)
            source = supplier
        else:
            furnace_group_id = from_pc.name
            # Find the plant that owns the furnace group
            plant_id = furnace_group_id.split("_")[0]
            plant = repository.plants.get(plant_id)
            furnace_group = plant.get_furnace_group(furnace_group_id)
            source = (plant, furnace_group)  # type: ignore[assignment]

        # Map destination
        if to_pc.process.type == tlp.ProcessType.DEMAND:
            demand_id = to_pc.name
            demand_center = repository.demand_centers.get(demand_id)
            destination = demand_center
        else:
            to_plant_id = to_pc.name.split("_")[0]
            to_plant = repository.plants.get(to_plant_id)
            to_furnace_group = to_plant.get_furnace_group(to_pc.name)
            destination = (to_plant, to_furnace_group)  # type: ignore[assignment]

        volume = alloc_value
        cost = allocations.get_allocation_cost(from_pc, to_pc, comm) if allocations.allocation_costs else 0.0

        # Add to commodity allocations
        if comm.name not in commodity_allocations:
            commodity_allocations[comm.name] = CommodityAllocations(
                commodity=comm.name, allocations={}, allocation_costs={}
            )

        if source not in commodity_allocations[comm.name].allocations:
            commodity_allocations[comm.name].allocations[source] = {}
        if source not in commodity_allocations[comm.name].allocation_costs:
            commodity_allocations[comm.name].allocation_costs[source] = {}

        commodity_allocations[comm.name].allocations[source][destination] = Volumes(volume)
        commodity_allocations[comm.name].allocation_costs[source][destination] = cost

    # Log statistics
    for commodity_name, allocs in commodity_allocations.items():
        count = sum(len(dests) for dests in allocs.allocations.values())
        if count > 0:
            logger.info(f"Commodity {commodity_name}: {count} allocations")

    return commodity_allocations


def solve_lp_only(trade_lp: tlp.TradeLPModel) -> dict[str, CommodityAllocations]:
    """Solve the LP without creating CommodityAllocations (used when clustering).

    This is a simplified version used when clustering is enabled. It just solves
    the LP and extracts the solution, returning empty CommodityAllocations.
    The actual CommodityAllocations will be created after disaggregation.

    Args:
        trade_lp: Configured TradeLPModel ready for solving

    Returns:
        Empty dict of CommodityAllocations (to be populated after disaggregation)
    """
    logger = logging.getLogger(f"{__name__}.solve_lp_only")
    result = trade_lp.solve_lp_model()

    # Check if the solution is not optimal
    if result.solver.termination_condition != pyo.TerminationCondition.optimal:
        logger.error(f"\nLP solver terminated with: {result.solver.termination_condition}")
        logger.error("Returning empty allocations due to non-optimal solution.")
        commodity_allocations = {}
        for commodity in trade_lp.commodities:
            commodity_allocations[commodity.name] = CommodityAllocations(
                commodity=commodity.name, allocations={}, allocation_costs={}
            )
        return commodity_allocations

    trade_lp.extract_solution()

    # Return empty CommodityAllocations - will be populated after disaggregation
    commodity_allocations = {}
    for commodity in trade_lp.commodities:
        commodity_allocations[commodity.name] = CommodityAllocations(
            commodity=commodity.name, allocations={}, allocation_costs={}
        )

    logger.info(
        f"LP solved successfully. Total allocations: {len(trade_lp.allocations.allocations) if trade_lp.allocations else 0}"
    )
    return commodity_allocations


def solve_steel_trade_lp_and_return_commodity_allocations(
    trade_lp: tlp.TradeLPModel, repository: InMemoryRepository
) -> dict[str, CommodityAllocations]:
    """Solve the steel trade LP model and extract commodity allocations.

    Solves the configured LP model using Pyomo/HiGHS, extracts the optimal allocation
    solution, and maps results back to domain objects (Plant, FurnaceGroup, Supplier,
    DemandCenter). Handles non-optimal solutions and writes debug output.

    Args:
        trade_lp: Configured TradeLPModel ready for solving (from set_up_steel_trade_lp)
        repository: InMemoryRepository for mapping process centers back to domain entities

    Returns:
        dict[str, CommodityAllocations]: Dictionary mapping commodity names to their
            allocations. Each CommodityAllocations contains:
            - allocations: Dict of (source, destination) → Volumes
            - costs: Dict of (source, destination) → cost

    Notes:
        - Returns empty allocations if solver doesn't reach optimal solution
        - Filters out allocations below LP_TOLERANCE (1e-4 tons)
        - Writes debug output to 'trade_lp_variables.csv' in working directory
        - Maps process centers to domain objects:
            - SUPPLY → Supplier
            - PRODUCTION → (Plant, FurnaceGroup)
            - DEMAND → DemandCenter
        - Logs detailed statistics about allocation counts per commodity
    """
    logger = logging.getLogger(f"{__name__}.solve_steel_trade_lp_and_return_commodity_allocations")
    result = trade_lp.solve_lp_model()

    # Check if the solution is not optimal
    if result.solver.termination_condition != pyo.TerminationCondition.optimal:
        logger.error(f"\nLP solver terminated with: {result.solver.termination_condition}")
        logger.error("Returning empty allocations due to non-optimal solution.")
        # Return empty allocations instead of crashing
        commodity_allocations = {}
        for commodity in trade_lp.commodities:
            commodity_allocations[commodity.name] = CommodityAllocations(commodity=commodity.name, allocations={})
        return commodity_allocations

    trade_lp.extract_solution()

    commodity_allocations = {}
    for commodity in trade_lp.commodities:
        commodity_allocations[commodity.name] = CommodityAllocations(commodity=commodity.name, allocations={})

    if trade_lp.allocations is None:
        logger.error("No allocations found in trade LP model. Returning empty allocations.")
        return commodity_allocations

    logger.info(f"\nTotal allocations found: {len(trade_lp.allocations.allocations)}")
    variable_file = open("trade_lp_variables.csv", "w", newline="")
    variable_file.write("from_process_center,to_process_center,commodity,allocation_value,allocation_cost\n")
    commodity_counts: dict[str, int] = {}
    for (from_pc_name, to_pc_name, commodity_name), var in trade_lp.lp_model.allocation_variables.items():
        alloc_value = pyo.value(var)
        variable_file.write(
            f"{from_pc_name},{to_pc_name},{commodity_name},{alloc_value},{trade_lp.lp_model.allocation_costs[(from_pc_name, to_pc_name, commodity_name)]}\n"
        )
        if alloc_value > 0:
            commodity_counts[commodity_name] = commodity_counts.get(commodity_name, 0) + 1
    variable_file.close()
    logger.info(f"Non-zero allocations by commodity: {commodity_counts}")

    # Iterate over all allocations from the LP model
    for (from_pc, to_pc, comm), alloc_value in trade_lp.allocations.allocations.items():
        if alloc_value <= LP_TOLERANCE:
            continue  # Skip zero or negative allocations

        if from_pc.process.type == tlp.ProcessType.SUPPLY:
            supplier = repository.suppliers.get(from_pc.name)
            source = supplier
        else:
            furnace_group_id = from_pc.name
            # Find the plant that owns the furnace group
            plant_id = furnace_group_id.split("_")[0]
            plant = repository.plants.get(plant_id)
            furnace_group = plant.get_furnace_group(furnace_group_id)
            source = (plant, furnace_group)  # type: ignore[assignment]

        if to_pc.process.type == tlp.ProcessType.DEMAND:
            demand_id = to_pc.name
            demand_center = repository.demand_centers.get(demand_id)
            destination = demand_center
        else:
            to_plant_id = to_pc.name.split("_")[0]
            to_plant = repository.plants.get(to_plant_id)
            to_furnace_group = to_plant.get_furnace_group(to_pc.name)
            destination = (to_plant, to_furnace_group)  # type: ignore[assignment]

        volume = alloc_value
        cost = trade_lp.allocations.get_allocation_cost(from_pc, to_pc, comm)

        # Add allocation to the CommodityAllocations structure
        commodity_allocations[comm.name].add_allocation(source, destination, Volumes(volume))
        commodity_allocations[comm.name].add_cost(source, destination, cost)

    return commodity_allocations


def check_if_bottlenecks_identified(
    commodity_allocations: dict[str, CommodityAllocations],
    repository: Repository,
    environment: Environment,
    year: Year,
) -> bool:
    """Identify production bottlenecks from trade allocation results.

    Analyzes commodity allocations to find furnace groups operating at or near capacity,
    which may constrain the system. Useful for to analyze trade model results if behaviour
    is unexpected.

    Args:
        commodity_allocations: Dict of commodity name → CommodityAllocations from solver
        repository: Repository with plants and furnace groups for capacity lookups
        environment: Environment (currently unused but kept for compatibility)
        year: The simulation year (currently unused but kept for compatibility)

    Notes:
        - Skips scrap commodity (no production bottlenecks)
        - Checks if total allocation from a furnace group approaches its capacity
        - Logs warnings for potential bottlenecks
        - Sets potential_bottleneck_found flag (logged but not returned)
        - Returns True if potential bottlenecks are found, False otherwise
    """
    logger = logging.getLogger(f"{__name__}.identify_bottlenecks")
    potential_bottleneck_found = False

    active_furnace_groups = [
        (plant, fg)
        for plant in repository.plants.list()
        for fg in plant.furnace_groups
        if fg.status.lower() in environment.config.active_statuses
    ]
    # Summarise supplier headroom for key metallic charges to aid diagnostics
    supplier_list = list(repository.suppliers.list())
    capacity_by_commodity: dict[str, float] = {}
    for supplier in supplier_list:
        commodity_name = str(supplier.commodity).lower()
        capacity_value = float(supplier.capacity_by_year.get(year, 0.0))
        capacity_by_commodity[commodity_name] = capacity_by_commodity.get(commodity_name, 0.0) + capacity_value

    tracked_commodities = ("io_low", "io_mid", "io_high", "scrap")
    for tracked in tracked_commodities:
        total_capacity = capacity_by_commodity.get(tracked, 0.0)
        allocated_from_suppliers: float = 0.0
        allocations_obj = commodity_allocations.get(tracked)
        if allocations_obj:
            for supplier in supplier_list:
                if str(supplier.commodity).lower() != tracked:
                    continue
                supplier_allocations = allocations_obj.get_allocations_from(supplier)
                for volume in supplier_allocations.values():
                    allocated_from_suppliers += float(volume)
        total_capacity_float = float(total_capacity)
        headroom = total_capacity_float - allocated_from_suppliers
        logger.info(
            "operation=tm_feedstock_headroom year=%s commodity=%s supplier_capacity_kt=%.1f allocated_from_suppliers_kt=%.1f headroom_kt=%.1f",
            int(year),
            tracked,
            total_capacity_float * T_TO_KT,
            allocated_from_suppliers * T_TO_KT,
            headroom * T_TO_KT,
        )
    # Check raw material suppliers
    for commodity, allocations in commodity_allocations.items():
        if commodity == "scrap":
            continue  # scrap is only an issue if we don't have enough iron supply

        # Check if any sources are not suppliers - if so, skip this analysis
        has_non_supplier_sources = False
        for source in allocations.allocations.keys():
            if not hasattr(source, "supplier_id"):
                has_non_supplier_sources = True
                break

        if has_non_supplier_sources:
            continue  # Skip analysis for this commodity if sources aren't all suppliers

        all_suppliers_utilized = True
        for supplier in repository.suppliers.list():
            if supplier.commodity != commodity:
                continue
            allocations_from_supplier = allocations.get_allocations_from(supplier)
            allocated_volume = sum(allocations_from_supplier.values())
            if allocated_volume < supplier.capacity_by_year[year] * 0.99999:
                all_suppliers_utilized = False
        if all_suppliers_utilized:
            potential_bottleneck_found = True
            logger.warning(
                f"[TM BOTTLENECK ANALYSIS] All suppliers for {commodity} are fully utilized. Potential bottleneck detected."
            )
            return True  # If all suppliers for a key commodity are fully utilized, we can stop here and return True

    # Check iron making
    all_iron_makers_utilized = True
    for plant, fg in active_furnace_groups:
        fg_allocated_vols: float = 0
        for com, alloc in commodity_allocations.items():
            fg_allocations = alloc.get_allocations_from((plant, fg))
            fg_allocated_vols += sum(fg_allocations.values())
        if fg_allocated_vols < fg.capacity * environment.config.capacity_limit * 0.99999:
            logger.debug(
                f"[TM BOTTLENECK ANALYSIS] Iron maker {fg.furnace_group_id} of technology {fg.technology.name} and status {fg.status} is not fully utilized."
            )
            all_iron_makers_utilized = False
    if all_iron_makers_utilized:
        potential_bottleneck_found = True
        logger.warning("[TM BOTTLENECK ANALYSIS] All iron makers are fully utilized. Potential bottleneck detected.")
        return True  # If all iron makers are fully utilized, we can stop here and return True
    # Check steel making
    steel_allocations = commodity_allocations.get("steel")
    all_steel_makers_utilized = True
    if steel_allocations:
        for plant, fg in active_furnace_groups:
            if fg.technology.product == "steel":
                fg_allocations = steel_allocations.get_allocations_from((plant, fg))
                allocated_volume = sum(fg_allocations.values())
                if allocated_volume < fg.capacity * environment.config.capacity_limit * 0.99999:
                    logger.debug(
                        f"[TM BOTTLENECK ANALYSIS] Steel maker {fg.furnace_group_id} of technology {fg.technology.name} and status {fg.status} is not fully utilized."
                    )
                    all_steel_makers_utilized = False
    if all_steel_makers_utilized:
        potential_bottleneck_found = True
        logger.warning("[TM BOTTLENECK ANALYSIS] All steel makers are fully utilized. Potential bottleneck detected.")
        return True  # If all steel makers are fully utilized, we can stop here and return True
    if not potential_bottleneck_found:
        logger.warning("[TM BOTTLENECK ANALYSIS] No potential bottlenecks found in steel trade allocations.")
    return False
