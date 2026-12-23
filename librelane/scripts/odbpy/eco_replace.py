# Copyright 2026 LibreLane Contributors
# SPDX-License-Identifier: Apache-2.0
import re
import sys

from reader import OdbReader, click, click_odb, odb


@click.command()
@click_odb
def cli(reader: OdbReader):
    with reader.eco_manager() as manager:
        eco_replacements = reader.config["ECO_CELL_REPLACEMENTS"] or []
        for target_info in eco_replacements:
            target_instance_rx_raw = target_info["target_instance_rx"]
            target_instance_rx = re.compile(target_instance_rx_raw)
            replacement_type_name: str = target_info["replacement_type"]
            target_type: str | None = target_info["target_type"]
            strict: bool = target_info["strict"]

            replacement_type: odb.dbMaster | None = reader.db.findMaster(
                replacement_type_name
            )
            if replacement_type is None:
                print(
                    f"[ERROR] No cell type '{replacement_type_name}' found.",
                    file=sys.stderr,
                )
                sys.exit(1)

            matched = False
            for inst in reader.block.getInsts():
                inst: odb.dbInst
                inst_name: str = inst.getName()
                inst_type: str = inst.getMaster().getName()
                if target_instance_rx.match(inst_name) is None:
                    continue
                if target_type is not None and inst_type != target_type:
                    continue
                matched = True
                print(
                    f"[INFO] Matched '{inst_name}' to replace with '{replacement_type_name}'…",
                    file=sys.stderr,
                )
                if inst_type == replacement_type:
                    print(
                        f"[INFO] Instance '{inst_name}' is already of type '{replacement_type_name}'. Skipping…",
                        file=sys.stderr,
                    )
                    continue

                manager.unlock_instance(inst)
                if not inst.swapMaster(replacement_type):
                    print(
                        f"[ERROR] OpenROAD failed to replace cell type for '{replacement_type_name}'.",
                        file=sys.stderr,
                    )
                    sys.exit(1)

                for iterm in inst.getITerms():
                    iterm: odb.dbITerm
                    if net := iterm.getNet():
                        manager.add_dirty_net(net)
            if not matched:
                if strict:
                    print(
                        f"[ERROR] Regex '{target_instance_rx_raw}' did not match any instances.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                else:
                    print(
                        f"[WARNING] Regex '{target_instance_rx_raw}' did not match any instances.",
                        file=sys.stderr,
                    )


if __name__ == "__main__":
    cli()
