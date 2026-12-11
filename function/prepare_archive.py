"""Prepare the Function archive for Terraform's external data source."""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


def valid_archive(path: Path, expected_sha256: str) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False

    digest = hashlib.sha256()
    with path.open("rb") as archive:
        while True:
            chunk = archive.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    if digest.hexdigest() != expected_sha256:
        return False

    try:
        with zipfile.ZipFile(path) as archive:
            return archive.testzip() is None
    except (OSError, zipfile.BadZipFile):
        return False


def fetch_archive(url: str, zip_path: Path) -> None:
    # urlopen's timeout applies to socket operations, so check total time too.
    deadline = time.monotonic() + 300
    with urlopen(url, timeout=15) as response, zip_path.open("wb") as archive:
        while True:
            chunk = response.read(1024 * 1024)
            if time.monotonic() > deadline:
                raise TimeoutError("Function archive download exceeded 300 seconds.")
            if not chunk:
                break
            archive.write(chunk)


def download_archive(query: dict, zip_path: Path) -> None:
    if not query["archive_par_url"]:
        raise ValueError("function_archive_par_url must be set when download_function_archive is true.")
    expected_sha256 = query["archive_sha256"].lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("function_archive_sha256 must be a 64-character hex SHA-256 digest.")

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    archive_object = query["archive_object"].lstrip("/")
    for base_url in (query["archive_par_url"], query["archive_par2_url"]):
        if not base_url:
            continue
        url = f"{base_url.rstrip('/')}/{archive_object}"
        for attempt in range(4):
            if zip_path.exists():
                zip_path.unlink()
            try:
                fetch_archive(url, zip_path)
            except HTTPError as error:
                if error.code not in (408, 429) and error.code < 500:
                    break
            except (OSError, URLError, HTTPException):
                pass
            else:
                if valid_archive(zip_path, expected_sha256):
                    return
                break
            if attempt < 3:
                time.sleep(2**attempt)
        print("Function archive download or validation failed for a configured PAR.", file=sys.stderr)

    if zip_path.exists():
        zip_path.unlink()
    raise RuntimeError("No configured PAR provided a valid function archive.")


def main() -> None:
    query = json.load(sys.stdin)
    zip_path = Path(query["zip_path"])
    if query["download_function_archive"] == "true":
        download_archive(query, zip_path)
    else:
        env = os.environ.copy()
        env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
        env["FUNCTION_PYTHON_VERSION"] = "3.12"
        env["FUNCTION_PYTHON_ABI"] = "cp312"
        subprocess.run(
            [
                "/bin/bash",
                str(Path(__file__).with_name("build-function-archive.sh")),
                query["function_src"],
                str(zip_path),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=sys.stderr,
            env=env,
        )
    print(json.dumps({"path": str(zip_path)}))


if __name__ == "__main__":
    main()
