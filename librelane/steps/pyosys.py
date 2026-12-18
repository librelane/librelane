# Copyright 2025 LibreLane Contributors
#
# Adapted from OpenLane
#
# Copyright 2024 Efabless Corporation
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import fnmatch
import io
import os
import re
import shlex
import shutil
import site
import subprocess
import sys
from abc import abstractmethod
from typing import ClassVar, Literal

from ..common import Path, get_script_dir, process_list_file
from ..common.serialize import json_dumpp, json_loadp
from ..config import Variable
from ..logging import debug, verbose
from ..state import DesignFormat, State
from .common import PythonLaunchInfo
from .step import MetricsUpdate, Step, StepException, ViewsUpdate

starts_with_whitespace = re.compile(r"^\s+.+$")

yosys_cell_rx = r"cell\s+\S+\s+\((\S+)\)"


def _check_any_tristate(
    cells: list[str],
    tristate_patterns: list[str],
):
    for cell in cells:
        for tristate_pattern in tristate_patterns:
            if fnmatch.fnmatch(cell, tristate_pattern):
                return True

    return False


def _parse_yosys_check(
    report: io.TextIOBase,
    tristate_patterns: list[str] | None = None,
    tristate_okay: bool = False,
    elaborate_only: bool = False,
) -> int:
    verbose("Parsing synthesis checks…")
    errors_encountered: int = 0
    last_warning = None
    current_warning = None

    tristate_patterns = tristate_patterns or []

    for line in report:
        if line.startswith(("Warning:", "Found and reported")):
            last_warning = current_warning
            current_warning = line
            if last_warning is None:
                continue

            cells = re.findall(yosys_cell_rx, last_warning)

            if elaborate_only and "but has no driver" in last_warning:
                debug("Ignoring undriven cell in elaborate-only mode:")
                debug(last_warning)
            elif tristate_okay and (
                ("tribuf" in last_warning)
                or _check_any_tristate(cells, tristate_patterns)
            ):
                debug("Ignoring tristate-related error:")
                debug(last_warning)
            else:
                debug("Encountered check error:")
                debug(last_warning)
                errors_encountered += 1
        elif (
            starts_with_whitespace.match(line) is not None
            and current_warning is not None
        ):
            current_warning += line
        else:
            pass
    return errors_encountered


verilog_rtl_cfg_vars = [
    Variable(
        "VERILOG_FILES",
        list[Path],
        "The paths of the design's Verilog files.",
    ),
    Variable(
        "VERILOG_DEFINES",
        list[str] | None,
        "Preprocessor defines for input Verilog files.",
        deprecated_names=["SYNTH_DEFINES"],
    ),
    Variable(
        "VERILOG_POWER_DEFINE",
        str | None,
        "Specifies the name of the define used to guard power and ground connections in the input RTL.",
        deprecated_names=["SYNTH_USE_PG_PINS_DEFINES", "SYNTH_POWER_DEFINE"],
        default="USE_POWER_PINS",
    ),
    Variable(
        "VERILOG_INCLUDE_DIRS",
        list[Path] | None,
        "Specifies the Verilog `include` directories.",
    ),
    Variable(
        "SYNTH_PARAMETERS",
        list[str] | None,
        "Key-value pairs to be `chparam`ed in Yosys, in the format `key1=value1`.",
    ),
    Variable(
        "USE_SLANG",
        bool,
        "Use the Slang frontend to process files, which has better SystemVerilog parsing capabilities but is not as battle-tested as the default Yosys friend.",
        default=False,
        deprecated_names=["USE_SYNLIG"],
    ),
    Variable(
        "SLANG_ARGUMENTS",
        list[str] | None,
        "Pass arguments to the Slang frontend.",
    ),
]

DesignFormat(
    "json_h",
    "h.json",
    "Design JSON Header File",
    alts=["JSON_HEADER"],
).register()


def _validate_icg(variable: Variable, input: str | None, warning_list_ref: list[str]):
    if input is not None:
        components = input.split("/")
        if len(components) != 4:
            raise ValueError(
                f"{variable.name} must be in the form '<cell>/<ce>/<clk>/<gclk>'"
            )
    return input


class PyosysStep(Step):
    config_vars = [
        Variable(
            "SYNTH_LATCH_MAP",
            Path | None,
            "A path to a file containing the latch mapping for Yosys.",
            pdk=True,
        ),
        Variable(
            "SYNTH_TRISTATE_MAP",
            Path | None,
            "A path to a file containing the tri-state buffer mapping for Yosys.",
            deprecated_names=["TRISTATE_BUFFER_MAP"],
            pdk=True,
        ),
        Variable(
            "SYNTH_CSA_MAP",
            Path | None,
            "A path to a file containing the carry-select adder mapping for Yosys.",
            deprecated_names=["CARRY_SELECT_ADDER_MAP"],
            pdk=True,
        ),
        Variable(
            "SYNTH_RCA_MAP",
            Path | None,
            "A path to a file containing the ripple-carry adder mapping for Yosys.",
            deprecated_names=["RIPPLE_CARRY_ADDER_MAP"],
            pdk=True,
        ),
        Variable(
            "SYNTH_FA_MAP",
            Path | None,
            "A path to a file containing the full adder mapping for Yosys.",
            deprecated_names=["FULL_ADDER_MAP"],
            pdk=True,
        ),
        Variable(
            "SYNTH_CLOCKGATE_MIN_WIDTH",
            int | None,
            "If set to a value, a group of flip-flops with size >= SYNTH_CLOCKGATE_MIN_WIDTH and an enable signal are clock-gated instead.",
            deprecated_names=[("USE_LIGHTER", lambda x: 1 if x else None)],
        ),
        Variable(
            "SYNTH_CLOCKGATE_POSEDGE_ICG",
            str | None,
            "The integrated clock gate cell used for positive-edge flip-flops, in the format `<cell>/<active-high clock enable port>/<clk port>/<gated clk port>`.",
            pdk=True,
            validator=_validate_icg,
        ),
        Variable(
            "SYNTH_CLOCKGATE_NEGEDGE_ICG",
            str | None,
            "The integrated clock gate cell used for positive-edge flip-flops, in the format `<cell>/<active-high clock enable port>/<clk port>/<gated clk port>`.",
            pdk=True,
            validator=_validate_icg,
        ),
        Variable(
            "SYNTH_CLOCKGATE_TIE_LO",
            str | None,
            "Port of the integrated clock gate cell to be tied to zero. Intended for DFT scan-enable pins.",
            pdk=True,
        ),
        Variable(
            "YOSYS_LOG_LEVEL",
            Literal["ALL", "WARNING", "ERROR"],
            "Which log level for Yosys. At WARNING or higher, the initialization splash is also disabled.",
            default="ALL",
        ),
        Variable(
            "SYNTH_CORNER",
            str | None,
            "A fully qualified IPVT corner to use during synthesis. If unspecified, the value for `DEFAULT_CORNER` from the PDK will be used.",
            pdk=True,
        ),
        Variable(
            "SYNTH_SHOW",
            bool,
            "Generate a graphviz DOT file for the design. This will fail on a completely empty design.",
            default=False,
        ),
        Variable(
            "SYNTH_STAT_STDCELLS_ONLY",
            bool,
            "If set to false, allows Yosys `stat` calls to factor in Macro .lib files and `EXTRA_LIBS`.",
            default=True,
        ),
    ]

    @classmethod
    def get_yosys_path(Self) -> str:
        yosys_bin = os.getenv("_LLN_OVERRIDE_YOSYS", "yosys")
        if "google.colab" in sys.modules:
            # HACK: Get Colab working
            yosys_bin = shutil.which("yosys") or yosys_bin
        return yosys_bin

    @abstractmethod
    def get_script_path(self) -> str:
        pass

    _python_launch_info_cached: ClassVar[PythonLaunchInfo | None] = None

    @classmethod
    def get_launch_info(Self) -> PythonLaunchInfo:
        if Self._python_launch_info_cached is not None:
            return Self._python_launch_info_cached
        # top priority: yosys binary likely doesn't have requisite libraries
        tried = []
        last_cmd = [
            sys.executable,
            "-c",
            "from pyosys import libyosys as ys",
        ]
        # HACK: Re-propagate NIX_PYTHONPATH
        # See https://github.com/NixOS/nixpkgs/issues/23676
        env = os.environ.copy()
        env["NIX_PYTHONPATH"] = ":".join(site.getsitepackages() + sys.path)
        python_exec_test = subprocess.call(
            last_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        if python_exec_test == 0:
            Self._python_launch_info_cached = PythonLaunchInfo((sys.executable,), False)
            return Self._python_launch_info_cached

        tried.append(shlex.join(last_cmd))

        yosys_bin = Self.get_yosys_path()
        last_cmd = [yosys_bin, "-y", "/dev/stdin"]
        try:
            native_exec_test_p = subprocess.Popen(
                last_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf8",
            )
            assert native_exec_test_p.stdin is not None
            native_exec_test_p.stdin.write("from pyosys import libyosys as ys\n")
            native_exec_test_p.stdin.close()
            native_exec_test = native_exec_test_p.wait()
            if native_exec_test == 0:
                Self._python_launch_info_cached = PythonLaunchInfo(
                    (yosys_bin, "-y"),
                    True,
                )
                return Self._python_launch_info_cached
        except FileNotFoundError:
            pass

        tried.append(shlex.join(last_cmd))

        msg = "\n* ".join(("Failed to run Python scripts using Yosys. Tried:", *tried))
        raise StepException(msg)

    def get_command(self, state_in: State) -> list[str]:
        launch_info = self.get_launch_info()
        cmd = [*launch_info.args, self.get_script_path()]
        if launch_info.built_in_interpreter:
            if self.config["YOSYS_LOG_LEVEL"] != "ALL":
                cmd += ["-Q"]
            if self.config["YOSYS_LOG_LEVEL"] == "WARNING":
                cmd += ["-q"]
            elif self.config["YOSYS_LOG_LEVEL"] == "ERROR":
                cmd += ["-qq"]
            cmd += ["--"]
        cmd += ["--config-in", os.path.join(self.step_dir, "config.json")]
        return cmd

    def run(self, state_in: State, **kwargs) -> tuple[ViewsUpdate, MetricsUpdate]:
        cmd = self.get_command(state_in)
        kwargs, env = self.extract_env(kwargs)
        # HACK: Get Colab working
        if "google.colab" in sys.modules:
            env.pop("PATH", "")
        env["PYTHONPATH"] = ":".join(
            (env.get("PYTHONPATH", ""), os.path.join(get_script_dir(), "pyosys"))
        )
        if not self.get_launch_info().built_in_interpreter:
            # HACK: Re-propagate NIX_PYTHONPATH
            # See https://github.com/NixOS/nixpkgs/issues/23676
            env["NIX_PYTHONPATH"] = ":".join(site.getsitepackages() + sys.path)
        subprocess_result = self.run_subprocess(cmd, env=env, **kwargs)
        return {}, subprocess_result["generated_metrics"]


class VerilogStep(PyosysStep):
    power_defines: bool = False

    config_vars = PyosysStep.config_vars + verilog_rtl_cfg_vars

    def get_command(self, state_in: State) -> list[str]:
        cmd = super().get_command(state_in)

        blackbox_models = []
        scl_lib_list = self.toolbox.filter_views(
            self.config, self.config["CELL_LIBS"], self.config.get("SYNTH_CORNER")
        )
        pad_lib_list = self.toolbox.filter_views(
            self.config, self.config["PAD_LIBS"], self.config.get("SYNTH_CORNER")
        )
        pad_lib_list = []
        if pad_libs := self.config.get("PAD_LIBS"):
            pad_lib_list = self.toolbox.filter_views(
                self.config, pad_libs, self.config.get("SYNTH_CORNER")
            )

        # Try your best to use powered blackbox models if power_defines is true
        if self.power_defines:
            if self.config["CELL_VERILOG_MODELS"] is not None:
                blackbox_models.append(
                    self.toolbox.create_blackbox_model(
                        frozenset(self.config["CELL_VERILOG_MODELS"]),
                        frozenset(["USE_POWER_PINS"]),
                    )
                )
            if self.config["PAD_VERILOG_MODELS"] is not None:
                blackbox_models.append(
                    self.toolbox.create_blackbox_model(
                        frozenset(self.config["PAD_VERILOG_MODELS"]),
                        frozenset(["USE_POWER_PINS"]),
                    )
                )
        else:
            # Fall back to scl_lib_list and pad_lib_list if you cant
            blackbox_models.extend(str(f) for f in scl_lib_list + pad_lib_list)

        # Priorities from higher to lower
        format_list = (
            [
                DesignFormat.VERILOG_HEADER,
                DesignFormat.POWERED_NETLIST,
                DesignFormat.NETLIST,
                DesignFormat.LIB,
            ]
            if self.power_defines
            else [
                DesignFormat.VERILOG_HEADER,
                DesignFormat.NETLIST,
                DesignFormat.POWERED_NETLIST,
                DesignFormat.LIB,
            ]
        )
        for view, _ in self.toolbox.get_macro_views_by_priority(
            self.config, format_list
        ):
            blackbox_models.append(str(view))

        macro_libs = self.toolbox.get_macro_views(self.config, DesignFormat.lib)

        if libs := self.config.get("EXTRA_LIBS"):
            macro_libs.extend(libs)
            blackbox_models.extend(str(f) for f in libs)
        if models := self.config.get("EXTRA_VERILOG_MODELS"):
            blackbox_models.extend(str(f) for f in models)

        excluded_cell_patterns: set[str] = set(
            self.config["EXTRA_EXCLUDED_CELLS"] or []
        )
        excluded_cell_patterns.update(
            process_list_file(self.config["SYNTH_EXCLUDED_CELL_FILE"])
        )
        excluded_cell_patterns.update(
            process_list_file(self.config["PNR_EXCLUDED_CELL_FILE"])
        )

        libs_synth = [str(p) for p in scl_lib_list + pad_lib_list]
        all_libs = [str(p) for p in libs_synth + macro_libs]
        extra_path = os.path.join(self.step_dir, "extra.json")
        json_dumpp(
            {
                "blackbox_models": blackbox_models,
                "libs_synth": libs_synth,
                "all_libs": all_libs,
                "excluded_cell_patterns": list(excluded_cell_patterns),
            },
            extra_path,
        )
        cmd.extend(["--extra-in", extra_path])
        return cmd


@Step.factory.register()
class JsonHeader(VerilogStep):
    """
    Extracts a high-level hierarchical view of the circuit in JSON format,
    including power connections. The power connections are used in later steps
    to ensure macros and cells are connected as desired.
    """

    id = "Yosys.JsonHeader"
    name = "Generate JSON Header"
    long_name = "Generate JSON Header"

    inputs = []
    outputs = [DesignFormat.JSON_HEADER]

    config_vars = PyosysStep.config_vars + verilog_rtl_cfg_vars

    power_defines = True

    def get_script_path(self) -> str:
        return os.path.join(get_script_dir(), "pyosys", "json_header.py")

    def get_command(self, state_in: State) -> list[str]:
        out_file = os.path.join(
            self.step_dir,
            f"{self.config['DESIGN_NAME']}.{DesignFormat.JSON_HEADER.extension}",
        )
        return super().get_command(state_in) + ["--output", out_file]

    def run(self, state_in: State, **kwargs) -> tuple[ViewsUpdate, MetricsUpdate]:
        out_file = os.path.join(
            self.step_dir,
            f"{self.config['DESIGN_NAME']}.{DesignFormat.JSON_HEADER.extension}",
        )
        views_updates, metrics_updates = super().run(state_in, **kwargs)
        views_updates[DesignFormat.JSON_HEADER] = Path(out_file)
        return views_updates, metrics_updates


class SynthesisCommon(VerilogStep):
    inputs = []  # The input RTL is part of the configuration
    outputs = [DesignFormat.NETLIST]

    config_vars = PyosysStep.config_vars + [
        Variable(
            "SYNTH_CHECKS_ALLOW_TRISTATE",
            bool,
            "Ignore multiple-driver warnings if they are connected to tri-state buffers on a best-effort basis.",
            default=True,
        ),
        Variable(
            "SYNTH_AUTONAME",
            bool,
            "Generates names for netlist instances. This results in instance names that can be extremely long, but are more human-readable.",
            default=False,
        ),
        Variable(
            "SYNTH_ABC_NEW",
            bool,
            "Experimental: Use the abc_new pass instead of abc, with the default synthesis strategy from Yosys.",
            default=False,
        ),
        Variable(
            "SYNTH_ABC_DFF",
            bool,
            "Passes D-flipflop cells through ABC for optimization (which can for example, eliminate identical flip-flops). Has no effect if SYNTH_ABC_NEW is true.",
            default=False,
        ),
        Variable(
            "SYNTH_ABC_STRATEGY_SCRIPT",
            Path | None,
            "Custom ABC strategy script, overriding the script generated by the SYNTH_STRATEGY.",
        ),
        Variable(
            "SYNTH_STRATEGY",
            Literal[
                "DEFAULT",
                "AREA 0",
                "AREA 1",
                "AREA 2",
                "AREA 3",
                "DELAY 0",
                "DELAY 1",
                "DELAY 2",
                "DELAY 3",
                "DELAY 4",
            ],
            "Strategies for abc logic synthesis and technology mapping. DEFAULT uses whichever script Yosys applies by default. AREA strategies usually result in a more compact design, while DELAY strategies usually result in a design that runs at a higher frequency. Please note that there is no way to know which strategy is the best before trying them. Has no effect if SYNTH_ABC_STRATEGY_SCRIPT is set. While marked experimental, SYNTH_ABC_NEW will always use DEFAULT.",
            default="DELAY 4",
        ),
        Variable(
            "SYNTH_ABC_BUFFERING",
            bool,
            "Enables `abc` cell buffering. Has no effect if either SYNTH_ABC_NEW is true or SYNTH_ABC_STRATEGY_SCRIPT is set.",
            default=False,
            deprecated_names=["SYNTH_BUFFERING"],
        ),
        Variable(
            "SYNTH_ABC_LEGACY_REFACTOR",
            bool,
            "Replaces the ABC command `drf -l` with `refactor` which matches older versions of LibreLane but is more unstable. Has no effect if either SYNTH_ABC_NEW is true or SYNTH_ABC_STRATEGY_SCRIPT is set.",
            default=False,
        ),
        Variable(
            "SYNTH_ABC_LEGACY_REWRITE",
            bool,
            "Replaces the ABC command `drw -l` with `rewrite` which matches older versions of LibreLane but is more unstable. Has no effect if either SYNTH_ABC_NEW is true or SYNTH_ABC_STRATEGY_SCRIPT is set.",
            default=False,
        ),
        Variable(
            "SYNTH_ABC_USE_MFS",
            bool,
            "Toggles use of the mfs command, which attempts to optimize the network in strategies other than AREA 3 or DELAY 4. Has no effect if either SYNTH_ABC_NEW is true or SYNTH_ABC_STRATEGY_SCRIPT is set.",
            default=True,
        ),
        Variable(
            "SYNTH_ABC_USE_MFS3",
            bool,
            "Experimental: attempts a SAT-based remapping in all area and delay strategies before 'retime', which may improve PPA results. Has no effect if either SYNTH_ABC_NEW is true or SYNTH_ABC_STRATEGY_SCRIPT is set.",
            default=False,
        ),
        Variable(
            "SYNTH_ABC_AREA_USE_NF",
            bool,
            "Experimental: uses the &nf delay-based mapper with a very high value instead of the amap area mapper, which may be better in some scenarios at recovering area. Has no effect if  either SYNTH_ABC_NEW is true or SYNTH_ABC_STRATEGY_SCRIPT is set.",
            default=False,
        ),
        Variable(
            "SYNTH_DIRECT_WIRE_BUFFERING",
            bool,
            "Enables inserting buffer cells for directly connected wires.",
            default=True,
            deprecated_names=["SYNTH_BUFFER_DIRECT_WIRES"],
        ),
        Variable(
            "SYNTH_SPLITNETS",
            bool,
            "Splits multi-bit nets into single-bit nets. Easier to trace but may not be supported by all tools.",
            default=True,
        ),
        Variable(
            "SYNTH_SIZING",
            bool,
            "Enables `abc` cell sizing (instead of buffering).",
            default=False,
        ),
        Variable(
            "SYNTH_HIERARCHY_MODE",
            Literal["flatten", "deferred_flatten", "keep"],
            "Affects how hierarchy is maintained throughout and after synthesis. 'flatten' flattens it during and after synthesis. 'deferred_flatten' flattens it after synthesis. 'keep' never flattens it. Please note that when using the Slang plugin, you need to pass '--keep-hierarchy' to `SLANG_ARGUMENTS` separately. To keep the hierarchy partially, use one of the flattening options and set the 'keep_hierarchy' attribute on instances or modules via: `SYNTH_KEEP_HIERARCHY_INSTANCES`, `SYNTH_KEEP_HIERARCHY_MODULES` or `SYNTH_KEEP_HIERARCHY_MIN_COST`.",
            default="flatten",
            deprecated_names=[
                (
                    "SYNTH_NO_FLAT",
                    lambda x: "deferred_flatten" if x else "flatten",
                ),
                ("SYNTH_ELABORATE_FLATTEN", lambda x: "flatten" if x else "keep"),
                ("SYNTH_FLAT_TOP", lambda x: "flatten" if x else "keep"),
            ],
        ),
        Variable(
            "SYNTH_KEEP_HIERARCHY_MIN_COST",
            int | None,
            "Sets the 'keep_hierarchy' attribute on modules where the gate count is estimated to exceed the specified threshold. This prevents larger modules from being flattened. This variable only affects the design when 'flatten' is called through `SYNTH_HIERARCHY_MODE`.",
        ),
        Variable(
            "SYNTH_KEEP_HIERARCHY_INSTANCES",
            list[str] | None,
            "A list of instances for which to set the 'keep_hierarchy' attribute. This variable only affects the design when 'flatten' is called through `SYNTH_HIERARCHY_MODE`.",
        ),
        Variable(
            "SYNTH_KEEP_HIERARCHY_MODULES",
            list[str] | None,
            "A list of modules for which to set the 'keep_hierarchy' attribute. This variable only affects the design when 'flatten' is called through `SYNTH_HIERARCHY_MODE`.",
        ),
        Variable(
            "SYNTH_SHARE_RESOURCES",
            bool,
            "A flag that enables yosys to reduce the number of cells by determining shareable resources and merging them.",
            default=True,
        ),
        Variable(
            "SYNTH_ADDER_TYPE",
            Literal["YOSYS", "FA", "RCA", "CSA"],
            "Adder type to which the $add and $sub operators are mapped to.  Possible values are `YOSYS/FA/RCA/CSA`; where `YOSYS` refers to using Yosys internal adder definition, `FA` refers to full-adder structure, `RCA` refers to ripple carry adder structure, and `CSA` refers to carry select adder.",
            default="YOSYS",
        ),
        Variable(
            "SYNTH_EXTRA_MAPPING_FILE",
            Path | None,
            "Points to an extra techmap file for yosys that runs right after yosys `synth` before generic techmap.",
        ),
        Variable(
            "SYNTH_ELABORATE_ONLY",
            bool,
            '"Elaborate" the design only without attempting any logic mapping. Useful when dealing with structural Verilog netlists.',
            default=False,
        ),
        Variable(
            "SYNTH_MUL_BOOTH",
            bool,
            "Runs the booth pass as part of synthesis: See https://yosyshq.readthedocs.io/projects/yosys/en/latest/cmd/booth.html",
            default=True,
        ),
        Variable(
            "SYNTH_TIE_UNDEFINED",
            Literal["high", "low"] | None,
            "Whether to tie undefined values low or high. Explicitly provide null if you wish to simply leave them undriven.",
            default="low",
        ),
        Variable(
            "SYNTH_WRITE_NOATTR",
            bool,
            "If true, Verilog-2001 attributes are omitted from output netlists. Some utilities do not support attributes.",
            default=True,
        ),
        Variable(
            "SYNTH_NORMALIZE_SINGLE_BIT_VECTORS",
            bool,
            "If true, vectors with the shape [0:0] are converted to normal wires in the netlist. If disabled, even one-width pins will be suffixed [0] in the layout when imported by most PnR tools.",
            default=True,
        ),
        Variable(
            "SYNTH_ARITH_TREE",
            bool,
            "Runs the arith_tree pass as part of synthesis: See https://yosyshq.readthedocs.io/projects/yosys/en/latest/cmd/index_passes_techmap.html#cmd-arith_tree",
            default=True,
        ),
        # Variable(
        #     "SYNTH_SDC_FILE",
        #     Path | None,
        #     "Specifies the SDC file read during all Synthesis steps",
        # ),
    ]

    def get_script_path(self) -> str:
        return os.path.join(get_script_dir(), "pyosys", "synthesize.py")

    def get_command(self, state_in: State) -> list[str]:
        out_file = os.path.join(
            self.step_dir,
            f"{self.config['DESIGN_NAME']}.{DesignFormat.NETLIST.extension}",
        )
        return super().get_command(state_in) + ["--output", out_file]

    def run(self, state_in: State, **kwargs) -> tuple[ViewsUpdate, MetricsUpdate]:
        out_file = os.path.join(
            self.step_dir,
            f"{self.config['DESIGN_NAME']}.{DesignFormat.NETLIST.extension}",
        )

        view_updates, metric_updates = super().run(state_in, **kwargs)

        stats_file = os.path.join(self.step_dir, "reports", "stat.json")
        stats: dict = json_loadp(stats_file)  # type: ignore

        metric_updates["design__instance__count"] = stats["design"]["num_cells"]
        if chip_area := stats["design"].get("area"):  # needs nonzero area
            metric_updates["design__instance__area"] = chip_area

        cells = stats["design"]["num_cells_by_type"]
        safe = ["$assert"]
        unmapped_cells = [
            v for (k, v) in cells.items() if k not in safe and k.startswith("$")
        ]
        metric_updates["design__instance_unmapped__count"] = sum(unmapped_cells)

        check_report_files = [
            os.path.join(self.step_dir, "reports", "pre_synth_chk.rpt"),
            os.path.join(self.step_dir, "reports", "chk.rpt"),
        ]
        metric_updates["synthesis__check_error__count"] = 0
        for check_error_count_file in check_report_files:
            try:
                with open(check_error_count_file, encoding="utf8") as f:
                    metric_updates["synthesis__check_error__count"] += (
                        _parse_yosys_check(
                            f,
                            self.config["TRISTATE_CELLS"],
                            self.config["SYNTH_CHECKS_ALLOW_TRISTATE"],
                            self.config["SYNTH_ELABORATE_ONLY"],
                        )
                    )
            except FileNotFoundError:
                pass

        view_updates[DesignFormat.NETLIST] = Path(out_file)

        return view_updates, metric_updates


@Step.factory.register()
class Synthesis(SynthesisCommon):
    """
    Performs synthesis and technology mapping on Verilog RTL files
    using Yosys and ABC, emitting a netlist.

    Some metrics will also be extracted and updated, namely:

    * ``design__instance__count``
    * ``design__instance_unmapped__count``
    * ``design__instance__area``

    Note that Yosys steps do not currently support gzipped standard cell dotlib
    files. They are however supported for macros:

    https://github.com/YosysHQ/yosys/issues/4830
    """

    id = "Yosys.Synthesis"
    name = "Synthesis"

    config_vars = SynthesisCommon.config_vars + verilog_rtl_cfg_vars


@Step.factory.register()
class Resynthesis(SynthesisCommon):
    """
    Like ``Synthesis``, but operates on the input netlist instead of RTL files.
    Useful to process/elaborate on netlists generated by tools other than Yosys.

    Some metrics will also be extracted and updated, namely:

    * ``design__instance__count``
    * ``design__instance_unmapped__count``
    * ``design__instance__area``

    Note that Yosys steps do not currently support gzipped standard cell dotlib
    files. They are however supported for macros:

    https://github.com/YosysHQ/yosys/issues/4830
    """

    id = "Yosys.Resynthesis"
    name = "Resynthesis"

    config_vars = SynthesisCommon.config_vars

    inputs = [DesignFormat.NETLIST]

    def get_command(self, state_in):
        return super().get_command(state_in) + [state_in[DesignFormat.NETLIST]]


@Step.factory.register()
class VHDLSynthesis(SynthesisCommon):
    """
    Performs synthesis and technology mapping on VHDL files
    using Yosys, GHDL and ABC, emitting a netlist.

    Some metrics will also be extracted and updated, namely:

    * ``design__instance__count``
    * ``design__instance_unmapped__count``
    * ``design__instance__area``

    Note that Yosys steps do not currently support gzipped standard cell dotlib
    files. They are however supported for macros:

    https://github.com/YosysHQ/yosys/issues/4830
    """

    id = "Yosys.VHDLSynthesis"
    name = "Synthesis (VHDL)"

    config_vars = SynthesisCommon.config_vars + [
        Variable(
            "VHDL_FILES",
            list[Path],
            "The paths of the design's VHDL files.",
        ),
        Variable(
            "GHDL_ARGUMENTS",
            list[str] | None,
            "Pass arguments to the ghdl frontend.",
        ),
    ]
