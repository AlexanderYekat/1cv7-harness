"""Input and checkout evidence for history and suite handoffs."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import subprocess

from .config77 import path_tag
from .report77 import sha256_bytes, sha256_file


def digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return sha256_bytes(data.encode("utf-8"))


def _file(path):
    path = Path(path)
    before = path.stat()
    sha256 = sha256_file(path)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino, before.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ino, after.st_ctime_ns):
        raise ValueError("input changed while being read")
    return sha256


def _files(paths):
    return {role: _file(path) for role, path in paths.items() if path is not None}


def project_digest(project):
    """Include files whose path tags in run.json do not identify their bytes."""
    paths = {role: getattr(project, role) for role in ("path", "template", "source", "form", "metadata")}
    paths.update({f"global/{index}": path for index, path in enumerate(project.globals)})
    if project.configuration is not None:
        from .md77 import _files as module_files
        if not project.configuration.is_dir():
            raise ValueError("configuration modules directory is missing")
        paths.update({f"configuration/{name}": project.configuration / name
                      for name in module_files(project.configuration)})
    if project.visual is not None:
        from .visual77 import baseline_paths
        for index, check in enumerate(project.visual.checks):
            image, record = baseline_paths(project.visual, check)
            paths.update({f"baseline/{index}/image": image, f"baseline/{index}/record": record})
    profile = project.public()
    for key in ("profile", "template", "source", "form", "metadata"):
        del profile[key]
    if profile["configuration"] is not None:
        del profile["configuration"]["modules"]
    del profile["analysis"]["globals"]
    for key in ("fixture_files", "json_files"):
        for entry in profile.get(key, []):
            entry.pop("source", None)
    return digest({"profile": profile, "files": _files(paths)})


def stand_digest(stand):
    """Fingerprint the local stand and DBF data at run start."""
    paths = {role: getattr(stand, role) for role in
             ("path", "exe", "cdb", "helper", "identity", "scenario", "import_protocol")}
    # Static/build checks can consult the stand metadata with any backend.
    metadata = stand.base / "1Cv7.MD"
    if metadata.is_file():
        paths["base/metadata"] = metadata
        # The copy uses the stand's files. The event log and locks are products
        # of previous runs, so neither should change a benchmark's input key.
        transient = {".lck", ".lock", ".mlg"}
        ignored = {"syslog", *(name.casefold() for name in stand.copy_exclude)}
        for folder, dirs, files in os.walk(stand.base, onerror=_walk_error):
            if Path(folder) == stand.base:
                dirs[:] = [name for name in dirs if name.casefold() not in ignored]
            for name in files:
                path = Path(folder) / name
                if (path.suffix.casefold() not in transient and path != metadata
                        and (path.parent != stand.base or name.casefold() not in ignored)):
                    paths[f"base/{path.relative_to(stand.base).as_posix()}"] = path
    if stand.backend == "native":
        has_tables = any(p.suffix.casefold() == ".dbf" and p.parent == stand.base for p in paths.values() if p)
        if not has_tables or not metadata.is_file():
            raise ValueError("the native stand has no verifiable local DBF data and metadata")
        paths["launcher"] = stand.extra.get("launcher")
        runtime = stand.extra.get("runtime")
        if runtime is not None:
            from .native_runtime77 import inspect_runtime
            runtime = inspect_runtime(runtime)["manifest_sha256"]
    else:
        runtime = None
    return digest({"profile": stand.public(), "host": host_id(), "runtime": runtime, "files": _files(paths)})


def _walk_error(error):
    raise error


def record(project, stand, wait_for_copy):
    result = {"schema_version": 1, "stand": stand.public(), "host_sha256": host_id(),
              "wait_for_copy": wait_for_copy, "project_sha256": None, "stand_sha256": None,
              "unavailable": {}}
    for key, value, fingerprint in (("project_sha256", project, project_digest),
                                    ("stand_sha256", stand, stand_digest)):
        try:
            result[key] = fingerprint(value)
        except (OSError, ValueError, RuntimeError) as error:
            result["unavailable"][key] = type(error).__name__
    return result


def confirm_project(comparison, project):
    recorded = comparison["project_sha256"]
    if recorded is None:
        return
    try:
        from .config77 import refresh_project_files
        current = project_digest(refresh_project_files(project))
    except (OSError, ValueError, RuntimeError):
        current = None
    if recorded != current:
        comparison["project_sha256"] = None
        comparison["unavailable"]["project_sha256"] = "input changed or became unreadable during the run"


def host_id():
    return sha256_bytes(socket.gethostname().casefold().encode("utf-8"))


def copy_path_tag(path):
    tag = path_tag(os.path.normcase(path))
    return {**tag, "name": Path(path).name}


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=True, timeout=20, env={
                              **os.environ, "GIT_OPTIONAL_LOCKS": "0",
                          }).stdout


def revision(path, *, suite=None, stand=None, root=None):
    """Record HEAD and worktree status, keeping profile paths relative to the repository."""
    root = root if root is not None else git_root(path)
    if root is None:
        return None
    try:
        rows = _git(root, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=normal").split(b"\0")
        prefix = b"# branch.oid "
        commit = next((line[len(prefix):].decode("ascii") for line in rows if line.startswith(prefix)), None)
        if commit is None or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
            return None
        dirty = any(row and not row.startswith(b"# ") for row in rows)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None

    def relative(value):
        if value is not None:
            value = Path(value).resolve()
            if value.is_relative_to(root):
                return value.relative_to(root).as_posix()
        return None

    return {"commit": commit, "dirty": dirty, "suite": relative(suite), "stand": relative(stand)}


def git_root(path):
    try:
        return Path(_git(path, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None
