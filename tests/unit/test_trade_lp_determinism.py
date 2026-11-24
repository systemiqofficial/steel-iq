"""The trade LP must be written identically whatever the Python hash seed (B011).

Set iteration order of strings changes with PYTHONHASHSEED. If any set feeds the order of the LP
variables or constraint terms, the solver sees a different problem and can pick a different, equally
cheap solution. This test builds a small model with a multi-product supplier, min/max ratio
constraints, a dependent commodity and an aggregated metallic charge constraint, writes it to MPS in
two subprocesses with different seeds, and requires the files to be byte-identical.

The file is written with file_determinism=0, so Pyomo keeps the insertion order the solver receives
instead of sorting indices (its default), which would hide the problem.
"""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace


def _location(iso3: str, lat: float) -> SimpleNamespace:
    return SimpleNamespace(lat=lat, lon=lat, iso3=iso3, distance_to_other_iso3={})


def build_and_write_mps(path: str) -> None:
    from steelo.domain.constants import LP_EPSILON
    from steelo.domain.trade_modelling.trade_lp_modelling import (
        BOMElement,
        Commodity,
        MaterialParameters,
        Process,
        ProcessCenter,
        ProcessConnector,
        ProcessType,
        TradeLPModel,
    )

    model = TradeLPModel(lp_epsilon=LP_EPSILON, random_seed=42)
    feedstocks = [Commodity(name) for name in ("scrap", "dri_mid", "dri_high", "pig_iron", "hbi_low")]
    bio_pci = Commodity("bio_pci")
    steel = Commodity("steel")

    # One supplier process producing every feedstock: its products order sets the legal allocation order
    feed_supply_boms = [
        BOMElement(name=f"{c.name}_supply", commodity=c, output_commodities=[c], parameters={}) for c in feedstocks
    ]
    bio_supply_bom = BOMElement(name="bio_pci_supply", commodity=bio_pci, output_commodities=[bio_pci], parameters={})
    demand_bom = BOMElement(name="steel_demand", commodity=steel, output_commodities=[steel], parameters={})
    eaf_boms = [
        BOMElement(
            name=f"EAF_{c.name}",
            commodity=c,
            output_commodities=[steel],
            parameters={
                MaterialParameters.INPUT_RATIO.value: 1.1,
                MaterialParameters.MAXIMUM_RATIO.value: 0.8,
                MaterialParameters.MINIMUM_RATIO.value: 0.05,
            },
            dependent_commodities={bio_pci: 0.1},
        )
        for c in feedstocks
    ]

    feed_supply = Process(name="feed_supply", type=ProcessType.SUPPLY, bill_of_materials=feed_supply_boms)
    bio_supply = Process(name="bio_pci_supply", type=ProcessType.SUPPLY, bill_of_materials=[bio_supply_bom])
    eaf = Process(name="EAF", type=ProcessType.PRODUCTION, bill_of_materials=eaf_boms)
    demand = Process(name="demand", type=ProcessType.DEMAND, bill_of_materials=[demand_bom])

    centers = [
        ProcessCenter(
            f"supply_{iso3}", feed_supply, capacity=500.0, location=_location(iso3, i), production_cost=100.0 + i
        )
        for i, iso3 in enumerate(("AUS", "BRA", "SWE", "ZAF"))
    ]
    centers.append(
        ProcessCenter("bio_pci_supply_process_center", bio_supply, capacity=500.0, location=_location("XXX", 9))
    )
    centers += [
        ProcessCenter(f"EAF_{iso3}", eaf, capacity=300.0, location=_location(iso3, 10 + i), production_cost=50.0)
        for i, iso3 in enumerate(("DEU", "FRA", "ITA"))
    ]
    centers += [
        ProcessCenter(f"demand_{iso3}", demand, capacity=200.0, location=_location(iso3, 20 + i))
        for i, iso3 in enumerate(("DEU", "USA"))
    ]

    model.add_commodities([*feedstocks, bio_pci, steel])
    model.add_processes([feed_supply, bio_supply, eaf, demand])
    model.add_process_centers(centers)
    model.add_bom_elements([*feed_supply_boms, bio_supply_bom, demand_bom, *eaf_boms])
    model.add_process_connectors(
        [
            ProcessConnector(from_process=feed_supply, to_process=eaf),
            ProcessConnector(from_process=bio_supply, to_process=eaf),
            ProcessConnector(from_process=eaf, to_process=demand),
        ]
    )
    model.aggregated_commodity_constraints = {("EAF", "dri"): {"maximum": 0.5}}
    model.build_lp_model()
    model.lp_model.write(path, format="mps", io_options={"symbolic_solver_labels": True, "file_determinism": 0})


def _write_with_seed(seed: str, path: Path) -> bytes:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    subprocess.run([sys.executable, __file__, str(path)], env=env, check=True, capture_output=True)
    return path.read_bytes()


def test_lp_is_byte_identical_under_different_hash_seeds(tmp_path):
    first = _write_with_seed("1", tmp_path / "seed_1.mps")
    second = _write_with_seed("2", tmp_path / "seed_2.mps")

    assert first, "MPS file is empty"
    assert first == second


if __name__ == "__main__":
    build_and_write_mps(sys.argv[1])
