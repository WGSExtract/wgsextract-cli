"""Use a trusted app source checkout's plan and lifecycle expectations only."""

from __future__ import annotations

import argparse
import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path

from scripts.installlab import oracle as main_oracle
from scripts.installlab.gui_oracle import PLAN, GuiOracle

plan_path = PLAN
oracle_type = GuiOracle


def parse_arguments(parser: argparse.ArgumentParser) -> argparse.Namespace:
    parser.add_argument(
        "--app-contract",
        type=Path,
        help="Trusted release source checkout supplying app plan/step expectations "
        "and where the app installs; scientific and other state checks remain those "
        "of this tree. Never use guest evidence.",
    )
    args = parser.parse_args()
    global plan_path, oracle_type
    plan_path, oracle_type = (
        load_contract(args.app_contract) if args.app_contract else (PLAN, GuiOracle)
    )
    return args


def load_contract(source: Path) -> tuple[Path, type[GuiOracle]]:
    """Keep today's scientific/state checks while matching released app steps.

    The caller must supply a trusted checkout, never collected guest evidence.
    Install Lab checks out the same immutable release revision as the installer.
    """
    scripts = source.resolve() / "scripts" / "installlab"
    plan = scripts / "gui" / "wgsextract-plan.json"
    oracle = scripts / "gui_oracle.py"
    if not plan.is_file() or not oracle.is_file():
        raise ValueError(f"App contract checkout lacks its plan/oracle: {scripts}")
    spec = importlib.util.spec_from_file_location("installlab_app_contract", oracle)
    if spec is None or spec.loader is None:
        raise ValueError(f"Cannot load app contract: {oracle}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    # Released contracts before the package migration import the host oracle by
    # its old top-level name. Keep that alias local to contract loading.
    previous_oracle = sys.modules.get("oracle")
    sys.modules["oracle"] = main_oracle
    try:
        spec.loader.exec_module(module)
    finally:
        if previous_oracle is None:
            del sys.modules["oracle"]
        else:
            sys.modules["oracle"] = previous_oracle
    if module.PLAN.resolve() != plan:
        raise ValueError("App contract oracle must use its checkout's plan")

    def release_check(self: GuiOracle, check: Callable[[GuiOracle], None]) -> None:
        tree_platform = self.app
        try:
            self.app = module.app_platform(self.result_file("lab-run.json"))
            check(self)
        finally:
            self.app = tree_platform

    def check_steps(self: GuiOracle) -> None:
        release_check(self, module.GuiOracle.check_steps)

    def check_app_reports(self: GuiOracle) -> None:
        release_check(self, module.GuiOracle.check_app_reports)

    # The files that show the app installed are the release's: v0.14 installed
    # for the current user in AppData/Local/WGSExtract, later releases in
    # AppData/Local/Programs/WGSExtract. The check itself stays this tree's.
    def check_app_installed(self: GuiOracle) -> None:
        release_check(self, GuiOracle.check_app_installed)

    # Only lifecycle/plan expectations follow the tag. In particular, never
    # replace check_outputs or the inherited biological accuracy checks.
    contract_oracle = type(
        "AppContractOracle",
        (GuiOracle,),
        {
            "check_steps": check_steps,
            "check_app_reports": check_app_reports,
            "check_app_installed": check_app_installed,
        },
    )
    return plan, contract_oracle
