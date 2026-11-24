import logging
from unittest.mock import Mock

import pytest


from steelo.domain.constants import PLACEHOLDER_SUPPLIER_ISO3, Volumes
from steelo.domain.models import (
    CommodityAllocations,
    DemandCenter,
    FurnaceGroup,
    Location,
    Plant,
    Supplier,
    TransportKPI,
)

# Country-to-country route distances in km, read from the source location as in the master data
DISTANCES_KM = {
    "AUS": {"DEU": 20_000.0},
    "BRA": {"DEU": 10_000.0},
    "SWE": {"DEU": 1_000.0},
}


def make_location(iso3: str) -> Location:
    """Build a mocked location in one country, with its route distances from DISTANCES_KM.

    Args:
        iso3: Country of the location.

    Returns:
        A Location spec mock.
    """
    location = Mock(spec=Location)
    location.iso3 = iso3
    location.lat = 0.0
    location.lon = 0.0
    location.distance_to_other_iso3 = DISTANCES_KM.get(iso3, {})
    return location


def make_plant_and_furnace_group(iso3: str) -> tuple[Plant, FurnaceGroup]:
    """Build a mocked (Plant, FurnaceGroup) allocation node located in one country.

    Args:
        iso3: Country of the plant.

    Returns:
        A (Plant, FurnaceGroup) tuple of spec mocks.
    """
    plant = Mock(spec=Plant)
    plant.location = make_location(iso3)
    furnace_group = Mock(spec=FurnaceGroup)
    # Reset once per year by the caller (CommodityAllocations.reset_transport_emissions)
    furnace_group.transport_emissions = 0.0
    plant.furnace_groups = [furnace_group]
    return plant, furnace_group


def make_supplier(iso3: str) -> Supplier:
    """Build a mocked supplier located in one country.

    Args:
        iso3: Country of the supplier.

    Returns:
        A Supplier spec mock with a location.

    Notes:
        `Supplier.location` is set in `__init__`, so the spec mock lacks it until assigned here.
    """
    supplier = Mock(spec=Supplier)
    supplier.location = make_location(iso3)
    return supplier


def make_transport_kpi(reporter_iso: str, partner_iso: str, commodity: str, ghg_factor: float) -> TransportKPI:
    """Build a transport record for one route.

    Args:
        reporter_iso: Origin country.
        partner_iso: Destination country.
        commodity: Commodity shipped.
        ghg_factor: Emission factor of the route.

    Returns:
        A TransportKPI with a zero transportation cost.
    """
    return TransportKPI(
        reporter_iso=reporter_iso,
        partner_iso=partner_iso,
        commodity=commodity,
        ghg_factor=ghg_factor,
        transportation_cost=0.0,
        updated_on="2026-10-09",
    )


def test_update_transport_emissions_sums_factor_times_volume_times_distance_over_sources():
    """A furnace group fed by a supplier and another furnace group gets the sum of factor x volume x distance."""
    supplier = make_supplier("AUS")
    source_plant, source_fg = make_plant_and_furnace_group("BRA")
    destination = make_plant_and_furnace_group("DEU")
    allocations = {
        supplier: {destination: Volumes(100.0)},
        (source_plant, source_fg): {destination: Volumes(50.0)},
    }
    transport_emissions = [
        make_transport_kpi("AUS", "DEU", "io_high", 0.5),
        make_transport_kpi("BRA", "DEU", "io_high", 0.2),
        make_transport_kpi("AUS", "DEU", "scrap", 9.0),
        make_transport_kpi("DEU", "AUS", "io_high", 9.0),
    ]

    CommodityAllocations(commodity="io_high", allocations=allocations).update_transport_emissions(
        transport_emissions,
    )

    _, destination_fg = destination
    assert destination_fg.transport_emissions == 0.5 * 100.0 * 20_000.0 + 0.2 * 50.0 * 10_000.0


def test_update_transport_emissions_closely_allocated_commodity_is_zero():
    """Hot metal contributes zero even on a cross-border route with a recorded factor."""
    source = make_plant_and_furnace_group("CHN")
    destination = make_plant_and_furnace_group("JPN")
    allocations = {source: {destination: Volumes(200.0)}}
    transport_emissions = [make_transport_kpi("CHN", "JPN", "hot_metal", 0.3)]

    CommodityAllocations(commodity="hot_metal", allocations=allocations).update_transport_emissions(
        transport_emissions,
    )

    _, destination_fg = destination
    assert destination_fg.transport_emissions == 0.0


def test_update_transport_emissions_domestic_route_is_zero():
    """A domestic route contributes zero, so it needs no transport record."""
    supplier = make_supplier("DEU")
    destination = make_plant_and_furnace_group("DEU")
    allocations = {supplier: {destination: Volumes(100.0)}}
    transport_emissions = [make_transport_kpi("AUS", "DEU", "scrap", 0.5)]

    CommodityAllocations(commodity="scrap", allocations=allocations).update_transport_emissions(
        transport_emissions,
    )

    _, destination_fg = destination
    assert destination_fg.transport_emissions == 0.0


def test_update_transport_emissions_unrecorded_route_is_zero_and_warns(caplog):
    """A cross-border route without a record for the commodity contributes zero and is named in a warning."""
    supplier = make_supplier("SWE")
    destination = make_plant_and_furnace_group("DEU")
    allocations = {supplier: {destination: Volumes(100.0)}}
    transport_emissions = [
        make_transport_kpi("SWE", "DEU", "steel", 0.2),
        make_transport_kpi("SWE", "POL", "io_high", 9.0),
    ]

    with caplog.at_level(logging.WARNING):
        CommodityAllocations(commodity="io_high", allocations=allocations).update_transport_emissions(
            transport_emissions,
        )

    _, destination_fg = destination
    assert destination_fg.transport_emissions == 0.0
    assert "SWE->DEU" in caplog.text


def test_update_transport_emissions_ignores_demand_centre_destinations():
    """A demand-centre destination gets no transport emissions and adds nothing to furnace groups."""
    supplier = make_supplier("AUS")
    demand_centre = Mock(spec=DemandCenter)
    destination = make_plant_and_furnace_group("DEU")
    allocations = {
        supplier: {
            demand_centre: Volumes(1000.0),
            destination: Volumes(10.0),
        },
    }
    transport_emissions = [make_transport_kpi("AUS", "DEU", "steel", 0.4)]

    CommodityAllocations(commodity="steel", allocations=allocations).update_transport_emissions(
        transport_emissions,
    )

    _, destination_fg = destination
    assert destination_fg.transport_emissions == 0.4 * 10.0 * 20_000.0
    assert not hasattr(demand_centre, "transport_emissions")


def test_furnace_group_receiving_two_commodities_keeps_the_sum_of_both():
    """One reset per year, then one call per commodity: the furnace group keeps both commodities' emissions (B006).

    Hot metal comes last on purpose: it used to reset every receiving furnace group and then return early.
    """
    supplier = make_supplier("AUS")
    other_supplier = make_supplier("SWE")
    destination = make_plant_and_furnace_group("DEU")
    plant, destination_fg = destination
    destination_fg.transport_emissions = 123.0  # left over from last year
    transport_emissions = [
        make_transport_kpi("AUS", "DEU", "hbi_high", 0.25),
        make_transport_kpi("SWE", "DEU", "scrap", 0.1),
    ]
    yearly_allocations = [
        CommodityAllocations(commodity="hbi_high", allocations={supplier: {destination: Volumes(100.0)}}),
        CommodityAllocations(commodity="scrap", allocations={other_supplier: {destination: Volumes(40.0)}}),
        CommodityAllocations(
            commodity="hot_metal", allocations={make_plant_and_furnace_group("DEU"): {destination: Volumes(70.0)}}
        ),
    ]

    CommodityAllocations.reset_transport_emissions([plant])
    for allocations in yearly_allocations:
        allocations.update_transport_emissions(transport_emissions)

    assert destination_fg.transport_emissions == 0.25 * 100.0 * 20_000.0 + 0.1 * 40.0 * 1_000.0


def test_route_without_a_country_distance_uses_the_geodesic_distance():
    """A source location with no country-to-country distance for the destination falls back to geodesic km (B007)."""
    supplier = make_supplier("NOR")
    supplier.location.lat, supplier.location.lon = 0.0, 0.0
    destination = make_plant_and_furnace_group("DEU")
    destination[0].location.lat, destination[0].location.lon = 0.0, 1.0
    allocations = {supplier: {destination: Volumes(10.0)}}

    CommodityAllocations(commodity="steel", allocations=allocations).update_transport_emissions(
        [make_transport_kpi("NOR", "DEU", "steel", 0.01)]
    )

    one_degree_at_equator_km = 111.32
    assert destination[1].transport_emissions == pytest.approx(0.01 * 10.0 * one_degree_at_equator_km, rel=1e-3)


def test_update_transport_emissions_placeholder_supplier_is_zero_and_not_warned(caplog):
    """The pooled placeholder supplier (XXX) is not a real trade route: zero emissions and no warning."""
    supplier = make_supplier(PLACEHOLDER_SUPPLIER_ISO3)
    destination = make_plant_and_furnace_group("DEU")
    allocations = {supplier: {destination: Volumes(100.0)}}

    with caplog.at_level(logging.WARNING):
        CommodityAllocations(commodity="scrap", allocations=allocations).update_transport_emissions([])

    _, destination_fg = destination
    assert destination_fg.transport_emissions == 0.0
    assert "No scrap transport emission record" not in caplog.text
