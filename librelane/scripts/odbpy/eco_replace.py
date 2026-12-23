# Copyright 2026 LibreLane Contributors
# SPDX-License-Identifier: Apache-2.0
import sys

from reader import OdbReader, click, click_odb, odb


@click.command()
@click_odb
def cli(reader: OdbReader):
    with reader.eco_manager() as manager:
        eco_replacements = reader.config["ECO_CELL_REPLACEMENTS"] or []
        for target_info in eco_replacements:
            target_name: str = target_info["target_name"]
            target_type_name: str = target_info["replacement_type"]

            target_type: odb.dbMaster | None = reader.db.findMaster(target_type_name)
            if target_type is None:
                print(
                    f"[ERROR] No cell type '{target_type_name}' found.",
                    file=sys.stderr,
                )
                sys.exit(1)

            target: odb.dbInst | None = reader.block.findInst(target_name)
            if target is None:
                print(
                    f"[ERROR] Instance '{target_name}' not found.",
                    file=sys.stderr,
                )
                sys.exit(1)

            if target.getMaster().getName() == target_type_name:
                print(
                    f"[INFO] Instance '{target_name}' is already of type '{target_type_name}'. Skipping…",
                    file=sys.stderr,
                )
                continue

            print(
                f"[INFO] Replacing type of instance '{target_name}' with '{target_type_name}'…",
                file=sys.stderr,
            )
            manager.unlock_instance(target)
            if not target.swapMaster(target_type):
                print(
                    f"[ERROR] OpenROAD failed to replace cell type for '{target_type_name}'.",
                    file=sys.stderr,
                )
                sys.exit(1)

            for iterm in target.getITerms():
                iterm: odb.dbITerm
                if net := iterm.getNet():
                    manager.add_dirty_net(net)


if __name__ == "__main__":
    cli()
