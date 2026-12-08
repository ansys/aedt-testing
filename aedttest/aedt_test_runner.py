import argparse
import datetime
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # Python 3.10 fallback

from contextlib import contextmanager
from pathlib import Path
from statistics import mean
from time import monotonic
from time import sleep
from typing import Any
from typing import Dict
from typing import Iterable
from typing import Iterator
from typing import List
from typing import Optional
from typing import Tuple
from typing import Union

from django import setup as django_setup
from django.conf import settings as django_settings
from django.template.loader import get_template

from aedttest.clusters.job_hosts import get_job_machines
from aedttest.logger import logger
from aedttest.logger import set_logger

MODULE_DIR = Path(__file__).resolve().parent
CWD_DIR = Path.cwd()
LOGFOLDER_PATH = CWD_DIR / "logs"
LOGFILE_PATH = LOGFOLDER_PATH / "aedt_test_framework.log"

# Maximum time to wait until the AEDT gRPC server accepts connections [s].
GRPC_STARTUP_TIMEOUT = int(os.environ.get("AEDTTEST_GRPC_TIMEOUT", 600))
# Maximum time for the simulation_data.py extraction subprocess to finish,
# including the actual solve triggered via analyze_setup() [s]. Guards against
# a hung gRPC call blocking the whole framework forever.
EXTRACTION_TIMEOUT = int(os.environ.get("AEDTTEST_EXTRACTION_TIMEOUT", 3600 * 6))
# Maximum time to wait for AEDT to exit after release_desktop() [s].
AEDT_SHUTDOWN_TIMEOUT = int(os.environ.get("AEDTTEST_SHUTDOWN_TIMEOUT", 300))

# Thread-safety for concurrent gRPC port allocation across parallel project threads.
# Without this, two threads could both call find_free_port() and receive the
# SAME port number, because the socket is closed (freeing the OS-level port)
# before AEDT actually binds to it - a classic TOCTOU race condition that
# caused sporadic "Failed to execute gRPC AEDT command: OpenProject" errors
# when running multiple projects in parallel.
_allocated_ports_lock = threading.Lock()
_allocated_ports: "set[int]" = set()

# configure Django templates
django_settings.configure(
    TEMPLATES=[
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [MODULE_DIR / "static" / "templates"],  # if you want the templates from a file
        },
    ]
)
django_setup()
MAIN_PAGE_TEMPLATE = get_template("main.html")
PROJECT_PAGE_TEMPLATE = get_template("project-report.html")


def main() -> None:
    """Main function that is executed by ``flit`` CLI script and by executing this python file."""
    try:
        cli_args = parse_arguments()
    except ValueError as exc:
        logger.error(str(exc))
        raise SystemExit(1)

    try:
        aedt_tester = ElectronicsDesktopTester(
            version=cli_args.aedt_version,
            max_cores=cli_args.max_cores,
            max_parallel_projects=cli_args.max_projects,
            config_folder=cli_args.config_folder,
            out_dir=cli_args.out_dir,
            save_projects=cli_args.save_sim_data,
            only_reference=cli_args.only_reference,
            reference_folder=cli_args.reference_folder,
            debug=cli_args.debug,
        )
        if not cli_args.suppress_validation:
            aedt_tester.validate_config()
            if cli_args.only_validate:
                return

        aedt_tester.run()

    except Exception as exc:
        logger.exception(str(exc))
        raise


class ElectronicsDesktopTester:
    def __init__(
        self,
        version: str,
        max_cores: int,
        max_parallel_projects: int,
        config_folder: Path,
        out_dir: Optional[str],
        save_projects: Optional[bool],
        only_reference: Optional[bool],
        reference_folder: Optional[Path],
        debug: Optional[bool] = False,
    ) -> None:
        logger.info(f"Initialize new Electronics Desktop Test run. Configuration folder is {config_folder}")
        self.version = version
        self.max_cores = max_cores
        self.max_parallel_projects = max_parallel_projects
        self.active_tasks = 0
        self.out_dir = Path(out_dir) if out_dir else CWD_DIR
        self.results_path = self.out_dir / f"results_{time_now(posix=True)}"
        self.reference_folder = self.results_path / "reference_folder"
        self.proj_dir = self.out_dir if save_projects else self.results_path
        self.keep_sim_data = bool(save_projects)
        self.only_reference = only_reference
        self.reference_data = {}
        if not only_reference and reference_folder is not None:
            for ref in reference_folder.rglob("*.json"):
                with open(ref) as file:
                    data = json.load(file)
                self.reference_data[data["name"]] = data
                self.reference_data[data["name"]]["filepath"] = reference_folder

        # Data extraction runs as a plain CPython subprocess of this process
        # (see run_aedt_with_extraction). No IronPython shim is involved anymore.
        self.extraction_script = str(MODULE_DIR / "simulation_data.py")
        self.debug = bool(debug)

        self.report_data: Dict[str, Any] = {}

        self.machines_dict = {machine.hostname: machine.cores for machine in get_job_machines()}

        self.project_tests_config = read_configs(config_folder)

    def validate_config(self) -> None:
        """Make quick validation of --config-folder [and --reference-file if present].

        Checks that distribution is specified correctly and that projects in
        reference identical to configuration.

        """
        for project_name, config in self.project_tests_config.items():
            distribution_config = config["distribution"]
            if "parametric_tasks" in distribution_config:
                tasks = distribution_config["parametric_tasks"]
                cores = distribution_config["cores"]
                if not isinstance(tasks, int):
                    raise KeyError("'parametric_tasks' key must be integer")

                if tasks < 1:
                    raise KeyError("'parametric_tasks' key must be >= 1")

                if tasks > cores:
                    # implicitly checks that cores >= 1
                    raise KeyError("'parametric_tasks' key must be <= 'cores'")

                if cores % tasks != 0:
                    raise KeyError("'cores' divided by 'parametric_tasks' must be integer")

        if not self.only_reference:
            not_found_in_conf = set(self.reference_data) - set(self.project_tests_config)
            if not_found_in_conf:
                msg = (
                    f"Following projects defined in reference results: {', '.join(list(not_found_in_conf))}"
                    ", but specified not in current configuration file"
                )
                raise KeyError(msg)

            not_found_in_ref = set(self.project_tests_config) - set(self.reference_data)
            if not_found_in_ref:
                msg = (
                    f"Following projects defined in configuration file: {', '.join(list(not_found_in_ref))}"
                    ", but found not in reference results file"
                )
                raise KeyError(msg)

        logger.info("Configuration validation is successful")

    def run(self) -> None:
        """Main function to start test suite."""
        self.validate_hardware()
        self.initialize_results()

        threads_list = []
        with mkdtemp_persistent(persistent=self.keep_sim_data, dir=self.proj_dir, prefix=f"{self.version}_") as tmp_dir:
            for project_name, allocated_machines in self.allocator():
                project_config = self.project_tests_config[project_name]

                logger.info(f"Start project {project_name}")
                copy_dependencies(project_config, tmp_dir)
                project_path = copy_proj(project_config, tmp_dir)

                thread_kwargs = {
                    "project_path": project_path,
                    "allocated_machines": allocated_machines,
                    "project_config": project_config,
                    "project_name": project_name,
                }
                thread = threading.Thread(target=self.task_runner, daemon=True, kwargs=thread_kwargs)
                thread.start()
                threads_list.append(thread)

            for th in threads_list:
                # wait for all threads to finish before delete folder
                th.join()

            self.render_main_html(finished=True)  # make thread-safe render
            msg = (
                f"Job is completed.\nReference result folder is stored under {self.reference_folder}"
                f"\nYou can view report by opening in web browser: {self.results_path / 'main.html'}"
            )

            logger.info(msg)

    def validate_hardware(self) -> None:
        """Validate that we have enough hardware resources to run requested configuration."""
        all_cores = [val for val in self.machines_dict.values()]
        total_available_cores = sum(all_cores)
        max_machine_cores = max(all_cores)
        for proj in self.project_tests_config:
            proj_cores = self.project_tests_config[proj]["distribution"]["cores"]
            if proj_cores > total_available_cores or (
                self.project_tests_config[proj]["distribution"]["single_node"] and proj_cores > max_machine_cores
            ):
                raise ValueError(f"{proj} requires {proj_cores} cores. Not enough resources to run")

    def initialize_results(self) -> None:
        """Copy static web parts (HTML, CSS, JS).

        Mutate ``self.report_data``. Set all projects status to be ``'Queued'``, default link and delta.

        """
        if self.results_path.exists():
            shutil.rmtree(str(self.results_path))
        copy_path_to(str(MODULE_DIR / "static" / "css"), str(self.results_path))
        copy_path_to(str(MODULE_DIR / "static" / "js"), str(self.results_path))
        self.reference_folder.mkdir()
        if self.only_reference:
            for project_name in self.project_tests_config:
                Path(self.reference_folder, project_name, "prof").mkdir(parents=True, exist_ok=True)
        self.report_data["all_delta"] = 1 if not self.only_reference else None
        self.report_data["projects"] = {}

        for project_name in sorted(self.project_tests_config):
            self.report_data["projects"][project_name] = {
                "cores": self.project_tests_config[project_name]["distribution"]["cores"],
                "status": "queued",
                "link": None,
                "delta": None,
                "avg": None,
                "time": time_now(),
            }

            if not self.only_reference:
                # initialize integer for proper rendering
                self.report_data["projects"][project_name]["delta"] = 0
                self.report_data["projects"][project_name]["avg"] = 0
                if project_name in self.reference_data:
                    reference_path = Path(self.reference_data[project_name]["filepath"], project_name)
                    copy_path_to(
                        reference_path.resolve(),
                        self.reference_folder,
                    )

        self.render_main_html()

    def render_main_html(self, finished: bool = False) -> None:
        """Renders main report page.

        Using ``self.report_data`` updates django template with the data.

        Parameters
        ----------
        finished : bool, default=False
             When True send a context to stop refreshing the HTML page.

        """
        ctx = {
            "projects": self.report_data["projects"],
            "finished": finished,
            "all_delta": self.report_data["all_delta"],
            "has_reference": not self.only_reference,
        }
        data = MAIN_PAGE_TEMPLATE.render(context=ctx)
        with open(self.results_path / "main.html", "w") as file:
            file.write(data)

    def render_project_html(self, project_name: str, project_report: Dict[str, Union[List[Any], int]]) -> None:
        """Renders project report page.

        Creates new page if none exists.
        Updates django template with XY plots, mesh, etc data.

        Parameters
        ----------
        project_name : str
            Name of the project to render.
        project_report : dict
            Data to render on plots.

        """
        page_ctx = {
            "plots": project_report["plots"],
            "project_name": project_name,
            "errors": project_report["error_exception"],
            "mesh": project_report["mesh"],
            "sim_time": project_report["simulation_time"],
            "slider_limit": project_report["slider_limit"],
            "max_avg": project_report["max_avg"],
            "has_reference": not self.only_reference,
        }
        data = PROJECT_PAGE_TEMPLATE.render(context=page_ctx)
        with open(self.results_path / f"{project_name}.html", "w") as file:
            file.write(data)

    def task_runner(
        self, project_name: str, project_path: str, project_config: Dict[str, Any], allocated_machines: Dict[str, Any]
    ) -> None:
        """Task runner that is called by each thread.

        Mutates ``self.report_data["projects"]`` and ``self.machines_dict``
        Calls update of HTML pages status, starts AEDT process, calls render of project_name.html

        Parameters
        ----------
        project_name : str
            Name of the project to start.
        project_path : str
            Path to the project.
        project_config : dict
            Configuration of project, distribution, etc.
        allocated_machines : dict
            Machines and cores that were allocated for this task.
        """
        self.report_data["projects"][project_name]["time"] = time_now()
        self.report_data["projects"][project_name]["status"] = "running"
        self.render_main_html()

        log_file = LOGFOLDER_PATH / f"framework_{project_name}.log"
        errors = None
        try:
            run_aedt_with_extraction(
                version=self.version,
                machines=allocated_machines,
                distribution_config=project_config["distribution"],
                project_path=project_path,
                extraction_script=self.extraction_script,
                log_file=str(log_file),
                debug=self.debug,
            )
            logger.debug(f"Project {project_name} analyses finished. Prepare report.")

        except OSError as exc:
            errors = str(exc)
        except subprocess.CalledProcessError as exc:
            errors = f"Electronics Desktop crashed. Most probably design is not valid. Log: {exc}"
        finally:
            # return cores back
            for machine in allocated_machines:
                self.machines_dict[machine] += allocated_machines[machine]["cores"]

        self.finalize_project_report(project_name, project_path, errors=errors)
        self.active_tasks -= 1

    def finalize_project_report(self, project_name: str, project_path: str, errors: Optional[str] = None) -> None:
        """Build and render the comparison report for one already-solved-and-extracted project.

        This is the shared "reporting" tail end of the pipeline: read the
        ``{project_name}.json`` results file written by
        ``aedttest/simulation_data.py``, compare against reference data,
        render ``{project_name}.html``, and update the summary entry on
        ``main.html``.

        Used both by ``task_runner()`` (in-process solve, see ``run()``) and
        by the standalone "report" step that processes results collected
        from a separately-submitted SLURM job (see ``aedttest.report_runner``)
        - in both cases the ``{project_name}.json`` file and this method are
        identical, only how the solve/extraction itself was launched differs.

        Parameters
        ----------
        project_name : str
            Name of the project.
        project_path : str
            Path to the (solved) project file - used to locate
            ``{project_name}.json`` next to it.
        errors : str, optional
            Any error message to prepend to the report (e.g. SLURM job
            failed, or the solve/extraction subprocess errored out).

        """
        project_report = self.prepare_project_report(project_name, project_path)
        if errors:
            project_report["error_exception"].insert(0, errors)  # type: ignore[union-attr]

        self.render_project_html(project_name, project_report)

        status = "success" if not project_report["error_exception"] else "fail"
        self.report_data["projects"][project_name].update(
            {
                "link": f"{project_name}.html",
                "delta": project_report["slider_limit"],
                "avg": project_report["max_avg"],
                "time": time_now(),
                "status": status,
            }
        )

        self.render_main_html()

    def prepare_project_report(self, project_name: str, project_path: str) -> Dict[str, Union[List[Any], int]]:
        """Prepare project report dictionary that is required by ``render_project_html()``.

        Parameters
        ----------
        project_name : str
            Name of the project.
        project_path : str
            Path to the project.

        Returns
        -------
        project_report : dict
            project report dictionary that is required by ``render_project_html()``.

        """
        report_file = Path(project_path).parent / f"{project_name}.json"
        project_report: Dict[str, Union[List[Any], Any]] = {
            "plots": [],
            "error_exception": [],
            "mesh": [],
            "simulation_time": [],
            "slider_limit": 0,
            "max_avg": 0,
        }
        project_data = self.check_all_results_present(project_report["error_exception"], report_file, project_name)
        project_data["aedt_version"] = self.version
        project_data["name"] = project_name

        keys_missing = bool(project_report["error_exception"])

        try:
            project_report["error_exception"] += project_data["error_exception"]

            if keys_missing:
                # cannot do extraction if some keys are missing
                return project_report

            for design_name, design_data in project_data["designs"].items():
                # get mesh data
                self.extract_mesh_or_time_data("mesh", design_data, design_name, project_name, project_report)
                # get simulation time
                self.extract_mesh_or_time_data(
                    "simulation_time", design_data, design_name, project_name, project_report
                )
                # extract XY curve data
                self.extract_curve_data(design_data, design_name, project_name, project_report)

            with open(self.reference_folder / f"ref_{project_name}.json", "w") as file:
                json.dump(project_data, file, indent=4)

        except Exception as exc:
            project_report["error_exception"].append(str(exc))

        return project_report

    def check_all_results_present(
        self, project_exceptions: List[str], report_file: Path, project_name: str
    ) -> Dict[str, Any]:
        """Check that report file exists.

        Check that project report exists in reference data.
        Check that all keys present in the reference data are also in the current run data.
        Check that all keys present in the current run data are also in the reference data.

        Parameters
        ----------
        project_exceptions : list
            List to append with errors.
        report_file : Path
            JSON file path with results.
        project_name : str
            Name of the project.

        Returns
        -------
        project_data : dict
            Dictionary loaded from .json file.

        """
        project_data: Dict[str, Any] = {"error_exception": []}
        if not report_file.exists():
            project_exceptions.append(f"Project report for {project_name} does not exist")
            return project_data

        with open(report_file) as file:
            project_data = json.load(file)

        if not self.only_reference:
            if project_name not in self.reference_data:
                project_exceptions.append(f"Project report for {project_name} is missing from reference file")
            else:
                compare_keys(
                    self.reference_data[project_name]["designs"],
                    project_data["designs"],
                    exceptions_list=project_exceptions,
                    results_type="current",
                )
                compare_keys(
                    project_data["designs"],
                    self.reference_data[project_name]["designs"],
                    exceptions_list=project_exceptions,
                    results_type="reference",
                )

        return project_data

    def extract_curve_data(
        self,
        design_data: Dict[str, Any],
        design_name: str,
        project_name: str,
        project_report: Dict[str, Union[List[Any], Any]],
    ) -> None:
        """Extract all XY curves for a particular design.

        Mutate ``project_report``.

        Parameters
        ----------
        design_data : dict
            All the data related to a single design in project_name.
        design_name : str
            Name of the design.
        project_name : str
            Name of the project.
        project_report : dict
            Project report dictionary that is required by 'render_project_html()'.

        """
        for report_name, report_data in design_data["report"].items():
            for trace_name, trace_data in report_data.items():
                if not trace_data["curves"]:
                    msg = f"{design_name}:{report_name}:{trace_name} is empty"
                    project_report["error_exception"].append(msg)
                    continue
                for curve_name, curve_data in trace_data["curves"].items():
                    plot_data = {
                        "name": f"{design_name}:{report_name}:{trace_name}:{curve_name}",
                        "id": unique_id(),
                        "x_label": f'"{trace_data["x_name"]} [{trace_data["x_unit"]}]"',
                        "y_label": f'"[{trace_data["y_unit"]}]"',
                        "x_axis": curve_data["x_data"],
                        "version_ref": -1,
                        "y_axis_ref": [],
                        "version_now": str(self.version),
                        "y_axis_now": curve_data["y_data"],
                        "diff": [],
                        "delta": -1,
                        "avg": -1,
                    }

                    if not self.only_reference:
                        y_ref_data = self.reference_data[project_name]["designs"][design_name]["report"][report_name][
                            trace_name
                        ]["curves"][curve_name]["y_data"]

                        if len(y_ref_data) != len(curve_data["y_data"]):
                            msg = (
                                f"Number of trace points in reference data [{len(y_ref_data)}] isn't equal to "
                                f"number in current data [{len(curve_data['y_data'])}]"
                            )
                            project_report["error_exception"].append(msg)
                            continue

                        max_delta = 0
                        difference = []
                        for ref, actual in zip(y_ref_data, curve_data["y_data"]):
                            difference.append(ref - actual)
                            # avoid division by zero by using small tolerance of 1e-20
                            max_delta = max(max_delta, abs(1 - ref / (actual or 1e-20)))

                        max_delta_perc = round(max_delta * 100, 3)
                        mean_curve_data = mean(curve_data["y_data"])
                        avg_perc = round(abs(1 - mean(y_ref_data) / (mean_curve_data or 1e-20)), 3)

                        # take always integer since ticks are integers, and +1 to allow to slide
                        project_report["slider_limit"] = max(project_report["slider_limit"], int(max_delta_perc) + 1)
                        project_report["max_avg"] = max(project_report["max_avg"], int(avg_perc))
                        plot_data.update(
                            {
                                "version_ref": self.reference_data[project_name]["aedt_version"],
                                "y_axis_ref": y_ref_data,
                                "diff": difference,
                                "delta": max_delta_perc,
                                "avg": avg_perc,
                            }
                        )

                    project_report["plots"].append(plot_data)

    def extract_mesh_or_time_data(
        self,
        key_name: str,
        design_data: Dict[str, Any],
        design_name: str,
        project_name: str,
        project_report: Dict[str, Union[List[Any], Any]],
    ) -> None:
        """Extract mesh or simulation time information.

        Mutate project_report.

        Parameters
        ----------
        key_name : str
            Mesh or simulation_time, depending on what to extract.
        design_data : dict
            All the data related to a single design in ``project_name``.
        design_name : str
            Name of the design.
        project_name : str
            Name of the project.
        project_report : dict
            Project report dictionary that is required by ``render_project_html()``.

        """
        for variation_name, variation_data in design_data[key_name].items():
            for setup_name, current_stat in variation_data.items():
                extract = "mesh_name" if key_name == "mesh" else "profile_name"
                absolute_path = design_data[extract][variation_name][setup_name]

                if absolute_path is None:
                    # Export of the underlying .prof/.mstat file failed upstream
                    # (e.g. pyaedt crashes on Icepak designs with no variables
                    # at all). There is no file to link, so just record the
                    # (already-None) stat without trying to build a Path/link.
                    stat_dict = {
                        "name": f"{design_name}:{setup_name}:{variation_name}",
                        "current": current_stat,
                        "link": None,
                    }
                    project_report[key_name].append(stat_dict)
                    continue

                # Check if profile exists already to avoid duplicates
                cont = 1
                filepath = new_absolute_path = Path(absolute_path)
                reference_profiles = Path(self.reference_folder, project_name, "prof")
                while (reference_profiles / new_absolute_path.name).exists():
                    new_absolute_path = filepath.parent / f"{filepath.stem}{cont}{filepath.suffix}"
                    cont += 1
                filepath.rename(new_absolute_path)

                new_path = str(copy_path_to(new_absolute_path, reference_profiles))
                new_path_relative = str(Path(new_path).relative_to(self.proj_dir)).replace("\\", "/")
                design_data[extract][variation_name][setup_name] = new_path_relative
                stat_dict = {
                    "name": f"{design_name}:{setup_name}:{variation_name}",
                    "current": current_stat,
                    "link": new_path_relative,
                }
                if not self.only_reference:
                    reference_dict = self.reference_data[project_name]["designs"][design_name]
                    if variation_name not in reference_dict[key_name]:
                        project_report["error_exception"].append(
                            f"Variation ({variation_name}) wasn't found in reference results for design: {design_name}"
                        )
                        continue

                    stat_dict["ref"] = reference_dict[key_name][variation_name][setup_name]
                    stat_dict["ref_link"] = reference_dict[extract][variation_name][setup_name]

                project_report[key_name].append(stat_dict)

    def allocator(self) -> Iterable[Tuple[str, Dict[str, Dict[str, int]]]]:
        """Generator that yields resources.

        Waits until resources are available.

        Yields
        ------
        proj_name : str
            Name of the project.
        allocated_machines : Dict
            Allocated machines.
        """
        sorted_by_cores_desc = sorted(
            self.project_tests_config.keys(),
            key=lambda x: self.project_tests_config[x]["distribution"]["cores"],
            reverse=True,
        )
        proj_name = ""
        while sorted_by_cores_desc:
            if self.active_tasks >= self.max_parallel_projects:
                logger.debug("Number of maximum tasks limit is reached. Wait for job to finish")
                sleep(4)
                continue

            allocated_machines = None
            for proj_name in sorted_by_cores_desc:
                # first try to fit all jobs within a single node for stability, since projects are sorted
                # by cores, this ensures that we have optimized resource utilization
                allocated_machines = allocate_task_within_node(
                    self.project_tests_config[proj_name]["distribution"], self.machines_dict
                )
                if allocated_machines:
                    break
            else:
                for proj_name in sorted_by_cores_desc:
                    # since no more machines to fit the whole project, let's split it across machines
                    allocated_machines = allocate_task(
                        self.project_tests_config[proj_name]["distribution"], self.machines_dict
                    )
                    if allocated_machines:
                        break
                else:
                    msg = "Waiting for resources. Cores left per machine:\n"
                    for machine, cores in self.machines_dict.items():
                        msg += f"{machine} has {cores} core(s) free\n"

                    logger.debug(msg)
                    sleep(5)

            if allocated_machines:
                for machine in allocated_machines:
                    self.machines_dict[machine] -= allocated_machines[machine]["cores"]

                sorted_by_cores_desc.remove(proj_name)
                self.active_tasks += 1
                yield proj_name, allocated_machines

                # Local single-host testing only: when multiple projects share
                # the SAME hostname (e.g. no real SLURM/cluster allocation,
                # just "localhost"), AEDT's own internal host-reservation
                # mechanism can race if two ansysedt.exe processes try to
                # register the same host almost simultaneously, causing
                # sporadic "Failed to execute gRPC AEDT command: OpenProject"
                # errors. A short stagger avoids that collision. On a real
                # cluster, each project gets distinct node names, so this
                # delay is a no-op in practice (no collision condition exists).
                if len(set(self.machines_dict.keys())) == 1:
                    sleep(15)


def allocate_task(
    distribution_config: Dict[str, int], machines_dict: Dict[str, int]
) -> Optional[Dict[str, Dict[str, int]]]:
    """Allocate task on one or more nodes.

    Will use MPI and split the job.
    If multiple parametric tasks are defined, distribute uniformly.

    Parameters
    ----------
    distribution_config : dict
        Data about required distribution for the project.
    machines_dict : dict
        All available machines in pool.

    Returns
    -------
    dict
        Allocated machines for the project or ``None`` if not allocated.

    """
    if distribution_config["single_node"]:
        return None

    tasks = distribution_config["parametric_tasks"]
    if tasks <= 1 and not distribution_config["auto"]:
        # should not split single task across nodes, if auto=false
        # such configs must be always allocated by allocate_task_within_node()
        return None

    cores_per_task = int(distribution_config["cores"] / tasks)
    to_fill = distribution_config["cores"]

    allocated_machines = {}
    for machine, cores in machines_dict.items():
        if cores < 1:
            # skip machine if no cores available
            continue

        if tasks == 1:
            allocate_cores = cores if to_fill - cores > 0 else to_fill
            allocate_tasks = 1
        else:
            # if tasks are specified, we cannot allocate less cores than in cores_per_task
            if cores < cores_per_task:
                continue

            allocate_tasks = min((cores // cores_per_task, tasks))
            tasks -= allocate_tasks
            allocate_cores = cores_per_task * allocate_tasks

        allocated_machines[machine] = {
            "cores": allocate_cores,
            "tasks": allocate_tasks,
        }
        to_fill -= allocate_cores

        if to_fill <= 0:
            break

    if to_fill > 0:
        # not enough resources
        logger.debug("Not enough resources to split job")
        return None

    return allocated_machines


def allocate_task_within_node(
    distribution_config: Dict[str, int], machines_dict: Dict[str, int]
) -> Dict[str, Dict[str, int]]:
    """Try to fit a task in a node without splitting.

    Parameters
    ----------
    distribution_config : dict
        Data about required distribution for the project.
    machines_dict : dict
        All available machines in pool.

    Returns
    -------
    machines : dict
        Allocated machines for the project or ``None`` if not allocated.

    """
    for machine, cores in machines_dict.items():
        if cores - distribution_config["cores"] >= 0:
            return {
                machine: {
                    "cores": distribution_config["cores"],
                    "tasks": distribution_config["parametric_tasks"],
                }
            }
    return {}


def copy_proj(project_config: Dict[str, Any], dst: str) -> Union[str, List[str]]:
    """Copy project to run location, temp by default.

    Parameters
    ----------
    project_config : dict
        Configuration of project, distribution, etc.
    dst : str
        Path where to copy.

    Returns
    -------
    path : str
        Location where it was copied.

    """
    src = project_config["path"]
    src_aedb = src.replace(".aedt", ".aedb")
    if Path(src_aedb).exists():
        copy_path_to(src_aedb, dst)
    return copy_path_to(src, dst)


def copy_dependencies(project_config: Dict[str, Any], dst: str) -> None:
    """Copies project dependencies to run location.

    Parameters
    ----------
    project_config : dict
        Configuration of project, distribution, etc.
    dst : str
        Path where to copy.

    """
    deps = project_config["dependencies"]

    if isinstance(deps, list):
        for dep in deps:
            copy_path_to(dep, dst)
    elif isinstance(deps, str):
        copy_path_to(deps, dst)


def copy_path_to(src: Union[str, Path], dst: Union[str, Path]) -> Union[str, List[str]]:
    """Copy path from src to dst.

    If ``src`` is a relative path, preserves relative folder tree.

    Parameters
    ----------
    src : str or Path
        Path with copy target, relative or absolute.
    dst : str or Path
        Path where to copy.

    Returns
    -------
    path: str or list
        Path to copied file or list with paths if folder is copied.

    """
    if isinstance(src, str):
        src = Path(src.replace("\\", "/"))
    if isinstance(dst, str):
        dst = Path(dst.replace("\\", "/"))

    if not src.is_absolute() and len(src.parents) > 1:
        unpack_dst = dst / src.parents[0]
        if not src.is_file():
            unpack_dst /= src.name
    elif not src.is_file():
        unpack_dst = dst / src.name
    else:
        unpack_dst = dst

    src = src.expanduser().resolve()
    if not src.exists():
        raise FileExistsError(f"File {src} doesn't exist")

    dst = str(unpack_dst)
    os.makedirs(dst, exist_ok=True)

    if src.is_file():
        file_path = shutil.copy2(str(src), dst)
        return file_path
    else:
        dst_tree = os.path.join(dst, src.name) if not str(unpack_dst).endswith(src.name) else dst
        shutil.copytree(str(src), dst_tree, dirs_exist_ok=True)
        return dst_tree


def mkdtemp_persistent(*args: Any, persistent: bool = True, **kwargs: Any) -> Any:
    """Provides a context manager to create a temporary/permanent directory depending on 'persistent' argument

    Parameters
    ----------
    *args: Any
        TemporaryDirectory args
    persistent : bool, default=True
         If ``True``, create a permanent directory.
    **kwargs: Any
        TemporaryDirectory keyword arguments.

    Returns
    -------
    tempfile.TemporaryDirectory
        Context manager with temp directory from ``tempfile`` module.

    """
    if persistent:

        @contextmanager
        def normal_mkdtemp() -> Iterator[str]:
            yield tempfile.mkdtemp(*args, **kwargs)

        return normal_mkdtemp()
    else:
        return tempfile.TemporaryDirectory(*args, **kwargs)


def generator_unique_id() -> Iterator[str]:
    """Generator that incrementally yields new IDs."""
    i = 1
    while True:
        yield f"a{i}"
        i += 1


id_generator = generator_unique_id()


def unique_id() -> str:
    """When called runs generator to pick new unique ID.

    Returns
    -------
    id : str
        New ID.

    """
    return next(id_generator)


def find_free_port() -> int:
    """Find a free TCP port on localhost.

    Thread-safe: tracks already-handed-out ports in this process so that
    concurrent calls (one per parallel project thread) never return the
    same port, even though the OS may still report it as available due to
    the delay between closing our probe socket and AEDT actually binding it.
    """
    with _allocated_ports_lock:
        for _ in range(50):  # retry a reasonable number of times
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("", 0))
                port = s.getsockname()[1]
            if port not in _allocated_ports:
                _allocated_ports.add(port)
                return port
        raise RuntimeError("Could not find a free port not already allocated to another running task.")


def execute_aedt(
    version: str,
    grpc_port: int,
    project_log_path: Optional[str] = None,
) -> "subprocess.Popen[bytes]":
    """Start Electronics Desktop as a bare, non-blocking gRPC server.

    This intentionally mirrors exactly how PyAEDT itself launches AEDT
    (``ansys.aedt.core.desktop``, internal ``_start_aedt``): just
    ``<exe> -grpcsrv <port> -ng``, nothing else. No ``-auto``/``-distributed``/
    ``-machinelist`` and no ``-RunScriptAndExit`` are passed here.

    Those distribution/batch-solve flags are meant for standalone
    ``-batchsolve`` runs with no live scripting session attached. Mixing them
    with a scripting/gRPC session is not a supported/tested combination and
    was found to make the AEDT command dispatcher hang on calls like
    ``SetActiveDesign``/``analyze_all`` even after ``OpenProject`` succeeded.

    Multi-core distribution for the actual solve is configured instead from
    ``simulation_data.py`` via PyAEDT's own supported ``analyze_setup(cores=,
    tasks=, ...)`` API, which internally manages the HPC registry (ACF) the
    same way AEDT's own HPC options dialog does.

    Parameters
    ----------
    version : str
        Version to run.
    grpc_port : int
        Port on which AEDT should expose its gRPC server.
    project_log_path : str, optional
        Path to the AEDT log file for this project.

    Returns
    -------
    process : subprocess.Popen
        Running (non-blocking) AEDT process.

    """
    aedt_path = get_aedt_executable_path(version)
    command = [aedt_path, "-ng", "-grpcsrv", str(grpc_port)]

    if int(version) >= 231:
        os.environ["ANSYSEM_GEOM_KERN_FORCE_OVERWRITE_ORIG_PROJECT"] = "1"

    if project_log_path is not None:
        command += ["-LogFile", project_log_path]

    logger.debug(f"Execute {subprocess.list2cmdline(command)}")
    stdout_log_path = f"{project_log_path}.stdout.log" if project_log_path else os.devnull
    stdout_log = open(stdout_log_path, "wb")
    try:
        process = subprocess.Popen(command, stdout=stdout_log, stderr=subprocess.STDOUT)
    finally:
        stdout_log.close()

    process.stdout_log_path = stdout_log_path  # type: ignore[attr-defined]
    return process


def wait_for_grpc_server(
    host: str,
    port: int,
    process: "subprocess.Popen[bytes]",
    timeout: int = GRPC_STARTUP_TIMEOUT,
) -> None:
    """Wait until the AEDT gRPC server accepts connections.

    Parameters
    ----------
    host : str
        Host on which AEDT was started.
    port : int
        gRPC port.
    process : subprocess.Popen
        Running AEDT process, monitored so that we fail fast if it dies.
    timeout : int
        Maximum time to wait in seconds.

    Raises
    ------
    OSError
        If AEDT terminated prematurely or did not open the port in time.

    """
    deadline = monotonic() + timeout
    connect_host = "127.0.0.1" if host == "localhost" else host
    while monotonic() < deadline:
        if process.poll() is not None:
            output = ""
            stdout_log_path = getattr(process, "stdout_log_path", None)
            if stdout_log_path and os.path.exists(stdout_log_path):
                with open(stdout_log_path, "rb") as f:
                    output = (f.read() or b"").decode(errors="replace")
            raise OSError(
                f"Electronics Desktop terminated before the gRPC server was available "
                f"(exit code {process.returncode}). Output: {output}"
            )
        # Linux 2026R1: AEDT uses a Unix Domain Socket instead of a TCP port
        if os.name == "posix":
            uds_socket = os.path.expanduser(f"~/.conn/AnsysEMUDS-{port}.sock")

            if os.path.exists(uds_socket):
                logger.debug(f"AEDT gRPC server is available via UDS: {uds_socket}")
                return

        # Windows / traditional TCP check
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(2)
            if probe.connect_ex((connect_host, port)) == 0:
                logger.debug(f"AEDT gRPC server is available on {host}:{port}")
                return

        sleep(2)

    process.kill()
    raise OSError(f"AEDT gRPC server did not start on {host}:{port} within {timeout}s")


def run_aedt_with_extraction(
    version: str,
    machines: Dict[str, Any],
    distribution_config: Dict[str, Any],
    project_path: str,
    extraction_script: str,
    log_file: str,
    debug: bool = False,
) -> None:
    """Start AEDT as a bare gRPC server, run the data extraction and shut everything down.

    Replaces the former IronPython ``launcher.py`` shim: the extraction script
    is executed by the very same CPython interpreter that runs this framework,
    and drives the whole analysis (open project, solve via
    ``analyze_setup(cores=, tasks=, ...)``, extract results) via PyAEDT's own
    gRPC API - no AEDT-side script is involved at all.

    Parameters
    ----------
    version : str
        Version of Electronics Desktop, e.g. ``"251"``.
    machines : dict
        Allocated machines for the job. Only single-node distribution
        (multiple cores/tasks on the local machine) is currently supported by
        this mechanism; the head AEDT process itself always runs locally.
    distribution_config : dict
        Distribution configuration for the job (``cores``, ``parametric_tasks``,
        ``auto``, ``distribution_types``).
    project_path : str
        Path to the project to analyze.
    extraction_script : str
        Path to ``simulation_data.py``.
    log_file : str
        Path to the framework log file of this project.
    debug : bool
        Enable DEBUG logging in the extraction script.

    """
    if len(machines) > 1:
        raise NotImplementedError(
            "Multi-node gRPC execution not implemented. "
            f"Project {project_path} was allocated across {len(machines)} nodes: {list(machines.keys())}. "
            "Only single-node execution is currently supported."
        )

    grpc_port = find_free_port()
    host = "localhost"
    log_path = f"{LOGFOLDER_PATH / Path(project_path).stem}.log"

    process = execute_aedt(version=version, grpc_port=grpc_port, project_log_path=log_path)

    try:
        wait_for_grpc_server(host, grpc_port, process)

        total_cores = sum(conf["cores"] for conf in machines.values()) or distribution_config.get("cores")
        total_tasks = sum(conf.get("tasks", 1) for conf in machines.values())

        command = [
            sys.executable,
            extraction_script,
            "--logfile-path",
            log_file,
            "--project-path",
            project_path,
            "--port",
            str(grpc_port),
            "--machine",
            host,
            "--aedt-version",
            aedt_version_to_pyaedt(version),
            "--cores",
            str(total_cores),
            "--tasks",
            str(total_tasks),
            "--num-variations",
            str(distribution_config.get("parametric_tasks", 1)),
            "--distribution-types",
            ",".join(distribution_config.get("distribution_types", ["Variations"])),
        ]
        if distribution_config.get("auto", True):
            command.append("--use-auto-settings")
        if debug:
            command.append("--debug")

        logger.debug(f"Execute {subprocess.list2cmdline(command)}")
        try:
            subprocess.run(command, timeout=EXTRACTION_TIMEOUT, check=True)
        except subprocess.TimeoutExpired as exc:
            raise OSError(
                f"Data extraction did not finish within {EXTRACTION_TIMEOUT}s "
                f"(project: {project_path}). The AEDT gRPC session will be killed."
            ) from exc
    finally:
        # simulation_data.py calls release_desktop(), so AEDT should exit on its own.
        # If the extraction hung/timed out above, AEDT is very likely stuck too,
        # so don't wait the full AEDT_SHUTDOWN_TIMEOUT again in that case.
        try:
            process.wait(timeout=AEDT_SHUTDOWN_TIMEOUT)
        except subprocess.TimeoutExpired:
            logger.warning("Electronics Desktop did not exit in time, terminating process")
            process.kill()
            process.wait()


def aedt_version_to_pyaedt(version: str) -> str:
    """Convert the CLI version to the PyAEDT notation.

    Parameters
    ----------
    version : str
        Version as passed via ``--aedt-version``, e.g. ``"251"``.

    Returns
    -------
    str
        Version in PyAEDT notation, e.g. ``"2025.1"``.

    """
    return f"20{version[:2]}.{version[2:]}"


def get_aedt_executable_path(version: str) -> str:
    """Get platform specific Electronics Desktop executable path.

    Parameters
    ----------
    version : str
        Version of Electronics Desktop.

    Returns
    -------
    path : str
        Path to Electronics Desktop executable.

    """
    aedt_path = get_aedt_install_path(version)

    if platform.system() == "Windows":
        executable = "ansysedt.exe"
    elif platform.system() == "Linux":
        executable = "ansysedt"
    else:
        raise SystemError("Platform is neither Windows nor Linux")

    aedt_path = aedt_path / executable

    return str(aedt_path)


def get_aedt_install_path(version: str) -> Path:
    """Extract installation path of AEDT from environment variable.

    Parameters
    ----------
    version : str
        Version of Electronics Desktop.

    Returns
    -------
    path : Path
        Path to Electronics Desktop root.
    """
    aedt_env = f"ANSYSEM_ROOT{version}"
    aedt_path = os.environ.get(aedt_env, None)
    if not aedt_path:
        raise ValueError(f"Environment variable {aedt_env} is not set.")

    return Path(aedt_path)


def time_now(posix: bool = False) -> str:
    """Return current date and time.

    Parameters
    ----------
    posix : bool
        Set to True if need to return date time to be compatible with file names.

    Returns
    -------
    str
        Date and time now.
    """
    time_format = "%Y_%m_%d_%H_%M_%S" if posix else "%Y-%m-%d %H:%M:%S"
    return datetime.datetime.now().strftime(time_format)


def compare_keys(
    dict_1: Dict[Any, Any],
    dict_2: Dict[Any, Any],
    exceptions_list: List[str],
    *,
    dict_path: str = "",
    results_type: str = "reference",
) -> None:
    """Compare that keys from ``dict_1`` are present in ``dict_2`` recursively.

    Mutates ``exceptions_list`` and appends errors if key is not present.

    """
    if dict_path:
        dict_path += "->"

    for key, val in dict_1.items():
        if key not in dict_2:
            exceptions_list.append(f"Key '{dict_path}{key}' is missing from {results_type} results")
            continue
        if isinstance(val, dict):
            compare_keys(val, dict_2[key], exceptions_list, dict_path=f"{dict_path}{key}", results_type=results_type)


def read_configs(config_folder: Path) -> Dict[str, Any]:
    """Reads configuration files.

    Reads all .toml files from config_folder and prefills them with default configuration settings.

    Parameters
    ----------
    config_folder : Path
        Path to configuration folder.

    Returns
    -------
    dict
        Merged dictionary with all projects.

    """
    project_tests_config = {}
    for config_file in config_folder.rglob("*.toml"):
        logger.debug(f"Add config {config_file}")

        with open(config_file, "rb") as file:
            proj_conf = tomllib.load(file)

        try:
            proj_conf = proj_conf["project"]
            proj_name = proj_conf["name"]
        except KeyError as exc:
            raise KeyError("Configuration file misses project name or has incorrect format") from exc

        default_config = {
            "path": f"{proj_name}.aedt",
            "dependencies": [],
            "distribution": {
                "cores": 1,
                "distribution_types": ["default"],
                "parametric_tasks": 1,
                "multilevel_distribution_tasks": 0,
                "single_node": False,
                "auto": True,
            },
        }

        merged = dict(default_config, **proj_conf)
        merged["distribution"] = dict(
            default_config["distribution"], **proj_conf.get("distribution", {})  # type: ignore[arg-type]
        )
        project_tests_config[proj_name] = merged

    if not project_tests_config:
        raise ValueError("Project configuration files (.toml) were not found.")

    return project_tests_config


def parse_arguments() -> argparse.Namespace:
    """Parse CLI arguments.

    Returns
    -------
    args : argparse.Namespace
        Validated arguments.

    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--aedt-version", required=True, help="Electronics Desktop version to test, e.g. 221")
    parser.add_argument("--config-folder", required=True, help="Path to project configuration folder")
    parser.add_argument("--reference-folder", help="Reference results folder path")
    parser.add_argument("--only-reference", action="store_true", help="Only create reference results")
    parser.add_argument(
        "--only-validate", action="store_true", help="Only validate current --config-file [and --reference-file]"
    )
    parser.add_argument(
        "--suppress-validation",
        action="store_true",
        help="Suppress validation of config file and reference file (DANGEROUS)",
    )

    parser.add_argument(
        "--out-dir", "-o", help="Output directory for reports and project files (if --save-sim-data set)"
    )
    parser.add_argument(
        "--save-sim-data", "-s", action="store_true", help="Save simulation data under output dir (--out-dir flag)"
    )
    parser.add_argument("--max-cores", "-c", type=int, help="total number of cores limit", default=99999)
    parser.add_argument(
        "--max-projects", "-mp", type=int, help="total number of parallel projects limit", default=99999
    )

    parser.add_argument("--debug", action="store_true", help="Adds additional DEBUG logs")
    cli_args = parser.parse_args()

    log_level = 10 if cli_args.debug else 20

    if not LOGFOLDER_PATH.exists():
        LOGFOLDER_PATH.mkdir()

    set_logger(logging_file=LOGFILE_PATH, level=log_level, pyaedt_module=None)

    if not cli_args.only_reference:
        if not cli_args.reference_folder:
            raise ValueError("Either set --only-reference flag or provide path via --reference-folder")

        cli_args.reference_folder = Path(cli_args.reference_folder)
        if not cli_args.reference_folder.is_dir():
            raise ValueError(f"Reference folder does not exist: {cli_args.reference_folder}")

        if len(list(cli_args.reference_folder.rglob("*.json"))) < 1:
            raise ValueError(f"No reference .json file found in {cli_args.reference_folder}")

    if cli_args.suppress_validation and cli_args.only_validate:
        raise ValueError("--only-validate and --suppress-validation are mutually exclusive")

    if not (cli_args.max_cores or cli_args.max_projects):
        logger.warning(
            "No limits are specified for current job. This may lead to failure if you lack of license or resources"
        )

    aedt_version_pattern = re.compile(r"\d\d\d$")
    if not aedt_version_pattern.match(cli_args.aedt_version):
        raise ValueError("Electronics Desktop version value is invalid. Valid format example: 221")

    cli_args.config_folder = Path(cli_args.config_folder)
    if not cli_args.config_folder.is_dir():
        raise ValueError(f"Configuration folder does not exist: {cli_args.config_folder}")

    if cli_args.save_sim_data and not cli_args.out_dir:
        raise ValueError("Saving of simulation data was requested but output directory is not provided")

    return cli_args


if __name__ == "__main__":
    main()
