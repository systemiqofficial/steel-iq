"""Tests for the optional ``Historic Trade Flows`` master-excel sheet: reader, JSON fixture and recreation.

The sheet is optional: an absent sheet reads as an empty list and writes no fixture. Within a
present sheet, structural problems raise rather than skip, so a typo cannot silently drop a route.
"""

from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from steelo.adapters.dataprocessing.excel_reader import read_historic_trade_flows
from steelo.adapters.repositories.json_repository import HistoricTradeFlowsJsonRepository
from steelo.data import recreation_functions
from steelo.data.recreation_functions import recreate_historic_trade_flows_data
from steelo.domain import HistoricTradeFlows, Year

SHEET = "Historic Trade Flows"
COUNTRY_MAPPINGS = [SimpleNamespace(iso3=iso3) for iso3 in ("CHN", "DEU", "USA")]


def _write_workbook(path: Path, sheets: dict[str, pd.DataFrame]) -> None:
    """Write only the given sheets, plus a filler so the workbook is never empty."""
    with pd.ExcelWriter(path) as writer:
        for sheet_name, df in sheets.items():
            df.to_excel(writer, sheet_name=sheet_name, index=False)
        if not sheets:
            pd.DataFrame({"filler": [1]}).to_excel(writer, sheet_name="Other", index=False)


def _flows_df(**overrides) -> pd.DataFrame:
    data = {
        "from iso3": ["CHN", "USA"],
        "to iso3": ["DEU", "DEU"],
        "commodity": ["steel", "hot metal"],
        "reference volume [t]": [100000, 5000.5],
        "penalty 2025": [1000, 10],
        "penalty 2026": [900, None],
        "penalty 2035": [0, 0],
    }
    data.update(overrides)
    return pd.DataFrame(data)


def test_read_happy_path(tmp_path):
    path = tmp_path / "master.xlsx"
    _write_workbook(path, {SHEET: _flows_df()})

    flows = read_historic_trade_flows(path, COUNTRY_MAPPINGS)

    assert [f.key for f in flows] == [("CHN", "DEU", "steel"), ("USA", "DEU", "hot_metal")]
    assert flows[0].reference_volume == 100000.0
    assert flows[0].penalty_by_year == {Year(2025): 1000.0, Year(2026): 900.0, Year(2035): 0.0}
    # A blank penalty cell is absent, not zero
    assert flows[1].penalty_by_year == {Year(2025): 10.0, Year(2035): 0.0}
    assert flows[1].get_penalty(Year(2026)) is None


def test_read_matches_column_names_case_insensitively(tmp_path):
    path = tmp_path / "master.xlsx"
    df = _flows_df().rename(columns={"from iso3": "From ISO3", "penalty 2025": "Penalty 2025"})
    _write_workbook(path, {SHEET: df})

    flows = read_historic_trade_flows(path, COUNTRY_MAPPINGS)

    assert flows[0].from_iso3 == "CHN"
    assert flows[0].get_penalty(Year(2025)) == 1000.0


def test_read_absent_sheet_is_empty(tmp_path):
    path = tmp_path / "master.xlsx"
    _write_workbook(path, {})

    assert read_historic_trade_flows(path, COUNTRY_MAPPINGS) == []


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"from iso3": ["CHN", "EU"]}, "known ISO3"),
        ({"to iso3": ["DEU", None]}, "known ISO3"),
        ({"to iso3": ["CHN", "DEU"]}, "to itself"),
        ({"commodity": ["steel", None]}, "commodity must not be blank"),
        ({"reference volume [t]": [100000, "lots"]}, "must be a number"),
        ({"penalty 2025": [-1, 10]}, "must not be negative"),
        ({"from iso3": ["CHN", "CHN"], "commodity": ["steel", "steel"]}, "duplicate route"),
    ],
)
def test_read_bad_rows_raise(tmp_path, overrides, message):
    path = tmp_path / "master.xlsx"
    _write_workbook(path, {SHEET: _flows_df(**overrides)})

    with pytest.raises(ValueError, match=message):
        read_historic_trade_flows(path, COUNTRY_MAPPINGS)


def test_read_missing_columns_raise(tmp_path):
    path = tmp_path / "master.xlsx"
    _write_workbook(path, {SHEET: _flows_df().drop(columns=["reference volume [t]"])})
    with pytest.raises(ValueError, match="missing required column"):
        read_historic_trade_flows(path, COUNTRY_MAPPINGS)

    _write_workbook(path, {SHEET: _flows_df().drop(columns=["penalty 2025", "penalty 2026", "penalty 2035"])})
    with pytest.raises(ValueError, match="no 'penalty <year>' columns"):
        read_historic_trade_flows(path, COUNTRY_MAPPINGS)


def test_repository_roundtrip(tmp_path):
    flow = HistoricTradeFlows(
        from_iso3="CHN",
        to_iso3="DEU",
        commodity="steel",
        reference_volume=100000.0,
        penalty_by_year={Year(2025): 1000.0, Year(2026): 900.0},
    )
    path = tmp_path / "historic_trade_flows.json"
    HistoricTradeFlowsJsonRepository(path).add_list([flow])

    (loaded,) = HistoricTradeFlowsJsonRepository(path).list()

    assert loaded == flow
    assert loaded.reference_volume == 100000.0
    assert loaded.penalty_by_year == {Year(2025): 1000.0, Year(2026): 900.0}


def test_repository_without_file_or_path_is_empty(tmp_path):
    assert HistoricTradeFlowsJsonRepository(tmp_path / "missing.json").list() == []
    assert HistoricTradeFlowsJsonRepository(None).list() == []


def test_recreate_writes_fixture(tmp_path, monkeypatch):
    excel_path = tmp_path / "master.xlsx"
    _write_workbook(excel_path, {SHEET: _flows_df()})
    monkeypatch.setattr(recreation_functions, "read_country_mappings", lambda **_: COUNTRY_MAPPINGS)
    json_path = tmp_path / "historic_trade_flows.json"

    repo = recreate_historic_trade_flows_data(json_path, excel_path)

    assert isinstance(repo, HistoricTradeFlowsJsonRepository)
    assert [f.key for f in HistoricTradeFlowsJsonRepository(json_path).list()] == [
        ("CHN", "DEU", "steel"),
        ("USA", "DEU", "hot_metal"),
    ]


def test_recreate_absent_sheet_writes_nothing(tmp_path):
    excel_path = tmp_path / "master.xlsx"
    _write_workbook(excel_path, {})
    json_path = tmp_path / "historic_trade_flows.json"

    assert recreate_historic_trade_flows_data(json_path, excel_path) is None
    assert not json_path.exists()
