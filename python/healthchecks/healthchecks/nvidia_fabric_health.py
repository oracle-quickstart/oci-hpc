#!/usr/bin/env python3

import argparse
import subprocess
import sys

from .shared_logging import logger

SMI_TIMEOUT_SEC = 10

NVIDIA_FABRIC_SHAPE_PREFIXES = (
    "BM.GPU.GB",
    "BM.GPU.H100",
    "BM.GPU.H200",
    "BM.GPU.B200",
    "BM.GPU.B300",
)


def is_nvidia_fabric_shape(shape):
    return shape.startswith(NVIDIA_FABRIC_SHAPE_PREFIXES) 


def check_nvidia_fabric(shape):
    if not is_nvidia_fabric_shape(shape):
        logger.debug("NVIDIA Fabric Check: Skipped for shape " + shape)
        return []

    try:
        result = subprocess.run(
            ["nvidia-smi", "-q", "-i", "0"],
            capture_output=True,
            check=False,
            text=True,
            timeout=SMI_TIMEOUT_SEC,
        )
    except FileNotFoundError:
        return ["nvidia-smi command not found"]
    except subprocess.TimeoutExpired:
        return [f"nvidia-smi -q -i 0 timed out after {SMI_TIMEOUT_SEC}s"]

    if result.returncode != 0:
        error_text = result.stderr.strip() or result.stdout.strip() or f"return code {result.returncode}"
        return ["failed to query NVIDIA fabric state: " + error_text]

    fabric_state = None
    fabric_status = None
    in_fabric_section = False

    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped == "Fabric":
            in_fabric_section = True
            continue
        if in_fabric_section and line.startswith("    ") and not line.startswith("        "):
            break
        if not in_fabric_section:
            continue
        if stripped.startswith("State"):
            fabric_state = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("Status"):
            fabric_status = stripped.split(":", 1)[1].strip()

    issues = []
    if fabric_state != "Completed":
        issues.append(f"Fabric State is {fabric_state or 'Unknown'}; expected Completed")
    if fabric_status != "Success":
        issues.append(f"Fabric Status is {fabric_status or 'Unknown'}; expected Success")

    if issues:
        logger.debug("NVIDIA Fabric Check: Failed: " + "; ".join(issues))
    else:
        logger.debug("NVIDIA Fabric Check: Passed")
    return issues


def main():
    parser = argparse.ArgumentParser(description="Check NVIDIA fabric manager health")
    parser.add_argument("--shape", required=True, help="OCI shape name")
    parser.add_argument("-l", "--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"], default="INFO")
    args = parser.parse_args()

    logger.setLevel(args.log_level)
    issues = check_nvidia_fabric(args.shape)
    for issue in issues:
        logger.error("NVIDIA fabric issues: " + issue)
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
