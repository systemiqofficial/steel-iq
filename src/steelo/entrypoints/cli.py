"""
Command line interface for the steelo package.
"""

import os
import sys
import argparse
from pathlib import Path
import logging
import subprocess
import shutil
import json
from datetime import datetime
from typing import Dict
from collections import defaultdict

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from ..domain import Year
from ..domain.constants import END_YEAR_DEFAULT, RANDOM_SEED_DEFAULT, START_YEAR_DEFAULT

from ..simulation import SimulationConfig, config_as_json_dict, config_default, run_names_in_use, unique_run_name
from ..bootstrap import bootstrap_simulation
from ..data.path_resolver import resolve_scenario_fixtures
from ..adapters.geospatial.boa_lcoe import resolve_boa_run
from ..utilities.variable_matching import POWER_MIX_TO_COVERAGE_MAP
from ..utils.symlink_manager import update_data_symlink, update_output_symlink, setup_legacy_symlinks

GUROBI_LICENSE_NOTICE = (
    "Gurobi is commercial software that is not part of this project. You need your own Gurobi "
    "license and must use it as its license agreement allows (for example, an academic license "
    "is not valid for commercial use)."
)


def _build_parser() -> argparse.ArgumentParser:
    """The argument parser of ``run_simulation``.

    Returns:
        The parser, every flag defined and nothing parsed yet.

    Notes:
        A flag that repeats a run setting's default takes it from ``config_default``, the years from the
        constants, so a CLI run on the defaults records the class defaults. ``--log-level`` defaults to WARNING
        against the class's DEBUG on purpose, for a quiet console.
    """
    # Initialize the argument parser
    parser = argparse.ArgumentParser(description="Run a full steel model simulation.")

    # Add the options for the simulation
    parser.add_argument(
        "--start-year",
        type=int,
        default=START_YEAR_DEFAULT,
        help="The year to start the simulation (default: %(default)s)",
    )
    parser.add_argument(
        "--end-year",
        type=int,
        default=END_YEAR_DEFAULT,
        help="The year to end the simulation (default: %(default)s)",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="Base output directory for simulation results (default: $STEELO_HOME/output)",
    )
    parser.add_argument(
        "--demand-scenario",
        type=str,
        default=config_default("chosen_demand_scenario"),
        help=(
            "Steel demand scenario of the run, named as in the 'Demand and scrap availability' sheet and picked "
            "at run time from the prepared data; a name it lacks stops the run before it starts "
            "(default: %(default)s)"
        ),
    )
    parser.add_argument(
        "--scrap-scenario",
        type=str,
        default=None,
        help=(
            "Scrap availability scenario of the run, named and picked the same way (default: same as --demand-scenario)"
        ),
    )
    parser.add_argument(
        "--grid-emissions-scenario",
        type=str,
        default=config_default("chosen_grid_emissions_scenario"),
        help=(
            "Grid emissivity projection applied at run time, named as in the 'Power grid emissivity' sheet "
            "without its 'projection_' prefix (default: '%(default)s'; alternative: 'Net Zero')"
        ),
    )
    parser.add_argument(
        "--run-name",
        type=str,
        default=None,
        help="Human-readable run name shown in the interactive plot titles (default: the sim_<timestamp> dir name); "
        "a name already in use under the output base gets _2, _3, and so on",
    )
    parser.add_argument(
        "--hydrogen-ceiling-percentile",
        type=float,
        default=None,
        help=(
            "Percentile of a region's LCOH used as the regional hydrogen price cap "
            "(default: the GeoConfig value, 100, which disables the cap)"
        ),
    )
    parser.add_argument(
        "--intraregional-trade",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Allow hydrogen imports between linked regions (default: the GeoConfig value, off)",
    )
    parser.add_argument(
        "--power-mix",
        choices=list(POWER_MIX_TO_COVERAGE_MAP),
        default=None,
        metavar="MIX",
        help=(
            "Power mix, quoted: %(choices)s. A baseload mix reads the BOA LCOE file of its coverage "
            "(default: the GeoConfig value, 85%% baseload + 15%% grid)"
        ),
    )
    parser.add_argument(
        "--log-level",
        type=str,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="WARNING",
        help="Set the logging level (default: WARNING)",
    )
    parser.add_argument(
        "--resume-from-year",
        type=int,
        default=None,
        help="Resume simulation from a checkpoint at the specified year",
    )

    # New arguments for caching and paths
    parser.add_argument(
        "--master-excel", type=str, help="Path to master Excel file (uses default or downloads if not provided)"
    )
    parser.add_argument("--no-cache", action="store_true", help="Disable preparation cache")
    parser.add_argument("--force-refresh", action="store_true", help="Force data re-preparation even if cached")
    parser.add_argument(
        "--steelo-home",
        type=str,
        default=os.environ.get("STEELO_HOME", str(Path.home() / ".steelo")),
        help="STEELO_HOME directory (default: ~/.steelo or $STEELO_HOME)",
    )
    parser.add_argument("--cache-stats", action="store_true", help="Show cache statistics and exit")
    parser.add_argument("--clear-cache", action="store_true", help="Clear preparation cache and exit")
    parser.add_argument(
        "--boa-run",
        type=str,
        default=None,
        help=(
            "Promoted BOA run that prices baseload power: a folder, or a run name under $BOA_DATA_ROOT "
            "(else ~/.boa)/lcoe-only/ (default: the LCOE files geo-data ships in the prepared data)"
        ),
    )
    parser.add_argument(
        "--clustering",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Cluster furnace groups to reduce LP complexity (default: on)",
    )
    # Former spelling of --clustering, kept so existing launch scripts still parse
    parser.add_argument(
        "--enable-clustering", dest="clustering", action="store_true", default=None, help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--plot-tm",
        action="store_true",
        help="Write the per-year trade maps under plots/TM (off by default; the interactive trade viewers replace them)",
    )
    parser.add_argument(
        "--plot-geo",
        action="store_true",
        help="Write the geospatial PNGs under plots/GEO (off by default)",
    )

    parser.add_argument(
        "--clustering-scope",
        type=str,
        choices=["iso3", "plant_group", "plant"],
        default=None,
        help=(
            "When clustering is enabled, geographical scope for clustering hot-metal-affected techs. "
            "'plant' (default): cluster by individual plant. 'plant_group': cluster by corporate group. "
            "'iso3': cluster by country. "
            "Only affects FGs with hot_metal/dri_*/liquid_iron feedstocks or outputs."
        ),
    )
    parser.add_argument(
        "--peg-iron-to-steel-price",
        action="store_true",
        help="Enable iron price pegging to steel price (default: disabled)",
    )
    parser.add_argument(
        "--iron-to-steel-price-ratio",
        type=float,
        default=config_default("iron_to_steel_price_ratio"),
        help="Ratio of steel price for iron floor when pegging is enabled (default: %(default)s)",
    )
    parser.add_argument(
        "--random-seed",
        type=int,
        default=RANDOM_SEED_DEFAULT,
        help=(
            "Seed for the run-time RNGs shared by the plant agent, geospatial and trade LP modules "
            "(default: %(default)s); data preparation keeps its own fixed seed"
        ),
    )
    parser.add_argument(
        "--enable-capacity-policy",
        action="store_true",
        help="Enable China's capacity-replacement policy (default: disabled)",
    )
    parser.add_argument(
        "--credit-validity-years",
        type=int,
        default=None,
        help=(
            "Years a capacity-pool credit may sit banked before it expires; requires "
            "--enable-capacity-policy (default: no expiry)"
        ),
    )
    parser.add_argument(
        "--cbam-rebate",
        action="store_true",
        help="Rebate the carbon already paid on exports leaving a carbon border region (default: disabled)",
    )
    parser.add_argument(
        "--historic-trade-flows",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Steer the trade LP towards the master's historic trade flows (default: the config value, on)",
    )
    parser.add_argument(
        "--optimization-solver",
        type=str,
        choices=["highs", "gurobi"],
        default=config_default("optimization_solver"),
        help="Trade LP solver backend (default: %(default)s). 'gurobi' requires your own Gurobi license "
        "and a gurobipy installation reachable from wherever the simulation runs; you must "
        "follow the terms of your license.",
    )
    return parser


def _exit_unless_prepared(console: Console, data_dir: Path, demand_scenario: str, scrap_scenario: str) -> None:
    """Stop the CLI before the run when the prepared data lacks the run's demand or scrap scenario.

    Args:
        console: The CLI's console, for the error.
        data_dir: The prepared data folder the run would use.
        demand_scenario: The run's demand scenario.
        scrap_scenario: The run's scrap scenario.

    Notes:
        Exits with code 1 and the resolver's message, which lists the scenarios the preparation holds; the
        prepared data is kept, since one preparation serves every scenario.
    """
    try:
        resolve_scenario_fixtures(data_dir / "fixtures", demand_scenario, scrap_scenario)
    except ValueError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        sys.exit(1)


def run_full_simulation() -> None:
    """
    Run a full simulation from start to end year with the
    configuration provided via command line arguments.

    Notes:
        The console script passes the return value to sys.exit(), so a successful run
        returns None (exit code 0); failures call sys.exit() with a non-zero code.
        The resolved ``--steelo-home`` is exported as ``STEELO_HOME`` for the rest of the process.
    """
    console = Console()
    parser = _build_parser()

    # Parse the command-line arguments
    try:
        args = parser.parse_args()

        if args.credit_validity_years is not None and args.credit_validity_years <= 0:
            parser.error("--credit-validity-years must be a positive number of years")
        if args.credit_validity_years is not None and not args.enable_capacity_policy:
            parser.error("--credit-validity-years requires --enable-capacity-policy")

        # Before the home, the cache and the run folder exist, so a wrong name costs nothing
        boa_run_dir = None
        if args.boa_run is not None:
            try:
                boa_run_dir = resolve_boa_run(args.boa_run)
            except FileNotFoundError as error:
                console.print(f"[red]{escape(str(error))}[/red]")
                sys.exit(1)
            console.print(f"[blue]Baseload LCOE run:[/blue] {escape(str(boa_run_dir))}")
        boa_run = boa_run_dir.name if boa_run_dir is not None else None

        # Setup directories
        steelo_home = Path(args.steelo_home)
        os.environ["STEELO_HOME"] = str(steelo_home)  # for helpers that read the variable, such as the geo-unit lookup
        steelo_home.mkdir(parents=True, exist_ok=True)

        # Handle cache operations
        from ..data.cache_manager import DataPreparationCache

        cache_manager = DataPreparationCache(steelo_home / "preparation_cache")

        if args.cache_stats:
            stats = cache_manager.get_cache_stats()
            console.print("[blue]Cache Statistics:[/blue]")
            for key, value in stats.items():
                console.print(f"  {key}: {value}")
            return

        if args.clear_cache:
            removed = cache_manager.clear_cache()
            console.print(f"[green]Cleared {removed} cached preparations[/green]")
            return

        # Prepare output directory
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_base = Path(args.output_dir) if args.output_dir else steelo_home / "output"
        output_base.mkdir(parents=True, exist_ok=True)
        run_name = (
            unique_run_name(args.run_name, run_names_in_use(output_base))
            if args.run_name and args.run_name.strip()
            else None
        )

        # Unique output directory for this simulation
        output_dir = output_base / f"sim_{timestamp}"
        output_dir.mkdir(parents=True, exist_ok=True)

        # Map log level string to logging constants
        log_levels = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "WARNING": logging.WARNING,
            "ERROR": logging.ERROR,
            "CRITICAL": logging.CRITICAL,
        }
        log_level = log_levels[args.log_level]

        # Scrap availability follows the demand scenario unless picked separately
        demand_scenario = args.demand_scenario
        scrap_scenario = args.scrap_scenario or args.demand_scenario
        grid_emissions_scenario = args.grid_emissions_scenario
        console.print(
            f"[blue]Demand scenario:[/blue] {demand_scenario}  [blue]Scrap scenario:[/blue] {scrap_scenario}  "
            f"[blue]Grid emissions scenario:[/blue] {grid_emissions_scenario}"
        )

        # Prepare data with caching
        from ..data import DataPreparationService

        prep_service = DataPreparationService(cache_manager=cache_manager, use_cache=not args.no_cache)

        # Determine master Excel path first
        master_excel_path = None
        if args.master_excel:
            master_excel_path = Path(args.master_excel)
            if not master_excel_path.exists():
                console.print(f"[red]Master Excel file not found: {master_excel_path}[/red]")
                sys.exit(1)

        # First resolve master Excel path if not provided
        if not master_excel_path:
            console.print("[blue]Resolving master Excel file...[/blue]")
            # Download master Excel to get a consistent path
            from ..data import DataManager

            data_manager = DataManager()
            data_manager.download_package("master-input", force=False)
            cache_path = data_manager.get_package_path("master-input")
            if cache_path and cache_path.exists():
                master_excel_path = cache_path / "master_input.xlsx"
                if not master_excel_path.exists():
                    console.print(f"[red]Master Excel file not found in package: {cache_path}[/red]")
                    sys.exit(1)
            else:
                console.print("[red]Failed to download master Excel package[/red]")
                sys.exit(1)

        # Check if we can use cached data directly
        cached_data_dir = None
        if not args.no_cache and not args.force_refresh:
            cached_data_dir = cache_manager.get_cached_preparation(master_excel_path)
            if cached_data_dir:
                # cached_data_dir already points to the data directory
                console.print(f"[blue]Using cached preparation from:[/blue] {cached_data_dir}")

        # Decide whether to use cache or prepare fresh data
        if cached_data_dir:
            # Use cached data directory directly
            actual_data_dir = cached_data_dir
            _exit_unless_prepared(console, actual_data_dir, demand_scenario, scrap_scenario)

            # Create symlink to cached data
            try:
                update_data_symlink(steelo_home, actual_data_dir)
                console.print(f"[green]Created data symlink:[/green] {steelo_home}/data -> {actual_data_dir}")
            except Exception as e:
                console.print(f"[yellow]Warning: Could not create data symlink: {e}[/yellow]")

            # Create simulation config
            config_kwargs = {
                "start_year": Year(args.start_year),
                "end_year": Year(args.end_year),
                "data_dir": actual_data_dir,
                "output_dir": output_dir,
                "master_excel_path": master_excel_path,
                "chosen_demand_scenario": demand_scenario,
                "chosen_scrap_scenario": scrap_scenario,
                "chosen_grid_emissions_scenario": grid_emissions_scenario,
                "run_name": run_name,
                "log_level": log_level,
                "random_seed": args.random_seed,
                "plot_tm": args.plot_tm,
                "plot_geo": args.plot_geo,
                "boa_run_dir": boa_run_dir,
                "boa_run": boa_run,
            }

            config = SimulationConfig.from_data_directory(**config_kwargs)

            # Override clustering setting from command line
            if args.clustering is not None:
                config.enable_furnace_group_clustering = args.clustering
                state = "enabled" if args.clustering else "disabled"
                console.print(f"[green]Furnace group clustering {state}[/green]")
            if args.clustering_scope is not None:
                config.geographical_clustering_scope = args.clustering_scope
                console.print(f"[green]Hot-metal-affected techs will cluster by {args.clustering_scope}[/green]")

            # Override iron price pegging settings from command line
            if args.peg_iron_to_steel_price:
                config.peg_iron_to_steel_price = True
                config.iron_to_steel_price_ratio = args.iron_to_steel_price_ratio
                console.print(
                    f"[green]Iron price pegging enabled at {args.iron_to_steel_price_ratio:.0%} of steel price[/green]"
                )

            if args.enable_capacity_policy:
                config.capacity_policy.enabled = True
                console.print("[green]China capacity-replacement policy enabled[/green]")
            if args.credit_validity_years is not None:
                config.capacity_policy.credit_validity_years = args.credit_validity_years
            if args.hydrogen_ceiling_percentile is not None:
                config.geo_config.hydrogen_ceiling_percentile = args.hydrogen_ceiling_percentile
                console.print(
                    f"[green]Hydrogen ceiling at the {args.hydrogen_ceiling_percentile:g}th LCOH percentile[/green]"
                )
            if args.intraregional_trade is not None:
                config.geo_config.intraregional_trade_allowed = args.intraregional_trade
                state = "enabled" if args.intraregional_trade else "disabled"
                console.print(f"[green]Intraregional hydrogen trade {state}[/green]")
            if args.power_mix is not None:
                config.geo_config.included_power_mix = args.power_mix
                console.print(f"[green]Power mix: {args.power_mix}[/green]")
            if args.cbam_rebate:
                config.carbon_border_export_rebates = True
                console.print("[green]Carbon border export rebates enabled[/green]")
            if args.historic_trade_flows is not None:
                config.include_historic_trade_flows = args.historic_trade_flows
                state = "enabled" if args.historic_trade_flows else "disabled"
                console.print(f"[green]Historic trade flows {state}[/green]")
            # Override trade LP solver backend from command line
            if args.optimization_solver != config_default("optimization_solver"):
                config.optimization_solver = args.optimization_solver
                console.print(f"[green]Trade LP solver backend set to: {args.optimization_solver}[/green]")
                if args.optimization_solver == "gurobi":
                    console.print(f"[yellow]{GUROBI_LICENSE_NOTICE}[/yellow]")

            # Save config and metadata
            config_path = output_dir / "simulation_config.json"
            config_path.write_text(json.dumps(config_as_json_dict(config), indent=2))

            prep_metadata = {
                "preparation_time": datetime.now().isoformat(),
                "cache_used": True,
                "master_excel": str(master_excel_path),
                "cached_from": str(cached_data_dir),
                "demand_scenario": demand_scenario,
                "scrap_scenario": scrap_scenario,
                "made_in": "cli",
                "master_source": "custom" if args.master_excel else "default",
            }
            (output_dir / "preparation_metadata.json").write_text(json.dumps(prep_metadata, indent=2))

        else:
            # Need to prepare fresh data - use a persistent directory
            console.print("[blue]Preparing data...[/blue]")

            # Create a unique directory for this preparation that won't be deleted
            prep_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            prep_dir = steelo_home / "temp_prep" / f"prep_{prep_timestamp}"
            prep_dir.mkdir(parents=True, exist_ok=True)

            try:
                # Prepare data
                prep_result = prep_service.prepare_data(
                    output_dir=prep_dir,
                    master_excel_path=master_excel_path,
                    force_refresh=args.force_refresh,
                    verbose=True,
                )

                actual_data_dir = prep_dir
                _exit_unless_prepared(console, actual_data_dir, demand_scenario, scrap_scenario)

                # Create symlink to prepared data
                try:
                    update_data_symlink(steelo_home, actual_data_dir)
                    console.print(f"[green]Created data symlink:[/green] {steelo_home}/data -> {actual_data_dir}")
                except Exception as e:
                    console.print(f"[yellow]Warning: Could not create data symlink: {e}[/yellow]")

                # Create simulation config using the prepared data directory
                config_kwargs = {
                    "start_year": Year(args.start_year),
                    "end_year": Year(args.end_year),
                    "data_dir": actual_data_dir,
                    "output_dir": output_dir,
                    "master_excel_path": master_excel_path,
                    "chosen_demand_scenario": demand_scenario,
                    "chosen_scrap_scenario": scrap_scenario,
                    "chosen_grid_emissions_scenario": grid_emissions_scenario,
                    "run_name": run_name,
                    "log_level": log_level,
                    "random_seed": args.random_seed,
                    "plot_tm": args.plot_tm,
                    "plot_geo": args.plot_geo,
                    "boa_run_dir": boa_run_dir,
                    "boa_run": boa_run,
                }

                config = SimulationConfig.from_data_directory(**config_kwargs)

                # Override clustering setting from command line
                if args.clustering is not None:
                    config.enable_furnace_group_clustering = args.clustering
                    state = "enabled" if args.clustering else "disabled"
                    console.print(f"[green]Furnace group clustering {state}[/green]")
                if args.clustering_scope is not None:
                    config.geographical_clustering_scope = args.clustering_scope
                    console.print(f"[green]Hot-metal-affected techs will cluster by {args.clustering_scope}[/green]")

                # Override iron price pegging settings from command line
                if args.peg_iron_to_steel_price:
                    config.peg_iron_to_steel_price = True
                    config.iron_to_steel_price_ratio = args.iron_to_steel_price_ratio
                    console.print(
                        f"[green]Iron price pegging enabled at {args.iron_to_steel_price_ratio:.0%} of steel price[/green]"
                    )

                if args.enable_capacity_policy:
                    config.capacity_policy.enabled = True
                    console.print("[green]China capacity-replacement policy enabled[/green]")
                if args.credit_validity_years is not None:
                    config.capacity_policy.credit_validity_years = args.credit_validity_years
                if args.hydrogen_ceiling_percentile is not None:
                    config.geo_config.hydrogen_ceiling_percentile = args.hydrogen_ceiling_percentile
                    console.print(
                        f"[green]Hydrogen ceiling at the {args.hydrogen_ceiling_percentile:g}th LCOH percentile[/green]"
                    )
                if args.intraregional_trade is not None:
                    config.geo_config.intraregional_trade_allowed = args.intraregional_trade
                    state = "enabled" if args.intraregional_trade else "disabled"
                    console.print(f"[green]Intraregional hydrogen trade {state}[/green]")
                if args.power_mix is not None:
                    config.geo_config.included_power_mix = args.power_mix
                    console.print(f"[green]Power mix: {args.power_mix}[/green]")
                if args.cbam_rebate:
                    config.carbon_border_export_rebates = True
                    console.print("[green]Carbon border export rebates enabled[/green]")
                if args.historic_trade_flows is not None:
                    config.include_historic_trade_flows = args.historic_trade_flows
                    state = "enabled" if args.historic_trade_flows else "disabled"
                    console.print(f"[green]Historic trade flows {state}[/green]")
                # Override trade LP solver backend from command line
                if args.optimization_solver != config_default("optimization_solver"):
                    config.optimization_solver = args.optimization_solver
                    console.print(f"[green]Trade LP solver backend set to: {args.optimization_solver}[/green]")
                    if args.optimization_solver == "gurobi":
                        console.print(f"[yellow]{GUROBI_LICENSE_NOTICE}[/yellow]")

                # Save config and metadata
                config_path = output_dir / "simulation_config.json"
                config_path.write_text(json.dumps(config_as_json_dict(config), indent=2))

                prep_metadata = {
                    "preparation_time": datetime.now().isoformat(),
                    "cache_used": False,
                    "master_excel": str(master_excel_path),
                    "preparation_duration": prep_result.total_duration,
                    "files_prepared": len(prep_result.files),
                    "temp_prep_dir": str(prep_dir),
                    "demand_scenario": demand_scenario,
                    "scrap_scenario": scrap_scenario,
                    "made_in": "cli",
                    "master_source": "custom" if args.master_excel else "default",
                }
                (output_dir / "preparation_metadata.json").write_text(json.dumps(prep_metadata, indent=2))

                # Clean up old temp_prep directories (keep last 5)
                temp_prep_base = steelo_home / "temp_prep"
                if temp_prep_base.exists():
                    prep_dirs = sorted(
                        [d for d in temp_prep_base.iterdir() if d.is_dir() and d.name.startswith("prep_")]
                    )
                    for old_dir in prep_dirs[:-5]:  # Keep last 5
                        try:
                            shutil.rmtree(old_dir)
                        except Exception:
                            pass  # Ignore cleanup errors

            except Exception as e:
                console.print(f"[red]Data preparation failed: {e}[/red]")
                # Clean up the prep directory on failure
                if prep_dir.exists():
                    shutil.rmtree(prep_dir)
                sys.exit(1)

        # If resuming from checkpoint, override start year
        if args.resume_from_year:
            config.start_year = Year(args.resume_from_year)
            console.print(f"[blue]Resuming simulation from checkpoint at year {args.resume_from_year}[/blue]")

        # Run simulation
        console.print(f"[blue]Running simulation in: {output_dir}[/blue]")
        try:
            runner = bootstrap_simulation(config)
            runner.run()
        except Exception as e:
            console.print(f"[red]Simulation failed: {e}[/red]")
            import traceback

            console.print(f"[red]Traceback: {traceback.format_exc()}[/red]")
            sys.exit(1)

        # Create "latest" symlink within output directory
        latest_link = output_base / "latest"
        if latest_link.exists() or latest_link.is_symlink():
            latest_link.unlink()
        latest_link.symlink_to(output_dir.name)

        # Create output symlink at steelo_home level
        try:
            update_output_symlink(steelo_home, output_dir)
            console.print(f"[green]Created output symlink:[/green] {steelo_home}/output_latest -> {output_dir}")
        except Exception as e:
            console.print(f"[yellow]Warning: Could not create output symlink: {e}[/yellow]")

        # Create legacy symlinks in project root for backward compatibility
        try:
            project_root = Path.cwd()
            setup_legacy_symlinks(project_root, steelo_home)
            console.print("[green]Created legacy symlinks in project root[/green]")
        except Exception as e:
            console.print(f"[yellow]Warning: Could not create legacy symlinks: {e}[/yellow]")

        console.print("[green]Simulation completed![/green]")
        console.print(f"[green]Results in:[/green] {output_dir}")
        console.print(f"[green]View it:[/green] steelo-viewer {output_dir}")
        console.print(f"[green]Latest symlink:[/green] {latest_link}")

    except argparse.ArgumentError as e:
        console.print(f"[red]Argument parsing error: {e}[/red]")
        sys.exit(1)
    except Exception as e:
        console.print(f"[red]Unexpected error: {e}[/red]")
        import traceback

        console.print(f"[red]Traceback: {traceback.format_exc()}[/red]")
        sys.exit(1)


def count_lines_of_code() -> str:
    """
    Count lines of code in the project using cloc or pure Python fallback.
    Shows both total count and directory breakdown.
    """
    console = Console()

    # Check if cloc is available
    if shutil.which("cloc"):
        return _count_with_cloc(console)
    else:
        console.print("[yellow]cloc not found, using pure Python fallback[/yellow]")
        return _count_with_python(console)


def _count_with_cloc(console: Console) -> str:
    """Count lines of code using cloc."""
    # First get the overall summary
    summary_cmd = [
        "cloc",
        ".",
        "--include-ext=py,html,js",
        "--exclude-dir=.git,.venv,temp-venv,node_modules,__pycache__,build,dist,staticfiles,docs,htmlcov,outputs,notebooks,django-bundle,media,python-standalone,debug-venv-1",
        "--not-match-d=.*migrations.*",
    ]

    # Then get the by-file breakdown for directory grouping
    detail_cmd = summary_cmd + ["--by-file-by-lang"]

    try:
        # Get summary first
        summary_result = subprocess.run(summary_cmd, capture_output=True, text=True, check=True)
        console.print("[blue]Overall Summary:[/blue]")
        console.print(summary_result.stdout)

        # Then get directory breakdown
        detail_result = subprocess.run(detail_cmd, capture_output=True, text=True, check=True)
        lines = detail_result.stdout.strip().split("\n")
        _display_cloc_by_directory(console, lines)

        return "Lines of code counted successfully with cloc!"

    except subprocess.CalledProcessError as e:
        console.print(f"[red]Error running cloc: {e}[/red]")
        console.print(f"[red]stderr: {e.stderr}[/red]")
        return "Error running cloc"


def _count_with_python(console: Console) -> str:
    """Count lines of code using pure Python."""
    project_root = Path(".")

    # File extensions to count
    extensions = {".py", ".html", ".js"}

    # Directories to exclude
    exclude_dirs = {
        ".git",
        ".venv",
        "temp-venv",
        "node_modules",
        "__pycache__",
        "build",
        "dist",
        "staticfiles",
        "docs",
        "htmlcov",
        "outputs",
        "notebooks",
        "django-bundle",
        "media",
        "python-standalone",
        "debug-venv-1",
    }

    total_files = 0
    total_lines = 0
    dir_stats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"files": 0, "lines": 0})
    ext_stats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"files": 0, "lines": 0})

    for file_path in project_root.rglob("*"):
        # Skip if not a file
        if not file_path.is_file():
            continue

        # Skip if wrong extension
        if file_path.suffix not in extensions:
            continue

        # Skip if in excluded directory or migrations
        if any(exclude_dir in file_path.parts for exclude_dir in exclude_dirs):
            continue

        if "migrations" in str(file_path):
            continue

        try:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = len(f.readlines())

            total_files += 1
            total_lines += lines

            # Track by extension
            ext = file_path.suffix
            ext_stats[ext]["files"] += 1
            ext_stats[ext]["lines"] += lines

            # Get directory relative to project root
            rel_path = file_path.relative_to(project_root)
            if rel_path.parent == Path("."):
                dir_name = "."
            else:
                # Show contextual path based on structure
                parts = rel_path.parts

                # Special handling for common project structures
                if parts[0] == "src":
                    if len(parts) >= 2:
                        dir_name = f"src/{parts[1]}"
                    else:
                        dir_name = "src"
                elif parts[0] == "tests":
                    if len(parts) >= 2:
                        dir_name = f"tests/{parts[1]}"
                    else:
                        dir_name = "tests"
                else:
                    # For other directories, show first level
                    dir_name = str(parts[0])

            dir_stats[dir_name]["files"] += 1
            dir_stats[dir_name]["lines"] += lines

        except Exception as e:
            console.print(f"[yellow]Warning: Could not read {file_path}: {e}[/yellow]")
            continue

    # Display overall summary first
    console.print("[blue]Overall Summary:[/blue]")
    console.print(f"[green]Total files:[/green] {total_files}")
    console.print(f"[green]Total lines:[/green] {total_lines}")

    # Show breakdown by file type
    console.print("\n[blue]By Language:[/blue]")
    for ext in sorted(ext_stats.keys()):
        stats = ext_stats[ext]
        lang_name = {"py": "Python", "html": "HTML", "js": "JavaScript"}.get(ext[1:], ext[1:])
        console.print(f"  {lang_name}: {stats['files']} files, {stats['lines']} lines")

    # Then show directory breakdown
    console.print()
    _display_directory_table(console, dir_stats)

    return "Lines of code counted successfully with Python!"


def _display_cloc_by_directory(console: Console, lines: list[str]) -> None:
    """Display cloc results grouped by directory."""
    dir_stats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"files": 0, "lines": 0})

    # Parse cloc --by-file-by-lang output
    for line in lines:
        if (
            not line.strip()
            or line.startswith("github.com/AlDanial/cloc")
            or line.startswith("---")
            or line.startswith("File")
        ):
            continue

        # Look for lines that start with ./
        if line.startswith("./"):
            # Split the line - format is: ./path/to/file.py    blank   comment   code
            parts = line.split()
            if len(parts) >= 4:
                file_path = parts[0]  # First column is the file path
                try:
                    # Last column is the code lines
                    lines_count = int(parts[-1])

                    # Extract directory - show meaningful path context
                    path_obj = Path(file_path)
                    if len(path_obj.parts) == 1:  # ./file.py (no parent directory)
                        dir_name = "."
                    else:
                        # Show contextual path based on structure
                        # Don't skip anything - use all parts directly
                        path_parts = path_obj.parts

                        # Special handling for common project structures
                        if len(path_parts) >= 2 and path_parts[0] == "src":
                            # For src/*, show src/module_name
                            dir_name = f"src/{path_parts[1]}"
                        elif len(path_parts) >= 2 and path_parts[0] == "tests":
                            # For tests/*, show tests/test_type
                            dir_name = f"tests/{path_parts[1]}"
                        else:
                            # For other directories, show first level
                            dir_name = str(path_parts[0])

                    dir_stats[dir_name]["files"] += 1
                    dir_stats[dir_name]["lines"] += lines_count
                except (ValueError, IndexError):
                    continue

    _display_directory_table(console, dir_stats)


def _display_directory_table(console: Console, dir_stats: dict) -> None:
    """Display directory statistics in a table."""
    table = Table(title="Lines of Code by Directory")
    table.add_column("Directory", style="cyan")
    table.add_column("Files", justify="right", style="magenta")
    table.add_column("Lines", justify="right", style="green")

    # Sort by lines (descending)
    sorted_dirs = sorted(dir_stats.items(), key=lambda x: x[1]["lines"], reverse=True)

    for dir_name, stats in sorted_dirs:
        table.add_row(dir_name, str(stats["files"]), str(stats["lines"]))

    console.print(table)


def show_geo_plots() -> None:
    """
    Create geographic plots from simulation output data.

    This CLI entrypoint replaces the old beth_GEO4executable.py script,
    following the clean architecture pattern by accepting configuration
    through command-line arguments.
    """
    import xarray as xr
    from ..simulation import SimulationConfig
    from ..domain.models import PlotPaths
    from ..utilities.plotting import plot_geo_layers

    parser = argparse.ArgumentParser(description="Generate geographic plots from simulation output")
    parser.add_argument("--data-dir", type=Path, required=True, help="Path to the prepared data directory")
    parser.add_argument("--output-dir", type=Path, required=True, help="Path to the output directory")
    parser.add_argument("--year", type=int, default=2025, help="Year to use in plot titles (default: 2025)")

    args = parser.parse_args()

    # Create SimulationConfig from data directory; this command exists to make the GEO plots
    config = SimulationConfig.from_data_directory(
        data_dir=args.data_dir,
        output_dir=args.output_dir,
        start_year=args.year,
        end_year=args.year,
        plot_geo=True,
    )

    # Create PlotPaths object
    plot_paths = PlotPaths(geo_plots_dir=config.geo_plots_dir)

    # Load the datasets
    geo_layers_path = args.output_dir / "geo_priority_kpi.nc"
    lcoh_path = args.output_dir / f"lcoh_map_{args.year}.nc"

    if not geo_layers_path.exists():
        console = Console()
        console.print(f"[red]Error: Could not find geo_priority_kpi.nc in {args.output_dir}[/red]")
        console.print("[yellow]Make sure you've run the simulation first.[/yellow]")
        sys.exit(1)

    # Load data
    dataset = xr.open_dataset(geo_layers_path)
    lcoh_dataset = None
    if lcoh_path.exists():
        lcoh_dataset = xr.open_dataset(lcoh_path)

    # Create plots
    console = Console()
    console.print(f"[green]Creating geographic plots in {config.geo_plots_dir}...[/green]")

    plot_geo_layers(
        dataset=dataset,
        plot_paths=plot_paths,
        year=args.year,
        lcoh_dataset=lcoh_dataset,
    )

    console.print("[green]✓ Geographic plots created successfully![/green]")
