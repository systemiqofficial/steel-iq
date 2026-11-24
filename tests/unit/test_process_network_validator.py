from types import SimpleNamespace

from steelo.adapters.repositories import InMemoryRepository
from steelo.domain import Location, Supplier, Volumes, Year
from steelo.domain.models import LegalProcessConnector
from steelo.domain.trade_modelling.process_network_validator import validate_process_network_connectivity
from steelo.simulation_types import get_default_technology_settings


def test_connector_to_disabled_technology_is_skipped():
    """Ensure validators ignore connectors targeting technologies disabled in the config."""
    repository = InMemoryRepository()
    supplier = Supplier(
        supplier_id="sup_io_mid",
        location=Location(lat=0.0, lon=0.0, country="Testland", region="Test", iso3="TST"),
        commodity="io_mid",
        capacity_by_year={Year(2025): Volumes(100.0)},
        production_cost_by_year={Year(2025): 42.0},
        mine_cost_by_year={},
        mine_price_by_year={},
    )
    repository.suppliers.add(supplier)

    connectors = [
        LegalProcessConnector(
            from_technology_name="io_mid_supply",
            to_technology_name="BF+CCU",
        )
    ]

    config = SimpleNamespace(
        primary_products=["steel", "iron"],
        technology_settings=get_default_technology_settings(),
        start_year=Year(2025),
    )

    results = validate_process_network_connectivity(
        repository=repository,
        legal_process_connectors=connectors,
        config=config,
        current_year=2025,
        verbose=False,
    )

    assert results["invalid_connectors"] == []


def _feedstock(metallic_charge: str, outputs: list[str]) -> SimpleNamespace:
    return SimpleNamespace(metallic_charge=metallic_charge, get_primary_outputs=lambda primary_products: outputs)


def _furnace_group(fg_id: str, technology: str, product: str, feedstocks: list[SimpleNamespace]) -> SimpleNamespace:
    return SimpleNamespace(
        furnace_group_id=fg_id,
        technology=SimpleNamespace(name=technology, product=product),
        effective_primary_feedstocks=feedstocks,
    )


def test_every_shared_commodity_on_a_connection_counts_as_available():
    """BF passes BOF both hot metal and pig iron: neither may be reported as a missing BOF input (B019).

    One edge per technology pair used to keep only the last shared commodity, so the other one was
    falsely reported as missing.
    """
    bf = _furnace_group(
        "fg_bf",
        "BF",
        "iron",
        [_feedstock("io_high", ["hot_metal", "pig_iron"])],
    )
    bof = _furnace_group(
        "fg_bof",
        "BOF",
        "steel",
        [_feedstock("hot_metal", ["steel"]), _feedstock("pig_iron", ["steel"])],
    )
    plant = SimpleNamespace(plant_id="plant_1", furnace_groups=[bf, bof])
    repository = SimpleNamespace(
        plants=SimpleNamespace(list=lambda: [plant]),
        suppliers=SimpleNamespace(list=lambda: []),
    )
    connectors = [LegalProcessConnector(from_technology_name="BF", to_technology_name="BOF")]
    config = SimpleNamespace(primary_products=["steel", "iron"], technology_settings=None, start_year=Year(2025))

    results = validate_process_network_connectivity(
        repository=repository,  # type: ignore[arg-type]
        legal_process_connectors=connectors,
        config=config,  # type: ignore[arg-type]
        current_year=2025,
        verbose=False,
    )

    assert "BOF" not in results["missing_inputs"]
    assert results["graph"]["BF"]["BOF"]["commodities"] == {"hot_metal", "pig_iron"}
    assert results["valid_connections"] == [{"from": "BF", "to": "BOF", "commodities": ["hot_metal", "pig_iron"]}]
