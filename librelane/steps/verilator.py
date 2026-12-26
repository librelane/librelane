# Copyright 2025 LibreLane Contributors
#
# Adapted from OpenLane
#
# Copyright 2023 Efabless Corporation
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
import os
import re

from ..common import Path
from ..config import Variable
from ..state import DesignFormat, State
from .step import MetricsUpdate, Step, StepException, ViewsUpdate


@Step.factory.register()
class Lint(Step):
    """
    Lints inputs RTL Verilog files.

    The linting is done with the defines for power and ground inputs on, as more
    macros are available with powered netlists than unpowered netlists.
    """

    id = "Verilator.Lint"
    name = "Verilator Lint"
    long_name = "Verilator Lint"
    inputs = []  # The input RTL is part of the configuration
    outputs = []

    config_vars = [
        Variable(
            "VERILOG_FILES",
            list[Path],
            "The paths of the design's Verilog files.",
        ),
        Variable(
            "VERILOG_INCLUDE_DIRS",
            list[Path] | None,
            "Specifies the Verilog `include` directories.",
        ),
        Variable(
            "VERILOG_POWER_DEFINE",
            str | None,
            "Specifies the name of the define used to guard power and ground connections in the input RTL.",
            deprecated_names=["SYNTH_USE_PG_PINS_DEFINES", "SYNTH_POWER_DEFINE"],
            default="USE_POWER_PINS",
        ),
        Variable(
            "LINTER_INCLUDE_PDK_MODELS",
            bool,
            "Include original standard-cell Verilog models instead of generated blackboxes. Pad-cell models remain blackboxed",
            default=False,
        ),
        Variable(
            "LINTER_RELATIVE_INCLUDES",
            bool,
            "When a file references an include file, resolve the filename relative to the path of the referencing file, instead of relative to the current directory.",
            default=True,
            deprecated_names=["VERILATOR_RELATIVE_INCLUDES"],
        ),
        Variable(
            "LINTER_ERROR_ON_LATCH",
            bool,
            "When a latch is inferred by an `always` block that is not explicitly marked as `always_latch`, report this as a linter error.",
            default=True,
        ),
        Variable(
            "LINTER_ERROR_ON_MULTIDRIVEN",
            bool,
            "When a net has multiple drivers, report this as a linter error.",
            default=True,
        ),
        Variable(
            "VERILOG_DEFINES",
            list[str] | None,
            "Preprocessor defines for input Verilog files",
            deprecated_names=["SYNTH_DEFINES"],
        ),
        Variable(
            "LINTER_DEFINES",
            list[str] | None,
            "Linter-specific preprocessor definitions; overrides VERILOG_DEFINES for the lint step if exists",
        ),
        Variable(
            "LINTER_DISABLE_WARNINGS",
            list[str] | None,
            "Warning codes that are passed to the linter to be disabled.",
            default=["DECLFILENAME", "EOFNEWLINE"],
        ),
        Variable(
            "LINTER_DISABLE_WARNINGS_BLACKBOX",
            list[str] | None,
            "Warning codes that are passed to the linter to be disabled for all blackbox modules.",
            default=["UNDRIVEN", "UNUSEDSIGNAL", "TIMESCALEMOD"],
        ),
        Variable(
            "LINTER_VLTS",
            list[Path] | None,
            "List of paths to Verilator Configuration format files (`.vlt`) that are passed to the linter.",
            deprecated_names=[("LINTER_VLT", lambda x: [x])],
        ),
    ]

    def run(self, state_in: State, **kwargs) -> tuple[ViewsUpdate, MetricsUpdate]:
        kwargs, env = self.extract_env(kwargs)
        views_updates: ViewsUpdate = {}
        metrics_updates: MetricsUpdate = {}
        extra_args = []

        blackboxes = []

        model_list: list[str] = []
        full_pdk_models: list[str] = []
        model_set: set[str] = set()

        if cell_verilog_models := self.config["CELL_VERILOG_MODELS"]:
            if self.config["LINTER_INCLUDE_PDK_MODELS"]:
                full_pdk_models.extend(str(path) for path in cell_verilog_models)
            else:
                blackboxes.append(
                    self.toolbox.create_blackbox_model(
                        frozenset(cell_verilog_models),
                        frozenset(["USE_POWER_PINS"]),
                    )
                )

        if pad_verilog_models := self.config["PAD_VERILOG_MODELS"]:
            blackboxes.append(
                self.toolbox.create_blackbox_model(
                    frozenset(pad_verilog_models),
                    frozenset(["USE_POWER_PINS"]),
                )
            )

        macro_views = self.toolbox.get_macro_views_by_priority(
            self.config,
            [
                DesignFormat.VERILOG_HEADER,
                DesignFormat.POWERED_NETLIST,
                DesignFormat.NETLIST,
            ],
        )
        for view, format in macro_views:
            if format == DesignFormat.VERILOG_HEADER:
                blackboxes.append(str(view))
            else:
                str_view = str(view)
                if str_view not in model_set:
                    model_set.add(str_view)
                    model_list.append(str_view)

        if extra_verilog_models := self.config["EXTRA_VERILOG_MODELS"]:
            for model in extra_verilog_models:
                str_model = str(model)
                if str_model not in model_set:
                    model_set.add(str_model)
                    model_list.append(str_model)
        defines = [
            *(
                self.config.get("LINTER_DEFINES")
                or self.config.get("VERILOG_DEFINES")
                or ()
            ),
            f"PDK_{self.config['PDK'].replace('-', '_')}",
            f"SCL_{self.config['STD_CELL_LIBRARY']}",
            "__librelane__",
            "__pnr__",
            *(
                [f"PAD_{self.config['PAD_CELL_LIBRARY']}"]
                * ("PAD_CELL_LIBRARY" in self.config)
            ),
            *(
                [self.config["VERILOG_POWER_DEFINE"]]
                * ("VERILOG_POWER_DEFINE" in self.config)
            ),
        ]

        if model_list:
            bb_path = self.toolbox.create_blackbox_model(
                tuple(model_list),
                frozenset(defines),
            )
            blackboxes.append(bb_path)

        vlt_file = os.path.join(self.step_dir, "_deps.vlt")
        with open(vlt_file, "w") as f:
            f.write("`verilator_config\n")
            if disable_warnings := self.config["LINTER_DISABLE_WARNINGS"]:
                f.writelines(f"lint_off -rule {warn}\n" for warn in disable_warnings)

            for blackbox in blackboxes:
                if disable_warnings_bb := self.config[
                    "LINTER_DISABLE_WARNINGS_BLACKBOX"
                ]:
                    f.writelines(
                        f'lint_off -rule {warn} -file "{blackbox}"\n'
                        for warn in disable_warnings_bb
                    )

        extra_args.append("--Wno-fatal")

        if self.config["LINTER_RELATIVE_INCLUDES"]:
            extra_args.append("--relative-includes")

        if self.config["LINTER_ERROR_ON_LATCH"]:
            extra_args.append("--Werror-LATCH")

        # It's more user-friendly to catch multiple-driver conflicts here in Verilator (if possible) than later in Yosys.
        if self.config["LINTER_ERROR_ON_MULTIDRIVEN"]:
            extra_args.append("--Werror-MULTIDRIVEN")

        if include_dirs := self.config["VERILOG_INCLUDE_DIRS"]:
            extra_args.extend([f"-I{dir}" for dir in include_dirs])

        for define in defines:
            extra_args.append(f"+define+{define}")

        if linter_vlts := self.config["LINTER_VLTS"]:
            extra_args.extend(linter_vlts)

        result = self.run_subprocess(
            [
                "verilator",
                "--lint-only",
                "--waiver-output",
                os.path.join(self.step_dir, "_waivers_output.vlt"),
                "--Wall",
                "--top-module",
                self.config["DESIGN_NAME"],
                vlt_file,
            ]
            + extra_args
            + full_pdk_models
            + blackboxes
            + self.config["VERILOG_FILES"],
            env=env,
            check=False,
        )

        warnings_count = 0
        errors_count = 0
        latch_count = 0
        timing_constructs = 0

        exiting_rx = re.compile(r"^\s*%Error: Exiting due to (\d+) error\(s\)")
        with open(self.get_log_path(), encoding="utf8") as f:
            for line in f:
                line = line.strip()
                if r"%Warning-" in line:
                    warnings_count += 1
                if r"%Error-LATCH" in line or r"%Warning-LATCH" in line:
                    latch_count += 1
                if r"%Error-NEEDTIMINGOPT" in line:
                    timing_constructs += 1
                if match := exiting_rx.search(line):
                    errors_count = int(match[1])

            if result["returncode"] != 0 and errors_count == 0:
                raise StepException(
                    f"Verilator exited unexpectedly with return code {result['returncode']}"
                )

        metrics_updates.update({"design__lint_error__count": errors_count})
        metrics_updates.update(
            {"design__lint_timing_construct__count": timing_constructs}
        )
        metrics_updates.update({"design__lint_warning__count": warnings_count})
        metrics_updates.update({"design__inferred_latch__count": latch_count})
        return views_updates, metrics_updates

    def layout_preview(self) -> str | None:
        return None
