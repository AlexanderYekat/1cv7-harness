"""Resume a run by its public identifier, using only the permitted project's files."""

import codecs
from datetime import date
from encodings import normalize_encoding
from encodings.aliases import aliases as codec_aliases
import hashlib
from itertools import chain, zip_longest
import json
import math
import os
from pathlib import PurePath
import re
import stat
import zlib

from . import __version__, artifacts, config77, form77, history_inputs77, md77, project_status77 as project, structured77
from .basecopy77 import LOG, LOG_ENTRIES
from .deadlines77 import Deadlines, PHASES
from .history77 import VERDICTS, hash_value, mapping, seconds
from .metadata77 import STREAM as METADATA_STREAM
from .native77 import path_refusal
from .project_status77 import ConnectionBlocked, _UnsafePath, _object
from .report77 import BLOCKED, FAILED, PASSED, SKIPPED, exit_code, sha256_bytes
from .run77 import _configuration_digest, _configuration_rows, _visual_digest
from .visual77 import (BASELINE_SCHEMA, ENVIRONMENT_KEYS, PNG_SIGNATURE, VisualCheck, baseline_paths,
                       caret_masks, parse_mask)

# As in project_status77, resolve codecs at startup. The project profile
# accepts arbitrary codec names, which otherwise trigger imports on a read.
SOURCE_CODECS = {"utf_8", "utf_8_sig", "utf_16", "utf_16_be", "utf_16_le",
                 "cp1251", "cp866", "koi8_r", "ascii", "latin_1"}
for _codec in SOURCE_CODECS:
    codecs.lookup(_codec)

if os.name == "nt":
    import _winapi
    import ctypes
    from ctypes import wintypes
    import msvcrt

    # Save the thread's error at the call boundary, before reacquiring the
    # GIL. A later GetLastError() can lose ERROR_NO_MORE_FILES under load.
    _directory_info = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    _directory_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _directory_info.restype = wintypes.BOOL
else:
    import fcntl


REASONS = {
    **project.REASONS,
    "invalid_arguments": "Укажите только один номер запуска без пути.",
    "not_found": "Нет доступного запуска с таким номером.",
    "invalid_report": "Не удалось подтвердить отчёт и его свидетельства.",
}
STAGES = ("inputs", "configuration", "static", "build", "platform_check", "tests", "visual", "report")
PROGRESS = ("copy-waiting", "copy-acquired", "waiting", "starting", *PHASES)
HALF_MS = 0.0005
HALF_US = 0.0000005
MAX_RECORD_BYTES = 64 << 20
# stage4_launcher77.PHASES is part of the launcher wire format. The reader
# cannot import the launcher or any of its platform dependencies.
NATIVE_PHASES = {
    "ownership": "open", "debugger-ready": "open", "open-base": "open",
    "debugger-commands": "open", "observer-binding": "open", "factory-registration": "open",
    "ert-operation": "calculation", "modal-recovery": "calculation", "session": "total",
}
BEFORE_ACTIVATION = ("registration_acquired", "debugger_created", "server_owned",
                     "debugger_commands", "observer_bound", "factory_observed")
OPENING = ("activation_ready", "client_created", "proxy_verified")
FORM_ACTIONS = {"click", "menu", "input", "select", "add_row", "cell", "delete_row", "key", "choose", "close_form"}
CONTROL_CLASSES = {"click": ("BUTTON", "CHECKBOX", "RADIO"), "menu": ("BUTTON",),
                   "input": ("1CEDIT", "BMASKED"), "select": ("COMBOBOX", "LISTBOX"),
                   "inspect_combo": ("COMBOBOX",), "check_combo": ("COMBOBOX",), "check": ()}
FORM_ASSERTIONS = {"value", "check", "row", "rows", "total", "tab", "inspect_combo", "check_combo",
                   "add_row", "delete_row", "cell"}
DIALOG_LOOKALIKES = str.maketrans("abcehkmoptxy", "авсенкмортху")
# Wire names and virtual-key codes from scenario77.KEYS. Reading a report
# must not import the native forms runtime.
FORM_KEYS = {
    name.casefold(): (name, code) for name, code in {
        "Insert": 0x2D, "Delete": 0x2E, "Enter": 0x0D, "Escape": 0x1B, "Tab": 0x09,
        "Up": 0x26, "Down": 0x28, "Left": 0x25, "Right": 0x27, "Home": 0x24, "End": 0x23,
        "PageUp": 0x21, "PageDown": 0x22, **{f"F{n}": 0x6F + n for n in range(2, 10)},
    }.items()
}
# These journal commands are handled directly by the watcher, outside scenario77.judge.
JOURNAL_COMMANDS = {"journal_period", "journal_unpost", "journal_deletion", "journal_children"}
DOCUMENT_STEPS = {"reopen", "create", "created", "find_document", "journal_copy", "journal_basis"}
FORM_STEP_KINDS = FORM_ACTIONS | JOURNAL_COMMANDS | FORM_ASSERTIONS | DOCUMENT_STEPS | {"message", "no_message", "dialog"}
TITLES_ROOT = r"Software\1C\1Cv7\7.7\Titles"
HASHES = ("project_sha256", "stand_sha256", "profile_sha256", "stand_profile_sha256",
          "source_sha256", "template_sha256", "scenario_sha256", "protocol_sha256")
BOOL = {"type": ["boolean", "null"]}
TEXT = {"type": ["string", "null"]}
OUTPUT_SCHEMA = _object({
    "tool": {"const": "run-status"}, "run_id": TEXT,
    "status": {"enum": ["disabled", "blocked", "unknown", "active", "interrupted", "completed"]},
    "code": {"enum": [None, *REASONS]}, "reason": TEXT, "launch_performed": {"const": False},
    "stage": {"enum": [None, *STAGES]}, "phase": {"enum": [None, *PROGRESS]},
    "backend": {"enum": [None, *config77.BACKENDS]},
    "input_version": _object({"harness77_version": TEXT, **{key: TEXT for key in HASHES}}),
    "freshness": {"enum": ["unknown", "stale", "inputs_match"]},
    "result": {"enum": [None, *VERDICTS]}, "exit_code": {"enum": [None, 0, 1, 2]},
    "one_c_started": BOOL, "platform_checked": BOOL, "tests": {"enum": [None, *VERDICTS, SKIPPED]},
    "cancelled": BOOL, "timed_out": BOOL, "timeout_phase": {"enum": [None, *PHASES, "total"]},
    "cleanup": _object({
        "status": {"enum": ["unknown", "verified", "failed", "not_applicable"]},
        "cleanup_verified": BOOL, "others_preserved": BOOL, "forced_cleanup": BOOL,
        "copy_kept": BOOL, "copy_removed": BOOL, "lock_released": BOOL, "source_unchanged": BOOL,
    }),
})


def status_result(code=None):
    result = dict.fromkeys(OUTPUT_SCHEMA["properties"])
    cleanup = dict.fromkeys(OUTPUT_SCHEMA["properties"]["cleanup"]["properties"])
    cleanup["status"] = "unknown"
    result.update(tool="run-status", status="disabled" if code == "disabled" else "blocked" if code else "unknown",
                  code=code, reason=REASONS.get(code), launch_performed=False, freshness="unknown",
                  cleanup=cleanup, input_version=dict.fromkeys(("harness77_version", *HASHES)))
    return result


def _require(condition):
    if not condition:
        raise ConnectionBlocked("invalid_report")


def _valid_id(value):
    if not isinstance(value, str) or not value.strip() or "/" in value or "\\" in value:
        return False
    try:
        project._check_name(value)
        return len(value.encode("utf-16-le")) <= 510 and value.isprintable()
    except (_UnsafePath, UnicodeError):
        return False


def _unique(pairs):
    data = dict(pairs)
    _require(len(data) == len(pairs))
    return data


def _parse(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=lambda _: _require(False))


def _same_json(left, right):
    """Compare decoded evidence without Python's True == 1 == 1.0 coercion."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json(a, b) for a, b in zip(left, right))
    return left == right


def _bounded_read(path):
    raw = path.inputs.read(path, limit=MAX_RECORD_BYTES + 1)
    _require(len(raw) <= MAX_RECORD_BYTES)
    return raw


def _json(path, *, expected_sha256=None):
    raw = _bounded_read(path)
    if expected_sha256 is not None and sha256_bytes(raw) != expected_sha256:
        raise ConnectionBlocked("input_changed")
    return _parse(raw)


def _stamp(info):
    return project._file_id(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns


class _Snapshot(project._Inputs):
    """Extend the connection snapshot through report and evidence verification."""

    def __init__(self):
        super().__init__()
        self.stamps = {}
        self.append_only = set()
        self.digests = {}
        self.absent = set()

    def check_stamp(self, name, actual):
        expected = self.stamps.setdefault(name, actual)
        if actual == expected:
            return
        if name in self.append_only and expected[0] == actual[0] and actual[1] > expected[1]:
            return
        raise ConnectionBlocked("input_changed")

    def observe(self, path, info):
        super().observe(path, info)
        self.check_stamp(path.parts, _stamp(info))

    def confirm(self, root):
        if any(path.exists() for path in self.absent):
            raise ConnectionBlocked("input_changed")
        for name in self.stamps:
            parts = name[len(root.parts):]
            try:
                with project._directory(root.root_fd, parts[:-1]) as parent:
                    self.check_stamp(name, _stamp(project._info(parent, parts[-1])))
            except FileNotFoundError:
                raise ConnectionBlocked("input_changed") from None


def _digest(path):
    path = path.resolve(strict=True)
    inputs = path.inputs
    key = inputs.names[path.parts]
    if key not in inputs.digests:
        if key in inputs.content:
            digest = sha256_bytes(inputs.content[key])
        else:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                inputs.observe(path, project._check_entry(os.fstat(stream.fileno())))
        inputs.digests[key] = digest
    return inputs.digests[key]


def _entries(directory):
    """Enumerate names from a pinned directory, never os.walk(path)."""
    parts = directory._relative_parts()
    if os.name != "nt":
        with project._directory(directory.root_fd, parts) as fd:
            yield from os.listdir(fd)
        return
    if not parts:
        raise _UnsafePath
    with project._directory(directory.root_fd, parts[:-1]) as parent:
        # Request FILE_LIST_DIRECTORY only for the verified directory.
        # FILE_FULL_DIR_INFO has a 68-byte header and variable UTF-16 names.
        listing = project._open_fd(parent, parts[-1], read=True)
        try:
            if not stat.S_ISDIR(project._check_entry(os.fstat(listing)).st_mode):
                raise _UnsafePath
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(listing))
            buffer = ctypes.create_string_buffer(65536)
            while _directory_info(handle, 14, buffer, len(buffer)):
                offset = 0
                while True:
                    length = ctypes.c_uint32.from_buffer(buffer, offset + 60).value
                    name = buffer[offset + 68:offset + 68 + length].decode("utf-16-le")
                    if name not in (".", ".."):
                        yield name
                    step = ctypes.c_uint32.from_buffer(buffer, offset).value
                    if not step:
                        break
                    offset += step
            if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise ConnectionBlocked("input_changed")
        finally:
            os.close(listing)


def _modules(folder):
    if not folder._relative_parts():
        raise _UnsafePath  # Never enumerate the project root as a module tree.
    folder.inputs.check_stamp(folder.parts, _stamp(folder.stat()))
    for name in _entries(folder):
        path = folder / name
        if stat.S_ISDIR(path.stat().st_mode):
            yield from _modules(path)
        else:
            yield path
    folder.inputs.check_stamp(folder.parts, _stamp(folder.stat()))


def _project_digest(profile, Input):
    # Match history_inputs77.project_digest, substituting descriptor-relative
    # reads for all files, including directory contents and visual baselines.
    paths = {role: getattr(profile, role) for role in ("path", "template", "source", "form", "metadata")}
    paths.update({f"global/{i}": path for i, path in enumerate(profile.globals)})
    if profile.configuration is not None:
        folder = Input(profile.configuration).resolve(strict=True)
        for path in _modules(folder):
            paths["configuration/" + path.relative_to(folder).as_posix()] = path
    if profile.visual is not None:
        for i, check in enumerate(profile.visual.checks):
            image, record = baseline_paths(profile.visual, check)
            paths.update({f"baseline/{i}/image": image, f"baseline/{i}/record": record})
    public = profile.public()
    for key in ("profile", "template", "source", "form", "metadata"):
        del public[key]
    if public["configuration"] is not None:
        del public["configuration"]["modules"]
    del public["analysis"]["globals"]
    for key in ("fixture_files", "json_files"):
        for entry in public.get(key, []):
            entry.pop("source", None)
    files = {key: _digest(Input(path)) for key, path in paths.items() if path is not None}
    return history_inputs77.digest({"profile": public, "files": files})


def _inline_declarations(inputs):
    """Keep what TOML declares, excluding only values loaded from other files."""
    tests = [dict(test) for test in inputs["tests"]]
    parameters = dict(inputs.get("parameters", {}))
    references = []
    for group in ("fixture_files", "json_files"):
        for entry in inputs.get(group, []):
            role = entry["role"]
            index = entry.get("test_index")
            if role == "expect_json":
                _require(type(index) is int and 0 <= index < len(tests))
                del tests[index]["expect_json"]
            else:
                _require(role in ("steps", "fixture_setup", "fixture_verify") and "test_index" not in entry)
                del parameters[role]
            # Bind the reference and its position even if the current file
            # differs. _input_snapshots checks the historical bytes separately.
            references.append([group, role, index, entry["source"]])
    # The profile alone determines which stages are mandatory. A print
    # form's bytes can change independently of its declaration.
    configuration = inputs.get("configuration")
    if configuration is not None and "print_forms" in configuration:
        forms = [{k: v for k, v in form.items() if k != "sha256"} for form in configuration["print_forms"]]
        configuration = dict(configuration, print_forms=forms)
    return {"tests": tests, "parameters": parameters, "references": references,
            "visual": inputs.get("visual"), "configuration": configuration}


def _version(result, saved, profile, stand, build, platform=None):
    comparison = saved.get("comparison", {})
    if "comparison" in saved:
        _require(type(comparison["schema_version"]) is int and comparison["schema_version"] == 1)
    version = result["input_version"]
    number = saved.get("version")
    if number is not None:
        _require(isinstance(number, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", number))
        version["harness77_version"] = number
    for key in ("project_sha256", "stand_sha256"):
        value = comparison.get(key)
        _require(value is None or hash_value(value))
        version[key] = value
    snapshot = saved.get("input_version", {})
    for key in HASHES[2:]:
        value = snapshot.get(key)
        _require(value is None or hash_value(value))
        version[key] = value
    if platform and result["backend"] == "import":
        # Earlier runs already hashed the imported protocol. Its recorded
        # path may be absolute. Use only the binding to locate today's file.
        item = mapping(platform.get("load")).get("protocol")
        if item and item.get("complete") is True and item.get("exists") is True:
            _require(hash_value(item["sha256"]) and version["protocol_sha256"] in (None, item["sha256"]))
            version["protocol_sha256"] = item["sha256"]

    matches = [number == __version__ if number else None, result["backend"] == stand.backend]
    file_matches = {}
    Input = type(profile.path)
    paths = {"profile_sha256": profile.path, "stand_profile_sha256": stand.path,
             "source_sha256": profile.source, "template_sha256": profile.template}
    if stand.backend == "simulation":
        paths["scenario_sha256"] = stand.scenario
    if stand.backend == "import":
        paths["protocol_sha256"] = stand.import_protocol
    for key, path in paths.items():
        if key in ("source_sha256", "template_sha256") and key in build:
            _require(hash_value(build[key]))
            # A changed file today makes a previous result stale. Conflicting
            # hashes *within* the report cannot identify the input at all.
            _require(version[key] is None or version[key] == build[key])
            version[key] = build[key]
        if version[key] is None:
            file_matches[key] = None
            continue
        try:
            file_matches[key] = _digest(Input(path)) == version[key]
        except FileNotFoundError:
            file_matches[key] = False
    matches.extend(file_matches.values())
    if (file_matches["source_sha256"] and file_matches["profile_sha256"] and number == __version__
            and "module_sha256" in build and profile.form is None):
        # Without a form generator, the hash-matched source independently
        # identifies the module, even if both hashes of the ERT were replaced.
        raw = _bounded_read(Input(profile.source))
        if sha256_bytes(raw) != version["source_sha256"]:
            raise ConnectionBlocked("input_changed")
        codec = normalize_encoding(profile.encoding).lower()
        _require(profile.encoding == "auto" or codec_aliases.get(codec, codec) in SOURCE_CODECS)
        text, encoding = artifacts._decode(raw, profile.encoding)
        text = artifacts.normalize_newlines(text)
        if profile.legacy_normalize:
            text, _ = artifacts.sanitize_for_cp1251(text)
        _require(build.get("encoding", encoding) == encoding
                 and sha256_bytes(text.encode("cp1251")) == build["module_sha256"])
    same_project = None
    if version["project_sha256"]:
        try:
            same_project = _project_digest(profile, Input) == version["project_sha256"]
        except FileNotFoundError:
            # A complete fingerprint proves all contributing files existed.
            same_project = False
    matches.append(same_project)
    if platform and result["backend"] in ("native", "simulation"):
        # A CLI override is legitimate. A deadline attributed to a known,
        # unchanged profile must actually have been declared there. The
        # project fingerprint also covers the TOML in pre-input_version runs.
        known_project = file_matches["profile_sha256"] or same_project
        deadlines = saved.get("deadlines", {})
        for phase, key in {**config77.TIMEOUT_KEYS, "reindex": "reindex_timeout_s"}.items():
            source = deadlines.get("sources", {}).get(phase)
            if "input_version" in saved or source is not None:
                _require(source in ("project", "stand", "cli", "default")
                         or (source == "absent" and phase == "reindex" and deadlines[key] == 0))
            if source == "project" and known_project:
                _require(deadlines[key] == _seconds(profile.deadlines_raw[key]))
            if source in ("stand", "absent") and known_project:
                _require(key not in profile.deadlines_raw)
            if source == "stand" and file_matches["stand_profile_sha256"]:
                _require(deadlines[key] == _seconds(stand.deadlines_raw[key]))
            if source == "absent" and file_matches["stand_profile_sha256"]:
                _require(key not in stand.deadlines_raw)
    declared = comparison.get("stand")
    if file_matches["stand_profile_sha256"]:
        _require(result["backend"] == stand.backend)
    if declared is not None and number == __version__:
        if file_matches["stand_profile_sha256"]:
            _require(_same_json(declared, stand.public()))
        elif not snapshot and not _same_json(declared, stand.public()):
            matches.append(False)

    # Independent evidence survives a pre-history report or a lost comparison.
    baselines = {}
    previous = saved.get("inputs")
    if previous:
        current = profile.public()
        for role in ("source", "template"):
            tag = previous[role]
            _require(hash_value(tag["sha256"]) and isinstance(tag["name"], str))
            if tag != current[role] and file_matches["profile_sha256"] is not False:
                raise ConnectionBlocked("not_found")
        # History already bound the effective tests and parameters before
        # input_version existed. A rewritten expectation is not a stale run.
        if same_project and number == __version__:
            _require(all(file_matches[k] is not False for k in ("source_sha256", "template_sha256", "profile_sha256")))
            if snapshot:
                _require(_same_json(previous, current))
            else:
                _require(_same_json(previous["tests"], current["tests"])
                         and _same_json(previous.get("parameters", {}), current["parameters"])
                         and _same_json(previous.get("visual"), current["visual"])
                         and _same_json(previous.get("configuration"), current["configuration"]))
        elif file_matches["profile_sha256"]:
            # Editing a source, a baseline or a file expectation cannot
            # invalidate independent evidence of the inline declarations.
            _require(_same_json(_inline_declarations(previous), _inline_declarations(current)))
        for key in ("source", "template", "form", "metadata", "analysis", "fixture_files", "json_files",
                    "configuration", "visual", "tests", "parameters", "encoding", "legacy_normalize", "project_id"):
            if key in previous or key in current:
                matches.append(_same_json(previous.get(key), current.get(key)))
        form = mapping(build.get("form"))
        metadata = mapping(form.get("metadata")) or mapping(next(
            (row.get("metadata") for row in saved["stages"] if row["stage"] == "static"), None))
        own_metadata = metadata if metadata.get("source") == "project" else {}
        for path, record in ((profile.form, form), (profile.metadata, own_metadata)):
            if path and hash_value(record.get("sha256")):
                try:
                    matches.append(_digest(Input(path)) == record["sha256"])
                except FileNotFoundError:
                    matches.append(False)
        # Only the current, bound profile may supply the path to today's
        # baseline. _visual verifies the archived baseline and result separately.
        if profile.visual and _same_json(previous.get("visual"), current["visual"]):
            visual = next(row for row in saved["stages"] if row["stage"] == "visual")
            for check, row in zip(profile.visual.checks, visual.get("checks", [])):
                if row["status"] != BLOCKED:
                    image, record = baseline_paths(profile.visual, check)
                    try:
                        same_image = _digest(Input(image)) == row["baseline"]["sha256"]
                    except FileNotFoundError:
                        same_image = False
                    matches.append(same_image)
                    # The project fingerprint includes the approval JSON too.
                    # A replacement approval cannot describe an older run.
                    if same_project:
                        _require(same_image)
                        baselines[check.name] = _json(Input(record), expected_sha256=_digest(Input(record)))
    if not version["stand_sha256"]:
        matches.append(None)
    result["freshness"] = "stale" if False in matches else "inputs_match" if all(matches) else "unknown"
    return file_matches, baselines


def _evidence_path(folder, item, expected=None, subdir=None):
    relative = item["path"]
    _require(isinstance(relative, str) and (expected is None or relative == expected))
    parts = relative.split("/")
    _require(all(part and part not in (".", "..") and "\\" not in part for part in parts))
    for part in parts:
        project._check_name(part)
    _require(item["name"] == parts[-1] and item.get("run_id", folder.name) == folder.name)
    return (folder / subdir if subdir else folder).joinpath(*parts)


def _evidence(folder, item, expected=None, *, read=None, subdir=None, complete=True, allow_empty=False):
    path = _evidence_path(folder, item, expected, subdir)
    matches = item.get("sha256_matches", True)
    _require(item["complete"] is complete and item["exists"] is True and type(matches) is bool
             and (matches or not complete)
             and hash_value(item["sha256"]) and type(item["size_bytes"]) is int
             and item["size_bytes"] >= (0 if allow_empty else 1))
    _require(path.stat().st_size == item["size_bytes"])
    # Bounded readers use the snapshot, so the digest covers the same
    # bytes they return. Other evidence (potentially large) is streamed.
    data = read(path) if read else None
    _require(_digest(path) == item["sha256"])
    return data


def _stages(report):
    inputs = report["inputs"]
    expected = ["static", "build", "platform_check", "tests"]
    if inputs.get("configuration") is not None:
        expected.insert(0, "configuration")
    if inputs.get("visual") is not None:
        expected.append("visual")
    rows = report["stages"]
    _require([row["stage"] for row in rows] == expected)
    stages = {row["stage"]: row for row in rows}
    if "input_version" not in report:
        # These fields first appeared together with input_version. A partial
        # removal must not silently relax MD, launcher or static checks.
        platform = stages["platform_check"]
        log = mapping(mapping(platform.get("base_copy")).get("session_log"))
        _require(not platform.keys() & {"run_id", "ert_sha256", "simulation_phase_ends_s"}
                 and "file" not in log and "source_paths_sha256" not in stages["static"]
                 and not any("changes_sha256" in item for item in stages.get("configuration", {}).get("evidence", []))
                 and not any("operation_name" in row for row in stages["tests"].get("tests", [])))
    for row in rows:
        _require(row["required"] is True and row["status"] in (*VERDICTS, SKIPPED)
                 and isinstance(row["evidence"], list))
        if row["stage"] not in ("build", "configuration", "tests") or row["status"] == SKIPPED:
            _require(not row["evidence"])
    statuses = [row["status"] for row in rows]
    overall = BLOCKED if BLOCKED in statuses else FAILED if FAILED in statuses else PASSED
    _require(report["status"] == overall and type(report["exit_code"]) is int
             and report["exit_code"] == exit_code(overall))
    static = stages["static"]
    _require(static["status"] != SKIPPED and stages["build"]["status"] in (PASSED, BLOCKED))
    if static["status"] == PASSED:
        _require(type(static["errors"]) is int and static["errors"] == 0
                 and static.get("skipped_checks", [] if "input_version" not in report else None) == []
                 and not any(row.get("severity") == "error" for row in static["diagnostics"]))
    if "configuration" in stages:
        _require(stages["configuration"]["status"] in (PASSED, BLOCKED))
    unbuilt = any(stages[k]["status"] != PASSED for k in ("configuration", "build") if k in stages)
    platform = stages["platform_check"]
    usage = "copy-per-run" if "configuration" in stages else "existing-direct-no-copy"
    if "base_usage" in report["platform"] or "input_version" in report:
        _require(report["platform"]["base_usage"] == usage)
    if "configuration" not in stages or unbuilt:
        _require("base_copy" not in platform and "copy_busy" not in platform)
    if "copy_busy" in platform:
        # The immediate refusal precedes construction of both copy and backend.
        _require(platform["status"] == BLOCKED and platform["platform_checked"] is False
                 and "base_copy" not in platform and "linkage_ok" not in platform
                 and mapping(report.get("comparison")).get("wait_for_copy", False) is False)
    _require((platform["status"] == SKIPPED) == unbuilt)
    check = platform.get("metadata_check")
    if check is not None:
        _require(isinstance(check["missing"], list) and hash_value(check["sha256"]))
        if check["missing"]:
            # _stand_kinds refuses before even constructing the backend.
            _require(platform["status"] == BLOCKED and platform["platform_checked"] is False
                     and not check.get("same_as_build") and "linkage_ok" not in platform)
    if platform["status"] == PASSED:
        _require(platform["linkage_ok"] is True and platform["load"]["status"] == PASSED
                 and isinstance(platform["result_files"], list))
    tests = stages["tests"]
    _require(isinstance(inputs["tests"], list))
    if unbuilt or (platform["status"] != PASSED and inputs["tests"]):
        _require(tests["status"] == SKIPPED)
    elif not inputs["tests"]:
        _require(tests["status"] == BLOCKED)
    else:
        _require(tests["status"] != SKIPPED)
    if "visual" in stages:
        _require((stages["visual"]["status"] == SKIPPED) == (platform["status"] != PASSED))
    return stages


def _static_evidence(folder, report, stages, profile, changed):
    static = stages["static"]
    if static["status"] != PASSED:
        return
    configuration = stages.get("configuration", {})
    built = configuration.get("status") == PASSED
    legacy = "input_version" not in report
    metadata = static.get("metadata")
    if metadata is not None:
        _require(hash_value(metadata["sha256"]) and metadata["source"] in ("configuration", "project", "stand"))
        _require((metadata["source"] == "configuration") == built)
        if built:
            _require(metadata["sha256"] == configuration["md_sha256"])
            if "configuration" in metadata and "configuration" in configuration:
                _require(metadata["configuration"] == configuration["configuration"])
        else:
            _require((metadata["source"] == "project") == (report["inputs"].get("metadata") is not None))
            form_metadata = mapping(stages["build"].get("form")).get("metadata")
            if form_metadata is not None:
                _require(_same_json(metadata, form_metadata))
    elif built or report["inputs"].get("metadata") is not None:
        _require(legacy and "metadata" not in static)

    modules = {row["path"] for row in changed}
    if "configuration_modules" in static or (built and not legacy):
        _require(built and static["configuration_modules"] == sorted(modules))
    if legacy and "checked_modules" not in static:
        return
    checked = static["checked_modules"]
    _require(isinstance(checked, list) and checked)
    source = report["inputs"]["source"]
    resolved = None
    if source == config77.path_tag(profile.source):
        resolved = config77.path_tag(os.path.normpath(profile.source))
    binding = static.get("source_paths_sha256")
    md = config77.path_tag(folder / "configuration" / "1Cv7.MD")
    seen_source = False
    seen_modules = set()
    for row in checked:
        role = row.get("role", "input" if legacy else None)
        _require(role in ("input", "global_context"))
        if role == "global_context":
            continue
        # lint77.analyze skips L7711 for each input without dialog context.
        # Older checked_modules may predate the individual context flags.
        if not legacy or "dialog" in row:
            _require(row["dialog"] is True)
        if not legacy or "context_rules" in row:
            rules = row["context_rules"]
            _require(isinstance(rules, list) and "L7711" in rules)
            if not legacy or "metadata" in row:
                _require(type(row["metadata"]) is bool)
                if not legacy or "metadata" in static:
                    _require(row["metadata"] == (metadata is not None))
                expected = ["L7711"] + (["L7712", "L7713", "L7714"] if row["metadata"] else [])
                _require(rules == expected)
        path = row["path"]
        _require(hash_value(path["sha256"]) and isinstance(path["name"], str))
        if built and path == md:
            seen_modules.add(row["module"])
        else:
            if binding is not None:
                _require(history_inputs77.digest([source, path]) == binding)
            else:
                _require(path == source or (resolved is not None and path == resolved))
            seen_source = True
    _require(seen_source and modules <= seen_modules)
    if built and not legacy:
        # run77 supplies the global module as context even when it is unchanged.
        _require(seen_modules - modules <= {md77.GLOBAL})


def _deadlines(report):
    deadlines = report.get("deadlines", {})
    if "input_version" in report:
        Deadlines.create(**{phase + "_s": deadlines[key] for phase, key in config77.TIMEOUT_KEYS.items()},
                         reindex_s=deadlines.get("reindex_timeout_s", 0))
    return deadlines


def _queue_target(report, stand, target):
    expected = report.get("input_version", {}).get("copy_wait_sha256")
    if stand.copy_path is not None and report["platform"]["copy"] == config77.path_tag(stand.copy_path):
        current = history_inputs77.copy_path_tag(stand.path.inputs.excluded[1])
        _require(expected in (None, current["sha256"]))
        expected = current["sha256"]
    # Old reports may have no separate normalized digest. On a changed
    # stand, use only a target provable from the archived path tags.
    if expected is None:
        expected = target["sha256"]
    _require(hash_value(expected))
    return {"name": target["name"], "sha256": expected}


def _wait_seconds(wait):
    _require(type(wait["acquired"]) is bool)
    elapsed = _seconds(wait["elapsed_s"])
    if "contention_elapsed_s" in wait:
        contention = _seconds(wait["contention_elapsed_s"])
        _require(contention <= elapsed and (not contention or wait.get("contended", True) is True))
    if "contended" in wait:
        _require(type(wait["contended"]) is bool)
    return elapsed


def _copy_lock(report, platform, copy, stand):
    """Validate the queue and the lock against the same copy, without visiting it."""
    if "copy_busy" in platform:
        _require(platform["copy_busy"] == _queue_target(report, stand, report["platform"]["copy"]))
    if not copy:
        return
    declared = report["platform"]["copy"]
    target = copy.get("path", declared)
    lock = copy.get("lock", {})
    if "lock" in lock:
        _require(lock["lock"] == target["name"] + ".lock")
    if "wait" not in copy:
        return
    wait = copy["wait"]
    _require(mapping(report.get("comparison")).get("wait_for_copy", True) is True)
    elapsed = _wait_seconds(wait)
    deadlines = _deadlines(report)
    limits = [_seconds(deadlines[k]) for k in ("open_timeout_s", "total_timeout_s") if k in deadlines]
    if wait["acquired"] is False:
        _require(set(copy) == {"wait"} and platform["status"] == BLOCKED and "linkage_ok" not in platform
                 and (platform.get("cancelled") is True or platform.get("timeout_phase") in ("open", "total")))
        if platform.get("timeout_phase") and limits:
            _require(elapsed + HALF_MS >= min(limits))
            if len(limits) == 2:
                _require(platform["timeout_phase"] == ("open" if limits[0] <= limits[1] else "total"))
    else:
        # _wait_for_copy_lock rechecks both budgets after acquisition.
        # The saved elapsed time is rounded, so equality alone is inconclusive.
        _require(wait["acquired"] is True and "lock" in lock and wait.get("contended", True) is True
                 and all(elapsed - HALF_MS < limit for limit in limits))
    _require(wait["target"] == _queue_target(report, stand, target))


def _copy_evidence(report, configuration, platform, stand):
    """Bind the installed files to the saved inputs without following any base paths."""
    copy = mapping(platform.get("base_copy"))
    if platform["status"] == SKIPPED:
        _require(not copy)
        return
    _copy_lock(report, platform, copy, stand)
    if (platform["status"] == BLOCKED and "linkage_ok" not in platform
            and not copy.keys() & {"source", "path", "md_sha256", "source_check", "kept", "print_forms"}):
        # Refusal while acquiring the lock or preparing the copy.
        return
    identity = report["platform"]
    if "input_version" in report:
        _require(isinstance(copy["session_log"], dict) and copy["session_log"])
        _require("evidence" not in copy["session_log"] or "file" in copy["session_log"])
    declared = mapping(mapping(report.get("comparison")).get("stand"))
    source, target = copy["source"], copy["path"]
    _require(hash_value(source["sha256"]) and hash_value(target["sha256"]) and source != target)
    # stand.public() tags the declared paths, including '..'. basecopy77
    # instead tags the resolved directories. Use the lexical exclusions from
    # project-status only when tied to the corresponding saved declaration.
    base = declared["base"] if declared else (mapping(identity["base"]) or source)
    destination = declared["copy"] if declared else identity["copy"]
    _require(identity["base"] in (base, source["name"]) and identity["copy"] == destination)
    binding = report.get("input_version", {}).get("copy_paths_sha256")
    if binding is not None and declared:
        _require(binding == history_inputs77.digest([[base, source], [destination, target]]))
    for index, (saved, path, actual) in enumerate(((base, stand.base, source),
                                                   (destination, stand.copy_path, target))):
        if path is not None and saved == config77.path_tag(path):
            _require(actual == config77.path_tag(stand.path.inputs.excluded[index]))
        elif binding is None or not declared:
            _require(actual == saved)
    _require(hash_value(configuration["template_sha256"])
             and copy["source_md_sha256"] == configuration["template_sha256"]
             and copy["md_sha256"] == configuration["md_sha256"])
    check = platform.get("metadata_check")
    if check is not None:
        _require(check["sha256"] == copy["md_sha256"])
    forms = report["inputs"]["configuration"].get("print_forms", [])
    installed = copy.get("print_forms", [])
    _require(isinstance(forms, list) and isinstance(installed, list))
    for form, entry in zip(forms, installed, strict=True):
        _require(hash_value(form["sha256"]) and form["sha256"] == entry["ert_sha256"]
                 and form["file"].casefold() == entry["ert"].casefold()
                 and entry["efd"].casefold() == PurePath(entry["ert"]).with_suffix(".efd").name.casefold()
                 and hash_value(entry["efd_sha256"]) and isinstance(entry["objects"], list))
        # Registration retains previous documents and canonicalizes metadata names.
        objects = {name.casefold() for name in entry["objects"]}
        _require(all(name.casefold() in objects for name in form["documents"]))
        for key in ("title", "button"):
            if form.get(key) is not None:
                _require(entry[key] == form[key])


def _module_bytes(compound, entry):
    """The builder hashes uncompressed Windows-1251 bytes, not the CFB stream."""
    payload = compound.read_stream(entry)
    _require(len(payload) == entry.size)
    decoder = zlib.decompressobj(wbits=-15)
    text = decoder.decompress(payload, MAX_RECORD_BYTES + 1)
    _require(decoder.eof and not decoder.unused_data and len(text) <= MAX_RECORD_BYTES)
    return text


def _configuration_streams(raw, stage, *, legacy):
    """Bind diagnostics to names from the verified MD, never the live base."""
    metadata = md77.Metadata(raw)
    compound = md77.CompoundFile(raw)
    paths = md77.cfb_paths(compound)
    modules, dialogs = {}, {}
    for entry in compound.directory_entries:
        if entry.object_type != 2 or entry.entry_id not in paths:
            continue
        path = paths[entry.entry_id]
        if entry.name == md77.MODULE_STREAM:
            named = md77.module_file(path, metadata)
            if named is not None:
                _require(path not in modules)
                modules[path] = named, entry
        elif entry.name == md77.DIALOG_STREAM:
            _require(path not in dialogs)
            dialogs[path] = entry
    if "configuration" in stage:
        _require(stage["configuration"] == metadata.configuration)
    changed = stage.get("changed", [])
    forms = stage.get("changed_forms", [])
    for rows, streams, key in ((changed, modules, "unchanged_modules"), (forms, dialogs, "unchanged_forms")):
        _require(isinstance(rows, list) and len({r["path"] for r in rows}) == len(rows))
        if key in stage:
            _require(type(stage[key]) is int and stage[key] == len(streams) - len(rows))
    # Ordinary run disables schema changes. md77.build copies the exact
    # template bytes iff neither a module nor a dialog was replaced.
    replacements = bool(changed or forms)
    if not legacy or "rebuilt" in stage:
        _require(stage["rebuilt"] is replacements)
    if not legacy or "template_sha256" in stage:
        _require(hash_value(stage["template_sha256"])
                 and (stage["md_sha256"] != stage["template_sha256"]) == replacements)
    changed_paths = {row["path"] for row in changed}
    for row in changed:
        named, entry = modules[row["path"]]
        _require(named == (row["file"], row["object"], row["module"]))
        if not legacy or "sha256_after" in row:
            text = _module_bytes(compound, entry)
            _require(row["sha256_after"] == sha256_bytes(text))
            if not legacy or "sha256_before" in row:
                _require(hash_value(row["sha256_before"]) and row["sha256_before"] != row["sha256_after"])
            if "lines_after" in row:
                _require(_same_json(row["lines_after"], text.count(b"\n") + 1))
    for row in forms:
        # read_forms names a dialog by the module in the same MD folder.
        path = row["path"]
        _require(path in dialogs and path.removesuffix(md77.DIALOG_STREAM) + md77.MODULE_STREAM == row["module_path"])
        (file, owner, kind), _ = modules[row["module_path"]]
        _require((file, owner, kind) == (row["module_file"], row["object"], row["module"])
                 and row["file"] == file.removesuffix(md77.SUFFIX) + md77.FORM_SUFFIX)
        if not legacy or "dialog_sha256_after" in row:
            text = md77.decode_dialog(compound.read_stream(dialogs[path]))
            _require(row["dialog_sha256_after"] == sha256_bytes(text.encode("cp1251")))
            if not legacy or "dialog_sha256_before" in row:
                # A form can change its generated module alone.
                _require(hash_value(row["dialog_sha256_before"]) and
                         (row["module_path"] in changed_paths or
                          row["dialog_sha256_before"] != row["dialog_sha256_after"]))


def _form_streams(compound, form, original):
    """Check recorded replacements on saved bytes. Never run the generator."""
    dialog = form77.dialog_entry(compound)
    payload = compound.read_stream(dialog)
    digest = sha256_bytes(artifacts.decode_dialog(payload).encode("cp1251"))
    _require(digest == form["dialog_sha256"] and hash_value(form["template_dialog_sha256"])
             and hash_value(form["sha256"]))
    if original is not None:
        old = original.read_stream(form77.dialog_entry(original))
        _require(sha256_bytes(artifacts.decode_dialog(old).encode("cp1251")) == form["template_dialog_sha256"])
    streams = {dialog.entry_id: payload}
    # A form can also replace the ERT's copy of the target metadata.
    copy = form.get("ert_metadata")
    if copy is not None:
        _require(copy["action"] in ("kept", "replaced") and hash_value(copy["template_sha256"]))
        entry, = [e for e in compound.directory_entries if e.object_type == 2 and e.name == METADATA_STREAM]
        if original is not None:
            old_entry = original.directory_entries[entry.entry_id]
            _require(sha256_bytes(original.read_stream(old_entry)) == copy["template_sha256"])
        data = compound.read_stream(entry)
        if copy["action"] == "replaced":
            _require(sha256_bytes(data) == copy["sha256"])
            streams[entry.entry_id] = data
        else:
            _require(sha256_bytes(data) == copy["template_sha256"])
    return streams


def _structured_text(path):
    raw = path.inputs.read(path, limit=structured77.MAX_BYTES + 1)
    _require(len(raw) <= structured77.MAX_BYTES)
    return raw.decode("utf-8")


def _snapshot_inventory(directory, pattern, declared):
    """Dropping both references in run.json cannot turn a file input into an inline one."""
    if not directory.exists():
        _require(not declared)
        directory.inputs.absent.add(directory)
        return
    directory.inputs.check_stamp(directory.parts, _stamp(directory.stat()))
    for name in _entries(directory):
        if re.fullmatch(pattern, name):
            _require(name in declared)
    directory.inputs.check_stamp(directory.parts, _stamp(directory.stat()))


def _input_snapshots(folder, inputs, files):
    """Bind the effective declarations to the bytes archived by run77._execute."""
    snapshots = []
    fixtures = set()
    for entry in inputs.get("fixture_files", []):
        item = files[len(snapshots)]
        role = entry["role"]
        _require(role in ("fixture_setup", "fixture_verify"))
        name = role + ".1s"
        _require(name not in fixtures and entry.get("encoding", "utf-8") == "utf-8")
        _require(all(_same_json(item[k], v) for k, v in entry.items() if k != "encoding"))
        raw = _evidence(folder, item, "fixture-inputs/" + name, read=_bounded_read)
        _require(raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n") == inputs["parameters"][role])
        fixtures.add(name)
        snapshots.append(item)
    _snapshot_inventory(folder / "fixture-inputs", r"fixture_(setup|verify)\.1s", fixtures)

    # config77.json_inputs emits steps first, then one snapshot per file
    # expectation, ordered by the original (possibly non-contiguous) test index.
    json_files = set()
    previous = -1
    for entry in inputs.get("json_files", []):
        item = files[len(snapshots)]
        _require(all(_same_json(item[k], v) for k, v in entry.items() if k != "encoding"))
        _require(entry.get("encoding", "utf-8") == item.get("encoding", "utf-8") == "utf-8")
        if entry["role"] == "steps":
            _require(not json_files and "test_index" not in entry and "test_index" not in item)
            name = "steps.json"
        else:
            index = entry["test_index"]
            _require(entry["role"] == "expect_json" and type(index) is int
                     and previous < index < len(inputs["tests"]))
            previous = index
            name = f"test-{index + 1:04d}.expected.json"
        text = _evidence(folder, item, "input-files/" + name, read=_structured_text)
        # Hash the original bytes. Only line endings are normalized by the
        # profile loader. In particular, a JSON expectation stays a string.
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if entry["role"] == "steps":
            structured77.parse(text)
            steps = json.loads(text)
            _require(isinstance(steps, list) and steps and all(isinstance(s, dict) and s for s in steps)
                     and config77._parameter(steps) and _same_json(steps, inputs["parameters"]["steps"]))
        else:
            test = inputs["tests"][index]
            _require(test["expect"] == PASSED and "expect_value" not in test and test["expect_json"] == text)
            structured77.validate(text, test.get("json_labels", {}))
        json_files.add(name)
        snapshots.append(item)
    _snapshot_inventory(folder / "input-files", r"steps\.json|test-[0-9]{4,}\.expected\.json", json_files)
    return snapshots


def _artifacts(folder, report, stages, stand, template, baselines):
    inputs = report["inputs"]
    platform = stages["platform_check"]
    build = stages["build"]
    for name, path, key, field in (
        ("build", "build/" + inputs["project_id"] + ".ert", "artifact", "ert_sha256"),
        ("configuration", "configuration/1Cv7.MD", "configuration", "md_sha256"),
    ):
        stage = stages.get(name)
        if not stage or stage["status"] != PASSED:
            _require(key not in report and not mapping(stage).get("evidence"))
            continue
        item, = stage["evidence"]
        raw = _evidence(folder, item, path, read=_bounded_read)
        _require(item["sha256"] == stage[field])
        if platform["status"] != SKIPPED:
            _require(_same_json(report[key], item))
        if name == "build":
            compound, module, _ = artifacts._container(raw)
            module_bytes = _module_bytes(compound, module)
            _require(hash_value(stage["source_sha256"]) and hash_value(stage["template_sha256"])
                     and stage["module_sha256"] == sha256_bytes(module_bytes))
            if "input_version" in report:
                _require(("form" in stage) == (inputs["form"] is not None))
            source = None
            if template is not None:
                original = _bounded_read(template)
                if sha256_bytes(original) != stage["template_sha256"]:
                    raise ConnectionBlocked("input_changed")
                source, old_module, _ = artifacts._container(original)
            streams = _form_streams(compound, stage["form"], source) if "form" in stage else {}
            if source is not None and (streams or inputs.get("form") is None):
                # Only replacements verified above may differ from the template.
                artifacts._verify_build(source, old_module.entry_id, module_bytes, raw, streams)
                if "preserved_streams" in stage:
                    count = sum(entry.object_type == 2 for entry in source.directory_entries) - 1 - len(streams)
                    _require(_same_json(stage["preserved_streams"], count))
            if "module_sha256" in item:
                _require(item["module_sha256"] == stage["module_sha256"])
            if "artifact" in report:
                _require(report["artifact"]["module_sha256"] == stage["module_sha256"])
        else:
            if "input_version" in report or "changes_sha256" in item:
                _require(item["changes_sha256"] == _configuration_digest(stage))
            pinned = report["platform"].get("pinned_hashes", {}).get("1Cv7.MD")
            if pinned is not None:
                _require(pinned == stage["template_sha256"])
            _configuration_streams(raw, stage, legacy="input_version" not in report)
            _copy_evidence(report, stage, platform, stand)

    snapshots = _input_snapshots(folder, inputs, report["result_files"])
    files = platform.get("result_files", [])
    _require(_same_json(report["result_files"], snapshots + files + stages["tests"]["evidence"]))
    _require(_same_json(report.get("screenshots", []), platform.get("screenshots", [])))
    for shot in report.get("screenshots", []):
        _require(shot["run_id"] == folder.name and type(shot["captured"]) is bool)
        if shot["captured"]:
            # screenshots77.collect uses out_dir as its evidence root.
            _evidence(folder, shot["file"], subdir="screenshots")
    captures = platform.get("captures", [])
    for capture in captures:
        if capture.get("file"):
            _evidence(folder, capture["file"])
    visual = stages.get("visual")
    if visual and visual["status"] != SKIPPED:
        return _visual(folder, inputs["visual"]["checks"], visual, captures, baselines)
    return True


def _seconds(value):
    _require(seconds(value) is not None)
    return value


def _simulation_observations(folder, report, durations, deadlines, wait):
    observations = report.get("observations", {})
    cancelled = report.get("cancelled") is True
    timeout = report.get("timeout_phase")
    _require(isinstance(durations, dict) and ("cancel" not in durations or cancelled))
    _require(observations.get("path", "observations.jsonl") == "observations.jsonl")
    spent = _seconds(wait.get("elapsed_s", 0))

    def check_budget(phase, measured, samples):
        key = config77.TIMEOUT_KEYS[phase]
        if key not in deadlines:
            return  # A legacy report might not have saved all limits.
        limit = _seconds(deadlines[key])
        queued = wait and phase in ("open", "total")
        if samples == 1 and not queued:
            _require(measured == round(limit, 3))
            return
        # RunClock rounds each sample independently. The copy queue also
        # rounds its own elapsed time before saving it in run.json.
        if queued:
            measured += spent
            samples += 1
        _require(abs(limit - measured) <= samples * HALF_MS + 2 * math.ulp(limit))

    # drive_phase records the last sample before checking cancellation and
    # expiry. Shutdown uses a fresh event and ignores its drive_phase outcome.
    journal = _observations(folder / "observations.jsonl", folder.name)
    seen = set()
    for event in chain(observations.get("tail", []), journal):
        _require(event["run_id"] == report["run_id"] and event["phase"] in PHASES)
        phase = event["phase"]
        seen.add(phase)
        if phase == "cancel":
            _require(cancelled)
        if "phase_deadline_s" in event:
            check_budget(phase, _seconds(event["phase_deadline_s"]), 1)
        if phase in ("shutdown", "cancel"):
            continue
        # A single step can overshoot both limits. Remaining time is
        # signed, and cancellation is checked before either deadline.
        may_overrun = cancelled or timeout == phase
        for key in ("phase_remaining_s", "total_remaining_s"):
            if key in event:
                remaining = event[key]
                _require(type(remaining) in (int, float) and math.isfinite(remaining))
                if remaining < 0:
                    _require(may_overrun or (key == "total_remaining_s" and timeout == "total"))
        if "phase_elapsed_s" in event:
            elapsed = _seconds(event["phase_elapsed_s"])
            if "phase_deadline_s" in event:
                _require(may_overrun or elapsed <= event["phase_deadline_s"])
            if "phase_remaining_s" in event:
                check_budget(phase, elapsed + event["phase_remaining_s"], 2)
            if phase in durations:
                _require(elapsed <= _seconds(durations[phase]))
        if "elapsed_s" in event and "total_remaining_s" in event:
            check_budget("total", _seconds(event["elapsed_s"]) + event["total_remaining_s"], 2)
    return seen


def _simulation_timing(folder, report, platform, scenario):
    """Check the recorded stop against RunClock, without replaying the scenario."""
    durations = platform.get("phase_durations_s", {})
    ends = platform.get("simulation_phase_ends_s")
    # RunClock and the copy queue report milliseconds. A rounded value
    # equal to a limit can still describe a sample just before the deadline.
    wait = mapping(mapping(platform.get("base_copy")).get("wait"))
    waited = _seconds(wait.get("elapsed_s", 0))
    deadlines = _deadlines(report)
    seen = _simulation_observations(folder, report, durations, deadlines, wait)
    timeout = report.get("timeout_phase")
    cancelled = report.get("cancelled") is True
    if wait.get("acquired") is False:
        # _copy_lock checks the queue's own deadline. No backend clock ran.
        _require(not seen and not durations and ends is None)
        return
    seen.update(durations)
    if platform.get("load") is not None:
        seen.add("calculation")
    if ends is not None:
        _require(isinstance(ends, dict) and "open" in ends and ends.keys() <= {"open", "calculation"})
        seen.update(ends)
        _require("calculation" not in seen or "calculation" in ends)
    last = "calculation" if "calculation" in seen else "open"
    if timeout in ("open", "calculation") and seen:
        _require(timeout == last)
    if platform["status"] == PASSED:
        _require(ends is None or "calculation" in ends)
    # A queue wait is rounded separately, while the manual clock's end
    # stamps are exact. Use a range only for the quantities actually rounded.
    queue_low = max(0.0, waited - HALF_MS)
    queue_high = waited + HALF_MS if wait else 0.0
    start = 0.0
    for phase in ("open", "calculation"):
        key = config77.TIMEOUT_KEYS[phase]
        limit = math.inf
        if key in deadlines:
            limit = _seconds(deadlines[key])
        earliest = limit - queue_high if phase == "open" else limit
        latest = limit - queue_low if phase == "open" else limit
        recorded = durations.get(phase)
        if phase in durations:
            _seconds(recorded)
        measured = None
        if ends is not None and phase in ends:
            end = _seconds(ends[phase])
            _require(start <= end)
            measured = end - start
            if recorded is not None:
                _require(round(measured, 3) == recorded)
            low = high = end
        elif recorded is not None:
            low, high = recorded - HALF_MS, recorded + HALF_MS
        else:
            low, high = 0, math.inf
        # RunClock.expired checks the phase first, even on a step that
        # exhausts the total budget too. Only the final phase can stop.
        if timeout == phase:
            _require(key not in deadlines or high >= start + earliest)
        elif not (cancelled and phase == last):
            _require(low < start + latest)
        if timeout == "total" and phase == last and "total_timeout_s" in deadlines:
            total = _seconds(deadlines["total_timeout_s"])
            previous = 0
            if ends is None and phase == "calculation":
                previous = durations.get("open", math.inf) + HALF_MS
            _require(high + previous >= total - queue_high)
        if measured is not None:
            start = end
        if scenario is None:
            continue
        spec = scenario.get(phase, {})
        duration = float(spec.get("duration_s", 0))
        steps = int(spec.get("samples", 4)) if duration > 0 else 0
        elapsed = duration if steps > 0 else 0.0
        if measured is not None:
            # Only use tolerance to match the declared duration. The actual
            # deadline and cancellation comparisons are exact, as in RunClock.
            tolerance = (max(0, steps) + 1) * math.ulp(start)
            _require(math.isclose(elapsed, measured, rel_tol=0, abs_tol=tolerance))
        else:
            _require(elapsed < latest)
            if recorded is not None:
                _require(math.isclose(elapsed, recorded, abs_tol=HALF_MS + math.ulp(elapsed)))
        if steps > 0 and spec.get("cancel_at_s") is not None:
            _require((elapsed if measured is None else measured) < spec["cancel_at_s"])


def _simulation_pass(scenario, run_id, platform, build):
    """Check declarations from the hash-matched scenario without running its steps."""
    _require(scenario.get("observed_run_id", run_id) == run_id
             and scenario.get("observed_ert_sha256", build["ert_sha256"]) == build["ert_sha256"]
             and scenario.get("open", {}).get("status") != "missing-base")
    calculation = scenario.get("calculation", {})
    load = calculation.get("load", {})
    _require(load.get("status", PASSED) == PASSED
             and _same_json(platform["load"].get("diagnostics", []), load.get("diagnostics", [])))
    if platform.get("captures"):
        drawn = {(c.get("state"), c.get("window")): c for c in scenario.get("captures", [])}
        for capture in platform["captures"]:
            spec = drawn[capture["state"], capture["window"]]
            for key in ("environment", "caret", "error"):
                _require(_same_json(capture.get(key), spec.get(key)))
            _require(_same_json(capture["stable"], spec.get("stable", True)))
            if "image" in spec:
                _require(all(_same_json(capture[k], spec["image"][k]) for k in ("width", "height")))
    shutdown = scenario.get("shutdown", {})
    _require(shutdown.get("status", "ok") == "ok")
    for key, default in (("forced_cleanup", False), ("server_exit_code", 0),
                         ("cleanup_verified", True), ("others_preserved", True)):
        if key in platform["shutdown"]:
            expected = shutdown.get(key, default)
            _require(_same_json(platform["shutdown"][key], bool(expected) if key == "forced_cleanup" else expected))

    # SimulationBackend persists each declaration in order. Compare the list
    # before _operation_files verifies actual bytes under the pinned run root.
    specs = calculation.get("result_files", [])
    _require(isinstance(specs, list))
    for spec, item in zip(specs, platform["result_files"], strict=True):
        name = PurePath(spec["name"])
        _require(name.parts and not name.anchor and ".." not in name.parts
                 and item["path"] == "results/" + name.as_posix()
                 and not spec.get("write_error") and spec.get("complete", True) is True
                 and item["complete"] is True and _same_json(spec["size_bytes"], item["size_bytes"]))
        expected = spec.get("expected_sha256")
        if expected is not None:
            _require(item["sha256"] == expected and item.get("sha256_matches") is True)
    return calculation


def _simulation_digest(spec):
    """Hash the Latin-1 pattern in _persist_results, bounded by the verified file size."""
    size = spec["size_bytes"]
    if not size:
        return sha256_bytes(b"")
    pattern = spec.get("fill", "x")[:size].encode("latin-1")
    _require(pattern)
    # Use whole repetitions so the next block starts at the same offset.
    block = pattern * max(1, min(65536, size) // len(pattern))
    count, tail = divmod(size, len(block))
    digest = hashlib.sha256()
    for _ in range(count):
        digest.update(block)
    digest.update(block[:tail])
    return digest.hexdigest()


def _combo_files(records, files, run_id):
    """Join FormWatcher's inspection_file to the independently verified file inventory."""
    linked = set()
    snapshots = {}
    for index, record in enumerate(records, 1):
        if "inspection_file" not in record:
            continue  # Short historical records can have only inline observations.
        path = f"form/combo-step-{index:04d}.json"
        item, snapshot = files[path]
        linked.add(path)
        snapshots[index] = snapshot
        ref = record["inspection_file"]
        _protocol_file(ref, item, run_id)
        _require(record["kind"] in ("inspect_combo", "check_combo") and _same_json(record["index"], index)
                 and _same_json(ref["schema_version"], 1) and {"sha256", "size"} <= ref.keys())
        _require(_same_json(snapshot["schema_version"], 1) and snapshot["kind"] == "combobox_inspection"
                 and _same_json(snapshot["step_index"], index) and snapshot["target"] == record["target"]
                 and snapshot.get("run_id", run_id) == run_id)
        inspection = record["combo_inspection"]
        for key in ("record_id", "window_id"):
            _require(type(snapshot[key]) is int and snapshot[key] > 0)
            for source in (record, inspection):
                if key in source:
                    _require(_same_json(source[key], snapshot[key]))
        for key in ("items", "selected_index", "selected_text", "visible", "enabled", "read_only_verified"):
            _require(_same_json(snapshot[key], inspection[key]))
        items, selected = snapshot["items"], snapshot["selected_index"]
        _require(snapshot["read_only_verified"] is True and type(snapshot["visible"]) is bool
                 and type(snapshot["enabled"]) is bool and isinstance(items, list)
                 and len(items) <= 1000
                 and all(isinstance(text, str) and len(text) <= 4096 and "\0" not in text for text in items))
        if selected is None:
            _require(snapshot["selected_text"] is None)
        else:
            _require(type(selected) is int and 0 <= selected < len(items)
                     and snapshot["selected_text"] == items[selected])
    _require(linked == files.keys())
    return snapshots


def _resolved_steps(declarations, resolved, sources):
    """FormWatcher starts each executed record with dict(resolved_step)."""
    _require(isinstance(declarations, list) and declarations and isinstance(resolved, list))
    for index, (declared, step) in enumerate(zip(declarations, resolved, strict=True), 1):
        kind, _ = _step_identity(index, declared, step)
        for key, value in declared.items():
            if key == kind:
                continue
            if kind == "dialog" and key == "button":
                value = value.strip()
            elif kind == "dialog" and key == "key":
                value = "Escape"
            elif kind == "journal_children" and key == "kinds":
                value = [name.strip() for name in value.split(",")]
            _require(_same_json(step[key], value))
        if "record_id" in step:
            _require(type(step["record_id"]) is int and step["record_id"] > 0)
    for records in sources:
        # The watcher stops on the first issue. Even a short prefix must
        # identify the exact controls and columns resolved before execution.
        _require(isinstance(records, list) and len(records) <= len(resolved))
        for step, record in zip(resolved, records):
            _require(all(_same_json(record[key], value) for key, value in step.items()))
            for key in ("record_id", "element_class", "column", "column_class", "column_window"):
                _require(key not in record or key in step)


def _operation_files(folder, platform, protocol, *, native, inputs):
    """Index the linked operations once for both file completeness and test results."""
    operations = None
    window = None
    description = created = None
    resolved = None
    combos = {}
    if protocol is not None:
        operations = {}
        for op in protocol.get("operations", []):
            name = op["name"]
            _require(isinstance(name, str) and name and name not in operations and op["status"] in VERDICTS
                     and op.get("run_id", folder.name) == folder.name)
            operations[name] = op
    for index, item in enumerate(platform.get("result_files", [])):
        if native and item.get("path", "").casefold() == "form/description.json":
            _require(description is None)
            description = _evidence(folder, item, "form/description.json", read=_json)
            _require(isinstance(description, dict) and description.get("run_id", folder.name) == folder.name)
            continue
        if native and item.get("path", "").casefold() == "form/created-description.json":
            _require(created is None)
            created = _evidence(folder, item, "form/created-description.json", read=_json)
            _require(isinstance(created, dict) and created.get("run_id", folder.name) == folder.name)
            continue
        if native and item.get("path", "").casefold() == "form/steps.json":
            _require(resolved is None)
            resolved = _evidence(folder, item, "form/steps.json", read=_json)
            _require(isinstance(resolved, list))
            continue
        if native and item.get("path", "").casefold() == "form/form-window.json":
            # Even a blocked session can have a linked watcher record.
            _require(window is None)
            window = _evidence(folder, item, "form/form-window.json", read=_json)
            _require(window["run_id"] == folder.name)
            wait = mapping(mapping(platform.get("open")).get("registration_wait"))
            if wait.get("acquired") is False:
                # FormWatcher.run writes these request fields in finally even
                # when stopped before the ERT open marker. No inspection ran.
                _require(window.keys() <= {"run_id", "click_requested", "actions_requested"})
            continue
        if native and re.fullmatch(r"form/combo-step-[0-9]{4,}\.json", item.get("path", ""), re.IGNORECASE):
            path = item["path"]
            _require(path not in combos)
            combos[path] = item, _evidence(folder, item, read=_json)
            continue
        partial = item.get("complete") is False
        if partial:
            if item.get("sha256_matches") is False:
                _require(platform["status"] == BLOCKED and item["exists"] is True)
            # run77._platform_run lets tests judge an expected write failure.
            # No other operation can lend its failure to an incomplete file.
            op = (operations or {}).get(item.get("operation"))
            _require(platform["status"] == BLOCKED or (op and op["status"] in (FAILED, BLOCKED)))
            if item.get("exists") is False:
                _require(item.get("run_id", folder.name) == folder.name and item.get("sha256") is None
                         and _same_json(item.get("size_bytes", 0), 0))
                if "path" in item:
                    path = _evidence_path(folder, item)
                    _require(not path.exists())
                    path.inputs.absent.add(path)
                continue
        simulation = platform.get("backend") == "simulation"
        if simulation:
            _require(item["path"].startswith("results/"))
        # _persist_results can finish writing zero bytes. Only ordinary
        # simulation outputs here have that contract, not the form record above.
        _evidence(folder, item, complete=not partial, allow_empty=partial or simulation)
        if simulation and protocol is not None:
            # Only the hash-matched scenario can supply this declaration.
            spec = protocol["result_files"][index]
            if spec.get("expected_sha256") is None:
                _require(item["sha256"] == _simulation_digest(spec))
    if native:
        result = (operations or {}).get("result", {})
        sources = [source["steps"] for source in (result, mapping(window)) if "steps" in source]
        declarations = mapping(inputs.get("parameters")).get("steps")
        if resolved is not None:
            _resolved_steps(declarations, resolved, sources)
        inspection = window if window is not None else mapping((operations or {}).get("open")).get("form")
        for records in sources or [[]]:
            snapshots = _combo_files(records, combos, folder.name)
            _control_steps(records, resolved, inspection, description, created, snapshots, declarations)
    return operations, window, description


def _png_size(path):
    """Read only IHDR. Never allocate an image from dimensions supplied by a report."""
    header = path.inputs.read(path, limit=33)[:33]
    _require(len(header) == 33 and header[:16] == PNG_SIGNATURE + b"\0\0\0\rIHDR"
             and zlib.crc32(header[12:29]) == int.from_bytes(header[29:33], "big"))
    width, height = (int.from_bytes(header[i:i + 4], "big") for i in (16, 20))
    _require(width > 0 and height > 0)
    return [width, height]


def _masked_area(masks, width, height, left=0, top=0):
    """Area of the clipped union, without allocating a grid of untrusted PNG dimensions."""
    events = []
    for mask in masks:
        x, y, w, h = (mask[k] for k in ("x", "y", "width", "height"))
        _require(all(type(n) is int for n in (x, y, w, h)) and w > 0 and h > 0)
        x1, x2 = max(left, x), min(left + width, x + w)
        y1, y2 = max(top, y), min(top + height, y + h)
        if x1 < x2 and y1 < y2:
            events.extend(((x1, 1, y1, y2), (x2, -1, y1, y2)))
    if not events:
        return 0
    # Sweep vertical edges. A segment tree counts overlapping rectangles
    # once, in O(n log n) time and O(n) space for n masks.
    ys = sorted({y for _, _, low, high in events for y in (low, high)})
    count = [0] * (4 * len(ys))
    length = [0] * len(count)

    def update(node, lo, hi, low, high, delta):
        if low <= ys[lo] and ys[hi] <= high:
            count[node] += delta
        else:
            mid = (lo + hi) // 2
            if low < ys[mid]:
                update(node * 2, lo, mid, low, high, delta)
            if high > ys[mid]:
                update(node * 2 + 1, mid, hi, low, high, delta)
        length[node] = (ys[hi] - ys[lo] if count[node] else
                        0 if hi == lo + 1 else length[node * 2] + length[node * 2 + 1])

    area = 0
    previous = left
    for x, delta, low, high in sorted(events):
        area += (x - previous) * length[1]
        update(1, 0, len(ys) - 1, low, high, delta)
        previous = x
    return area


def _visual_inputs(check, declaration, capture, baseline, sizes):
    """Validate the observations used by visual77.check_capture, without rendering an image."""
    _require(_same_json([capture["width"], capture["height"]], sizes["actual"]))
    environment = capture["environment"]
    _require(all(environment.get(key) is not None for key in ENVIRONMENT_KEYS))
    if baseline is not None:
        _require(baseline["schema"] == BASELINE_SCHEMA and _same_json(baseline["schema_version"], 1)
                 and baseline["check"] == check["name"] and baseline["state"] == check["state"]
                 and baseline["window"] == check["window"]
                 and baseline["image"]["sha256"] == check["baseline"]["sha256"]
                 and _same_json(baseline.get("approved"), check["baseline"].get("approved")))
        for key, dimension in zip(("width", "height"), sizes["baseline"]):
            _require(_same_json(baseline["image"].get(key, dimension), dimension))
        _require(all(_same_json(baseline["environment"][key], environment[key]) for key in ENVIRONMENT_KEYS))
    visual = VisualCheck(**declaration)
    _require(type(visual.mask_caret) is bool and isinstance(visual.masks, list))
    expected = [parse_mask(mask, "visual") for mask in visual.masks]
    expected.extend(caret_masks(capture, baseline, visual))
    masks = check["masks"]
    _require(isinstance(masks, list))
    unknown_caret = baseline is None and visual.mask_caret and len(masks) == len(expected) + 1
    if unknown_caret:
        # An old or stale project has no authenticated approval JSON. Only a
        # single trailing baseline caret is possible, never a free-form mask.
        caret = masks[-1]
        _require(set(caret) == {"x", "y", "width", "height", "reason"}
                 and caret["reason"] == "system caret (baseline)")
        expected.append(caret)
    _require(_same_json(masks, expected))
    return not unknown_caret


def _visual_metrics(check, declaration, sizes):
    """Invariants of visual77.compare, independent of the two saved verdicts."""
    baseline, actual = sizes["baseline"], sizes["actual"]
    equal = baseline == actual
    width, height = map(max, zip(baseline, actual))
    _require(_same_json(check["size"], dict(baseline=baseline, actual=actual, equal=equal))
             and sizes["diff"] == [width, height] and _same_json(check["pixels"], width * height))
    tolerance = declaration["channel_tolerance"]
    allowed = declaration["max_diff_pixels"]
    _require(type(tolerance) is int and 0 <= tolerance <= 255 and type(allowed) is int and allowed >= 0
             and _same_json(check["tolerance"], dict(channel=tolerance, max_diff_pixels=allowed)))
    masked, different, delta = check["masked_pixels"], check["diff_pixels"], check["max_channel_delta"]
    _require(all(type(n) is int and n >= 0 for n in (masked, different, delta))
             and masked + different <= check["pixels"] and delta <= 255)
    # Outside the intersection each unmasked pixel differs, regardless of tolerance.
    overlap = min(baseline[0], actual[0]) * min(baseline[1], actual[1])
    _require(masked + different >= check["pixels"] - overlap)
    _require(masked == _masked_area(check["masks"], width, height))
    if masked == check["pixels"]:
        _require(delta == 0)
    _require((different or delta <= tolerance) and (not equal or not different or delta > tolerance))
    if check["files"]["baseline"]["sha256"] == check["files"]["actual"]["sha256"]:
        _require(different == delta == 0)
    box = check["diff_box"]
    if different:
        x, y, w, h = (box[k] for k in ("x", "y", "width", "height"))
        _require(all(type(n) is int for n in (x, y, w, h)) and x >= 0 and y >= 0 and w > 0 and h > 0
                 and x + w <= width and y + h <= height and different <= w * h
                 and (different > 1 or w == h == 1))
        _require(different <= w * h - _masked_area(check["masks"], w, h, x, y))
    else:
        _require(box is None)
    _require(check["status"] == (PASSED if equal and different <= allowed else FAILED))


def _visual(folder, declarations, visual, captures, baselines):
    checks = visual["checks"]
    _require(checks)
    linked = "inputs_sha256" in visual
    if linked:
        _require(visual["inputs_sha256"] == _visual_digest(checks, captures))
    confirmed = True
    for check, declaration in zip(checks, declarations, strict=True):
        _require(check["status"] in VERDICTS and all(check[key] == declaration[key]
                                                    for key in ("name", "state", "window")))
        if check["status"] == BLOCKED:
            continue
        capture = next(c for c in captures if (c["state"], c["window"]) == (check["state"], check["window"]))
        files = check["files"]
        _require(capture["stable"] is True and not capture.get("error")
                 and check["capture"]["path"] == capture["file"]["path"]
                 and check["capture"]["sha256"] == capture["file"]["sha256"] == files["actual"]["sha256"]
                 and check["baseline"]["sha256"] == files["baseline"]["sha256"])
        prefix = f'visual/{check["name"]}/'
        sizes = {role: _evidence(folder, files[role], prefix + role + ".png", read=_png_size)
                 for role in ("baseline", "actual", "diff")}
        stored = _evidence(folder, files["result"], prefix + "result.json", read=_json)
        _require(_same_json(stored, {k: v for k, v in check.items() if k != "files"}))
        known_masks = _visual_inputs(check, declaration, capture, baselines.get(check["name"]), sizes)
        if not known_masks and not linked:
            confirmed = False
        _visual_metrics(check, declaration, sizes)
    statuses = [check["status"] for check in checks]
    _require(visual["status"] == (BLOCKED if BLOCKED in statuses else FAILED if FAILED in statuses else PASSED))
    return confirmed


def _record_facts(observed, key, facts):
    """Merge partial observations only where they agree on all shared fields."""
    previous = observed.setdefault(key, {})
    if any(not _same_json(previous[k], v) for k, v in facts.items() if k in previous):
        return False
    previous.update(facts)
    return True


def _test_declaration(test, row):
    """_judge_tests copies the effective declaration before adding observations."""
    fields = {"name", "command", "description", "expect", "expect_value", "expect_json", "json_labels"}
    _require("expect_json_file" not in row and test.keys() <= fields
             and _same_json(test, {key: row[key] for key in fields.intersection(row)}))
    _require(test["expect"] in VERDICTS and row["status"] in VERDICTS)
    if "expect_json" in test:
        _require(test["expect"] == PASSED and "expect_value" not in test and "value" not in row)
    else:
        _require("json_labels" not in test)
    # operation_status is only emitted alongside a structured comparison.
    # In that case the command passed even if comparison subsequently blocked.
    if "structured" in row:
        _require("expect_json" in test and row["operation_status"] == PASSED
                 and row["value_met"] is True and mapping(row["structured"])
                 and row["status"] in (PASSED, BLOCKED))
    else:
        _require("operation_status" not in row)


def _tests(folder, declarations, stage, operations, *, legacy_simulation=False):
    if stage["status"] == SKIPPED or not declarations:
        _require(not stage.get("tests") and not stage["evidence"])
        return stage["status"]
    rows = stage["tests"]
    _require(len(rows) == len(declarations))
    evidence = []
    observed = {}
    fallbacks = {}
    ambiguous = False
    # Before operation_name was recorded, a missing command could select a
    # different operation for each test. A match on a test whose name equals
    # its command establishes that the command itself existed.
    unnamed = legacy_simulation and not any("operation_name" in row for row in rows)
    known_commands = {test["command"] for test, row in zip(declarations, rows)
                      if test["command"] == test["name"] and "value_met" in row}
    by_test = {}
    for i, (test, row) in enumerate(zip(declarations, rows), 1):
        _test_declaration(test, row)
        name = row.get("operation_name", test["command"])
        _require(name in (test["command"], test["name"]))
        op = None
        if operations is not None:
            op = operations.get(test["command"]) or operations.get(test["name"])
            if "operation_name" in row:
                _require(op and op["name"] == name)
        structured = mapping(row.get("structured"))
        if op is not None:
            # _judge_tests copies the command diagnostics, then appends the
            # JSON comparison diagnostics even when that comparison blocks.
            diagnostics = op.get("diagnostics", [])
            extra = structured.get("diagnostics", [])
            _require(isinstance(diagnostics, list) and isinstance(extra, list)
                     and _same_json(row["diagnostics"], diagnostics + extra))
            if structured:
                _require(op["status"] == PASSED)
        actual = None
        file = structured.get("result")
        if file is not None:
            path = f"structured/test-{i:04d}.actual.json"
            _require(file["run_id"] == folder.name and file["operation"] == test["command"]
                     and file["size_bytes"] <= structured77.MAX_BYTES)
            empty_blocked = (row["status"] == structured.get("status") == BLOCKED
                             and any(d.get("code") == "json_result_missing" for d in structured["diagnostics"]))
            actual = _evidence(folder, file, path, read=_structured_text, allow_empty=empty_blocked)
            if operations is not None:
                _require(op and op["status"] == PASSED and actual == op.get("value"))
            evidence.append(file)
        if operations is None and "value_met" in row:
            # No linked operation list (old report or changed scenario).
            # A structured comparison can block after the operation passed.
            fallback = name != test["command"]
            _require(fallbacks.setdefault(test["command"], fallback) == fallback)
            facts = {"status": row["operation_status"] if structured else row["status"]}
            if actual is not None or "value" in row:
                facts["value"] = actual if actual is not None else row["value"]
                # A single invocation also has a single str(value). Preserve
                # that fact when only the test rows survive a scenario edit.
                facts["value_text"] = str(facts["value"])
            may_differ = unnamed and name not in known_commands
            if may_differ:
                _require(_record_facts(by_test, (name, test["name"]), facts))
            if not _record_facts(observed, name, facts):
                _require(may_differ)
                ambiguous = True
        if row["status"] == BLOCKED:
            _require(stage["status"] == BLOCKED)
            if structured:
                _require(structured["status"] == BLOCKED and row["expectation_met"] is False)
                continue
            if "value_met" not in row:  # No matching operation.
                _require(op is None and row["expectation_met"] is False)
                continue
        # _judge_tests always writes the value for a matched ordinary
        # operation, including explicit JSON null. Only structured tests
        # keep it separately. Missing evidence cannot match the text "None".
        value = row["value"] if "expect_json" not in test else actual
        if operations is not None:
            _require(op and op["status"] == row["status"])
            if "expect_json" not in test:
                _require(_same_json(value, op.get("value")))
                # _judge_tests uses the operation's spelling. JSON equality
                # alone ignores signed zero and the insertion order of keys.
                value = op.get("value")
        value_met = "expect_value" not in test or str(value) == test["expect_value"]
        _require(row["value_met"] is value_met)
        met = test["expect"] == row["status"] and value_met
        if "expect_json" in test and row["status"] == PASSED:
            _require(actual is not None)
            judged = structured77.compare(structured77.parse(test["expect_json"]), structured77.parse(actual),
                                          test.get("json_labels"))
            _require(all(_same_json(structured[k], v) for k, v in judged.items())
                     and _same_json(structured["diagnostics"], judged["differences"]))
            met &= judged["status"] == PASSED
        else:
            _require(not structured)
        _require(row["expectation_met"] is met)
    _require(_same_json(evidence, stage["evidence"]))
    expected = (BLOCKED if any(row["status"] == BLOCKED for row in rows) else
                PASSED if all(row["expectation_met"] for row in rows) else FAILED)
    _require(stage["status"] == expected)
    return None if ambiguous else expected


def _boolean(record, key):
    value = record.get(key)
    _require(value is None or type(value) is bool)
    return value


def _owned(trace, run_id, *, checked=False):
    _require(_same_json(trace["schema_version"], 1) and trace["run_id"] == run_id
             and isinstance(trace["events"], list))
    # StartupTrace.note publishes these milestones once and in order. Older
    # traces can omit milestones, but cannot reverse or duplicate them.
    order = (*BEFORE_ACTIVATION, *OPENING, "initialize_permitted", "initialize_started", "initialize_finished")
    events = {}
    last = -1
    for event in trace["events"]:
        stage = event.get("stage")
        if stage in order:
            index = order.index(stage)
            _require(index > last)
            last = index
            events[stage] = event
    server = events.get("server_owned")
    proxy = events.get("proxy_verified")
    if server is None:
        _require(proxy is None)
        return False
    verified = server.get("ownership_verified") is True and type(server.get("pid")) is int and server["pid"] > 0
    _require(verified or (not checked and proxy is None))
    if not verified:
        return False
    # Older traces have only the PID. Where present, the retained server
    # must be a child of this debugger and cannot predate its creation.
    for key in ("creation_filetime", "debugger_creation_filetime", "parent_pid"):
        if key in server:
            _require(type(server[key]) is int and server[key] > 0)
    if "creation_filetime" in server and "debugger_creation_filetime" in server:
        _require(server["creation_filetime"] >= server["debugger_creation_filetime"])
    debugger = events.get("debugger_created", {})
    if "pid" in debugger and "parent_pid" in server:
        _require(_same_json(debugger["pid"], server["parent_pid"]))
    processes = {server["pid"]}
    for event in (debugger, events.get("client_created", {})):
        if "pid" in event:
            _require(type(event["pid"]) is int and event["pid"] > 0 and event["pid"] not in processes)
            processes.add(event["pid"])
    if "parent_pid" in server:
        _require(server["parent_pid"] not in (server["pid"], events.get("client_created", {}).get("pid")))
    if proxy is not None:
        _require(_same_json(proxy["pid"], server["pid"]))
        if "tid" in proxy:
            # concurrent77.validate_proxy excludes the unverified STA sentinel.
            _require(type(proxy["tid"]) is int and proxy["tid"] > 0 and proxy["tid"] != 65535)
    return True


def _startup(folder):
    path = folder / "native" / "startup.json"
    if not path.exists():
        folder.inputs.absent.add(path)
        return None
    trace = _json(path)
    _require(isinstance(trace, dict))
    return trace


def _startup_facts(result, folder):
    """Keep the same independent trace facts if the launcher exits without a protocol."""
    trace = _startup(folder)
    if trace is not None:
        if _owned(trace, folder.name):
            result["one_c_started"] = True
        if trace.get("status") == "cancelled":
            result["cancelled"] = True
    return trace


def _session_startup(folder, protocol):
    """Reconcile the trace published by session77 with its copy in the protocol."""
    embedded = mapping(protocol.get("open")).get("startup")
    separate = _startup(folder)
    if embedded is not None and separate is not None:
        if embedded.get("publication_error") and protocol["status"] == BLOCKED:
            # A failed final publication can leave the preceding atomic snapshot.
            _owned(separate, folder.name)
            _require(_same_json(separate["events"], embedded["events"][:len(separate["events"])]))
        else:
            _require(_same_json(embedded, separate))
    trace = embedded if embedded is not None else separate
    if trace is None:
        return {}, False
    return trace, _owned(trace, folder.name, checked=protocol["platform_checked"] or protocol["status"] == PASSED)


def _protocol_file(item, stored, run_id):
    # NativeBackend re-evidences the launcher's declarations. Adapters
    # use either size or size_bytes and may omit optional file metadata.
    _require(item.get("run_id", run_id) == run_id and item.get("path") == stored.get("path")
             and item.get("operation") == stored.get("operation"))
    if stored.get("sha256_matches") is False:
        # NativeBackend maps the launcher's expected digest to file_evidence
        # of the actual bytes. The reader still hashes those bytes separately.
        _require(stored["complete"] is False and hash_value(item["sha256"])
                 and item["sha256"] != stored["sha256"])
    else:
        _require(item.get("complete") is stored.get("complete"))
        if "sha256" in item:
            _require(item["sha256"] == stored["sha256"])
    for key in ("size", "size_bytes"):
        if key in item:
            _require(type(item[key]) is int and item[key] == stored["size_bytes"])
    for key in ("name", "exists", "operation", "package", "package_status"):
        if key in item:
            _require(type(item[key]) is type(stored[key]) and item[key] == stored[key])


def _clean_exit(shutdown):
    return (_same_json(shutdown.get("server_exit_code", 0), 0)
            and _same_json(shutdown.get("issues", []), []))


def _stop_reason(record, cancelled, timeout):
    reason = record.get("reason")
    if reason == "cancelled":
        _require(cancelled is True)
    for phase in (*PHASES, "total"):
        if reason == phase + "_timeout":
            _require(timeout == phase)


def _simulation_stop(report, platform, cancelled, timeout):
    # SimulationBackend._stop enters cancel only for caller cancellation.
    # Timeouts go straight to shutdown. Either can precede a later MD error.
    _require(timeout in (None, "open", "calculation", "total") and not (timeout and cancelled))
    for record in (report, platform):
        if record.get("reason") in ("compilation_failed", "database_path_missing",
                                    "shutdown_error", "artifact_write_error"):
            _require(platform["status"] in (BLOCKED, FAILED) and not (cancelled or timeout))


def _native_stop(folder, report, platform, protocol, startup, cancelled, timeout):
    opening = mapping(protocol.get("open"))
    # startup_wait_ms can expire on opening or on the overall session
    # budget. Mapping a debugger timeout to "open" loses that distinction.
    refused = mapping(opening.get("registration_wait")).get("acquired") is False

    def check_phase(phase):
        _require(NATIVE_PHASES.get(phase, phase) == timeout)
        if refused:
            _require(phase in (None, "open", "session", "total"))

    check_phase(protocol.get("native_timeout_phase", timeout))
    _stop_reason(protocol, cancelled, timeout)
    for record in (report, platform, protocol):
        if record.get("reason") == "compilation_failed":
            _require(protocol["status"] == FAILED and protocol["load"]["status"] == FAILED)
    # session77.open_windows writes this diagnostic even if enumeration
    # itself failed. Neither the windows nor the raw error belong in a reply.
    snapshot = folder / "native" / "open-timeout-windows.json"
    if snapshot.is_file():
        _require(_same_json(_json(snapshot), opening["timeout_windows"]))
    else:
        folder.inputs.absent.add(snapshot)
    if "timeout_windows" in opening:
        evidence = opening["timeout_windows"]
        _require(timeout == "open" and protocol.get("native_timeout_phase", "open") == "open"
                 and evidence["run_id"] == folder.name
                 and (isinstance(evidence.get("windows"), list) != isinstance(evidence.get("error"), str))
                 and mapping(opening.get("registration_wait")).get("acquired", True) is True)
    for issue in mapping(protocol.get("shutdown")).get("issues", []):
        if isinstance(issue, str) and issue.startswith("timeout_phase: "):
            phase = issue.removeprefix("timeout_phase: ")
            check_phase(phase)
            _require(protocol.get("native_timeout_phase", phase) == phase)
    if startup.get("status") == "cancelled":
        _require(cancelled is True)
    if (cancelled or timeout or startup.get("status") in ("blocked", "cancelled")
            or startup.get("error") or startup.get("publication_error")
            or protocol.get("marker_read_failure") or protocol.get("initialize_permit_error")):
        # A later configuration diagnosis can reclassify the stage. It
        # cannot turn the launcher's own stop into a successful protocol.
        _require(protocol["status"] == BLOCKED and protocol["platform_checked"] is False)
    if protocol["platform_checked"] or protocol["status"] == PASSED:
        _require(startup.get("status", "ready") == "ready")


def _startup_limits(report, platform, protocol, deadlines):
    """Use the budgets actually passed to session77, including time spent on the copy."""
    opening = mapping(protocol.get("open"))
    effective = mapping(protocol.get("platform_identity")).get("deadlines_effective")
    _require(_same_json(effective, report["platform"].get("deadlines_effective")))
    if effective is not None and ("input_version" in report or "sources" in effective):
        # Waiting for a copy can change the budgets but never their sources.
        _require(_same_json(effective.get("sources"), deadlines.get("sources")))
    if effective is None:
        effective = {}
    _require(isinstance(effective, dict))
    copy_wait = mapping(platform.get("base_copy")).get("wait")
    spent = _seconds(copy_wait["elapsed_s"]) if copy_wait else 0
    rounding = HALF_MS if copy_wait else 0
    limits = {}
    for key in ("open_timeout_s", "total_timeout_s"):
        # The copy duration in run.json is rounded to milliseconds. Both
        # launcher budgets subtract the same unrounded duration.
        budget = _seconds(deadlines[key]) if key in deadlines else math.inf
        remaining = _seconds(effective[key]) if key in effective else None
        if key == "open_timeout_s" and "startup_deadline_s" in opening:
            startup = _seconds(opening["startup_deadline_s"])
            _require(remaining is None or remaining == startup)
            remaining = startup
        if remaining is not None:
            _require(remaining > 0 and remaining <= budget)
            if key in deadlines:
                _require(abs((budget - remaining) - spent) <= rounding + math.ulp(budget))
            limits[key] = remaining
        else:
            limits[key] = budget - max(0, spent - rounding)
    if effective:
        for key in ("calculation_timeout_s", "shutdown_timeout_s", "cancel_timeout_s", "reindex_timeout_s"):
            if key in effective and key in deadlines:
                _require(_seconds(effective[key]) == deadlines[key])
        if all(k in effective and k in deadlines for k in limits):
            opening_cost, total_cost = (deadlines[k] - effective[k] for k in limits)
            _require(abs(opening_cost - total_cost) <= 2 * math.ulp(deadlines["total_timeout_s"]))
    # Reindexing may extend opening the base. It never extends registration.
    startup_limit = min(limits.values())
    reindex = opening.get("reindex_expected")
    if reindex is not None:
        _require(type(reindex) is bool and mapping(opening.get("base_trace")).get("interrupted", reindex) is reindex)
    extra = _seconds(deadlines.get("reindex_timeout_s", 0))
    full = limits["open_timeout_s"] + (0 if reindex is False else extra)
    if "deadline_s" in opening:
        recorded = _seconds(opening["deadline_s"])
        _require(recorded > 0 and recorded <= full)
        if reindex is not None and ("startup_deadline_s" in opening or "open_timeout_s" in effective):
            _require(recorded == full)
        full = recorded
    total = limits["total_timeout_s"]
    return min(startup_limit, full), min(full, total), total


def _before_registration(protocol, startup, durations):
    """A queue refusal precedes the process baseline, debugger and first ERT command."""
    opening, shutdown = protocol["open"], mapping(protocol.get("shutdown"))
    _require(not startup.get("events") and startup.get("waiting_for", "registration") == "registration"
             and startup.get("status") != "ready" and not opening.get("startup_s")
             and opening.get("elapsed_s") is None and not protocol.get("captures")
             and shutdown.get("server_exit_code") is None and not shutdown.get("observed_after_exit")
             and shutdown.get("poll_rounds") is None and durations.get("shutdown") is None)
    # stage4_launcher77.interpret can leave a blocked placeholder for each
    # missing command. Even a failed operation with a value is not one.
    load = protocol.get("load")
    if load is not None:
        _require(load.get("status", BLOCKED) == BLOCKED and not load.get("diagnostics") and load.get("value") is None)
    for op in protocol.get("operations", []):
        _require(op["status"] == BLOCKED and not op.get("diagnostics") and op.get("value") is None
                 and op.get("expectation_met") is None
                 and not op.keys() & {"form", "form_issues", "steps", "actions", "click", "posting"})


def _startup_measurements(times, events, elapsed):
    """session77 samples each duration immediately before publishing its milestone."""
    for field, milestone in (("ownership", "server_owned"), ("debugger_ready", "debugger_commands")):
        if times.get(field) is None:
            continue
        value = _seconds(times[field])
        _require(value >= elapsed)
        elapsed = value
        earlier = BEFORE_ACTIVATION[:BEFORE_ACTIVATION.index(milestone)]
        for event in events:
            if "observed_s" not in event:
                continue
            stage, observed = event["stage"], event["observed_s"]
            if stage in earlier:
                _require(observed - HALF_US <= value + HALF_MS)
            elif stage in BEFORE_ACTIVATION or stage in OPENING or stage.startswith("initialize_"):
                _require(value - HALF_MS <= observed + HALF_US)
    return elapsed


def _native_timing(report, platform, protocol, startup):
    deadlines = _deadlines(report)
    limit, open_limit, total_limit = _startup_limits(report, platform, protocol, deadlines)
    opening = mapping(protocol.get("open"))
    # Some older adapters have only the platform stage's measurements.
    durations = protocol.get("phase_durations_s", platform.get("phase_durations_s", {}))
    if "phase_durations_s" in protocol:
        _require(_same_json(durations, platform.get("phase_durations_s")))
    completed = protocol["platform_checked"] or protocol["status"] != BLOCKED
    elapsed = 0
    if "registration_wait" in opening:
        wait = opening["registration_wait"]
        if wait is None:
            _require(not completed)
        else:
            _require(type(wait["acquired"]) is bool and (wait["acquired"] or not completed))
            if not wait["acquired"]:
                _before_registration(protocol, startup, durations)
            # Older queue refusals only recorded acquisition.
            if wait["acquired"] or "elapsed_s" in wait:
                elapsed = _wait_seconds(wait)
    # StartupTrace starts before the registration wait. note() adds the
    # stage to seen *before* the deadline guard, so activation_ready itself
    # no longer has the short debugger deadline.
    previous = before_poll = 0
    for event in startup.get("events", []):
        stage = event.get("stage")
        if "observed_s" not in event:
            continue
        observed = _seconds(event["observed_s"])
        _require(observed >= previous and observed + HALF_US >= elapsed - HALF_MS)
        previous = observed
        # The session loop samples the start of a poll before observing
        # proxy and Initialize markers. Only earlier events are guaranteed
        # to precede the start of the measured shutdown interval.
        if stage in BEFORE_ACTIVATION or stage in ("activation_ready", "client_created"):
            before_poll = observed
        if completed:
            # All trace publications are guarded by the session deadline.
            # Initialize markers may be observed after the first ERT command,
            # at which point the shorter opening deadline no longer applies.
            bound = limit if stage in BEFORE_ACTIVATION else open_limit if stage in OPENING else total_limit
            _require(observed - HALF_US < bound)
    # Acquisition can finish late. The guard before launching the debugger
    # then refuses to start. Such a blocked report remains readable.
    elapsed = _startup_measurements(mapping(opening.get("startup_s")), startup.get("events", []), elapsed)
    if completed:
        _require(elapsed - HALF_MS < limit)
    # Session duration includes cleanup. Only the observed shutdown portion
    # uses shutdown_timeout_s, and a fast exit can leave it unobserved.
    shutdown = durations.get("shutdown")
    if shutdown is not None:
        _seconds(shutdown)
        if completed and "shutdown_timeout_s" in deadlines:
            _require(shutdown - HALF_MS < _seconds(deadlines["shutdown_timeout_s"]))
    if durations.get("session") is not None:
        session = _seconds(durations["session"])
        _require(session >= elapsed and session + HALF_MS >= previous - HALF_US)
        if shutdown is not None:
            # Wait, ownership and readiness overlap. Shutdown is subsequent.
            # Each of the three millisecond readings is independently rounded.
            earliest = max(0, elapsed - HALF_MS, before_poll - HALF_US)
            _require(session >= shutdown and session + HALF_MS >= earliest + max(0, shutdown - HALF_MS))


def _posting(op):
    """Check fixture77.operation's numeric pair, including expected posting failures."""
    unpost = op["name"].startswith("unpost-")
    success = "1|0" if unpost else "1|1"
    passed = op["status"] == PASSED
    if passed:
        _require(op.get("value") == success and op["diagnostics"] == [])
    if "posting" not in op:
        # Only a fixture error can make fixture77.operation return before
        # recording the numeric pair. The value alone is not evidence.
        _require(not passed and op.get("fixture_errors"))
        return
    evidence = op["posting"]
    returned, posted, errors = evidence["returned"], evidence["posted"], evidence["errors"]
    _require(isinstance(errors, list) and all(isinstance(error, str) for error in errors))
    for bit in (returned, posted):
        _require(bit is None or (type(bit) is int and bit in (0, 1)))
    valid = returned is not None and posted is not None
    value = f"{returned}|{posted}" if valid else None
    _require(value == op.get("value"))
    # A malformed pair without any error blocks the adapter.
    if errors or op.get("diagnostics"):
        _require(not passed)
    else:
        _require(valid and passed == (value == success))


def _form_found(inspection):
    _require(inspection["found"] is True and not inspection.get("error"))


def _layout_consistent(units):
    """Reconcile fit_units' rounded measurements with the saved layout verdict."""
    if units is None:
        return None

    def pixels(value):
        return type(value) in (int, float) and 0 <= value < math.inf

    consistent = _boolean(units, "consistent")
    for key in ("tolerance_px", "max_residual_px"):
        if key in units:
            _require(pixels(units[key]))
    worst = units.get("max_residual_px")
    if "controls" in units:
        count = units["controls"]
        _require(type(count) is int and count >= 0)
        if count == 0:
            _require(not consistent and worst is None)
    if "residuals_px" in units:
        residuals = units["residuals_px"]
        _require(isinstance(residuals, dict) and residuals
                 and units.get("controls", len(residuals)) == len(residuals)
                 and all(pixels(r) for r in residuals.values()))
        measured = max(residuals.values())
        _require(worst is None or measured == worst)
        worst = measured
    if worst is not None and "tolerance_px" in units:
        _require(consistent == (worst <= units["tolerance_px"]))
    return consistent


def _combo_matches(kind, step, record):
    inspection = record.get("combo_inspection") or {}
    if _boolean(inspection, "read_only_verified") is not True:
        _require("combo_comparison" not in record)
        return False
    _require(record.get("element_class", "COMBOBOX") == "COMBOBOX")
    if "focus_before" in inspection and "focus_after" in inspection:
        _require(_same_json(inspection["focus_before"], inspection["focus_after"]))
    if kind == "inspect_combo":
        return True
    expected, actual = step["items"], inspection["items"]
    _require(_same_json(record.get("items", expected), expected))
    _require(all(isinstance(items, list) and all(isinstance(s, str) for s in items)
                 for items in (expected, actual)))
    # As in scenario77.compare_combo, an absent item differs from an empty string.
    difference = None
    for index, (wanted, shown) in enumerate(zip_longest(expected, actual)):
        if wanted != shown:
            difference = dict(index=index, path=f"/items/{index}", expected=wanted, actual=shown,
                              expected_present=wanted is not None, actual_present=shown is not None)
            break
    comparison = record.get("combo_comparison", {})
    computed = dict(matches=difference is None, expected_count=len(expected), actual_count=len(actual),
                    first_difference=difference)
    _require(isinstance(comparison, dict) and all(_same_json(comparison[key], computed[key])
                                                  for key in comparison.keys() & computed.keys()))
    return difference is None


def _assertion_matches(kind, step, record, trip):
    """Evaluate the same saved observation for positive and negative verdicts."""
    if kind == "value":
        # An empty string is a value. A read error takes precedence.
        return ("value_error" not in trip and "value" in trip
                and trip["value"].strip() == step["text"].strip())
    if kind == "check":
        state = record.get("state")
        if state is None or "error" in state:
            return False
        key, = {"text", "checked", "enabled", "visible"}.intersection(step)
        if key == "text":
            return (state.get(key) or "").strip() == step[key].strip()
        _require(type(step[key]) is bool and (key not in state or type(state[key]) is bool))
        return state.get(key) is step[key]
    if kind == "tab":
        return record.get("tab_verified") is True
    if kind in ("inspect_combo", "check_combo"):
        return _combo_matches(kind, step, record)
    if trip.get("table_error"):
        return False
    if kind == "cell":
        return _boolean(record["action"], "committed") is True
    if kind == "total":
        return "total" in trip and trip["total"].strip() == step["text"].strip()
    if "row" not in trip or "rows" not in trip:
        return False
    _require(type(trip["rows"]) is int and type(trip["row"]) is int)
    if kind in ("add_row", "delete_row"):
        before = mapping(record.get("before")).get("rows")
        if before is None:
            return False
        _require(type(before) is int)
        return trip["rows"] == before + (1 if kind == "add_row" else -1)
    if kind == "row" and (record.get("input_ended") is False or record.get("row_focus_missing")):
        return False
    return trip[kind] == step[kind]


def _journal_window(trip, inspection):
    """The controller names the owned dialog or its frame, never a higher ancestor."""
    if "chain" in inspection:
        windows = inspection["chain"]
        _require(isinstance(windows, list) and windows)
    if "journal_hwnd" not in trip:
        return None  # Older records can lack the controller's window number.
    value = trip["journal_hwnd"]
    _require(type(value) in (int, str))
    hwnd = int(value)
    _require(hwnd != 0)
    if "chain" in inspection:
        _require(any(_same_json(hwnd, w["hwnd"]) for w in windows[:2]))
    return hwnd


def _reopen_layout_error(record):
    # FormWatcher raises before recording form_open. _control_steps checks
    # the exact error against the active description and the inspected IDs
    # and captions before this can explain a negative result.
    prefix = f"step {record['index']} (reopen 'reopen'): RuntimeError: reopened form: "
    issue = record.get("issue")
    return ("form_open" not in record and isinstance(issue, str)
            and issue.startswith((prefix + "control ", prefix + "controls missing: ")))


def _document_matches(kind, step, record, trip):
    """Apply the same document checks to successful and expected-failure steps."""
    if trip.get("journal_error"):
        return False
    if kind == "reopen":
        if _boolean(record, "closed_before_reopen") is not True:
            return False
        if "before_reopen" in record:
            # form_presence.open measures visibility. A hidden dialog
            # or frame still owns its handle and prevents reopening.
            presence = record["before_reopen"]
            windows = presence["windows"]
            _require(isinstance(windows, list) and windows and presence.get("open", False) is False
                     and all(window["exists"] is False for window in windows))
        reopened = record.get("reopened", {})
        return (not trip.get("reopen_error") and trip.get("reopen_return") == trip.get("reopen_same") == "1"
                and _boolean(reopened, "found") is True and not reopened.get("error")
                and ("units" not in reopened or _layout_consistent(reopened["units"]) is True)
                and not _reopen_layout_error(record))
    if kind == "created":
        return trip.get("journal_saved") == "1" and bool(trip.get("journal_reference"))
    if kind == "find_document":
        if step.get("open") is False:
            return trip.get("journal_match") == "1" and _boolean(record, "cursor_verified") is True
        if not _boolean(record, "existing_form_verified"):
            return False
        _require(trip["journal_opened"] == trip["journal_match"] == "1" and trip["journal_reference"])
    else:
        if not _boolean(record, "new_form_verified"):
            return False
        _require(trip["journal_new"] == "1")
        if kind in ("journal_copy", "journal_basis"):
            _require(trip[kind] == "1" and trip["journal_source"] and trip["journal_hwnd"]
                     and trip["journal_value"] and trip["journal_date"] and "journal_number" in trip
                     and trip["journal_posted"] == trip["journal_deleted"] == "0")
            if kind == "journal_basis":
                _require(trip["journal_link"] == trip["journal_source"] and trip["journal_number"]
                         and trip["journal_comment"])
    if kind in ("find_document", "create") and record.get("action"):
        _posted_key(record["action"], "Enter" if kind == "find_document" else "Insert")
    return True


def _form_readback(kind, step, record, trip):
    """Check the controller and window observations used by scenario77.judge."""
    if kind in FORM_ASSERTIONS:
        _require(_assertion_matches(kind, step, record, trip))
    elif kind == "choose":
        _require(not trip.get("table_error"))
    elif kind in DOCUMENT_STEPS:
        _require(_document_matches(kind, step, record, trip))


def _successful_trip(trip):
    _require(trip["returned"] is True and trip["complete"] is True and trip.get("diagnostics", []) == []
             and not trip.get("error") and not trip.get("exchange_error")
             and isinstance(trip.get("messages", []), list))


def _before_action(kind, step, record):
    """Check prerequisites before a dialog or merge can obscure the initial response."""
    calls = record.get("calls")
    if kind == "reopen" and calls is not None:
        # The watcher skips the closing call if the previous window is already gone.
        _require(len(calls) in (1, 2) and "reopen_close" not in calls[-1])
        for offset, call in enumerate(calls, 2 - len(calls)):
            if "number" in call:
                _require(_same_json(call["number"], record["index"] + offset * 1000))
        if len(calls) == 2:
            _require(calls[0].get("reopen_close") == "1" and not calls[0].get("reopen_error"))
    if kind not in ("cell", "add_row", "delete_row", "key", "choose"):
        return
    before = record.get("before")
    _require(calls is None or (isinstance(calls, list) and calls))
    first = calls[0] if calls else before
    if first is None:
        return  # Older records may have only the summary.
    if calls and before is not None:
        # A guarded delete can refresh the current row after ending input.
        candidates = calls if kind == "delete_row" and "row" in step else calls[:1]
        _require(any(_same_json(before, call) for call in candidates))
    for state in (first, before):
        if state is None:
            continue
        _require(not state.get("table_error"))
        if "row" in step:
            _require(not state.get("state_error") and type(step["row"]) is int
                     and _same_json(state["row"], step["row"]))
    # A declaration can name a caption. Only the resolved step identifies
    # the actual column that begin_table checked.
    if kind == "cell" and "column" in record:
        _require(first["column"].casefold() == record["column"].casefold())


def _choice_calls(step, action, calls, base, preopened):
    """Positioning replies are not included in the merged round_trip."""
    _require(not any(call.get("table_error") for call in calls))
    ready, = [call for call in calls if "choice_ready" in call]
    _require(_same_json(ready["choice_ready"], 1) and ready is not calls[-1]
             and all("choice_result" not in call for call in calls[:-1]))
    if "choice_current" in action:
        _require(_same_json(action["choice_current"], ready.get("choice_current")))
    frame = mapping(mapping(action.get("choice_window")).get("frame"))
    handles = [call["choice_hwnd"] for call in calls if "choice_hwnd" in call]
    if handles or "hwnd" in frame:
        _require(type(frame["hwnd"]) is int and _same_json(handles, [frame["hwnd"]]))
    numbered = [call for call in calls if call.get("number", 0) < 0]
    if numbered:
        stages = [5, 1, 2, 3, 4] if preopened else [1, 2, 3, 4]
        _require(_same_json([call["number"] for call in numbered], [base - n for n in stages])
                 and numbered[-2] is ready and numbered[-1] is calls[-1]
                 and "choice_hwnd" in numbered[-4] and (not preopened or numbered[0] is calls[0]))
    if "row" in step:
        # The guarded F4 path checks the row again after opening the
        # catalog popup and once more after choosing the catalog kind.
        for call in (calls[1], calls[2]):
            _require(not call.get("state_error") and _same_json(call["row"], step["row"]))


def _posted_key(event, name, window=None):
    """Check the available post_key fields, including older short summaries."""
    name, vk = FORM_KEYS[name.strip().casefold()]
    _require(event["returned"] is True and event.get("key", name) == name
             and _same_json(event.get("vk", vk), vk) and event.get("posted", True) is True
             and event.get("identity_rechecked", True) is True and "failed_stage" not in event)
    if "hwnd" in event:
        _require(type(event["hwnd"]) is int and event["hwnd"] != 0)
        if "hwnd" in mapping(window):
            _require(_same_json(event["hwnd"], window["hwnd"]))


def _selection(record, action, text, *, verified=True):
    """Match select_item's unique exact match and verify_selection's readback."""
    _require(action.get("selection_verified", verified) is verified)
    for flag, kind in (("combo", "COMBOBOX"), ("listbox", "LISTBOX")):
        if flag in action:
            _require(action[flag] is True and record.get("element_class", kind) == kind)
    _require(not ("combo" in action and "listbox" in action))
    before, after = action.get("before", {}), action.get("after", {})
    for state in (before, after):
        if "index" in state:
            selected = state["index"]
            _require(type(selected) is int and selected >= -1)
            if selected == -1:
                _require(state.get("text") is None)
            elif "items" in state:
                items = state["items"]
                _require(isinstance(items, list) and selected < len(items)
                         and state.get("text", items[selected]) == items[selected])
    index = action.get("selected_index", after.get("index") if verified else None)
    if "items" in before:
        items = before["items"]
        _require(isinstance(items, list) and items.count(text) == 1)
        found = items.index(text)
        if index is None and "selected_index" not in action:
            index = found
        _require(_same_json(index, found))
    if "selected_index" in action or index is not None or (verified and "index" in after):
        _require(type(index) is int and index >= 0)
    if verified:
        _require(_same_json(after.get("index", index), index) and after.get("text", text) == text)
    elif index is not None and "index" in after and "text" in after:
        # verify_selection derives the flag from these two observations.
        _require(not (_same_json(after["index"], index) and after["text"] == text))
    if verified and "items" in after:
        items = after["items"]
        _require(isinstance(items, list) and type(index) is int and index < len(items) and items[index] == text)
    if "index" in before and index is not None:
        unchanged = _same_json(before["index"], index)
        _require((verified or not unchanged) and action.get("unchanged", unchanged) is unchanged
                 and action.get("notification_sent", not unchanged) is (not unchanged))


def _cell_input(record, action, text):
    """Typing, focus and Enter must refer to the same editor."""
    typing = action.get("typing", {})
    _require(action.get("committed", True) is True and typing.get("typed", True) is True
             and typing.get("text", text) == text and "failed_stage" not in typing)
    handles = [item[key] for item, key in ((action, "target"), (action, "hwnd"), (typing, "hwnd"),
                                           (action.get("focus_before", {}), "hwnd"),
                                           (action.get("focus_before_enter", {}), "hwnd")) if key in item]
    _require(all(type(hwnd) is int and hwnd != 0 and hwnd == handles[0] for hwnd in handles))
    for check in typing.get("focus_checks", []):
        _require(check["matches"] is True)
        if handles:
            _require(_same_json(check["focus"]["hwnd"], handles[0]))
    editor = action.get("editor_before", {})
    expected = record.get("column_window", action.get("expected_editor", editor.get("id")))
    _require(_same_json(action.get("expected_editor", expected), expected)
             and _same_json(editor.get("id", expected), expected)
             and editor.get("visible", True) is True and editor.get("enabled", True) is True)
    _posted_key(action, "Enter")


def _menu_selection(step, action):
    """Match button_menu77.select_index, including separators in the physical index."""
    _require(action.get("menu_closed") is True and "menu_cleanup_error" not in action)
    if "opens" in step:
        _require("item" in step and action["opened_frame"]["text"] == step["opens"])
    else:
        _require("opened_frame" not in action)
    if "menu_items" not in action:
        # Short records may only confirm that the menu closed.
        _require("selected_index" not in action)
        return
    items = action["menu_items"]
    _require(isinstance(items, list) and len(items) <= 1000)
    titles, matches = [], []
    for index, entry in enumerate(items):
        _require(isinstance(entry["text"], str) and type(entry["separator"]) is bool)
        if entry["separator"]:
            continue
        titles.append(entry["text"])
        if entry["text"] == step.get("item"):
            matches.append(index)
    if "items" in step:
        _require(_same_json(titles, step["items"]))
    if "item" in step:
        index, = matches
        _require(items[index]["enabled"] is True and items[index]["submenu"] is False
                 and _same_json(action["selected_index"], index))
    else:
        _require("selected_index" not in action)  # The watcher pressed Escape.


def _chain_action(chain):
    # The watcher retains the same action on the initiating step and the
    # last dialog. Short records may omit details in either copy.
    action = chain[-1].get("action", {})
    if len(chain) > 1 and "action" in chain[0]:
        first = chain[0]["action"]
        _require(all(_same_json(first[k], action[k]) for k in first.keys() & action.keys() - {"returned"}))
        action = {**first, **action}
    return action


def _action_intent(step, chain):
    """Check available action details even when the final reply is on a dialog."""
    record = chain[0]
    kind = record["kind"]
    if kind not in ("click", "menu", "input", "select", "cell", "key", "add_row", "delete_row"):
        return
    action = _chain_action(chain)
    _require("failed_stage" not in action and action.get("requested", True) is True
             and action.get("identity_rechecked", True) is True)
    if kind in ("click", "menu"):
        _require(action.get("found", True) is True and action.get("message", "BM_CLICK") == "BM_CLICK")
        if kind == "menu":
            _menu_selection(step, action)
        return
    if kind in ("key", "add_row", "delete_row"):
        name = {"add_row": "Insert", "delete_row": "Delete"}.get(kind, step[kind])
        _posted_key(action, name)
        return
    text = step["text"]
    _require(isinstance(text, str) and record.get("text", text) == text and action.get("text", text) == text)
    if kind == "select":
        _selection(record, action, text)
    elif kind == "cell":
        _cell_input(record, action, text)
    else:
        # Empty input sends one Backspace. A masked editor may format the
        # displayed value, so text_typed is not the requested character stream.
        count = max(1, len(text))
        _require(action.get("found", True) is True and _same_json(action.get("characters_sent", count), count))
        # FormWindow.left completes the input only when neither the field
        # nor its editor retains focus. A missing focus is a valid outcome.
        focus = action.get("focus_after")
        if focus is not None:
            hwnd = focus["hwnd"]
            _require(type(hwnd) is int and hwnd != 0)
            for key in ("target", "field"):
                recipient = action.get(key, {})
                if "hwnd" in recipient:
                    _require(type(recipient["hwnd"]) is int and recipient["hwnd"] != hwnd)


def _catalog_selection(step, selection, pending):
    """Match the requested kind as choice77.select_catalog did before Enter."""
    _require(selection["popup_closed"] is True)
    if "key" in selection:
        _posted_key(selection["key"], "Enter", mapping(selection.get("popup", pending)).get("list"))
    if "popup" in selection:
        popup = selection["popup"]
        if pending is not None:
            _require(_same_json(popup, pending))
        if "row" in step and "row" in popup:
            _require(_same_json(popup["row"], step["row"]))
    if not selection.keys() & {"names", "index", "caption"}:
        return  # Older summaries only recorded the key and popup closure.
    names, index = selection["names"], selection["index"]
    _require(isinstance(names, list) and all(isinstance(name, str) for name in names)
             and type(index) is int and 0 <= index < len(names) and selection["caption"] == names[index])
    requested = step["catalog_caption"].strip().casefold()
    _require(requested and names[index].strip().casefold() == requested
             and sum(name.strip().casefold() == requested for name in names) == 1)


def _choice(step, previous, chain, calls, trip):
    """Reconcile begin_choice and verify_choice across the action and any dialogs."""
    record = chain[0]
    action = record["action"]
    # choice_result=1 means either the requested element was returned
    # (Enter) or the original value was preserved (Escape).
    cancel = step.get("cancel", False)
    _require((cancel is True and "text" not in step) or
             ("cancel" not in step and isinstance(step.get("text"), str) and step["text"].strip()))
    if "text" in record:
        _require(not cancel and record["text"] == step["text"])
    if "cancel" in record:
        _require(record["cancel"] is cancel)
    _posted_key(action, "Escape" if cancel else "Enter", mapping(action.get("choice_window")).get("list"))
    # The resolved step can name a different column than the UI caption,
    # but the requested row and catalog are copied from the declaration.
    for key in ("row", "catalog_caption", "catalog"):
        if key in record and key in step:
            _require(_same_json(record[key], step[key]))
    _require(action.get("choice", True) is True and action["choice_verified"] is True
             and action.get("choice_checked", True) is True and action.get("choice_closed", True) is True)
    if len(chain) > 1:
        # The watcher saves the same action on the last dialog after verification.
        _require(_same_json(action, chain[-1]["action"]))
    pending = mapping(previous.get("action")).get("pending_choice")
    # choice77.request reserves negative numbers for this step. Stage 5
    # remembers the old value without reactivating an already open choice.
    base = -10 * record["index"]
    first = calls[0] if calls else record.get("before")
    preopened = (action.get("preopened") is True or pending is not None
                 or mapping(first).get("number") == base - 5
                 or ("catalog_caption" in step and "row" not in step))
    if "open_key" in action:
        _require(not preopened)
        _posted_key(action["open_key"], "F4", action.get("focus_before"))
    if preopened:
        _require("row" not in step)
        if pending is not None:
            _require(previous["kind"] == "add_row")
            if pending.get("catalog_popup"):
                _require("catalog_caption" in step and _same_json(pending["row"], first["row"]))
            elif "choice_window" in action:
                _require(_same_json(pending, action["choice_window"]))
    elif "editor" in action:
        # Only the F4 path requires an editor. A pending choice after
        # add_row may already have taken focus away from the parent table.
        editor = action["editor"]
        _require(type(editor["id"]) is int)
        if "column_window" in record:
            _require(_same_json(editor["id"], record["column_window"]))
        if "row" in step:
            _require(editor["visible"] is True and editor["enabled"] is True)
    if first is not None and (preopened or "row" in step) and "column" in record:
        _require(first["column"].casefold() == record["column"].casefold())
    if "catalog_selection" in action:
        _catalog_selection(step, action["catalog_selection"], pending)
    if calls or "choice_result" in trip:
        _require(_same_json(trip["choice_result"], 1) and not trip.get("table_error"))
        if "choice_value" in action:
            _require(_same_json(action["choice_value"], trip.get("choice_value")))
    if first is not None and "catalog_caption" in step:
        _require(_same_json(first["row"], trip["row"]))
    if first is not None and "row" in step:
        _require(_same_json(first["rows"], trip["rows"]) and not trip.get("state_error"))
    if calls:
        _choice_calls(step, action, calls, base, preopened)


def _step_calls(kind, chain, trip, *, failed_reply=False):
    """Reconcile the individual responses with the watcher's saved round_trip."""
    merged = kind in FORM_ACTIONS or kind in ("dialog", "reopen", "row")
    if not any("calls" in record for record in chain):
        # go_to_row saves only its summary. Older records may have no detail.
        _require(not merged or kind == "row" or "calls" not in trip)
        return []
    calls = []
    for record in chain:
        # A modal action and each of its dialogs save disjoint slices, some
        # possibly empty. Only the final dialog reports the entire chain.
        _require(isinstance(record["calls"], list))
        calls.extend(record["calls"])
    _require(calls)
    if not failed_reply:
        for call in calls:
            _successful_trip(call)
    if trip is None:
        return calls
    if not merged:
        # Tabs and journal commands store the final answer, not a merge.
        _require(_same_json(trip, {k: v for k, v in calls[-1].items() if k != "number"}))
        return calls
    # scenario77.merge_trips combines all messages, but takes the observed
    # state and the controller's return values only from the last call.
    last_fields = ("rows", "row", "column", "state_error", "table_error", "value", "value_error", "total",
                   "choice_result", "choice_value", "reopen_return", "reopen_same", "reopen_error",
                   "journal_new", "journal_hwnd", "journal_saved", "journal_reference", "journal_error")
    expected = {key: calls[-1][key] for key in last_fields if key in calls[-1]}
    _require(all(type(c[k]) is bool for c in calls for k in ("returned", "complete") if k in c))
    expected.update(returned=all(c.get("returned") for c in calls), complete=all(c.get("complete") for c in calls),
                    calls=len(calls), messages=[line for c in calls for line in c.get("messages") or []],
                    diagnostics=[d for c in calls for d in c.get("diagnostics") or []])
    error = next((c["error"] for c in calls if c.get("error")), None)
    if error:
        expected["error"] = error
    _require(_same_json(trip, expected))
    return calls


def _journal_states(step, record):
    """Bind the named observations to the first and last controller calls."""
    suffix = record["kind"].removeprefix("journal_")
    states = {}
    # A child handed off for viewing or editing returns only after later
    # steps. Its opening command's last reply describes the *child*.
    handoff = suffix == "children" and (step.get("browse") or step.get("edit"))
    end = record
    if handoff:
        end = record.get("viewing_return" if step.get("browse") else "editing_return", {})
        if end.get("issue"):
            end = {}  # A failed return is accounted for on the last step.
    for key, source, index in (("before", record, 0), ("after", end, -1)):
        name = "after_cancel" if key == "after" and suffix == "basis" else f"{key}_{suffix}"
        named = source.get(name, {})
        _require(isinstance(named, dict) and _record_facts(states, key, named))
        calls = source.get("calls", [])
        if calls and (len(calls) > 1 or key == "after" or handoff):
            call = {k: v for k, v in calls[index].items() if k != "number"}
            _require(_record_facts(states, key, call))
    if "round_trip" in end:
        _require(_record_facts(states, "after", end["round_trip"]))
    return states["before"], states["after"]


def _journal_period(step, record, before, after):
    """The controller returns year:month:day, the request uses ISO dates."""
    _require(record.get("period_closed", True) is True and record.get("action", {}).get("posted", True) is True)
    _require(all(field["typed"] is True for field in record.get("inputs", [])))
    bounds = {}
    for key in ("start", "end"):
        field = "journal_" + key
        if field in before:
            bounds[key] = date(*map(int, before[field].split(":")))
    if len(bounds) == 2:
        _require(bounds["start"] <= bounds["end"])
    for key in ("start", "end"):
        field = "journal_" + key
        if field in after:
            actual = date(*map(int, after[field].split(":")))
            expected = bounds.get(key) if step.get("cancel") else date.fromisoformat(step[key])
            _require(expected is None or actual == expected)


def _journal_answer(step, record):
    """Check an available confirmation against the button selected by the watcher."""
    kind = record["kind"]
    cancel = step.get("cancel", False)
    confirmation_id = None
    if kind == "journal_basis":
        selection = record.get("kind_selection", {})
        _require(selection.get("cancel", True) is True)
        _require("answer" not in selection or isinstance(selection["answer"], dict))
        answer, window = selection.get("answer"), record.get("kind_window", {})
        title, caption = "Выбор вида документа", "Отмена"
    elif kind == "journal_period":
        answer, window = record.get("answer"), record.get("period_window", {})
        title, caption = "Параметры журнала", "Отмена" if cancel else "ОК"
        _require(window.get("class", "#32770") == "#32770")
    else:
        if "confirmation" in record and record["confirmation"] is None:
            _require(not cancel and "answer" not in record)
            return
        answer, window = record.get("answer"), record.get("confirmation", {})
        title = "Подтвердите отмену проведения документа !"
        if kind == "journal_deletion":
            title = ("Объект будет помечен на удаление !" if step["deleted"]
                     else "Подтвердите отмену удаления объекта !")
        caption = "Нет" if cancel else "Да"
        _require(window.get("class", "#32770") == "#32770")
        confirmation_id = 7 if cancel else 6
    if answer is not None:
        _require(answer.get("message", "WM_COMMAND/BN_CLICKED") == "WM_COMMAND/BN_CLICKED")
    _dialog_answer(dict(dialog=title, button=caption), dict(window=window, answer=answer),
                   journal=True, confirmation_id=confirmation_id)


def _journal_failure(step, record, inspection):
    """A final readback is saved only after dispatch and any confirmation succeeded."""
    kind = record["kind"]
    if kind == "journal_period" and "after_period" in record:
        before, after = _journal_states(step, record)
        if (record.get("period_closed") is True and mapping(record.get("answer")).get("requested") is True
                and all(r.get("returned") is True and r.get("complete") is True and not r.get("diagnostics")
                        and not r.get("journal_error") and r.get("journal_start") and r.get("journal_end")
                        for r in (before, after))):
            try:
                _journal_period(step, record, before, after)
            except (ConnectionBlocked, TypeError, ValueError, OverflowError, AttributeError):
                return  # Invalid dates or a mismatched interval really can fail.
            raise ConnectionBlocked("invalid_report")
        return
    if kind not in ("journal_unpost", "journal_deletion"):
        return
    deleting = kind == "journal_deletion"
    calls = record.get("calls", [])
    last_number = (-107000 if deleting else -105000) - 2 * record["index"] - 1
    final_call = (calls and (calls[-1].get("number") == last_number
                  or (len(calls) == 2 and "number" not in calls[-1] and "journal_current" in calls[-1])))
    if "after_" + kind.removeprefix("journal_") not in record and "round_trip" not in record and not final_call:
        return  # A refusal or controller error can precede the final read.
    before, after = _journal_states(step, record)
    if (after.get("returned") is not True or after.get("complete") is not True or after.get("diagnostics")
            or after.get("journal_error") or after.get("journal_match") != "1"
            or not after.get("journal_current") or after.get("journal_current") != before.get("journal_current")
            or after.get("journal_posted") not in ("0", "1") or not after.get("journal_value")
            or after.get("journal_value") != step["expected"]):
        return
    # A mismatched HWND really does cause checked_cursor to fail. An early
    # record may have no window data with which to disprove that refusal.
    windows = mapping(inspection).get("chain", [])
    if "journal_hwnd" in after and windows:
        if str(after["journal_hwnd"]) not in {str(w["hwnd"]) for w in windows[:2]}:
            return
    elif "journal_hwnd" not in after or after["journal_hwnd"] != before.get("journal_hwnd"):
        return
    field = "journal_deleted" if deleting else "journal_posted"
    expected = str(int(step["deleted"])) if deleting else "0"
    if step.get("cancel"):
        expected = before.get(field)
    _require(expected not in ("0", "1") or after.get(field) != expected)


def _journal_command(step, record, cursor):
    """Direct commands bypass scenario77.judge, but still save controller observations."""
    kind = record["kind"]
    command = {"journal_deletion": 0x8011, "journal_unpost": 0x806E, "journal_period": 0x8071,
               "journal_basis": 0x806D, "journal_children": 0x806C}[kind]
    enabled = step.get("enabled", True)
    cancel = step.get("cancel", False)
    for key in ("expected", "deleted", "start", "end", "enabled", "cancel", "edit", "browse", "expected_after"):
        if key in record and (key in step or key in ("enabled", "cancel", "edit", "browse")):
            _require(_same_json(record[key], step.get(key, key == "enabled")))
    menu, action = record.get("menu", {}), record.get("action", {})
    _require(menu.get("enabled", enabled) is enabled and action.get("requested", enabled) is enabled)
    for item in (menu, action):
        _require(_same_json(item.get("command", command), command))
    if enabled:
        _require(action.get("returned", True) is True and action.get("identity_rechecked", True) is True
                 and action.get("message", "WM_COMMAND") == "WM_COMMAND" and not record.get("dismissed"))
        if kind != "journal_children":
            _require("answer" not in record or isinstance(record["answer"], dict))
            _journal_answer(step, record)
    else:
        _require(not action.get("returned") and not record.get("confirmation") and not record.get("answer"))

    before, after = _journal_states(step, record)
    for reply in (before, after):
        # Earlier reports can omit observations. Never ignore a contradiction
        # merely because the watcher saved no separate round_trip.
        _require(reply.get("returned", True) is True and reply.get("complete", True) is True
                 and not reply.get("diagnostics") and not reply.get("error") and not reply.get("exchange_error")
                 and not reply.get("journal_error"))
        if kind == "journal_period":
            continue
        _require(reply.get("journal_match", "1") == "1")
        if "journal_current" in reply:
            ref = reply["journal_current"]
            _require(ref and (cursor is None or _same_json(ref, cursor)))
            cursor = ref
        _require(reply.get("journal_posted", "0") in ("0", "1"))
        if kind in ("journal_deletion", "journal_basis"):
            _require(reply.get("journal_deleted", "0") in ("0", "1"))
        if "journal_value" in reply:
            _require(reply["journal_value"])
    if kind == "journal_period":
        return _journal_period(step, record, before, after)
    if kind in ("journal_basis", "journal_children"):
        # Cancelling the chooser and returning from the subordinate journal
        # must both preserve the selected source. Editing can change its value.
        fields = {"journal_posted", "journal_deleted"}
        if kind == "journal_basis":
            fields.add("journal_value")
            _require(action.get("posted", True) is True and record.get("chooser_closed", True) is True)
        else:
            fields.update(("journal_id", "journal_hwnd"))
            _require(record.get("exact_selection_verified", True) is True)
            result = record
            if step.get("browse") or step.get("edit"):
                result = record.get("viewing_return" if step.get("browse") else "editing_return", {})
                key = "browse_handoff_verified" if step.get("browse") else "edit_handoff_verified"
                _require(record.get(key, True) is True)
            if not result.get("issue"):
                _require(result.get("return_verified", True) is True)
            for reply, key in ((before, "expected"), (after, "expected_after" if step.get("edit") else "expected")):
                if "journal_value" in reply and key in step:
                    _require(reply["journal_value"] == step[key])
        _require(all(_same_json(before[k], after[k]) for k in fields & before.keys() & after.keys()))
        return
    _require(after.get("journal_value", step["expected"]) == step["expected"])
    if kind == "journal_deletion":
        # The launcher refuses to toggle an already matching deletion mark.
        target = "1" if step["deleted"] else "0"
        _require(before.get("journal_deleted") != target)
        if "journal_deleted" in after:
            _require((after["journal_deleted"] == target) is (not cancel))
    elif "journal_posted" in after and (not cancel or "journal_posted" in before):
        _require(after["journal_posted"] == (before["journal_posted"] if cancel else "0"))


def _button_caption(text):
    # scenario77.answer_plan compares visible captions, including Latin OK
    # and its Cyrillic lookalike. Window messages have different rules.
    return (text or "").replace("&", "").strip().casefold().translate(DIALOG_LOOKALIKES)


def _dialog_answer(step, record, *, journal=False, confirmation_id=None):
    """Bind the reply to the requested modal, using only saved window data."""
    window, answer = record["window"], record["answer"]
    if journal and answer is None:
        answer = {}  # Older summaries can still have an independent window snapshot.
    else:
        _require(answer["requested"] is True and not answer.get("error")
                 and answer.get("identity_rechecked", True) is True)
    children = window.get("children", [])
    _require(isinstance(children, list))
    direct = [c for c in children if c.get("parent") in (None, window.get("hwnd"))]
    wanted = " ".join(step["dialog"].split())
    title = " ".join((window.get("text") or "").split())
    message = " ".join((c.get("text") or "") for c in direct if c.get("class", "").casefold() == "static")
    message = " ".join(message.split()) or title
    # Early summaries may have only an empty modal object and requested.
    if confirmation_id is not None:
        # Unlike ordinary dialog steps, unpost and deletion first check
        # dialog_text. The title is a fallback only when no message exists.
        if "text" in window or message:
            _require(wanted == message)
    elif journal:
        if "text" in window:
            _require(wanted == title)
    elif "text" in window or "children" in window:
        _require(wanted == message or ("key" not in step and wanted == title))
    if "text" in record:
        _require(record["text"] == step["text"])
    if "text" in answer:
        _require(answer["text"] == step["text"])
    if "children" in window and ("text" in step or "key" in step):
        field, = [c for c in direct if c.get("class", "").casefold() in ("edit", "1cedit", "bmasked")]
        if "field" in answer:
            editors = [c for c in children if c.get("parent") == field["hwnd"]]
            target = editors[0] if len(editors) == 1 else field
            _require(all(_same_json(answer["field"].get(k), target.get(k)) for k in ("hwnd", "id", "class")))
    if "key" in step:
        _require(step["key"].casefold() == "escape" and answer["key"] == "Escape"
                 and answer["dialog_closed"] is True and window.get("class", "#32770") == "#32770"
                 and "button" not in step and "button" not in answer)
        if "dialog" in answer:
            _require(_same_json(answer["dialog"], window["hwnd"]))
        if "input" in answer:
            _require(answer["input"]["typed"] is True and answer["input"]["text_after"] == step["text"])
        return

    _require("key" not in answer and "key" not in record and "input" not in answer)
    if "field" in answer:
        _require("text" in step)
    caption = _button_caption(step["button"]) if "button" in step else None
    if "button" in record:
        _require(caption is not None and _button_caption(record["button"]) == caption)
    if "button" in answer:
        chosen = answer["button"]
        _require(isinstance(chosen, dict) and chosen.keys() & {"hwnd", "id", "text"})
        if confirmation_id is not None and "id" in chosen:
            _require(_same_json(chosen["id"], confirmation_id))
        if caption is not None and "text" in chosen:
            _require(_button_caption(chosen["text"]) == caption)
    if "children" not in window:
        return
    buttons = [c for c in direct if c.get("class", "").casefold() == "button"
               and c.get("visible", True) is True and (c.get("style") is None or c["style"] & 15 in (0, 1))]
    matches = [b for b in buttons if caption is None or _button_caption(b.get("text")) == caption]
    _require(len(matches) == 1)
    button = matches[0]
    if confirmation_id is not None:
        _require(_same_json(button["id"], confirmation_id))
    if journal and "button" not in answer:
        return  # The saved window itself has already been checked.
    # form_window77.answer records these fields from the very button
    # selected by answer_plan, before posting the command.
    chosen = answer["button"]
    _require(all(_same_json(chosen[k], button.get(k)) for k in ("hwnd", "id", "text") if k in chosen))


def _step_identity(index, declared, record):
    # In scenario77.steps, key can be an option on dialog, and row can
    # qualify another step. Neither changes the action being checked.
    kinds = FORM_STEP_KINDS.intersection(declared)
    if "dialog" in kinds:
        kinds.discard("key")
    if len(kinds) > 1:
        kinds.discard("row")
    kind, = kinds
    _require(_same_json(record["index"], index) and record["kind"] == kind)
    target = declared[kind]
    if isinstance(target, str):
        target = target.strip()
    elif target is True:
        target = kind
    if kind == "key":
        _require(record["target"].casefold() == target.casefold())
    else:
        _require(_same_json(record["target"], target))
    if kind == "menu":
        for key in ("item", "items", "opens"):
            if key in record:
                _require(_same_json(record[key], declared[key]))
    elif kind == "find_document":
        for key, default in (("open", True), ("limit", 100)):
            if key in record:
                _require(_same_json(record[key], declared.get(key, default)))
    return kind, target


def _step_messages(kind, target, trip, pending, *, failed=False):
    # The last response of an action (possibly on a dialog) starts a new
    # sequence. A message assertion includes its own response as well.
    if kind in FORM_ACTIONS or kind in ("dialog", "reopen"):
        pending.clear()
    if kind not in ("tab", "create", "find_document", "journal_copy", "journal_basis"):
        messages = trip.get("messages", [])
        _require(isinstance(messages, list))
        pending.update(line.strip() for line in messages)
    if kind in ("message", "no_message"):
        matches = (target in pending) == (kind == "message")
        _require(matches != failed)


def _failed_step(step, chain, pending, *, origin_step, follows):
    """Reject an asserted failure contradicted by the completed observation."""
    record = chain[-1]
    kind = record["kind"]
    simple_action = kind in ("click", "menu", "dialog", "input", "select", "key", "close_form")
    document = kind in DOCUMENT_STEPS and not (kind == "journal_basis" and step.get("cancel"))
    if not (simple_action or document or kind in FORM_ASSERTIONS or kind in ("message", "no_message")):
        return
    # An exception, refusal, unexpected modal or failed controller reply
    # can end the step before scenario77.judge reaches the assertion.
    trip = record.get("round_trip", {})
    action = mapping(record.get("action"))
    if kind == "menu":
        # The menu and any expected frame are judged before BM_CLICK's return.
        if not _boolean(action, "menu_closed") or (step.get("opens") and not action.get("opened_frame")):
            return
    if kind == "dialog":
        answer = mapping(record.get("answer"))
        if record["window"] is None or answer.get("refused") or not _boolean(answer, "requested"):
            # Only a posted answer can resume the action or collect calls.
            _require(not record.keys() & {"action", "calls", "modal", "unexpected", "round_trip", "form_open"})
            return
        if "key" in step and not _boolean(answer, "dialog_closed"):
            return
        _dialog_answer(step, record)
        # A successfully answered intermediate dialog passes even if the
        # next window never appears. The following step reports that failure.
        _require(not follows)
        action = _chain_action(chain)
    # FormWatcher inspects a combo only after a complete, clean reply
    # while the form is open. A published comparison rules out early exits.
    inspected = kind in ("inspect_combo", "check_combo") and (
        "combo_comparison" in record or "inspection_file" in record
        or mapping(record.get("combo_inspection")).get("read_only_verified") is True)
    if simple_action and not action.get("refused") and not record.get("unexpected"):
        # A pending modal defers judgment to the dialog. The initiating
        # action cannot already have failed its return or window check.
        _require(record.get("modal") is None)
    if document:
        if not trip:
            # Closing, navigation or the chooser can fail before any final
            # controller reply. No inspection can already have been verified.
            _require(not any(record.get(key) for key in ("cursor_verified", "existing_form_verified",
                                                         "new_form_verified", "reopened")))
            return
        _before_action(kind, step, record)
    elif inspected:
        _require(record.get("form_open", True) is True and not record.get("unexpected") and not action.get("refused"))
    elif record.get("unexpected") or action.get("refused") or not trip:
        return
    _require(all(type(trip[key]) is bool for key in ("returned", "complete") if key in trip)
             and isinstance(trip.get("diagnostics", []), list)
             and ("form_open" not in record or type(record["form_open"]) is bool))
    if trip.get("returned") is not True or trip.get("complete") is not True or trip.get("diagnostics"):
        _require(not inspected)
        if simple_action or document:
            _step_calls(kind, chain, trip, failed_reply=True)
        return
    _successful_trip(trip)
    _step_calls(kind, chain, trip)
    if document:
        matches = _document_matches(kind, step, record, trip)
        # Cursor-only selection returns from judge before the open-window
        # check. A closed form cannot explain a failed selection there.
        if matches:
            _require(not (kind == "find_document" and step.get("open") is False)
                     and record.get("form_open") is False)
    elif kind in ("message", "no_message"):
        _step_messages(kind, record["target"], trip, pending, failed=True)
    elif simple_action:
        # The watcher merges calls only after a returned action. Short
        # records may omit the send or the final window observation.
        if "returned" not in action:
            return
        _require(action["returned"] is True)
        if chain[0]["kind"] == "choose" and action.get("choice") and not action.get("choice_verified"):
            return
        if chain[0]["kind"] == "select" and not action.get("selection_verified") and (
                action.get("combo") or action.get("listbox") or "selection_verified" in action):
            _require(action.get("text", origin_step["text"]) == origin_step["text"])
            _selection(chain[0], action, origin_step["text"], verified=False)
            return
        _action_intent(origin_step, chain)
        if "form_open" in record:
            _require(record["form_open"] is bool(step.get("closes")))
    elif record.get("form_open") is not False:
        if kind in ("add_row", "delete_row", "cell"):
            if action.get("returned") is False:
                return
            _before_action(kind, step, record)
        _require(not _assertion_matches(kind, step, record, trip))


def _failed_return(declarations, records):
    # FormWatcher calls finish_edit after the last step. It can mark it failed
    # after the assertion, recording the error on the opening step too.
    for step, record in zip(declarations, records):
        if "journal_children" in step and (step.get("browse") or step.get("edit")):
            key = "viewing_return" if step.get("browse") else "editing_return"
            issue = mapping(record.get(key)).get("issue")
            return bool(issue) and records[-1]["issue"] == "; subordinate return: " + issue
    return False


def _check_steps(declarations, records, *, failed):
    """Check the saved step verdicts against the scenario, without replaying it."""
    _require(isinstance(declarations, list) and declarations and isinstance(records, list))
    _require(len(records) <= len(declarations) if failed else len(records) == len(declarations))
    pending = set()
    modal = None
    origin = None
    cursor = None
    chain = []
    for index, (declared, record) in enumerate(zip(declarations, records), 1):
        kind, target = _step_identity(index, declared, record)
        follows = index < len(declarations) and "dialog" in declarations[index]
        if kind == "dialog":
            _require(origin is not None and _same_json(record.get("chain", origin), origin)
                     and record.get("last", not follows) is (not follows))
            if modal is not None:
                _require(_same_json(record["window"], modal))
        else:
            origin = index
            if "dialogs" in record:
                end = index
                while end < len(declarations) and "dialog" in declarations[end]:
                    end += 1
                _require(kind in FORM_ACTIONS and _same_json(record["dialogs"], end - index))
        if failed and record["status"] == FAILED:
            _require(index == len(records) and isinstance(record["issue"], str) and record["issue"].strip())
            if kind == "dialog":
                missing = f"step {index} (dialog {target!r}): no modal window opened"
                if modal is None:
                    # The watcher took no action and received no reply on this step.
                    _require(record["window"] is None and record["issue"] == missing
                             and not record.keys() & {"answer", "calls", "action", "modal", "unexpected",
                                                      "round_trip", "form_open"})
                else:
                    _require(record["issue"] != missing)
            if not _failed_return(declarations, records):
                _failed_step(declared, [*chain, record], pending,
                             origin_step=declarations[origin - 1], follows=follows)
                return
        else:
            _require(record["status"] == PASSED and record["issue"] is None)
        action, answer = mapping(record.get("action")), mapping(record.get("answer"))
        _require(not record.get("unexpected") and not action.get("refused") and not answer.get("refused"))
        _before_action(kind, declared, record)
        _require((kind == "dialog") == (modal is not None))
        if kind == "dialog":
            _dialog_answer(declared, record)
        # Only an action or a non-final dialog can defer its answer. Infer
        # the chain boundary from the saved declarations, never from 'issue'.
        modal = record.get("modal")
        chain.append(record)
        if follows:
            _require((kind in FORM_ACTIONS or kind == "dialog") and not declared.get("closes"))
            if modal is not None:
                _require(isinstance(modal, dict) and "round_trip" not in record)
                continue
            # No pending window: only a recorded failure of the very next
            # dialog can explain this. An initiating action must have finished
            # normally. A non-final dialog judges just its own answer.
            _require(failed and index + 1 == len(records) and records[index]["status"] == FAILED
                     and records[index]["window"] is None)
            if kind == "dialog":
                _require("action" not in record and "round_trip" not in record)
                continue
        else:
            _require(modal is None)
        if kind in FORM_ACTIONS or kind == "dialog":
            _require(action.get("returned") is True)
            if action.get("choice"):
                _require(action.get("choice_verified") is True)
            if action.get("combo") or action.get("listbox"):
                _require(action.get("selection_verified") is True)
        cursor_only = kind == "find_document" and declared.get("open") is False
        if declared.get("closes"):
            _require(record.get("form_open") is False)
        elif "form_open" in record and kind not in ("message", "no_message") and not cursor_only:
            _require(record["form_open"] is True)
        direct = kind in JOURNAL_COMMANDS or (kind == "journal_basis" and declared.get("cancel"))
        calls = _step_calls(kind, chain, record.get("round_trip"))
        start = chain[0]["index"] - 1
        if chain[0]["kind"] == "choose":
            _choice(declarations[start], records[start - 1] if start else {}, chain, calls, record["round_trip"])
        else:
            _action_intent(declarations[start], chain)
        chain.clear()
        if cursor_only:
            cursor = record["round_trip"].get("journal_current")
        if direct:
            _journal_command(declared, record, cursor)
        if direct and "round_trip" not in record:
            continue
        trip = record["round_trip"]
        _successful_trip(trip)
        if direct:
            continue
        _form_readback(kind, declared, record, trip)
        _step_messages(kind, target, trip, pending)


def _requested_actions(params):
    requested = []
    if "click_id" in params:
        _require("actions" not in params)
        requested.append({"action": "click", "id": params["click_id"]})
    elif "actions" in params:
        for part in params["actions"].split(","):
            kind, _, target = part.strip().partition(":")
            action = {"action": kind}
            if kind == "type":
                target, _, text = target.partition("=")
                _require(text)
                action["text"] = text
            _require(kind in ("type", "click") and target.isdigit())
            requested.append(dict(action, id=int(target)))
    _require(all(type(a["id"]) is int and 1 <= a["id"] <= 65535 for a in requested))
    return requested


def _action_records(requested, result, *, watcher=False):
    """Normalize older click-only records and the watcher's stopped prefix."""
    if "actions_requested" in result:
        _require(_same_json(result["actions_requested"], requested))
    clicks = [a["id"] for a in requested if a["action"] == "click"]
    if "click_requested" in result:
        _require(_same_json(result["click_requested"], clicks[-1] if clicks else None))
    if not requested:
        _require("actions" not in result and "click" not in result)
        return []
    done = result.get("actions", [])
    _require(isinstance(done, list) and len(done) <= len(requested))
    if "actions" not in result and result.get("click"):
        _require(len(requested) == 1 and clicks)
        done = [result["click"]]
    if watcher:
        # FormWatcher.act stops on a failed send. The adapter fills in each
        # missing record with its requested id before saving the protocol.
        _require(all(a.get("returned") is True for a in done[:-1]))
        _require(not done or len(done) == len(requested) or not done[-1].get("returned"))
        done = [*done, *({"record_id": a["id"]} for a in requested[len(done):])]
    records = []
    last_click = {}
    stopped = False
    for action, outcome in zip(requested, done, strict=True):
        kind, identifier = action["action"], action["id"]
        _require(_same_json(outcome["record_id"], identifier) and outcome.get("action", kind) == kind)
        if stopped:
            _require(outcome.keys() == {"record_id"})
        records.append({"action": kind, **outcome})
        if kind == "click" and outcome.keys() != {"record_id"}:
            last_click = records[-1]
        for key in ("found", "returned", "requested", "identity_rechecked"):
            if key in outcome:
                _require(type(outcome[key]) is bool)
        stopped = not outcome.get("returned")
        if not stopped:
            _require(outcome["found"] is True and outcome.get("requested", True) is True
                     and outcome.get("identity_rechecked", True) is True)
        if kind == "type" and outcome.get("found"):
            text = action["text"]
            _require(outcome.get("text", text) == text)
            if "characters_sent" in outcome:
                sent = outcome["characters_sent"]
                _require(type(sent) is int and 0 <= sent <= len(text) and (sent < len(text)) == stopped)
    if "click" in result:
        click = result["click"]
        _require(clicks and isinstance(click, dict)
                 and _same_json({"action": "click", **click} if click else {}, last_click))
    return records


def _form_actions(params, result, window, description, inspection):
    """Reconcile result with FormAdapter.operation for both verdicts."""
    if result["status"] == FAILED and result["diagnostics"] and "form_issues" not in result:
        # An early controller error precedes inspection and handler output.
        _require(not result.keys() & {"actions", "click"})
        return
    requested = _requested_actions(params)
    records = _action_records(requested, result)
    if window is not None:
        if requested and result["status"] == PASSED:
            _form_found(window)
        _require(_same_json(records, _action_records(requested, window, watcher=True)))
    # With no requested actions the adapter can still report a failed
    # closure, but it cannot report any control, send or handler issues.
    expected = []
    for record in records:
        key = "button" if record["action"] == "click" else "field"
        _control_target(record, inspection, description)
        target = f"{key} {record['record_id']}"
        if not record.get("found"):
            expected.append(f"{target} not found")
            break
        if not record.get("returned"):
            expected.append(f"{record.get('message')} to {target} did not return")
            break
        if mapping(record.get(key)).get("inside_client") is not True:
            expected.append(f"{target} is not wholly inside the form's client area")
    if any(a["action"] == "click" for a in requested):
        value = result.get("value")
        _require(value is None or isinstance(value, str))
        clicks = [line for line in (value or "").split(";") if line.startswith("clicked:")]
        if clicks != ["clicked:1"]:
            expected.append("the handler did not run exactly once: " + str(clicks))
    issues = result.get("form_issues", [])
    # Only the controller saw closed:1. Missing closure is independent of
    # the evidence for the controls, sends and click handler.
    _require(issues == expected or issues == ["the form was not closed", *expected])


def _form_step_result(steps, op, window):
    """Reconcile the watcher with the result command before judging any expectation."""
    failed = op["status"] == FAILED
    if op["diagnostics"]:
        # The launcher can return early on a controller error before it
        # reads the inspection, even if the watcher saved some steps.
        _require(failed and "steps" not in op)
        return
    records, issues = op["steps"], op["form_issues"]
    _require(isinstance(issues, list) and bool(issues) == failed)
    if window is not None:
        _require(_same_json(window.get("steps", []), records))
        if not failed:
            _form_found(window)
    _check_steps(steps, records, failed=failed)
    if not failed:
        return

    # scenario77.judge_result reports the first failed step or an incomplete
    # sequence. The launcher may prepend a failed inspection. Only the
    # controller knows whether it closed a form that no step closed.
    expected = []
    if window is not None:
        if window.get("error") or not window.get("found"):
            expected.append("inspection: " + str(window.get("error") or window.get("reason")))
    elif issues[0] == "no form inspection evidence":
        _require(not records)
        expected.append(issues[0])
    elif issues[0].startswith("inspection: "):
        expected.append(issues[0])
    if records and records[-1]["issue"]:
        expected.append(records[-1]["issue"])
    elif len(records) < len(steps):
        expected.append(f"only {len(records)} of {len(steps)} steps ran")
    closed = False
    for step, record in zip(steps, records):
        if record["kind"] == "reopen":
            closed = False
        if step.get("closes") and record.get("form_open") is False:
            closed = True
    _require(issues == expected or (not closed and issues == [*expected, "the form was not closed"]))


def _described_controls(description):
    # form_window77.window_ids numbers windows in reverse record order.
    # A table reserves column IDs and a catalog tree has its own fixed ID.
    items = description["controls"]
    _require(isinstance(items, list))
    browser = description.get("browser") or {}
    position, columns = browser.get("position", len(items)), browser.get("columns", 0)
    _require(type(position) is int and type(columns) is int and position >= 0 and columns >= 0)
    for index, item in enumerate(items):
        offset = len(items) - 1 - index
        window_id = form77.FIRST_ID + offset + (columns if offset >= position else 0)
        if browser and item.get("class") == form77.TREE:
            window_id = 4679
        yield window_id, item


def _window_fields(saved, observed):
    """Compare only fields present in both the action and the inspection."""
    _require(isinstance(saved, dict) and isinstance(observed, dict))
    for key in ("id", "hwnd", "class", "text", "visible", "enabled", "rect", "inside_client"):
        if key in saved and key in observed:
            _require(_same_json(saved[key], observed[key]))


def _control_target(action, inspection, description, step=None, snapshot=None):
    """Join the requested record, its window number and the actual recipient."""
    source = action if step is None else step
    kind = action["action"] if step is None else step["kind"]
    element_class = source.get("element_class")
    allowed = CONTROL_CLASSES.get(kind)
    if kind == "check" and (step.get("expect") == "checked" or "checked" in step):
        allowed = ("CHECKBOX", "RADIO")
    record_id = source.get("record_id")
    if "record_id" in source:
        _require(type(record_id) is int and record_id > 0)
    control_id = action.get("control_id")
    if "control_id" in action:
        _require((control_id is None and action.get("found") is False)
                 or (type(control_id) is int and control_id > 0))
    if description is not None:
        candidates = list(_described_controls(description))
        if step is None:
            matches = [(n, c) for n, c in candidates if _same_json(c["id"], record_id)]
            if not matches:
                # act() can also record a failed lookup for an unknown record.
                _require(not action.get("found") and control_id is None
                         and not action.keys() & {"button", "field", "target"})
                return
        else:
            # scenario77.resolve gives identifiers priority over captions.
            target = step["target"].casefold()
            matches = [(n, c) for n, c in candidates if (c.get("identifier") or "").casefold() == target]
            if not matches:
                matches = [(n, c) for n, c in candidates
                           if (c.get("caption") or "").replace("&", "").strip().casefold() == target]
        (expected, item), = matches
        _require(type(item["id"]) is int and item["id"] > 0
                 and (record_id is None or record_id == item["id"])
                 and sum(_same_json(c["id"], item["id"]) for _, c in candidates) == 1)
        if step is not None:
            element_class = item["class"]
            _require(step.get("element_class", element_class) == element_class)
        elif kind == "click" and action.get("returned") and "class" in item:
            _require(item["class"] in CONTROL_CLASSES["click"])
        _require(_same_json(action.get("record_id", item["id"]), item["id"]))
        _require(action.get("control_id", expected) == expected)
        control_id, record_id = expected, item["id"]
    if step is not None and allowed and (description is not None or "element_class" in step):
        _require(element_class in allowed)
    if kind in ("check", "inspect_combo", "check_combo"):
        _read_target(step, snapshot, inspection, record_id, control_id)
    else:
        _action_recipient(kind, action, inspection, element_class, control_id)


def _read_target(step, snapshot, inspection, record_id, control_id):
    # A full combo snapshot stores the window number separately from the
    # step. Either one can be the only source in a short report.
    for source in (step, mapping(step.get("combo_inspection")), mapping(snapshot)):
        if "record_id" in source:
            _require(record_id is None or _same_json(source["record_id"], record_id))
            record_id = source["record_id"]
        if "window_id" in source:
            _require(control_id is None or _same_json(source["window_id"], control_id))
            control_id = source["window_id"]
    if (control_id is not None and "controls" in mapping(inspection)
            and (step.get("status") == PASSED or "state" in step or "combo_inspection" in step)):
        _require(sum(_same_json(c["id"], control_id) for c in inspection["controls"]) == 1)


def _action_recipient(kind, action, inspection, element_class, control_id):
    if kind == "select" and element_class:
        for flag, expected in (("combo", "COMBOBOX"), ("listbox", "LISTBOX")):
            if flag in action:
                _require(element_class == expected and action[flag] is True)
    if control_id is None or "controls" not in mapping(inspection):
        return
    controls = [c for c in inspection["controls"] if _same_json(c["id"], control_id)]
    if "found" in action and inspection.get("found"):
        _require(action["found"] is bool(controls))
    if not action.get("returned") and not action.keys() & {"button", "field", "target", "hwnd"}:
        return
    control, = controls
    if kind == "select":
        if "hwnd" in action and "hwnd" in control:
            _require(_same_json(action["hwnd"], control["hwnd"]))
    elif kind in ("input", "type"):
        _window_fields(action.get("field", {}), control)
        # form_window77.editor sends WM_CHAR to the sole child of a
        # wrapped editor. The field itself keeps the numbered window ID.
        children = control.get("children", [])
        _require(isinstance(children, list))
        _window_fields(action.get("target", {}), children[0] if len(children) == 1 else control)
    else:
        _window_fields(action.get("button", {}), control)


def _journal_search(record, inspection, step):
    """Reconcile completed End/Up navigation with its calls and the original journal."""
    cursor_only = step.get("open") is False
    trip = record["round_trip"]
    if cursor_only and record.get("cursor_verified"):
        _journal_window(trip, mapping(inspection))
    if "search" not in record:
        return
    rows = record["search"]
    _require(isinstance(rows, list) and 0 < len(rows) <= step.get("limit", 100))
    calls = record.get("calls")
    if calls is not None:
        _require(len(calls) == len(rows) + (0 if cursor_only else 1))
    for offset, row in enumerate(rows):
        _posted_key(row["action"], "Up" if offset else "End")
        reply = row["round_trip"]
        _successful_trip(reply)
        last = offset == len(rows) - 1
        _require(not reply.get("journal_error") and reply["journal_match"] == ("1" if last else "0"))
        _journal_window(reply, mapping(inspection))
        if calls is not None:
            call = calls[offset]
            _require(_same_json(call, dict(reply, number=-101000 - offset) if "number" in call else reply))
    if cursor_only:
        _require(_same_json(trip, rows[-1]["round_trip"]))


def _verified_document(record, journal, description):
    """A verified transition requires a fresh dialog or frame, if recorded."""
    key = "opened_form" if record["kind"] == "find_document" else "created_form"
    inspection = record.get(key, {})
    if key in record:
        _form_found(inspection)
        if "units" in inspection:
            _require(_layout_consistent(inspection["units"]) is True)
        _form_controls(inspection, description, [])
    hwnd = _journal_window(record["round_trip"], inspection)
    if hwnd is not None:
        # create and find_document don't persist the entire old inventory,
        # but the journal's own handles are known to predate this action.
        for previous in (mapping(journal).get("chain", []), record.get("before_windows", [])):
            _require(all(w["hwnd"] != hwnd for w in previous))


def _runtime_caption(description, step):
    """Apply an explicit caption expectation to this and later inspections."""
    if description is None or "caption_control" not in step:
        return description
    identifier = step["caption_control"].casefold()
    controls = list(description["controls"])
    index, = [i for i, c in enumerate(controls) if (c.get("identifier") or "").casefold() == identifier]
    controls[index] = dict(controls[index], caption=step["caption_text"])
    return dict(description, controls=controls)


def _control_steps(records, resolved, inspection, description, created, snapshots, declarations):
    """Use only the inspection of the current form, including after navigation."""
    origin = None
    # Include the unexecuted suffix: the whole scenario is resolved before
    # starting the watcher, but there are no action observations in that suffix.
    for index, record in enumerate([*records, *(resolved or [])[len(records):]], 1):
        kind = record["kind"]
        if kind != "dialog":
            origin = record if kind in CONTROL_CLASSES else None
        if origin is not None:
            _control_target(mapping(record.get("action")), inspection, description, origin, snapshots.get(index))
        step = declarations[index - 1] if declarations else record
        if kind == "find_document" and "round_trip" in record:
            _journal_search(record, inspection, step)
        if record.get("status") == FAILED:
            _journal_failure(step, record, inspection)
        cursor_command = (kind in ("journal_unpost", "journal_deletion", "journal_children")
                          or (kind == "journal_basis" and step.get("cancel")))
        if cursor_command and record.get("status") == PASSED:
            for reply in _journal_states(step, record):
                _journal_window(reply, mapping(inspection))
            action = mapping(record.get("action"))
            windows = mapping(inspection).get("chain", [])
            if len(windows) > 1 and "hwnd" in action:
                _require(_same_json(action["hwnd"], windows[1]["hwnd"]))
        if (kind in ("create", "journal_copy") or (kind == "journal_basis" and not record.get("cancel"))
                or (kind == "find_document" and step.get("open") is not False)
                or (kind == "journal_children" and (record.get("edit") or record.get("browse")))):
            # In journal mode description.json describes the initial journal.
            if kind != "journal_children" and (record.get("existing_form_verified") or record.get("new_form_verified")):
                _verified_document(record, inspection, created)
            description = created
            if kind == "journal_children":
                description = _runtime_caption(description, step)
            inspection = record.get("opened_form" if kind in ("find_document", "journal_children") else "created_form")
        elif kind == "tab":
            inspection = record.get("tab_form")
        elif kind == "reopen":
            inspection = record.get("reopened")
            description = _runtime_caption(description, step)
            if "runtime_caption_expectations" in record:
                _require(record["runtime_caption_expectations"] == {step["caption_control"]: step["caption_text"]})
            if record.get("status") == PASSED and inspection is not None:
                _form_controls(inspection, description, [])
            elif _reopen_layout_error(record):
                _require(description is not None and inspection["found"] is True)
                missing, captions = _control_differences(inspection["controls"], description)
                errors = missing + captions
                _require(errors and record["issue"] == (
                    f"step {index} (reopen 'reopen'): RuntimeError: reopened form: " + "; ".join(errors)))


def _form_controls(inspection, description, issues):
    """Check judge_layout and judge_captions using only linked observations."""
    prefix = "controls missing: "
    missing = [issue for issue in issues if issue.startswith(prefix)]
    captions = [issue for issue in issues if issue.startswith("control ")]
    if missing or captions:
        _require(inspection.get("found", True) is True)
    controls = inspection.get("controls", [])
    _require(isinstance(controls, list) and all(type(c["id"]) is int for c in controls))
    present = {c["id"] for c in controls}
    if description is None or "controls" not in inspection or not inspection.get("found"):
        # Even without a description an observed window ID cannot be
        # missing. Caption errors, however, refer to record IDs.
        if missing:
            line, = missing
            ids = [int(part) for part in line[len(prefix):].split(", ")]
            _require(all(i > 0 for i in ids) and present.isdisjoint(ids)
                     and line == prefix + ", ".join(map(str, sorted(set(ids)))))
        for issue in captions:
            _require(re.match(r"control [0-9]+ \([A-Z0-9]+\) shows ", issue) and ", described " in issue)
        return

    _require((missing, captions) == _control_differences(controls, description))


def _control_differences(controls, description):
    expected, mismatches = set(), []
    texts = {c["id"]: c["text"] for c in controls if "text" in c}
    for window_id, item in _described_controls(description):
        expected.add(window_id)
        kind = item.get("class")
        if kind == "STATIC" and item.get("formula"):
            continue
        if kind in ("BUTTON", "STATIC", "CHECKBOX", "RADIO", "1CGROUPBOX") and window_id in texts:
            actual = texts[window_id]
            if actual != item["caption"]:
                mismatches.append(f"control {item['id']} ({kind}) shows {actual!r}, described {item['caption']!r}")
    absent = sorted(expected - {c["id"] for c in controls})
    return (["controls missing: " + ", ".join(map(str, absent))] if absent else []), mismatches


def _form_open(op, window, description):
    """Check open-return and the parts of the layout verdict the report exposes."""
    summary = op.get("form")
    if "form" in op:
        _require(isinstance(summary, dict))
        if window is not None:
            for key in ("found", "parent", "units", "screenshots", "fields_open", "controls"):
                if key in summary:
                    _require(_same_json(summary[key], window.get(key)))
    value = op.get("value")
    inspection = mapping(window if window is not None else summary)
    # Only open judges the initial layout. The result command independently
    # checks the watcher, its actions or steps, and closure.
    consistent = _layout_consistent(inspection.get("units"))
    if op["status"] == PASSED:
        _require(value == "1")
        for source in (summary, window):
            if source is not None:
                _form_found(source)
                if "units" in source:
                    _require(consistent is True)
        _form_controls(inspection, description, [])
        return
    if "form_issues" not in op:
        # Early controller errors and short reports predate the summary.
        _require(op["diagnostics"] or ("value" in op and value != "1"))
        return
    issues = op["form_issues"]
    opening = "the form did not open visibly: open-return "
    # stage4 initializes value to None before the controller can report
    # an error. A layout issue, however, must still agree with the inspection.
    if op["diagnostics"] and value is None and summary is None:
        layout = (opening, "no form inspection evidence", "inspection error: ", "form window not found: ",
                  "positions do not follow one mapping: ", "controls missing: ", "control ")
        if not any(issue.startswith(layout) for issue in issues):
            return
    _require([issue for issue in issues if issue.startswith(opening)]
             == ([] if value == "1" else [opening + str(value)]))
    _form_controls(inspection, description, issues)
    for issue in issues:
        if issue.startswith(opening):
            continue
        if issue == "no form inspection evidence":
            _require(summary is None and (window is None or description is None))
        elif issue.startswith("inspection error: "):
            if window is not None:
                _require(issue == "inspection error: " + window["error"])
        elif issue.startswith("form window not found: "):
            _require(not inspection.get("found"))
        elif issue.startswith("positions do not follow one mapping: "):
            _require(not consistent)
        else:
            _require(issue.startswith(("controls missing: ", "control ")))


def _forms_operations(ops, inputs, window, description):
    """Mirror the serialized command order without loading the forms runtime."""
    params = inputs.get("parameters", {})
    steps = params.get("steps")
    _require(steps is None or not params.keys() & {"actions", "click_id"})
    commands = ["check", "open", "result"]
    if params.get("fixture_post"):
        commands.append("post")
    for step in params.get("fixture_operations", []):
        _require(step["action"] in ("post", "unpost"))
        commands.extend([step["action"] + "-" + step["id"], "verify-" + step["id"]])
    if params.get("fixture_verify") is not None:
        commands.append("verify")
    requested = {test["command"] for test in inputs["tests"]}
    _require(set(commands[3:]) <= requested <= set(commands))
    _require([op["name"] for op in ops] == commands)
    for op in ops:
        _require(op["status"] in (PASSED, FAILED) and isinstance(op["diagnostics"], list))
        name = op["name"]
        _require("steps" not in op or (name == "result" and steps is not None))
        _require("form" not in op or name == "open")
        _require(not op.keys() & {"actions", "click"} or (name == "result" and steps is None))
        if name == "post" or name.startswith(("post-", "unpost-")):
            _posting(op)
        else:
            _require("posting" not in op)
        if op["status"] == FAILED and ("form_issues" in op or (name == "result" and not op["diagnostics"])):
            issues = op["form_issues"]
            _require(isinstance(issues, list) and issues
                     and all(isinstance(issue, str) and issue.strip() for issue in issues))
        if name == "open":
            _form_open(op, window, description)
        if name == "result":
            if steps is None:
                inspection = window if window is not None else ops[1].get("form")
                _form_actions(params, op, window, description, inspection)
            else:
                _form_step_result(steps, op, window)
        if op["status"] == PASSED:
            _require(op.get("form_issues", []) == [] and op.get("fixture_errors", []) == [])
            if steps is not None:
                _require(not op["diagnostics"])
            if name == "verify" or name.startswith("verify-"):
                _require(isinstance(op.get("value"), str) and op.get("diagnostics", []) == [])
            if name == "check":
                _require(op.get("value") == "1")


def _native_load(protocol, runtime, inputs, window, description):
    """Stage 4 derives load from the first operation, before judging application expectations."""
    ops = protocol.get("operations", [])
    _require(isinstance(ops, list))
    # StandProfile.public() did not identify the runtime. Validate the
    # form protocol itself even when the old stand fingerprint is absent.
    # Never use the current stand to infer a historical launch.
    form_fields = {"form", "form_issues", "steps", "actions", "click", "posting", "fixture_errors"}
    names = {op["name"] for op in ops}
    form_contract = (runtime == "forms" or window is not None or any(form_fields.intersection(op) for op in ops)
                     or (runtime is None and ({"check", "open", "result"} <= names
                         or inputs.get("parameters", {}).keys() & {"steps", "click_id", "actions"})))
    if form_contract and protocol["status"] != BLOCKED:
        _require(runtime != "headless")
        _forms_operations(ops, inputs, window, description)
    if runtime or "check" in names:
        if not ops and protocol["status"] == BLOCKED:
            _require(mapping(protocol.get("load")).get("status", BLOCKED) == BLOCKED)
            return
        _require(ops and ops[0]["name"] == "check")
    else:
        # An external launcher may report only application operations.
        # Timeout metadata is independent of how the load was recorded.
        return
    first, load = ops[0], protocol["load"]
    _require(load["status"] == first["status"]
             and _same_json(load.get("diagnostics", []), first.get("diagnostics", [])))
    if protocol["status"] == PASSED:
        _require(first["status"] == PASSED)
    if runtime == "headless" and protocol["status"] != BLOCKED:
        _require([op["name"] for op in ops] == ["check", "execute"])
        _require(all(op["status"] in (PASSED, FAILED) for op in ops))
        expected = FAILED if any(op["status"] == FAILED for op in ops) else PASSED
        _require(protocol["status"] == expected)
    if form_contract and protocol["status"] != BLOCKED:
        # Only a failed load fails the adapter itself. The project judges
        # subsequent operations, including expected application failures.
        _require(protocol["status"] == first["status"])


def _session_rows(raw):
    # Mirror basecopy77.session_log's read-only parsing. Calling that writer
    # would open the copy's SYSLOG and replace our evidence.
    for line in raw.decode("cp1251", errors="replace").splitlines():
        fields = line.split(";", 7)
        if len(fields) != 8:
            continue
        text = fields[7].removesuffix(";;")
        if len(text) > 1 and text.startswith('"') and text.endswith('"'):
            text = text[1:-1].replace('""', '"')
        yield dict(date=fields[0], time=fields[1], user=fields[2], mode=fields[3],
                   category=fields[4], event=fields[5], text=text)


def _session_events(folder, copy, changed, status):
    """Verify the log's total, inline prefix and the file that supplied them."""
    if not copy:
        return []
    log = copy.get("session_log", {})
    _require(isinstance(log, dict))
    name = "base-session-log.txt"
    path = folder / name
    if "evidence" not in log:
        # An unavailable journal or an older inline record cannot override
        # a separate session file left in the run directory.
        _require("file" not in log and "bytes" not in log and not path.exists())
        path.inputs.absent.add(path)
        if "count" not in log and "entries" not in log:
            if "session_log" in copy:
                _require(log.get("path") == LOG and isinstance(log.get("error"), str))
            return []
    count, entries = log["count"], log["entries"]
    _require(type(count) is int and count >= 0 and isinstance(entries, list)
             and len(entries) == min(count, LOG_ENTRIES) and "error" not in log)
    if "evidence" not in log:
        _require(count == len(entries) and all(isinstance(e["event"], str) and isinstance(e["text"], str)
                                               for e in entries))
        return entries
    _require(log["evidence"] == name and log["path"] == LOG and type(log["bytes"]) is int)
    if "file" in log:
        raw = _evidence(folder, log["file"], name, read=_bounded_read, allow_empty=True)
    else:
        # Before the full digest was added, the byte count and parsed rows
        # were already recorded alongside the fixed relative evidence name.
        raw = _bounded_read(path)
    _require(log["bytes"] == len(raw))
    total = 0
    for total, event in enumerate(_session_rows(raw), 1):
        if total <= LOG_ENTRIES:
            _require(total <= len(entries) and _same_json(entries[total - 1], event))
        elif status == PASSED and event["event"] == "GrbgSyntaxErr":
            # The executor only judged the prefix. A known later error
            # prevents confirmation of success, without inventing a verdict.
            _require(not any(d["changed"] for d in md77.configuration_diagnostics([event], changed)))
    _require(total == count)
    return entries


def _configuration_error(folder, platform, changed):
    """Use the same event-to-module mapping as run77._configuration_compiled."""
    diagnostics = platform.get("configuration_diagnostics", [])
    _require(isinstance(diagnostics, list) and all(type(d["changed"]) is bool for d in diagnostics))
    entries = _session_events(folder, platform.get("base_copy"), changed, platform["status"])
    found = md77.configuration_diagnostics(entries, changed)
    log = mapping(mapping(platform.get("base_copy")).get("session_log"))
    if found and ("configuration_diagnostics" in platform or "file" in log):
        # The executor can also add a column from the MD text. No reading
        # or decompilation is needed to verify the owner of an error.
        for event, recorded in zip(found, diagnostics, strict=True):
            _require(all(_same_json(recorded[key], value) for key, value in event.items()))
    return any(d["changed"] for d in found) or any(d["changed"] for d in diagnostics)


def _platform(result, folder, report, platform, build, changed_modules, runtime):
    backend = result["backend"]
    checked = _boolean(report, "platform_checked")
    cancelled = _boolean(report, "cancelled")
    timeout = report.get("timeout_phase")
    _require(timeout in (None, *PHASES, "total"))
    status = platform["status"]
    for record in (report, platform):
        _stop_reason(record, cancelled, timeout)
    if backend == "simulation":
        _simulation_stop(report, platform, cancelled, timeout)
    # run77._configuration_compiled uses the session log after the launcher
    # returns. A clean blocked session can expose a changed module's defect
    # without ever completing the platform check.
    changed = _configuration_error(folder, platform, changed_modules)
    shutdown = mapping(platform.get("shutdown"))
    clean = shutdown.get("cleanup_verified") is True and not shutdown.get("forced_cleanup")
    if changed:
        _require(status == FAILED or (status == BLOCKED and not clean))
    if cancelled or timeout:
        _require(status == BLOCKED or (status == FAILED and changed and clean))
    legacy = "input_version" not in report
    if not legacy and status == PASSED:
        shared = {"platform_checked", "cancelled", "timeout_phase", "shutdown"}
        _require(shared <= report.keys() and shared <= platform.keys() and "backend" in platform
                 and cancelled is False)
    for key in ("platform_checked", "cancelled", "timeout_phase", "shutdown"):
        if key in platform:
            _require(_same_json(platform[key], report.get(key)))
        if key in platform and key in ("cancelled", "platform_checked"):
            _boolean(platform, key)
    _require(platform.get("backend", backend) == backend)
    # Refusals before entering a backend (e.g. the copy queue) have no
    # linkage fields. A rejected backend result cannot attest even cleanup.
    if (status in (PASSED, FAILED) or "linkage_ok" in platform or "run_id" in platform
            or "ert_sha256" in platform or platform.get("open") or report.get("shutdown") is not None):
        _require(platform["linkage_ok"] is True
                 and platform.get("run_id", folder.name if legacy else None) == folder.name
                 and platform.get("ert_sha256", build["ert_sha256"] if legacy else None) == build["ert_sha256"])
    if status in (PASSED, FAILED):
        _require(backend != "import" and platform["platform_checked"] is checked and checked is not None)
        if backend == "native":
            _require(checked or (changed and clean))
        elif status == PASSED:
            _require(shutdown.get("status") == "ok")
    result.update(platform_checked=checked, cancelled=cancelled, timeout_phase=timeout,
                  timed_out=(timeout is not None) if "timeout_phase" in report else None)
    if backend != "native" or status == SKIPPED:
        _require(not checked and "platform_protocol" not in report)
        result["one_c_started"] = False
        return None
    protocol = None
    if "platform_protocol" not in report:
        if not legacy:
            # run77 records every produced native protocol, even for a
            # blocked session. A failed launcher may produce none at all.
            path = folder / "platform-result.json"
            _require(not path.exists() and status == BLOCKED and report.get("shutdown") is None
                     and not any(platform.get(k) for k in ("open", "load", "result_files", "screenshots",
                                                          "captures", "base_list")))
            path.inputs.absent.add(path)
    else:
        protocol = _evidence(folder, report["platform_protocol"], "platform-result.json", read=_json)
        _require(protocol["status"] in VERDICTS and protocol["run_id"] == folder.name
                 and protocol["ert_sha256"] == build["ert_sha256"]
                 and protocol["platform_checked"] is checked and platform["linkage_ok"] is True)
        for key in ("shutdown", "open", "load", "timeout_phase"):
            _require(_same_json(protocol.get(key), platform.get(key)))
        # Cleanup is read from the top-level field. It must be linked even
        # if both nested copies were removed from a blocked report.
        _require(_same_json(protocol.get("shutdown"), report.get("shutdown")))
        if "cancelled" in protocol:
            _require(protocol["cancelled"] is cancelled)
        startup, owned = _session_startup(folder, protocol)
        _native_stop(folder, report, platform, protocol, startup, cancelled, timeout)
        _native_timing(report, platform, protocol, startup)
        if owned:
            result["one_c_started"] = True
        _require(_same_json(protocol.get("base_list") or None, platform.get("base_list"))
                 and _same_json(protocol.get("screenshots", []), platform.get("screenshots", [])))
        if status == PASSED:
            _require(protocol["status"] == PASSED and shutdown.get("cleanup_verified") is True)
        if status == FAILED:
            original = protocol["status"]
            _require((original == FAILED and checked) or
                     (original == PASSED and checked and changed and shutdown.get("cleanup_verified") is True) or
                     (original == BLOCKED and changed and clean))
        for item, stored in zip(protocol.get("result_files", []), platform["result_files"], strict=True):
            _protocol_file(item, stored, folder.name)
        if "captures" in platform:
            for item, stored in zip(protocol.get("captures", []), platform["captures"], strict=True):
                _require(_same_json({k: v for k, v in stored.items() if k != "file"},
                                    {k: v for k, v in item.items() if k != "file"}))
                if stored.get("file"):
                    _protocol_file(item["file"], stored["file"], folder.name)
    if checked or shutdown.get("status") in (PASSED, "ok"):
        # Older adapters omit some launcher fields. Explicit contradictions
        # cannot attest a clean shutdown, even when both reports repeat them.
        _require(_clean_exit(shutdown) and shutdown.get("forced_cleanup", False) is False)
        if runtime is not None:
            # The built-in launcher includes baseline_preserved in the
            # shutdown verdict. A queue refusal has no positive verdict.
            _require(shutdown.get("others_preserved") is True)
    if checked:
        _require(protocol is not None and shutdown.get("status", PASSED) in (PASSED, "ok")
                 and shutdown.get("cleanup_verified") is True)
        result["one_c_started"] = True
    opening = mapping(platform.get("open")) if protocol is not None else {}
    if protocol is None and not checked and platform.get("linkage_ok") is True:
        # NativeBackend._blocked defaults cancelled to false when there is
        # no platform-result.json. It cannot negate an observed cancellation.
        _startup_facts(result, folder)
    copy = mapping(platform.get("base_copy"))
    if (path_refusal(platform) or mapping(opening.get("registration_wait")).get("acquired") is False
            or mapping(platform.get("metadata_check")).get("missing")
            or "copy_busy" in platform
            or mapping(copy.get("wait")).get("acquired") is False):
        _require(platform["status"] == BLOCKED and result["one_c_started"] is None)
        result["one_c_started"] = False
    return protocol


def _base_list_snapshot(value):
    """The launcher fingerprints the list even when the registry key is absent."""
    if not isinstance(value, dict) or value.get("root") != TITLES_ROOT:
        return False
    if value.get("present") is False:
        return "values" not in value and "sha256" not in value
    return (value.get("present") is True and type(value.get("values")) is int
            and value["values"] >= 0 and hash_value(value.get("sha256")))


def _cleanup(result, report, platform, runtime):
    cleanup = result["cleanup"]
    required = []
    shutdown = mapping(report.get("shutdown"))
    if result["backend"] == "native" and "platform_protocol" not in report:
        # Old reports did not bind unchecked sessions to a protocol. Do not
        # upgrade their historical result to verified lifecycle evidence.
        shutdown = {}
    for key in ("cleanup_verified", "others_preserved", "forced_cleanup"):
        cleanup[key] = _boolean(shutdown, key)
    copy = mapping(platform.get("base_copy"))
    no_copy = (path_refusal(platform) or "copy_busy" in platform
               or (set(copy) == {"wait"} and mapping(copy["wait"]).get("acquired") is False))
    if result["backend"] == "native" and platform["status"] != SKIPPED and not no_copy:
        required.append(cleanup["cleanup_verified"])
        wait = mapping(mapping(platform.get("open")).get("registration_wait"))
        # As in suite77._continuation_issue, the launcher takes its process
        # baseline only after acquisition. Its cleanup is still mandatory.
        stopped = (wait.get("acquired") is False and platform["status"] == BLOCKED
                   and cleanup["forced_cleanup"] is False
                   and ((platform.get("reason") == "cancelled" and result["cancelled"] is True)
                        or (platform.get("reason") == "open_timeout" and result["timeout_phase"] == "open")))
        if not stopped:
            required.extend([cleanup["others_preserved"], _clean_exit(shutdown)])
            if "status" in shutdown:
                required.append(shutdown["status"] in (PASSED, "ok"))
        if cleanup["forced_cleanup"]:
            required.append(False)
    config = report["inputs"].get("configuration")
    needs_list = runtime is not None and config is not None and not no_copy and platform["status"] != SKIPPED
    if needs_list or "base_list" in platform:
        base_list = platform.get("base_list", {})
        unchanged = _boolean(base_list, "unchanged")
        if "before" in base_list and "after" in base_list and unchanged is not None:
            _require(unchanged == _same_json(base_list["before"], base_list["after"]))
        if needs_list and not all(_base_list_snapshot(base_list.get(k)) for k in ("before", "after")):
            required.append(None)
        required.append(unchanged)
    if not no_copy and (copy or (config and platform["status"] != SKIPPED)):
        kept = cleanup["copy_kept"] = _boolean(copy, "kept")
        removed = cleanup["copy_removed"] = _boolean(mapping(copy.get("removal")), "removed")
        lock = mapping(copy.get("lock"))
        released = _boolean(lock, "released")
        if released and "lock" not in lock:
            released = None
        cleanup["lock_released"] = released
        source = mapping(copy.get("source_check"))
        unchanged = cleanup["source_unchanged"] = _boolean(source, "unchanged")
        if "count" in source:
            count = source["count"]
            _require(type(count) is int and count >= 0 and (unchanged is None or unchanged == (count == 0)))
        if "differences" in source:
            differences = source["differences"]
            _require(isinstance(differences, list) and (unchanged is None or unchanged == (not differences)))
        _require(not (kept and removed))
        if mapping(config).get("keep_copy") is True:
            required.append(kept)
        else:
            required.append(False if kept else removed)
        required.extend([released, unchanged])
    cleanup["status"] = ("not_applicable" if not required else "failed" if False in required else
                         "verified" if all(required) else "unknown")


def _activity(path, owner):
    owner = mapping(owner)
    token = owner.get("token")
    if (not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token)
            or type(owner.get("device")) is not int or type(owner.get("inode")) is not int):
        return "unknown"
    try:
        if not path.is_file():
            return "unknown"
        with path.open("rb") as stream:
            fd = stream.fileno()
            info = os.fstat(fd)
            if (info.st_size != 33 or not info.st_ino or (info.st_dev, info.st_ino) !=
                    (owner["device"], owner["inode"]) or os.read(fd, 32) != token.encode("ascii")):
                return "unknown"
            if os.name == "nt":
                # Mandatory Windows byte lock. Distinguish lock conflict from
                # access denied, short reads and any other I/O error.
                try:
                    last, _ = _winapi.ReadFile(msvcrt.get_osfhandle(fd), 1)
                    if last != b"\n":
                        return "unknown"
                except OSError as error:
                    return "active" if error.winerror == 33 else "unknown"
            else:
                if os.read(fd, 1) != b"\n":
                    return "unknown"
                try:
                    fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return "active"
            return "interrupted"
    except OSError:
        return "unknown"


def _observations(path, run_id, *, growing=False):
    """Complete observations from this run, newest first, within the bounded tail."""
    if not path.is_file():
        return
    if growing:
        path.inputs.append_only.add(path.parts)
    with path.open("rb") as stream:
        start = max(0, os.fstat(stream.fileno()).st_size - (1 << 20))
        stream.seek(start)
        lines = stream.read(1 << 20).split(b"\n")
    for line in reversed(lines[bool(start):-1]):
        try:
            row = _parse(line)
        except (ValueError, ConnectionBlocked, RecursionError):
            continue
        if mapping(row).get("run_id") == run_id and row.get("phase") in PROGRESS:
            yield row


def _pending(result, folder, saved):
    stage = saved["stage"]
    _require(stage in (*STAGES, "copy-waiting", "copy-acquired"))
    if stage.startswith("copy-"):
        result["phase"] = stage
        stage = "platform_check"
    result["stage"] = stage
    if result["backend"] != "native":
        result.update(one_c_started=False, platform_checked=False)
    if stage not in ("platform_check", "tests", "visual", "report"):
        return
    phases = (row["phase"] for row in _observations(folder / "observations.jsonl", folder.name, growing=True))
    if stage == "platform_check":
        result["phase"] = next(phases, result["phase"])
    # SimulationBackend enters cancel only on cancellation. Its subsequent
    # shutdown observations supersede the phase, not the fact of cancellation.
    if result["backend"] == "simulation" and (result["phase"] == "cancel" or "cancel" in phases):
        result["cancelled"] = True
    if result["backend"] == "native":
        trace = _startup_facts(result, folder)
        if trace is not None:
            # The native wrapper keeps observing "open" throughout the
            # launcher's work. Its own startup trace can be more specific.
            if stage == "platform_check" and result["phase"] in (None, "copy-acquired", "open"):
                if any(e.get("stage") == "debugger_created" for e in trace["events"]):
                    result["phase"] = "starting"
                elif trace.get("waiting_for") == "registration":
                    result["phase"] = "waiting"


def _read(folder, profile, stand):
    final = folder / "run.json"
    marker = folder / "run-progress.json"
    pending = not final.is_file()
    if pending and not marker.is_file():
        raise ConnectionBlocked("not_found")
    result = status_result()
    result["run_id"] = folder.name
    saved = _json(marker if pending else final)
    tag = saved.get("profile") if pending else mapping(saved.get("inputs")).get("profile")
    directory = saved.get("directory") == config77.path_tag(folder) if pending else saved.get("run_dir") == str(folder)
    snapshot = saved.get("input_version")
    if (saved.get("run_id") != folder.name or tag != config77.path_tag(profile.path) or not directory
            or (snapshot is not None and snapshot.get("stand_profile") != config77.path_tag(stand.path))):
        raise ConnectionBlocked("not_found")
    _require(type(saved["schema_version"]) is int and saved["schema_version"] == 1
             and saved["tool"] == "harness77" and saved["operation"] == ("run-progress" if pending else "run"))
    backend = saved["backend"] if pending else saved["platform"]["backend"]
    _require(backend in config77.BACKENDS)
    result["backend"] = backend
    if pending:
        _require(snapshot is not None)
        _pending(result, folder, saved)
        _version(result, saved, profile, stand, {})
        result["status"] = _activity(folder / "run.owner", saved.get("owner"))
        if final.is_file():  # The writer publishes before releasing the owner.
            return _read(folder, profile, stand)
        return result, None, None

    declared = mapping(mapping(saved.get("comparison")).get("stand"))
    if declared:
        _require(declared["backend"] == backend and declared["stand"] == saved["platform"]["stand"])
    if snapshot is None and saved["platform"].get("stand") != stand.name:
        raise ConnectionBlocked("not_found")
    _require(saved.get("mode", "full") == "full")
    stages = _stages(saved)
    build = stages["build"]
    configuration = stages.get("configuration", {})
    changed = _configuration_rows(configuration.get("changed", []), configuration.get("changed_forms", []))
    platform = stages["platform_check"]
    matched, baselines = _version(result, saved, profile, stand, build, platform)
    template = type(folder)(profile.template) if matched["template_sha256"] else None
    visual_confirmed = _artifacts(folder, saved, stages, stand, template, baselines)
    runtime = mapping(snapshot).get("runtime")
    if runtime is not None:
        _require(backend == "native" and runtime in ("headless", "forms"))
    if matched["stand_profile_sha256"]:
        _require(runtime is None or runtime == stand.extra.get("runtime"))
        runtime = stand.extra.get("runtime")
    protocol = _platform(result, folder, saved, platform, build, changed, runtime)
    _static_evidence(folder, saved, stages, profile, changed)
    if "configuration" not in stages and (declared or matched["stand_profile_sha256"]):
        # Before the backend runs the identity is a path tag. The backend
        # replaces it with the base name. Never resolve a path from a report.
        base = (declared or stand.public())["base"]
        _require(hash_value(base["sha256"]) and isinstance(base["name"], str)
                 and saved["platform"]["base"] in (base, base["name"]))
    if backend == "simulation":
        scenario = None
        if platform["status"] == PASSED and matched.get("scenario_sha256"):
            scenario = _json(type(folder)(stand.scenario), expected_sha256=result["input_version"]["scenario_sha256"])
            protocol = _simulation_pass(scenario, folder.name, platform, build)
        _simulation_timing(folder, saved, platform, scenario)
    operations, window, description = _operation_files(folder, platform, protocol, native=backend == "native",
                                                       inputs=saved["inputs"])
    if backend == "native" and protocol is not None:
        _native_load(protocol, runtime, saved["inputs"], window, description)
    legacy_simulation = (backend == "simulation" and snapshot is None
                         and "run_id" not in platform and "ert_sha256" not in platform)
    tests = _tests(folder, saved["inputs"]["tests"], stages["tests"], operations,
                   legacy_simulation=legacy_simulation)
    _cleanup(result, saved, platform, runtime)
    unconfirmed = tests is None or not visual_confirmed
    verdict = None if unconfirmed and saved["status"] == PASSED else saved["status"]
    result.update(status="completed", stage="report", result=verdict, exit_code=saved["exit_code"], tests=tests)
    return result, saved, protocol


def read_status(root, run_id, *, activation=None):
    """Read one Local or direct run. Never use any path supplied by the client."""
    return read_run(root, run_id, activation=activation)[0]


def read_review_run(root, run_id):
    """Owner-only snapshot of the fixed layout created by accept-patch, without Local activation."""
    with project._project_root(PurePath(root)) as directory:
        _require(_valid_id(run_id))
        inputs = type(directory).inputs = _Snapshot()
        stand_file, profile_file = directory / "stand.toml", directory / "project.toml"
        _require(stand_file.is_file())
        snapshot = inputs.profile(stand_file)
        load = project._bind(config77.load_stand, _load_toml=lambda parsed: parsed)
        stand = load(snapshot)
        inputs.protect(stand, snapshot[0]["stand"]["base"])
        _require(stand.backend == "native" and stand.copy_path and not inputs.copy_overlaps())
        _require(profile_file.is_file())
        profile = project._project(inputs.profile(profile_file))
        _require(profile.uses_base_copy and not profile.keep_copy)
        result = _read(directory / "runs" / run_id, profile, stand)
        inputs.confirm(directory)
        return result


def read_run(root, run_id, *, activation=None):
    """For local evaluators only. Return the exact evidence verified in the same snapshot."""
    failure = "config_invalid"
    try:
        with project._project_root(PurePath(root)) as directory:
            Input = type(directory)
            inputs = Input.inputs = _Snapshot()
            _, local = project._connection(directory, activation, valid_arguments=_valid_id(run_id))
            if "project" not in local.data["bindings"]:
                raise ConnectionBlocked("project_unbound")
            failure = "stand_invalid"
            stand_file = project._bound_file(local, "stand")
            snapshot = inputs.profile(stand_file)
            load = project._bind(config77.load_stand, _load_toml=lambda parsed: parsed)
            stand = load(snapshot)
            inputs.protect(stand, snapshot[0]["stand"]["base"])
            failure = "project_invalid"
            profile_path = project._bound_file(local, "project")
            if stand.backend == "simulation" and not Input(stand.scenario).is_file():
                raise ConnectionBlocked("scenario_missing")
            if stand.backend == "import" and not Input(stand.import_protocol).is_file():
                raise ConnectionBlocked("protocol_missing")
            if stand.backend == "native" and not (stand.exe and ("launcher" in stand.extra or "runtime" in stand.extra)):
                raise ConnectionBlocked("native_incomplete")
            if "runtime" in stand.extra and stand.copy_path is None:
                raise ConnectionBlocked("runtime_requires_copy")
            profile = project._project(inputs.profile(profile_path))
            if "runtime" in stand.extra and not profile.uses_base_copy:
                raise ConnectionBlocked("runtime_requires_copy")
            if profile.uses_base_copy and not stand.copy_path:
                raise ConnectionBlocked("copy_not_configured")
            if profile.uses_base_copy and inputs.copy_overlaps():
                raise ConnectionBlocked("copy_path_overlap")
            failure = "invalid_report"
            results = local.home / "results" if activation else directory / ".artifacts" / "runs"
            result = _read(results / run_id, profile, stand)
            inputs.confirm(directory)
            return result
    except ConnectionBlocked as error:
        return status_result(error.code), None, None
    except _UnsafePath:
        return status_result("unsafe_path"), None, None
    except Exception:
        return status_result(failure), None, None
