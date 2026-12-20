"""Fingerprint ordinary output files before the first model call."""
import hashlib
import json
import sys
from pathlib import Path

from sandbox_common.contract import OUTPUT_DIR


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(directory, max_size):
    if directory.is_symlink():
        raise ValueError("Output directory cannot be a symlink")
    if not directory.exists():
        return {}
    versions = {}
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file() or path.stat().st_size > max_size:
            continue
        if len(versions) >= 256:
            raise ValueError("Too many output files to snapshot")
        versions[path.name] = digest(path)
    return versions


if __name__ == "__main__":
    print(json.dumps(snapshot(Path(OUTPUT_DIR), int(sys.argv[1]))))
