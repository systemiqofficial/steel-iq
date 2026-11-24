"""Data recreation functions - pure business logic, no CLI concerns.

This module contains functions for recreating JSON repositories from various data sources.
These functions were moved from cli.py to follow clean architecture principles.
"""

import csv
import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any, Iterable
from collections import defaultdict

import pandas as pd
import pycountry
from rich.console import Console

from ..domain.models import Plant, PlantGroup, InputCosts, compose_geo_key
from ..domain.constants import PLANT_LIFETIME, T_TO_KG, Year
from ..adapters.dataprocessing.excel_reader import (
    read_biomass_availability,
    read_co2_storage_availability,
    read_demand_and_scrap_scenarios,
    read_demand_centers,
    read_scrap_as_suppliers,
    read_mines_as_suppliers,
    read_dynamic_business_cases,
    read_tariffs,
    read_historic_trade_flows,
    read_carbon_costs,
    read_regional_input_prices_from_master_excel,
    read_regional_emissivities,
    read_capex_and_learning_rate_data,
    read_cost_of_capital,
    read_legal_process_connectors,
    read_country_mappings,
    read_hydrogen_efficiency,
    read_hydrogen_capex_opex,
    read_subsidies,
    read_transport_kpis_combined,
    read_technology_emission_factors,
    read_fopex,
    read_carbon_border_mechanisms,
    read_fallback_material_costs,
    read_willingness_to_pay,
    read_capacity_pool_provinces,
    read_capacity_pool_technologies,
    read_capacity_pool_opening_credits,
)
from ..adapters.repositories.json_repository import (
    BiomassAvailabilityJsonRepository,
    PlantJsonRepository,
    DemandCenterJsonRepository,
    SupplierJsonRepository,
    PlantGroupJsonRepository,
    TariffJsonRepository,
    HistoricTradeFlowsJsonRepository,
    CarbonCostsJsonRepository,
    PrimaryFeedstockJsonRepository,
    InputCostsJsonRepository,
    RegionEmissivityJsonRepository,
    CapexJsonRepository,
    CostOfCapitalJsonRepository,
    LegalProcessConnectorJsonRepository,
    HydrogenEfficiencyJsonRepository,
    HydrogenCapexOpexJsonRepository,
    SubsidyJsonRepository,
    TransportKPIJsonRepository,
    TechnologyEmissionFactorsJsonRepository,
    FOPEXRepository,
    CarbonBorderMechanismJsonRepository,
    FallbackMaterialCostJsonRepository,
    WillingnessToPayJsonRepository,
    CapacityPoolProvinceJsonRepository,
    CapacityPoolTechnologyJsonRepository,
    CapacityPoolOpeningCreditJsonRepository,
)
from ..domain.calculate_costs import calculate_lcoh_from_electricity_country_level
from .geo_hierarchy_overrides import (
    ADMIN1_COLUMNS,
    GEO_UNIT_DISPLAY_OVERRIDES,
    OWNED_AS_SEPARATE_COUNTRY,
)

console = Console()
logger = logging.getLogger(__name__)


def recreate_country_mappings_data(
    *,
    json_path: Path,
    master_excel_path: Path | None = None,
) -> None:
    """Recreate country_mappings.json from master Excel file."""
    console.print(f"[blue]Creating country mappings[/blue]: {json_path}")

    if not master_excel_path or not master_excel_path.exists():
        raise ValueError("Master Excel file is required to create country_mappings.json")

    # Import here to avoid circular imports
    from ..adapters.repositories.json_repository import CountryMappingInDb

    try:
        # Read mappings from master Excel
        mappings = read_country_mappings(master_excel_path, "Country mapping")

        # Serialise via the Pydantic model so every detected bloc column is carried
        mappings_data = [CountryMappingInDb.from_domain(mapping).model_dump(by_alias=True) for mapping in mappings]

        # Sort by ISO3 for consistent output
        mappings_data.sort(key=lambda x: x["ISO 3-letter code"] or "")

        # Write to JSON file
        json_path.parent.mkdir(parents=True, exist_ok=True)
        with open(json_path, "w") as f:
            json.dump(mappings_data, f, indent=2)

        console.print(f"[green]✓[/green] Created {len(mappings_data)} country mappings")

    except Exception as e:
        console.print(f"[red]Error creating country mappings: {e}[/red]")
        raise


def recreate_plants_data(
    *,
    plants: list[Plant],
    json_path: Path,
    canonical_metadata: dict[str, Any] | None = None,
    data_reference_year: int | None = None,
    master_excel_path: Path | None = None,
    master_excel_version: str | None = None,
) -> PlantJsonRepository:
    """
    Write a list of Plant objects to a JSON file, optionally with metadata sidecar.

    This function has been simplified to only handle writing pre-processed plants to JSON.
    All data enrichment (dynamic business cases, energy prices, etc.) should be done
    by MasterExcelReader.read_plants() before calling this function.

    CRITICAL: canonical_metadata must have keys matching the final furnace_group_ids
    in the plants data, AFTER aggregation has been applied.

    Args:
        plants: List of fully-enriched Plant domain objects
        json_path: Path where to write the plants.json file
        canonical_metadata: Optional dict mapping furnace_group_id to FurnaceGroupMetadata.
                          Keys must match final post-aggregation IDs.
        data_reference_year: Year when age calculations are anchored (required if metadata provided)
        master_excel_path: Path to source Excel file (required if metadata provided)
        master_excel_version: Version string of master Excel (required if metadata provided)

    Returns:
        PlantJsonRepository instance containing the written plants

    Raises:
        ValueError: If metadata/plants ID mismatch detected
    """
    console.print(f"[blue]Writing {len(plants)} plants to[/blue]: {json_path}")

    # Ensure output directory exists
    json_path.parent.mkdir(parents=True, exist_ok=True)

    # If metadata provided, validate and write sidecar
    if canonical_metadata is not None:
        if data_reference_year is None or master_excel_path is None or master_excel_version is None:
            raise ValueError(
                "data_reference_year, master_excel_path, and master_excel_version are required when metadata is provided"
            )

        # Import here to avoid circular dependency
        from ..adapters.dataprocessing.plant_metadata import (
            create_metadata_dict,
            write_metadata_sidecar,
            validate_metadata_coverage,
        )

        # Validate metadata matches plants before writing
        plant_fg_ids = {fg.furnace_group_id for plant in plants for fg in plant.furnace_groups}
        metadata_fg_ids = set(canonical_metadata.keys())

        try:
            validate_metadata_coverage(plant_fg_ids, metadata_fg_ids)
        except ValueError as e:
            # Re-raise with more context
            raise ValueError(f"Metadata validation failed before writing: {e}") from e

        # Create and write metadata sidecar
        metadata_dict = create_metadata_dict(
            furnace_group_metadata=canonical_metadata,
            plant_lifetime_used=PLANT_LIFETIME,
            data_reference_year=data_reference_year,
            master_excel_path=master_excel_path,
            master_excel_version=master_excel_version,
        )

        write_metadata_sidecar(metadata_dict, json_path.parent)

        console.print(f"[green]✓[/green] Written metadata for {len(canonical_metadata)} furnace groups")

    # Write plants to repository
    write_repository = PlantJsonRepository(json_path, PLANT_LIFETIME)
    write_repository.add_list(plants)

    console.print(f"[green]✓[/green] Successfully wrote {len(plants)} plants to {json_path}")

    return write_repository


def recreate_demand_center_data(
    json_path: Path,
    demand_excel_path: Path,
    demand_sheet_name: str,
    gravity_distances_path: Path | None = None,
    location_csv: Path | None = None,
    *,
    demand_scenario: str,
) -> DemandCenterJsonRepository:
    """
    Recreate the JSON sample demand center data from the current CSV file.

    Only the rows of `demand_scenario` (the sheet's "Scenario" column) are read.
    Note: gravity_distances_path and location_csv must be provided by the caller.
    """
    if not gravity_distances_path:
        raise ValueError("gravity_distances_path parameter is required")
    if not location_csv:
        raise ValueError("location_csv parameter is required")

    demand_centers = read_demand_centers(
        gravity_distances_path=gravity_distances_path,
        demand_excel_path=demand_excel_path,
        demand_sheet_name=demand_sheet_name,
        location_csv=location_csv,
        demand_scenario=demand_scenario,
    )

    write_repository = DemandCenterJsonRepository(json_path)
    write_repository.add_list(demand_centers)
    console.print(f"[green]Sample demand center data written to[/green]: {json_path}")

    return write_repository


def recreate_mines_and_scrap_as_suppliers_data(
    json_path: Path,
    master_excel_path: str,
    scrap_sheet_name: str,
    mines_sheet_name: str = "Iron ore mines",
    location_csv: Path | None = None,
    gravity_distances_pkl_path: Path | None = None,
    *,
    scrap_scenario: str,
) -> SupplierJsonRepository:
    """
    Recreate the JSON sample mines/scrap suppliers data from the current Excel file.

    Scrap suppliers are read for `scrap_scenario` (the sheet's "Scenario" column); mines have no scenario.
    Note: location_csv is now a required parameter.
    """
    if location_csv is None:
        raise ValueError("location_csv parameter is required")

    location_path = str(location_csv)

    # Use provided gravity_distances_pkl_path if available
    gravity_path = gravity_distances_pkl_path if gravity_distances_pkl_path is not None else None

    scrap_suppliers = read_scrap_as_suppliers(
        scrap_excel_path=str(master_excel_path),
        scrap_sheet_name=scrap_sheet_name,
        location_csv=location_path,
        gravity_distances_pkl_path=gravity_path,
        scrap_scenario=scrap_scenario,
    )
    console.print(f"[blue]  Read {len(scrap_suppliers)} scrap suppliers[/blue]")

    mine_suppliers = read_mines_as_suppliers(
        mine_data_excel_path=str(master_excel_path),
        mine_data_sheet_name=mines_sheet_name,
        location_csv=location_path,
    )
    console.print(f"[blue]  Read {len(mine_suppliers)} iron ore mine suppliers[/blue]")

    suppliers = scrap_suppliers + mine_suppliers
    write_repository = SupplierJsonRepository(json_path)
    write_repository.add_list(suppliers)
    console.print(f"[green]Sample mine/scrap suppliers data written to[/green]: {json_path}")
    console.print(
        f"[green]  Total suppliers: {len(suppliers)} ({len(scrap_suppliers)} scrap + {len(mine_suppliers)} mines)[/green]"
    )
    return write_repository


def scenario_fixture_path(fixtures_dir: Path, kind: str, scenario: str) -> Path:
    """
    The file a preparation writes for one demand or scrap scenario.

    Args:
        fixtures_dir: The preparation's fixtures folder.
        kind: "demand" or "scrap".
        scenario: The scenario's name in the sheet's "Scenario" column.

    Returns:
        Path: ``demand_scenarios/<slug>/demand_centers.json`` or ``scrap_scenarios/<slug>/suppliers.json`` under
        ``fixtures_dir``, ``<slug>`` the name in lower case with each run of characters other than letters and digits
        made one hyphen.

    Raises:
        ValueError: If the name holds no letter or digit.
    """
    folder, filename = {
        "demand": ("demand_scenarios", "demand_centers.json"),
        "scrap": ("scrap_scenarios", "suppliers.json"),
    }[kind]
    slug = re.sub(r"[\W_]+", "-", scenario.casefold()).strip("-")
    if not slug:
        raise ValueError(f"Scenario name {scenario!r} holds no letter or digit to name its folder")
    return fixtures_dir / folder / slug / filename


def write_scenario_index(json_path: Path, paths: dict[str, dict[str, Path]]) -> Path:
    """
    Write the index that maps each demand and scrap scenario name to its file.

    Args:
        json_path: The index, ``scenarios.json`` in the fixtures folder.
        paths: Under "demand" and "scrap", each scenario name and the path of its file.

    Returns:
        Path: ``json_path``, holding ``{"demand": {name: path}, "scrap": {name: path}}`` with each path relative to
        the fixtures folder, so readers never derive a name from a folder.
    """
    index = {
        kind: {name: path.relative_to(json_path.parent).as_posix() for name, path in kind_paths.items()}
        for kind, kind_paths in paths.items()
    }
    json_path.write_text(json.dumps(index, indent=2))
    return json_path


def recreate_scenario_fixtures(
    *,
    json_path: Path,
    master_excel_path: Path,
    sheet_name: str,
    mines_sheet_name: str,
    gravity_distances_path: Path,
    location_csv: Path,
) -> Path:
    """
    Write the demand centres of every demand scenario, the suppliers of every scrap scenario and their index.

    Args:
        json_path: The index, ``scenarios.json`` in the fixtures folder; the scenario files go under the same folder.
        master_excel_path: Workbook holding the demand and scrap sheet and the mines sheet.
        sheet_name: The demand and scrap sheet, with "Scenario" and "Metric" columns.
        mines_sheet_name: The iron ore mines sheet; its mines go into every scrap scenario's suppliers.
        gravity_distances_path: Pickled {iso3: {iso3: distance}} dict.
        location_csv: Country centroid CSV used to place each centre and supplier.

    Returns:
        Path: The index written by ``write_scenario_index``.

    Raises:
        ValueError: If two names of one kind would share a folder.

    Notes:
        A run picks its pair from the index, so one preparation serves every scenario. The sheet is read once per
        scenario and the mines once per scrap scenario.
    """
    fixtures_dir = json_path.parent
    names = read_demand_and_scrap_scenarios(master_excel_path, sheet_name)
    paths = {
        kind: {name: scenario_fixture_path(fixtures_dir, kind, name) for name in kind_names}
        for kind, kind_names in names.items()
    }
    for kind, kind_paths in paths.items():
        if len(set(kind_paths.values())) != len(kind_paths):
            raise ValueError(f"The {kind} scenarios {sorted(kind_paths)} do not each have a folder name of their own")

    for name, path in paths["demand"].items():
        path.parent.mkdir(parents=True, exist_ok=True)
        recreate_demand_center_data(
            json_path=path,
            demand_excel_path=master_excel_path,
            demand_sheet_name=sheet_name,
            gravity_distances_path=gravity_distances_path,
            location_csv=location_csv,
            demand_scenario=name,
        )
    for name, path in paths["scrap"].items():
        path.parent.mkdir(parents=True, exist_ok=True)
        recreate_mines_and_scrap_as_suppliers_data(
            json_path=path,
            master_excel_path=str(master_excel_path),
            scrap_sheet_name=sheet_name,
            mines_sheet_name=mines_sheet_name,
            location_csv=location_csv,
            gravity_distances_pkl_path=gravity_distances_path,
            scrap_scenario=name,
        )
    return write_scenario_index(json_path, paths)


def recreate_tarrifs_data(
    json_path: Path,
    tariff_excel_path: str,
    tariff_sheet_name: str = "Tariffs",
    country_mapping_sheet_name: str = "Country mapping",
) -> TariffJsonRepository:
    """
    Recreate the JSON sample tariffs data from the current Excel file.

    Args:
        json_path: Path to output JSON file.
        tariff_excel_path: Path to Excel file containing tariff data.
        tariff_sheet_name: Name of the tariff sheet in the Excel file.
        country_mapping_sheet_name: Name of the country mapping sheet in the Excel file.

    Returns:
        TariffJsonRepository containing the loaded tariffs.
    """
    # Load country mappings from the Excel file
    country_mappings = read_country_mappings(
        excel_path=Path(tariff_excel_path),
        sheet_name=country_mapping_sheet_name,
    )

    tariffs = read_tariffs(
        tariff_excel_path=tariff_excel_path,
        tariff_sheet_name=tariff_sheet_name,
        country_mappings=country_mappings,
    )
    # Start by deleting the existing file if it exists
    if json_path.exists():
        console.print(f"[blue]Deleting existing tariffs JSON file[/blue]: {json_path}")
        json_path.unlink()
    write_repository = TariffJsonRepository(json_path)
    write_repository.add_list(tariffs)

    console.print(f"[green]Sample tariffs data written to[/green]: {json_path}")
    return write_repository


def recreate_historic_trade_flows_data(
    json_path: Path,
    excel_path: Path,
    sheet_name: str = "Historic Trade Flows",
    country_mapping_sheet_name: str = "Country mapping",
) -> HistoricTradeFlowsJsonRepository | None:
    """Recreate the historic trade flows fixture from the master Excel file.

    Args:
        json_path: Path to the JSON fixture to write.
        excel_path: Path to the master Excel file.
        sheet_name: Name of the sheet (default: "Historic Trade Flows").
        country_mapping_sheet_name: Name of the country mapping sheet, used to check ISO3 codes.

    Returns:
        The repository pointing at the written fixture, or None when the
        optional sheet is absent. No fixture is written then.

    Raises:
        ValueError: When the sheet is present but malformed (see ``read_historic_trade_flows``).
    """
    if sheet_name not in pd.ExcelFile(excel_path).sheet_names:
        console.print(f"[yellow]Sheet '{sheet_name}' absent - not writing {json_path.name}[/yellow]")
        return None

    console.print(f"[blue]Reading historic trade flows from Excel[/blue]: {excel_path}")
    country_mappings = read_country_mappings(excel_path=Path(excel_path), sheet_name=country_mapping_sheet_name)
    flows = read_historic_trade_flows(excel_path, country_mappings=country_mappings, sheet_name=sheet_name)

    repo = HistoricTradeFlowsJsonRepository(json_path)
    repo.add_list(flows)
    console.print(f"[green]Writing historic trade flows to[/green]: {json_path}")
    return repo


def recreate_subsidy_data(
    json_path: Path,
    excel_path: Path,
    subsidies_sheet_name: str = "Subsidies",
    country_mapping_sheet_name: str = "Country mapping",
) -> SubsidyJsonRepository:
    """
    Recreate the JSON sample subsidy data from the current Excel file.
    """
    console.print(f"[blue]Reading subsidy data from Excel[/blue]: {excel_path}")

    subsidy_data = read_subsidies(
        excel_path, subsidies_sheet=subsidies_sheet_name, country_mapping_sheet=country_mapping_sheet_name
    )

    repo = SubsidyJsonRepository(json_path)
    repo.add_list(subsidy_data)
    console.print(f"[green]Writing subsidy data to[/green]: {json_path}")

    return repo


# geo_hierarchy: a country's first-order divisions keyed by ISO 3166-2 code (Location.geo_unit), generated from Natural
# Earth admin-1 + pycountry. Hand-verified overrides live in geo_hierarchy_overrides.py.


def _pycountry_top_level_codes(iso2: str) -> set[str]:
    """Return the first-order (top-level) ISO 3166-2 codes pycountry lists for a country.

    Args:
        iso2: ISO 3166-1 alpha-2 country code (e.g. "CN").

    Returns:
        Codes whose subdivision has no parent — i.e. the country's first-order divisions.
    """
    return {
        sub.code
        for sub in pycountry.subdivisions
        if sub.country_code == iso2 and getattr(sub, "parent_code", None) in (None, "")
    }


def build_geo_hierarchy(
    records: Iterable[dict[str, Any]],
    *,
    declared_iso2: Iterable[str] = ("CN",),
) -> list[dict[str, Any]]:
    """Build geo_hierarchy rows from Natural Earth admin-1 attribute records.

    For each declared country, keeps NE features whose `iso_3166_2` is a pycountry first-order
    (top-level) code, excluding any the model owns as a separate country
    (``OWNED_AS_SEPARATE_COUNTRY``). The top-level gate doubles as a family detector: a country
    whose NE features are one level too deep (Italy's provincie, France's departements) yields
    zero admitted units, which is raised as a loud error rather than emitted at the wrong level
    — those countries need the NE-`region`-column rollup path (not implemented; deferred).

    Args:
        records: NE admin-1 features as dicts carrying at least ``ADMIN1_COLUMNS``.
        declared_iso2: ISO 3166-1 alpha-2 codes of the countries to populate. Features of any
            other country are ignored, so they resolve at country level via the fallback.

    Returns:
        One row per first-order unit, sorted by ``geo_key``, each with: ``iso3``, ``geo_unit``
        (ISO 3166-2 code), ``geo_key`` (``iso3:code``), ``display_name``, ``unit_type``,
        ``ne_region`` (NE macro-grouping, faithful pass-through — consumed only by the later
        GEO percentile rollup), ``ne_name``.

    Raises:
        NotImplementedError: If a declared country has features but none are first-order codes
            (NE feature is finer than first-order) — it needs the region-column path.

    Notes:
        Validating against pycountry top-level codes also drops NE disputed placeholders such
        as ``CN-X01~`` (Paracel Islands) without a hand-maintained list.
    """
    declared = set(declared_iso2)
    records = list(records)
    rows: list[dict[str, Any]] = []

    for iso2 in declared:
        top_level = _pycountry_top_level_codes(iso2)
        excluded = OWNED_AS_SEPARATE_COUNTRY.get(iso2, set())
        country_records = [r for r in records if r.get("iso_a2") == iso2]
        admitted = 0

        for record in country_records:
            code = (record.get("iso_3166_2") or "").strip()
            if not code or code in excluded or code not in top_level:
                continue
            admitted += 1
            iso3 = record["adm0_a3"]
            ne_name = (record.get("name") or "").strip()
            rows.append(
                {
                    "iso3": iso3,
                    "geo_unit": code,
                    "geo_key": compose_geo_key(iso3, code),
                    "display_name": GEO_UNIT_DISPLAY_OVERRIDES.get(code, ne_name),
                    "unit_type": (record.get("type_en") or "").strip(),
                    "ne_region": (record.get("region") or "").strip(),
                    "ne_name": ne_name,
                }
            )

        if country_records and admitted == 0:
            raise NotImplementedError(
                f"{iso2}: no NE admin-1 feature is a first-order ISO 3166-2 unit — the feature "
                f"level is finer than first-order (e.g. provinces, not regions). This country "
                f"needs the NE `region`-column rollup path, which is not implemented."
            )

    rows.sort(key=lambda row: row["geo_key"])
    return rows


def recreate_geo_hierarchy_data(
    geo_hierarchy_json_path: Path,
    admin1_shapefile_path: Path,
    declared_iso2: Iterable[str] = ("CN",),
) -> list[dict]:
    """Recreate geo_hierarchy.json from the Natural Earth admin-1 shapefile.

    Args:
        geo_hierarchy_json_path: Output path for the generated table.
        admin1_shapefile_path: Path to ``ne_10m_admin_1_states_provinces.shp``.
        declared_iso2: Countries to populate (China only for now).

    Returns:
        The geo_hierarchy rows that were written, for in-memory use by the caller
        (e.g. handing the valid geo-keys to the plants readers without re-reading the file).
    """
    import geopandas as gpd

    console.print(f"[blue]Reading Natural Earth admin-1 from[/blue]: {admin1_shapefile_path}")
    gdf = gpd.read_file(admin1_shapefile_path)
    present = [column for column in ADMIN1_COLUMNS if column in gdf.columns]
    rows = build_geo_hierarchy(gdf[present].to_dict("records"), declared_iso2=declared_iso2)

    geo_hierarchy_json_path.write_text(json.dumps(rows, indent=2, ensure_ascii=False))
    console.print(f"[green]Wrote {len(rows)} geo_hierarchy rows to[/green]: {geo_hierarchy_json_path}")
    return rows


GEO_OPTIONS_COLUMNS = [
    "Region",
    "Country (iso3)",
    "Country (name)",
    "Subnational (geo_unit)",
    "Subnational (display_name)",
    "unit_type",
    "geo_key",
]


def write_geo_options_csv(geo_hierarchy_json_path: Path, out_csv_path: Path) -> Path:
    """Generate the ``geo_options.csv`` reference from a ``geo_hierarchy.json``.

    One row per populated sub-national unit, sorted by ``geo_key`` — the human-facing list of authorable
    geo-keys to paste into the master Excel. The country name is joined from the sibling
    ``country_mappings.json`` (the model's own iso3→name source; the hierarchy rows carry no country
    name), and is left blank if that file is absent. ``Region`` is the Natural Earth ``ne_region``
    pass-through and is blank for units NE leaves unregioned.

    Args:
        geo_hierarchy_json_path: Path to a generated ``geo_hierarchy.json``.
        out_csv_path: Destination CSV path.

    Returns:
        The path the CSV was written to.
    """
    rows = json.loads(geo_hierarchy_json_path.read_text())

    iso3_to_name: dict[str, str] = {}
    country_mappings_path = geo_hierarchy_json_path.parent / "country_mappings.json"
    if country_mappings_path.exists():
        for mapping in json.loads(country_mappings_path.read_text()):
            iso3_code = mapping.get("ISO 3-letter code")
            if iso3_code:
                iso3_to_name[iso3_code] = mapping.get("Country", "")

    out_rows = []
    for row in sorted(rows, key=lambda r: r["geo_key"]):
        iso3 = row["iso3"]
        out_rows.append(
            {
                "Region": row.get("ne_region", ""),
                "Country (iso3)": iso3,
                "Country (name)": iso3_to_name.get(iso3, ""),
                "Subnational (geo_unit)": row["geo_unit"],
                "Subnational (display_name)": row["display_name"],
                "unit_type": row.get("unit_type", ""),
                "geo_key": row["geo_key"],
            }
        )

    with out_csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=GEO_OPTIONS_COLUMNS)
        writer.writeheader()
        writer.writerows(out_rows)

    console.print(f"[green]Wrote {len(out_rows)} geo_options rows to[/green]: {out_csv_path}")
    return out_csv_path


def recreate_willingness_to_pay_data(
    json_path: Path,
    excel_path: Path,
    country_mappings: list,
    willingness_to_pay_sheet_name: str = "Willingness to pay",
) -> WillingnessToPayJsonRepository:
    """
    Recreate the JSON willingness to pay data from the current Excel file.

    Args:
        json_path: Path to the JSON file to write
        excel_path: Path to the Excel file to read from
        country_mappings: List of CountryMapping objects for resolving regions
        willingness_to_pay_sheet_name: Name of the sheet in Excel (default: "Willingness to pay")

    Returns:
        The repository instance pointing to the newly written JSON
    """
    console.print(f"[blue]Reading willingness to pay data from Excel[/blue]: {excel_path}")

    wtp_data = read_willingness_to_pay(
        excel_path,
        country_mappings=country_mappings,
        sheet_name=willingness_to_pay_sheet_name,
    )

    repo = WillingnessToPayJsonRepository(json_path)
    repo.add_list(wtp_data)
    console.print(f"[green]Writing willingness to pay data to[/green]: {json_path}")

    return repo


def recreate_carbon_costs_data(carbon_cost_json_path: Path, excel_path: Path) -> CarbonCostsJsonRepository:
    """
    Recreate the JSON carbon‐costs data from the current Excel file.
    If a JSON file already exists at json_path, it is deleted first.
    Returns the repository instance pointing to the newly written JSON.
    """
    # 1) Read domain objects from Excel:
    series_list = read_carbon_costs(excel_path)

    console.print(f"[green]Writing carbon_costs to[/green]: {carbon_cost_json_path}")

    # 3) Instantiate repository and write the new list:
    repo = CarbonCostsJsonRepository(carbon_cost_json_path)
    repo.add_list(series_list)
    return repo


def recreate_region_emissivity_data(
    region_emissivity_json_path: Path,
    excel_path: Path,
    grid_emissivity_sheet: str = "Power grid emissivity",
    gas_coke_emissivity_sheet: str = "Met coal & gas emissions",
) -> RegionEmissivityJsonRepository:
    """
    Recreate the JSON grid emissivity data from the current Excel file.
    """
    console.print(f"[blue]Reading grid emissivity data from Excel[/blue]: {excel_path} sheet Power grid emissivity")

    grid_emissivity_data = read_regional_emissivities(
        excel_path=excel_path, grid_sheet_name=grid_emissivity_sheet, gas_sheet_name=gas_coke_emissivity_sheet
    )

    repo = RegionEmissivityJsonRepository(region_emissivity_json_path)
    repo.add_list(grid_emissivity_data)
    console.print(f"[green]Writing carbon_costs to[/green]: {region_emissivity_json_path}")

    return repo


def recreate_input_costs_data(
    input_costs_json_path: Path,
    excel_path: Path,
    input_costs_sheet: str = "Input costs",
) -> InputCostsJsonRepository:
    """
    Recreate the JSON input‐costs file from a list of InputCosts domain objects.
    If a JSON file already exists at json_path, it is deleted first.
    Returns the repository instance pointing to the newly written JSON.
    """
    ic_list = read_regional_input_prices_from_master_excel(
        excel_path=excel_path,
        input_costs_sheet=input_costs_sheet,
    )

    # Augment input costs with hydrogen prices derived from electricity + CAPEX/OPEX inputs.
    hydrogen_efficiency_entries = read_hydrogen_efficiency(excel_path)
    hydrogen_capex_entries = read_hydrogen_capex_opex(excel_path)

    if hydrogen_efficiency_entries and hydrogen_capex_entries:
        hydrogen_efficiency_by_year = {entry.year: entry.efficiency for entry in hydrogen_efficiency_entries}
        hydrogen_capex_by_country = {entry.country_code: entry.values for entry in hydrogen_capex_entries}

        # Index InputCosts for quick lookup and capture electricity price per year
        ic_index: dict[tuple[str, Year], InputCosts] = {}
        electricity_by_year: dict[Year, dict[str, float]] = defaultdict(dict)
        for ic in ic_list:
            year = Year(int(ic.year))
            ic_index[(ic.geo_key, year)] = ic
            electricity_price = ic.costs.get("electricity")
            if electricity_price is not None:
                electricity_by_year[year][ic.geo_key] = electricity_price

        for year, electricity_by_country in electricity_by_year.items():
            # Filter to countries where we have CAPEX/OPEX values for the current year
            # H2 capex is country-keyed, so sub-national geo_keys fall out here (handled at runtime)
            applicable_electricity = {
                geo_key: price
                for geo_key, price in electricity_by_country.items()
                if geo_key in hydrogen_capex_by_country and year in hydrogen_capex_by_country[geo_key]
            }
            if not applicable_electricity:
                continue

            try:
                lcoh_by_country = calculate_lcoh_from_electricity_country_level(
                    electricity_by_country=applicable_electricity,
                    hydrogen_efficiency=hydrogen_efficiency_by_year,
                    hydrogen_capex_opex=hydrogen_capex_by_country,
                    year=year,
                )
            except ValueError as exc:
                console.print(
                    f"[yellow]Skipping hydrogen price derivation for {int(year)} due to data gap: {exc}[/yellow]"
                )
                continue

            for geo_key, usd_per_kg in lcoh_by_country.items():
                existing_ic: InputCosts | None = ic_index.get((geo_key, year))
                if existing_ic is None:
                    continue
                # Convert USD/kg to USD/t to match other BOM-aligned commodities.
                existing_ic.costs["hydrogen"] = usd_per_kg * T_TO_KG

    repo = InputCostsJsonRepository(input_costs_json_path)
    repo.add_list(ic_list)
    console.print(f"[blue]Written input costs to[/blue]: {input_costs_json_path}")
    return repo


def recreate_plant_groups_data(*, plants_json_path: Path, plant_groups_json_path: Path) -> PlantGroupJsonRepository:
    """
    Recreate the JSON sample plant group data from the current plants JSON file.
    """
    console.print(f"[blue]Reading sample plants for grouping[/blue]: {plants_json_path}")
    plant_repo = PlantJsonRepository(plants_json_path, PLANT_LIFETIME)
    plants_list = plant_repo.list()

    console.print("[blue]Grouping plants into plant groups[/blue]")
    pgs: dict[str, list[Plant]] = {}
    for plant in plants_list:
        parent_id = plant.ultimate_plant_group
        pgs.setdefault(parent_id, []).append(plant)

    console.print(f"[blue]Writing plant groups to[/blue]: {plant_groups_json_path}")
    group_repo = PlantGroupJsonRepository(plant_groups_json_path, PLANT_LIFETIME)
    group_repo.add_list([PlantGroup(plant_group_id=gid, plants=pgs[gid]) for gid in sorted(pgs)])
    console.print(f"[green]Sample plant groups data written to[/green]: {plant_groups_json_path}")
    return group_repo


def recreate_primary_feedstock_data(
    primary_feedstock_json_path: Path, excel_path: Path, bom_excel_sheet: str = "Bill of Materials"
) -> PrimaryFeedstockJsonRepository:
    """
    Recreate the JSON PrimaryFeedstock data.
    If json_path already exists, it is deleted first.
    If excel_path is provided, read from that Excel to build domain objects; otherwise,
    you must have already constructed a list of PrimaryFeedstock elsewhere.
    """
    # 2) Instantiate repository:
    repo = PrimaryFeedstockJsonRepository(primary_feedstock_json_path)

    # 3) If an Excel path is provided, read from it and write those entries:
    pf_dict, aggregated_constraints = read_dynamic_business_cases(str(excel_path), excel_sheet=bom_excel_sheet)
    # Flatten the dict to get a single list of PrimaryFeedstock objects
    pf_list = [pf for pf_list in pf_dict.values() for pf in pf_list]
    repo.add_list(pf_list)
    # Note: aggregated_constraints are not stored in the repository - they should be added to environment

    return repo


def recreate_capex_data(capex_json_path: Path, master_excel_path: Path | None = None) -> CapexJsonRepository:
    """Recreate capex data from master Excel file."""
    if not master_excel_path:
        raise ValueError("master_excel_path is required for recreate_capex_data")

    # 2) Instantiate repository:
    repo = CapexJsonRepository(capex_json_path)

    console.print(f"[green]Writing capex data to[/green]: {capex_json_path}")
    capex_data_list = read_capex_and_learning_rate_data(str(master_excel_path))
    repo.add_list(capex_data_list)

    return repo


def recreate_cost_of_capital_data(
    cost_of_capital_json_path: Path, master_excel_path: Path | None = None
) -> CostOfCapitalJsonRepository:
    """Recreate cost of capital data from master Excel file."""
    if not master_excel_path:
        raise ValueError("master_excel_path is required for recreate_cost_of_capital_data")

    # 2) Instantiate repository:
    repo = CostOfCapitalJsonRepository(cost_of_capital_json_path)

    # 3) If an Excel path is provided, read from it and write those entries:
    console.print(f"[green]Writing cost_of_capital data to[/green]: {cost_of_capital_json_path}")
    costs_of_capital_list = read_cost_of_capital(str(master_excel_path))
    repo.add_list(costs_of_capital_list)

    return repo


def recreate_tech_switches_data(tech_switches_csv_path: Path, master_excel_path: Path) -> Path:
    """
    Extract tech switches from Master Excel file and save as CSV.

    Args:
        tech_switches_csv_path: Path where the CSV should be saved
        master_excel_path: Path to master Excel file

    Returns:
        Path to the created CSV file
    """
    from steelo.adapters.dataprocessing.master_excel_reader import MasterExcelReader

    with MasterExcelReader(master_excel_path) as reader:
        result = reader.read_tech_switches()

        if result.success:
            # Copy the extracted CSV to the desired location
            shutil.copy2(result.file_path, tech_switches_csv_path)
            return tech_switches_csv_path
        else:
            # Raise error with details
            error_msgs = [e.message for e in result.errors] if result.errors else ["Unknown error"]
            raise ValueError(f"Failed to extract tech switches from master Excel: {'; '.join(error_msgs)}")


def recreate_legal_process_connectors_data(
    legal_process_connectors_json_path: Path, excel_path: Path, sheet_name: str = "Legal Process connectors"
) -> LegalProcessConnectorJsonRepository:
    """Recreate legal process connectors data from master Excel file."""
    console.print(f"[blue]Reading legal process connectors from Excel[/blue]: {excel_path}")

    # Read data from Excel
    legal_process_connectors = read_legal_process_connectors(excel_path, sheet_name)

    # Create repository and save
    repo = LegalProcessConnectorJsonRepository(legal_process_connectors_json_path)
    repo.add_list(legal_process_connectors)

    console.print(
        f"[green]Created {legal_process_connectors_json_path.name} with "
        f"{len(legal_process_connectors)} legal process connectors entries[/green]"
    )
    return repo


def recreate_hydrogen_efficiency_data(
    hydrogen_efficiency_json_path: Path, excel_path: Path, sheet_name: str = "Hydrogen efficiency"
) -> HydrogenEfficiencyJsonRepository:
    """
    Recreate hydrogen efficiency data JSON from master Excel.

    Args:
        hydrogen_efficiency_json_path: Output path for JSON file
        excel_path: Path to master Excel file
        sheet_name: Name of the sheet containing hydrogen efficiency data

    Returns:
        Repository instance with the loaded data
    """
    console.print(f"[blue]Reading hydrogen efficiency data from Excel[/blue]: {excel_path}")

    # Read data from Excel
    hydrogen_efficiency = read_hydrogen_efficiency(excel_path, sheet_name)

    # Create repository and save
    repo = HydrogenEfficiencyJsonRepository(hydrogen_efficiency_json_path)
    repo.add_list(hydrogen_efficiency)

    console.print(
        f"[green]Created {hydrogen_efficiency_json_path.name} with "
        f"{len(hydrogen_efficiency)} hydrogen efficiency entries[/green]"
    )
    return repo


def recreate_hydrogen_capex_opex_data(
    hydrogen_capex_opex_json_path: Path, excel_path: Path, sheet_name: str = "Hydrogen CAPEX_OPEX component"
) -> HydrogenCapexOpexJsonRepository:
    """
    Recreate hydrogen CAPEX/OPEX data JSON from master Excel.

    Args:
        hydrogen_capex_opex_json_path: Output path for JSON file
        excel_path: Path to master Excel file
        sheet_name: Name of the sheet containing hydrogen CAPEX/OPEX data

    Returns:
        Repository instance with the loaded data
    """
    console.print(f"[blue]Reading hydrogen CAPEX/OPEX data from Excel[/blue]: {excel_path}")

    # Read data from Excel
    hydrogen_capex_opex = read_hydrogen_capex_opex(excel_path, sheet_name)

    # Create repository and save
    repo = HydrogenCapexOpexJsonRepository(hydrogen_capex_opex_json_path)
    repo.add_list(hydrogen_capex_opex)

    console.print(
        f"[green]Created {hydrogen_capex_opex_json_path.name} with "
        f"{len(hydrogen_capex_opex)} hydrogen CAPEX/OPEX entries[/green]"
    )
    return repo


def recreate_transport_emissions_data(
    transport_emissions_json_path: Path, excel_path: Path, sheet_name: str = "Transport emissions"
) -> TransportKPIJsonRepository:
    """Recreate transport emissions JSON from master Excel, combining emissions and transportation costs."""
    console.print(f"[blue]Reading transport KPIs (emissions + costs) from Excel[/blue]: {excel_path}")

    # Read combined data from both emissions and transportation costs sheets
    transport_kpis = read_transport_kpis_combined(
        excel_path, emissions_sheet=sheet_name, costs_sheet="Transportation costs"
    )

    # Create repository and save
    repo = TransportKPIJsonRepository(transport_emissions_json_path)
    repo.add_list(transport_kpis)

    console.print(
        f"[green]Created {transport_emissions_json_path.name} with {len(transport_kpis)} combined transport KPI entries[/green]"
    )
    return repo


def recreate_biomass_availability_data(
    biomass_availability_json_path: Path, excel_path: Path, sheet_name: str = "Biomass availability"
) -> BiomassAvailabilityJsonRepository:
    """Recreate biomass availability JSON from master Excel (includes both biomass and CO2 storage)."""
    console.print(f"[blue]Reading biomass availability from Excel[/blue]: {excel_path}")

    # Read biomass data from Excel
    biomass_availabilities = read_biomass_availability(excel_path, sheet_name)

    # Read CO2 storage data from Excel
    console.print(f"[blue]Reading CO2 storage availability from Excel[/blue]: {excel_path}")
    co2_availabilities = read_co2_storage_availability(excel_path, "CO2 storage")

    # Combine both types of constraints
    all_availabilities = biomass_availabilities + co2_availabilities

    # Create repository and save
    repo = BiomassAvailabilityJsonRepository(biomass_availability_json_path)
    repo.add_list(all_availabilities)

    console.print(
        f"[green]Created {biomass_availability_json_path.name} with "
        f"{len(biomass_availabilities)} biomass and {len(co2_availabilities)} CO2 storage entries "
        f"(total: {len(all_availabilities)} entries)[/green]"
    )
    return repo


def recreate_technology_emission_factors_data(
    technology_emission_factors_json_path: Path, excel_path: Path, sheet_name: str = "Technology emission factors"
) -> TechnologyEmissionFactorsJsonRepository:
    """
    Recreate technology emission factors JSON from master Excel.

    Args:
        technology_emission_factors_json_path: Output path for JSON file
        excel_path: Path to master Excel file
        sheet_name: Name of the sheet containing technology emission factors data

    Returns:
        Repository instance with the loaded data
    """
    console.print(f"[blue]Reading technology emission factors data from Excel[/blue]: {excel_path}")

    # Read data from Excel
    technology_emission_factors = read_technology_emission_factors(excel_path, sheet_name)

    # Create repository and save
    repo = TechnologyEmissionFactorsJsonRepository(technology_emission_factors_json_path)
    repo.add_list(technology_emission_factors)

    console.print(
        f"[green]Created {technology_emission_factors_json_path.name} with "
        f"{len(technology_emission_factors)} technology emission factors entries[/green]"
    )
    return repo


def recreate_fopex_data(fopex_json_path: Path, excel_path: Path, sheet_name: str = "Fixed OPEX") -> FOPEXRepository:
    """
    Recreate FOPEX JSON from master Excel.

    Args:
        fopex_json_path: Output path for JSON file
        excel_path: Path to master Excel file
        sheet_name: Name of the sheet containing FOPEX data

    Returns:
        Repository instance with the loaded data
    """
    console.print(f"[blue]Reading FOPEX data from Excel[/blue]: {excel_path}")

    # Read data from Excel
    fopex_list = read_fopex(excel_path, sheet_name)

    # Create repository and save
    repo = FOPEXRepository(fopex_json_path)
    repo.add_list(fopex_list)

    console.print(f"[green]Created {fopex_json_path.name} with {len(fopex_list)} FOPEX entries[/green]")
    return repo


def recreate_carbon_border_mechanisms_data(
    *,
    json_path: Path,
    master_excel_path: Path,
    sheet_name: str = "CBAM",
) -> CarbonBorderMechanismJsonRepository:
    """Recreate carbon_border_mechanisms.json from master Excel file.

    Args:
        json_path: Path where the JSON file will be created
        master_excel_path: Path to the master Excel file
        sheet_name: Name of the sheet containing CBAM data (default: "CBAM")

    Returns:
        Repository instance with the loaded data
    """
    console.print(f"[blue]Creating carbon border mechanisms[/blue]: {json_path}")

    if not master_excel_path or not master_excel_path.exists():
        raise ValueError("Master Excel file is required to create carbon_border_mechanisms.json")

    # Read mechanisms from master Excel
    mechanisms = read_carbon_border_mechanisms(master_excel_path, sheet_name)

    # Create repository and save
    repo = CarbonBorderMechanismJsonRepository(json_path)
    repo.add_list(mechanisms)

    # Write to file - use the mechanisms that were added
    from ..adapters.repositories.json_repository import CarbonBorderMechanismInDb

    mechanisms_in_db = [CarbonBorderMechanismInDb.from_domain(m) for m in repo._mechanisms_to_write]
    repo._write_models(mechanisms_in_db)

    console.print(f"[green]Created {json_path.name} with {len(mechanisms)} carbon border mechanisms[/green]")
    return repo


def recreate_fallback_material_costs(
    fallback_material_costs_json_path: Path, excel_path: Path, sheet_name: str = "Fallback material cost"
) -> FallbackMaterialCostJsonRepository:
    """Recreate fallback material costs JSON from master Excel."""
    console.print(f"[blue]Reading fallback material costs from Excel[/blue]: {excel_path}")

    try:
        # Read data from Excel
        fallback_costs = read_fallback_material_costs(excel_path, sheet_name)
    except Exception as e:
        console.print(f"[yellow]Sheet '{sheet_name}' not found or error reading: {e}[/yellow]")
        console.print("[yellow]Creating empty fallback material costs file[/yellow]")
        fallback_costs = []

    # Create repository and save
    repo = FallbackMaterialCostJsonRepository(fallback_material_costs_json_path)
    repo.add_list(fallback_costs)

    console.print(
        f"[green]Created {fallback_material_costs_json_path.name} with "
        f"{len(fallback_costs)} fallback material cost entries[/green]"
    )
    return repo


def chinese_capacity_pool_geo_keys() -> set[str]:
    """The geo_keys of every Chinese first-order unit the model resolves.

    Built with the same construction as ``build_geo_hierarchy`` (pycountry
    first-order codes minus units owned as separate countries) because the
    geo_hierarchy fixture is generated in a later preparation step and does
    not exist yet when the capacity pool fixtures are recreated.
    """
    codes = _pycountry_top_level_codes("CN") - OWNED_AS_SEPARATE_COUNTRY.get("CN", set())
    return {compose_geo_key("CHN", code) for code in codes}


def _report_capacity_pool_issues(issues: list) -> None:
    """Report validation issues: warnings are logged, errors fail recreation.

    Raises:
        ValueError: When any issue is an error, listing every error found.
    """
    warnings = [issue for issue in issues if issue.severity == "warning"]
    errors = [issue for issue in issues if issue.severity == "error"]
    if warnings:
        console.print(f"[yellow]Capacity pool content gaps ({len(warnings)}) - fixtures still build:[/yellow]")
    for issue in warnings:
        console.print(f"[yellow]  {issue.sheet}: {issue.message}[/yellow]")
        logger.warning("%s: %s", issue.sheet, issue.message)
    if errors:
        detail = "\n".join(f"{issue.sheet}: {issue.message}" for issue in errors)
        raise ValueError(f"Capacity pool sheet validation failed:\n{detail}")


def recreate_capacity_pool_provinces_data(
    json_path: Path,
    excel_path: Path,
    sheet_name: str = "Capacity pool - CHN provinces",
) -> CapacityPoolProvinceJsonRepository | None:
    """Recreate the capacity pool provinces fixture from the master Excel file.

    Args:
        json_path: Path to the JSON fixture to write.
        excel_path: Path to the master Excel file.
        sheet_name: Name of the sheet (default: "Capacity pool - CHN provinces").

    Returns:
        The repository pointing at the written fixture, or None when the
        optional sheet is absent — no fixture is written then, so a missing
        fixture stays distinguishable from an empty one.

    Raises:
        ValueError: When the sheet is present but fails validation.
    """
    from ..capacity_policy.validation import validate_provinces

    if sheet_name not in pd.ExcelFile(excel_path).sheet_names:
        console.print(f"[yellow]Sheet '{sheet_name}' absent - not writing {json_path.name}[/yellow]")
        return None

    console.print(f"[blue]Reading capacity pool provinces from Excel[/blue]: {excel_path}")
    rows = read_capacity_pool_provinces(excel_path, sheet_name=sheet_name)
    _report_capacity_pool_issues(
        validate_provinces(rows, chinese_geo_keys=chinese_capacity_pool_geo_keys(), sheet=sheet_name)
    )

    repo = CapacityPoolProvinceJsonRepository(json_path)
    repo.add_list(rows)
    console.print(f"[green]Writing capacity pool provinces to[/green]: {json_path}")
    return repo


def recreate_capacity_pool_technologies_data(
    json_path: Path,
    excel_path: Path,
    sheet_name: str = "Capacity pool - technologies",
) -> CapacityPoolTechnologyJsonRepository | None:
    """Recreate the capacity pool technologies fixture from the master Excel file.

    Sheet names are validated against the same workbook's technology roster
    (`Techno-economic details`) and reductant vocabulary (`Bill of Materials`).
    Unauthored classification flags are content gaps: they warn here and only
    block a run with the policy enabled. Alongside the fixture, the effective
    transition-ratio grid implied by the flags and overrides is written as a
    diagnostic CSV — generated, never authored.

    Args:
        json_path: Path to the JSON fixture to write.
        excel_path: Path to the master Excel file.
        sheet_name: Name of the sheet (default: "Capacity pool - technologies").

    Returns:
        The repository pointing at the written fixture, or None when the
        optional sheet is absent (no fixture, no grid).

    Raises:
        ValueError: When the sheet is present but fails validation.
    """
    from ..capacity_policy.config import CapacityPolicyConfig
    from ..capacity_policy.inputs import effective_ratio_grid
    from ..capacity_policy.validation import validate_technologies

    if sheet_name not in pd.ExcelFile(excel_path).sheet_names:
        console.print(f"[yellow]Sheet '{sheet_name}' absent - not writing {json_path.name}[/yellow]")
        return None

    console.print(f"[blue]Reading capacity pool technologies from Excel[/blue]: {excel_path}")
    rows = read_capacity_pool_technologies(excel_path, sheet_name=sheet_name)
    techno_df = pd.read_excel(excel_path, sheet_name="Techno-economic details")
    roster = set(techno_df["Technology"].dropna().astype(str).str.strip())
    bom_df = pd.read_excel(excel_path, sheet_name="Bill of Materials")
    vocabulary = set(bom_df["Reductant"].dropna().astype(str).str.strip())
    _report_capacity_pool_issues(
        validate_technologies(rows, technology_roster=roster, reductant_vocabulary=vocabulary, sheet=sheet_name)
    )

    repo = CapacityPoolTechnologyJsonRepository(json_path)
    repo.add_list(rows)
    console.print(f"[green]Writing capacity pool technologies to[/green]: {json_path}")

    labels, grid = effective_ratio_grid(rows, CapacityPolicyConfig().replacement_ratio)
    grid_path = json_path.parent / "capacity_pool_ratio_grid.csv"
    with open(grid_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["old route \\ new route"] + labels)
        for label, line in zip(labels, grid):
            writer.writerow([label] + line)
    console.print(f"[green]Wrote effective ratio grid diagnostic to[/green]: {grid_path}")
    return repo


def recreate_capacity_pool_opening_credits_data(
    json_path: Path,
    excel_path: Path,
    sheet_name: str = "Capacity pool - opening credits",
) -> CapacityPoolOpeningCreditJsonRepository | None:
    """Recreate the capacity pool opening-credits fixture from the master Excel file.

    Args:
        json_path: Path to the JSON fixture to write.
        excel_path: Path to the master Excel file.
        sheet_name: Name of the sheet (default: "Capacity pool - opening credits").

    Returns:
        The repository pointing at the written fixture, or None when the
        optional sheet is absent — no fixture is written then.

    Raises:
        ValueError: When the sheet is present but fails validation.
    """
    from ..capacity_policy.validation import validate_opening_credits

    if sheet_name not in pd.ExcelFile(excel_path).sheet_names:
        console.print(f"[yellow]Sheet '{sheet_name}' absent - not writing {json_path.name}[/yellow]")
        return None

    console.print(f"[blue]Reading capacity pool opening credits from Excel[/blue]: {excel_path}")
    rows = read_capacity_pool_opening_credits(excel_path, sheet_name=sheet_name)
    techno_df = pd.read_excel(excel_path, sheet_name="Techno-economic details")
    roster = set(techno_df["Technology"].dropna().astype(str).str.strip())
    _report_capacity_pool_issues(
        validate_opening_credits(
            rows,
            technology_roster=roster,
            chinese_geo_keys=chinese_capacity_pool_geo_keys(),
            sheet=sheet_name,
        )
    )

    repo = CapacityPoolOpeningCreditJsonRepository(json_path)
    repo.add_list(rows)
    console.print(f"[green]Writing capacity pool opening credits to[/green]: {json_path}")
    return repo
