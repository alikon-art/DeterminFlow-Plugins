"""Run interactive Antigravity login against the same account used by DF."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

if not __package__:
    # The login command runs this installed script without Core or PYTHONPATH.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from determinflow_plugin_cli_agents.backend.antigravity_launch import (
    account_directory,
    launch_arguments,
    launch_environment,
)
from determinflow_plugin_cli_agents.backend.process_tree import replace_process


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--cli-path", required=True)
    parser.add_argument("--account-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        account = account_directory(args.account_dir, create=True)
        replace_process(launch_arguments(args.cli_path, account, login=True), launch_environment(account))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Antigravity 登录无法启动：{exc}\n")


if __name__ == "__main__":
    main()
