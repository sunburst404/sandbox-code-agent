"""Read-only MCP example. Only direct UTF-8 text files under the configured directory."""
import os
import stat
import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP

server = FastMCP("knowledge")
ROOT = Path(sys.argv[1]).resolve(strict=True) if __name__ == "__main__" else None
LIMIT = 16384


def valid(name: str) -> bool:
    return Path(name).name == name and Path(name).suffix.lower() in {".md", ".txt", ".csv", ".json"}


@server.tool()
def list_documents() -> list[str]:
    """List available knowledge-base document names."""
    return sorted(p.name for p in ROOT.iterdir() if valid(p.name) and not p.is_symlink() and p.is_file())


@server.tool()
def read_document(name: str) -> str:
    """Read one listed text document (up to 16 KiB)."""
    if not valid(name):
        raise ValueError("Invalid document name")
    with open(ROOT / name, "rb", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("Not a regular file")
        data = f.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Document too large")
    return data.decode("utf-8")


if __name__ == "__main__":
    server.run(transport="stdio")
