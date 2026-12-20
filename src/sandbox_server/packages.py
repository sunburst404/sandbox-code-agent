"""A scoped PyPI Simple proxy. pip in the container selects compatible wheels."""
import hashlib
import html
import json
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from .capabilities import CapabilityError, read_http, remaining


class PackageProvider:
    def __init__(self, config, sandbox):
        self.cache = config.cache_dir.expanduser()
        self.budget = config.max_download_bytes
        self.sandbox = sandbox
        self.files = {}
        self.deadline = 0

    def execute(self, tool, args, deadline):
        names = args.get("packages")
        if (set(args) != {"packages"} or not isinstance(names, list) or not names
                or not all(isinstance(n, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*(==[a-zA-Z0-9.+!_-]+)?", n)
                           for n in names)):
            raise CapabilityError("INVALID_ARGUMENTS")
        try:
            for n in names:
                Requirement(n)
        except ValueError:
            raise CapabilityError("INVALID_ARGUMENTS") from None
        self.sandbox.check_space(0)
        self.deadline = deadline
        self.files.clear()
        return {"packages": names, "timeout": remaining(deadline),
                "workspace_bytes": self.sandbox.config.resources.workspace_bytes}

    def serve(self, path):
        remaining(self.deadline)
        match = re.fullmatch(r"/packages/simple/([a-zA-Z0-9][a-zA-Z0-9_.-]*)/", path)
        with httpx.Client() as client:
            if match:
                name = canonicalize_name(match[1])
                raw = read_http(client, "GET", f"https://pypi.org/simple/{name}/", self.deadline, 32 * 1024**2,
                                headers={"Accept": "application/vnd.pypi.simple.v1+json"})
                return "text/html; charset=utf-8", self.index(json.loads(raw)["files"])
            if path not in self.files:
                raise CapabilityError("INVALID_SOURCE")
            data = self.download(client, self.files[path], self.deadline)
            self.sandbox.check_space(len(data))
            return "application/octet-stream", data

    def index(self, files):
        links = ["<!DOCTYPE html><html><body>"]
        for item in files:
            name = item["filename"]
            digest = item["hashes"].get("sha256", "")
            if (item.get("yanked") or not re.fullmatch(r"[a-zA-Z0-9_.+!-]+\.whl", name)
                    or not re.fullmatch("[a-f0-9]{64}", digest)):
                continue
            path = f"/packages/files/{digest}/{name}"
            self.files[path] = item
            python = html.escape(item.get("requires-python") or "")
            links.append(f'<a href="{path}#sha256={digest}" data-requires-python="{python}">{name}</a>')
        return ("\n".join(links) + "</body></html>").encode()

    def download(self, client, f, deadline):
        digest = f["hashes"]["sha256"]
        url = urlsplit(f["url"])
        if (url.scheme != "https" or url.netloc != "files.pythonhosted.org" or not url.path.endswith(".whl")
                or not re.fullmatch("[a-f0-9]{64}", digest)):
            raise CapabilityError("INVALID_SOURCE")
        size = f["size"]
        if not 0 < size <= self.budget:
            raise CapabilityError("SIZE_LIMIT")
        self.budget -= size
        path = self.cache / digest
        if path.is_file() and path.stat().st_size == size:
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() == digest:
                return data
        data = read_http(client, "GET", f["url"], deadline, size)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise CapabilityError("INTEGRITY_ERROR")
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.cache, delete=False) as tmp:
            tmp.write(data)
        Path(tmp.name).replace(path)
        return data
