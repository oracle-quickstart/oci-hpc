"""Dispatch healthcheck commands to package modules."""

import runpy
import sys
from pathlib import Path


def main():
    script_path = Path(sys.argv[0])
    module_name = script_path.with_suffix("").name
    if module_name is None:
        raise SystemExit(f"Unsupported healthcheck executable: {script_path.name}")
    runpy.run_module(f"healthchecks.{module_name}", run_name="__main__", alter_sys=True)
