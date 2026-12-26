"""JSON-RPC project discovery and read-only status, using only synthetic projects."""

from contextlib import ExitStack, contextmanager
import io
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from harness77 import __version__, config77, connect77, mcp77, project_status77 as status77
from harness77.local_launcher77 import Local
from harness77.project_status77 import _InputPath
from stage4_fixtures import base_scenario, write_project, write_sim_stand


SECRET = "CANARY_125"
PROJECT = {"project": "../project.toml", "stand": "../stand.toml"}
LINT = {"lint": "../input.1s"}


class ProjectStatusTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="h77-status-")
        self.addCleanup(temporary.cleanup)
        self.child_env = {
            "PYTHONPATH": str(Path(mcp77.__file__).resolve().parents[1]),
            "PYTHONNOUSERSITE": "1",
            "TEMP": temporary.name, "TMP": temporary.name, "TMPDIR": temporary.name,
        }
        self.parent = Path(temporary.name).resolve()
        self.root = self.parent / ("проект " + SECRET)
        self.home = self.root / ".harness77"
        self.home.mkdir(parents=True)
        self.config = self.home / "config.json"
        self.marker = self.root / "harness77.txt"
        self.marker.write_text(SECRET, encoding="utf-8")
        (self.root / "input.1s").write_text(SECRET, encoding="utf-8")
        self.connect(LINT)
        self.start()

    def connect(self, bindings, **changes):
        data = {"schema_version": 1, "version": __version__, "sha256": "a" * 64,
                "bindings": bindings, "url": f"https://invalid.example/{SECRET}",
                "external_python": f"../../{SECRET}", **changes}
        self.config.write_text(json.dumps(data), encoding="utf-8")

    def simulation(self):
        self.project = write_project(self.root, project_id=SECRET)
        self.stand = write_sim_stand(self.root, base_scenario(), name=SECRET, base=f"../base-{SECRET}")
        self.connect(PROJECT)

    def native_profile(self, root):
        native = root / "native.toml"
        native.write_text('schema_version=1\n[stand]\nname="s"\nbackend="native"\n'
                          'launcher="fake"\n[stand.paths]\nexe="fake"\n[stand.base]\npath="unused"\n',
                          encoding="utf-8")
        return native

    def start(self, activation="", *, cwd=None):
        self.output, self.log = io.BytesIO(), io.StringIO()
        with patch.object(mcp77, "os", environ={"HARNESS77_LOCAL_CONFIG": str(activation)}):
            self.server = mcp77.Server(io.BytesIO(), self.output, cwd=cwd or self.root, log=self.log)
        self.request_id = 0

    def rpc(self, method, **params):
        self.request_id += 1
        request = {"jsonrpc": "2.0", "id": self.request_id, "method": method, "params": params}
        offset = self.output.tell()
        self.server._handle(json.dumps(request).encode())
        for worker in self.server.workers:
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
        reply = json.loads(self.output.getvalue()[offset:])
        self.assertEqual((reply["jsonrpc"], reply["id"]), ("2.0", self.request_id))
        return reply

    def request(self, method, **params):
        reply = self.rpc(method, **params)
        self.assertNotIn("error", reply)
        return reply["result"]

    def discover(self, version="2025-06-18"):
        init = self.request("initialize", protocolVersion=version, capabilities={})
        self.assertIn("project-status", init["instructions"])
        self.server._handle(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
        tools = self.request("tools/list")["tools"]
        tool, = [item for item in tools if item["name"] == "project-status"]
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertFalse(tool["annotations"]["destructiveHint"])
        self.assertFalse(tool["annotations"]["openWorldHint"])
        self.assertEqual(tool["inputSchema"], {"type": "object", "properties": {}, "required": [],
                                                "additionalProperties": False})
        schema = tool["outputSchema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        return init, schema

    def status(self, code=None, **params):
        reply = self.request("tools/call", name="project-status", **params)
        # Never include the transcript or process arguments in a failure report.
        transcript = json.dumps(reply, ensure_ascii=False) + self.log.getvalue()
        for needle in (SECRET, self.parent.name, "a" * 64, "ВВВ", "invalid.example", "input.1s", "stand.toml",
                       "config.json", "Traceback", '"argv"', '"cwd"', '"stdout"', '"stderr"'):
            self.assertFalse(needle in transcript, "Unexpected private data in the status reply or log")
        self.assertEqual(reply["isError"], code is not None)
        data = reply["structuredContent"]
        item, = reply["content"]
        self.assertEqual(item["type"], "text")
        self.assertEqual(json.loads(item["text"]), data)
        self.assertEqual(data["tool"], "project-status")
        self.assertEqual(data["code"], code)
        self.assertEqual(data["status"], "disabled" if code == "disabled" else "blocked" if code else "configured")
        self.assertEqual(bool(data["reason"]), bool(code))
        self.assertIs(data["launch_performed"], False)
        self.assertIs(data["platform_checked"], False)
        self.assertEqual(set(data["modes"]), {"lint", "run", "suite", "native", "simulation", "import"})
        for mode in data["modes"].values():
            self.assertEqual(set(mode), {"available", "code", "reason"})
            self.assertIsInstance(mode["available"], bool)
            if mode["available"]:
                self.assertIsNone(code)
                self.assertIsNone(mode["code"])
                self.assertIsNone(mode["reason"])
            else:
                self.assertTrue(mode["code"])
                self.assertTrue(mode["reason"].strip())
                if code:
                    self.assertEqual((mode["code"], mode["reason"]), (code, data["reason"]))
        return data

    def available(self, data):
        return {key for key, mode in data["modes"].items() if mode["available"]}

    def denied_before_lookup(self, component, code="unsafe_path"):
        """A sanitized denial alone does not prove the server stayed inside the root."""
        attempts = []

        def guard(method):
            def checked(path, *args, **kwargs):
                if component in path.parts:
                    attempts.append((method.__name__, path))
                    raise AssertionError(SECRET)
                return method(path, *args, **kwargs)
            return checked

        with ExitStack() as stack:
            for name in ("stat", "lstat", "resolve", "open"):
                stack.enter_context(patch.object(Path, name, guard(getattr(Path, name))))
            for name in ("_open_fd", "_info"):
                method = getattr(status77, name)

                def checked(parent, part, _method=method, **kwargs):
                    if part == component:
                        attempts.append((_method.__name__, part))
                        raise AssertionError(SECRET)
                    return _method(parent, part, **kwargs)

                stack.enter_context(patch.object(status77, name, checked))
            self.status(code)
        self.assertEqual(attempts, [])

    def test_direct_lint_discovery_and_negotiated_version(self):
        init, schema = self.discover()
        data = self.status(arguments={})
        self.assertEqual(set(data), set(schema["required"]))
        self.assertEqual(set(data["modes"]), set(schema["properties"]["modes"]["required"]))
        self.assertEqual(data["harness77_version"], init["serverInfo"]["version"])
        self.assertEqual(data["pinned_version"], __version__)
        self.assertEqual(data["mcp_version"], "2025-06-18")
        self.assertIsNone(data["platform_version"])
        self.assertIsNone(data["backend"])
        self.assertEqual(self.available(data), {"lint"})
        self.assertEqual(data["modes"]["native"]["code"], "stand_unbound")
        self.discover("unknown-" + SECRET)
        self.assertEqual(self.status()["mcp_version"], mcp77.PROTOCOL_VERSIONS[0])

    def test_slow_status_does_not_delay_ping_or_run_and_suite_cancellation(self):
        self.simulation()
        load = Local.load
        for (name, role), activation in product((("run", "project"), ("suite", "suite")), ("", self.config)):
            with self.subTest(tool=name, launcher=bool(activation)):
                self.start(activation)
                active, reading = threading.Event(), threading.Event()
                cancelled, release = threading.Event(), threading.Event()

                def communicate(timeout):
                    active.set()
                    if cancelled.wait(timeout) or release.is_set():
                        return b"", b""
                    raise subprocess.TimeoutExpired(name, timeout)

                def slow_load(local):
                    if not active.is_set():  # Local check for the initial CLI call
                        return load(local)
                    reading.set()
                    if not release.wait(5):
                        raise TimeoutError("protocol reader blocked on Local")
                    return load(local)

                def requests():
                    try:
                        yield json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                          "params": {"name": name, "arguments": {
                                              role: f"{role}.toml", "stand": "stand.toml"}}}).encode()
                        self.assertTrue(active.wait(5))
                        yield b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"project-status"}}'
                        self.assertTrue(reading.wait(5))
                        yield b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":1}}'
                        yield b'{"jsonrpc":"2.0","id":3,"method":"ping"}'
                        # Both must happen before releasing Local or closing stdin (which also stops runs).
                        self.assertTrue(cancelled.wait(5))
                        self.assertEqual([json.loads(line)["id"] for line in self.output.getvalue().splitlines()], [3])
                    finally:
                        release.set()

                self.server.reader = requests()
                with (patch.object(Local, "load", slow_load), patch("subprocess.Popen") as child,
                      patch.object(self.server, "_cancel_path") as cancel_path):
                    child.return_value.communicate.side_effect = communicate
                    child.return_value.returncode = 2
                    cancel_path.return_value.touch.side_effect = cancelled.set
                    self.assertEqual(self.server.serve(), 0)
                    self.assertEqual(child.call_count, 1)
                    cancel_path.return_value.touch.assert_called_once_with()
                replies = [json.loads(line) for line in self.output.getvalue().splitlines()]
                self.assertEqual([row["id"] for row in replies], [3, 2])
                self.assertEqual(replies[0]["result"], {})
                self.assertEqual(replies[1]["result"]["structuredContent"]["status"], "configured")
                self.assertFalse(self.server.calls)

    def test_active_status_reserves_its_id_and_cancels_without_echo_or_reply(self):
        self.start(self.config)
        self.discover()
        reading, release = threading.Event(), threading.Event()
        load = Local.load

        def slow_load(local):
            reading.set()
            if not release.wait(5):
                raise TimeoutError(SECRET)
            return load(local)

        call = json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                           "params": {"name": "project-status", "_meta": {"progressToken": SECRET}}}).encode()
        cancel = json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                             "params": {"requestId": 3, "reason": SECRET}}).encode()
        offset = self.output.tell()
        with (patch.object(Local, "load", autospec=True, side_effect=slow_load) as loader,
              patch.object(self.server, "_cancel_path") as cancel_path):
            try:
                self.server._handle(call)
                self.assertTrue(reading.wait(5))
                self.server._handle(call)
                self.server._handle(cancel)
            finally:
                release.set()
                for worker in self.server.workers:
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())
            self.assertEqual(loader.call_count, 1)
            cancel_path.assert_not_called()
        duplicate, = map(json.loads, self.output.getvalue()[offset:].splitlines())
        self.assertEqual((duplicate["id"], duplicate["error"]["code"]), (3, -32600))
        self.assertFalse(SECRET in json.dumps(duplicate) + self.log.getvalue())
        self.assertFalse(self.server.calls)
        self.assertEqual(self.available(self.status()), {"lint"})  # id 3 is free again

    def test_busy_id_precedes_local_and_immediate_protocol_responses(self):
        self.start(self.config)
        init, _ = self.discover()
        offset = self.output.tell()
        reading, release = threading.Event(), threading.Event()
        load = Local.load

        def slow_load(local):
            reading.set()
            if not release.wait(5):
                raise TimeoutError(SECRET)
            return load(local)

        def message(method, params, identifier=3):
            return json.dumps(dict(jsonrpc="2.0", id=identifier, method=method, params=params)).encode()

        duplicates = [
            ("tools/call", {"name": "lint", "arguments": {"paths": [SECRET]}}),
            ("tools/call", {"name": "run"}),
            ("tools/call", {"name": SECRET}),
            ("tools/call", [SECRET]),
            ("initialize", {"protocolVersion": "2024-11-05"}),
            ("tools/list", {}), ("ping", {}), (SECRET, {}),
        ]

        def requests():
            try:
                yield message("tools/call", {"name": "project-status"})
                self.assertTrue(reading.wait(5))
                self.marker.unlink()
                for method, params in duplicates:
                    yield message(method, params)
                yield message("ping", {}, "3")  # a string and a number are distinct
            finally:
                release.set()

        self.server.reader = requests()
        with (patch.object(Local, "load", slow_load),
              patch.object(status77, "launcher_defaults", wraps=status77.launcher_defaults) as defaults,
              patch.object(self.server, "_execute") as execute):
            self.assertEqual(self.server.serve(), 0)
            self.assertEqual(defaults.call_count, 0)
            self.assertEqual(execute.call_count, 0)
        replies = list(map(json.loads, self.output.getvalue()[offset:].splitlines()))
        self.assertEqual(len(replies), len(duplicates) + 2)
        for reply in replies[:-2]:
            self.assertEqual((reply["jsonrpc"], reply["id"], reply["error"]["code"]), ("2.0", 3, -32600))
            self.assertNotIn("result", reply)
        self.assertEqual(replies[-2], {"jsonrpc": "2.0", "id": "3", "result": {}})
        self.assertEqual(replies[-1]["id"], 3)
        self.assertEqual(replies[-1]["result"]["structuredContent"]["status"], "configured")
        self.assertEqual(self.server.protocol_version, init["protocolVersion"])
        self.assertFalse(SECRET in json.dumps(replies) + self.log.getvalue())
        self.assertFalse(self.server.calls)

    def test_unexpected_status_worker_error_is_sanitized_and_recoverable(self):
        init, schema = self.discover()
        with patch.object(status77, "read_status", side_effect=RuntimeError(SECRET)):
            data = self.status("status_unavailable")
        self.assertEqual(set(data), set(schema["required"]))
        self.assertEqual(data["mcp_version"], init["protocolVersion"])
        self.assertIsNone(data["pinned_version"])
        self.assertIsNone(data["backend"])
        self.assertEqual(self.available(self.status()), {"lint"})

    def test_direct_mcp_recognizes_unprepared_connect_lint(self):
        root = self.parent / "new-project"
        root.mkdir()
        source = root / "Модуль проверки.1s"
        source.write_text(SECRET, encoding="utf-8")
        (root / "unrelated.toml").write_text("invalid " + SECRET, encoding="utf-8")
        url = f"https://invalid.example/{SECRET}/harness77-{__version__}-py3-none-any.whl"
        with (patch("socket.socket", side_effect=AssertionError(SECRET)) as network,
              patch.object(Local, "select", side_effect=AssertionError(SECRET)) as select,
              patch("subprocess.Popen", side_effect=AssertionError(SECRET)) as child):
            connect77.connect(root, lint=source.name, sha256="a" * 64, url=url)
            self.start(cwd=root)
            self.discover()
            data = self.status()
            self.assertEqual(self.available(data), {"lint"})
            self.assertEqual(data["pinned_version"], __version__)
            source.unlink()
            self.status("lint_missing")
            for guard in (network, select, child):
                self.assertEqual(guard.call_count, 0)
        self.assertFalse((root / ".harness77/cache").exists())
        self.assertFalse((root / ".harness77/results").exists())

    def test_fresh_stdio_server_for_lint_simulation_and_broken_activation(self):
        # Start only the MCP server. The in-process test below guards against
        # subprocesses created by the server itself.
        requests = (
            b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}\n'
            b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
            b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"project-status"}}\n'
        )
        for case, modes in (("lint", {"lint"}), ("simulation", {"simulation", "run"}), ("broken", set())):
            with self.subTest(case=case):
                if case == "simulation":
                    self.simulation()
                if case == "broken":
                    self.config.write_text(SECRET, encoding="utf-8")
                env = dict(self.child_env, HARNESS77_LOCAL_CONFIG="" if case == "lint" else str(self.config))
                try:
                    process = subprocess.run([sys.executable, "-B", "-m", "harness77", "mcp"], input=requests,
                                             cwd=self.root, env=env, capture_output=True, timeout=30)
                except subprocess.SubprocessError:
                    raise AssertionError("MCP stdio server failed") from None
                self.assertEqual(process.returncode, 0)
                self.assertFalse(SECRET.encode() in process.stdout + process.stderr)
                init, tools, call = [json.loads(line)["result"] for line in process.stdout.splitlines()]
                self.assertIn("project-status", init["instructions"])
                tool, = [item for item in tools["tools"] if item["name"] == "project-status"]
                schema = tool["outputSchema"]
                data = call["structuredContent"]
                self.assertEqual(data, json.loads(call["content"][0]["text"]))
                self.assertEqual(set(data), set(schema["required"]))
                fields = schema["properties"]
                self.assertEqual(data["mcp_version"], init["protocolVersion"])
                self.assertEqual(data["harness77_version"], init["serverInfo"]["version"])
                self.assertIn(data["status"], fields["status"]["enum"])
                self.assertIn(data["backend"], fields["backend"]["enum"])
                self.assertIn(data["code"], fields["code"]["enum"])
                self.assertEqual(set(data["modes"]), set(fields["modes"]["required"]))
                for name, mode in data["modes"].items():
                    spec = fields["modes"]["properties"][name]
                    self.assertEqual(set(mode), set(spec["required"]))
                    self.assertIn(mode["code"], spec["properties"]["code"]["enum"])
                self.assertEqual(self.available(data), modes)
                self.assertEqual(call["isError"], case == "broken")
                self.assertEqual(data["code"], "config_invalid" if case == "broken" else None)
                self.assertIs(data["launch_performed"], False)
                self.assertIs(data["platform_checked"], False)

    def test_cold_and_repeated_calls_do_not_attempt_bytecode_writes(self):
        # Use a fresh interpreter with normal caching and an empty cache for
        # each profile. Intercept even unsuccessful writes before they reach disk.
        probe = b"""
from importlib.machinery import SourceFileLoader
import io, json, sys
from harness77.mcp77 import Server

assert not sys.dont_write_bytecode
out = io.BytesIO()
server = Server(io.BytesIO(), out)

def rpc(i, method, **params):
    offset = out.tell()
    server._handle(json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params)).encode())
    for worker in server.workers:
        worker.join(timeout=5)
        assert not worker.is_alive()
    return json.loads(out.getvalue()[offset:])["result"]

rpc(1, "initialize", protocolVersion="2025-11-25")
server._handle(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
assert any(t["name"] == "project-status" for t in rpc(2, "tools/list")["tools"])
attempts = []
def record(loader, *args, **kwargs):
    attempts.append(i)

original = SourceFileLoader.set_data
try:
    SourceFileLoader.set_data = record
    for i in (3, 4):
        reply = rpc(i, "tools/call", name="project-status")
        assert not sys.dont_write_bytecode
        assert not reply["isError"] and reply["structuredContent"]["status"] == "configured"
finally:
    SourceFileLoader.set_data = original
print(json.dumps([attempts.count(3), attempts.count(4)]))
"""
        self.simulation()
        original = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        for name, extra in (
            ("lint", ""),
            ("simulation", ""),
            ("visual", '[visual]\nbaselines="images"\n[[visual.checks]]\nname="check"\nstate="open"\n'),
            ("fixture", '[platform.parameters]\nfixture_setup_file="module.1s"\n'),
            ("runtime", '[configuration]\nmodules="modules"\n'),
            ("print", '[[configuration.print_forms]]\nert="form.ert"\ndocuments=["Документ.Проба"]\n'),
        ):
            with self.subTest(profile=name):
                self.connect(LINT if name == "lint" else PROJECT)
                if name in ("runtime", "print"):
                    self.runtime_stand("forms")
                self.project.write_text(original + extra, encoding="utf-8")
                env = dict(self.child_env, PYTHONPYCACHEPREFIX=str(self.parent / ("cache-" + name)))
                try:
                    child = subprocess.run([sys.executable, "-"], input=probe, cwd=self.root, env=env,
                                           capture_output=True, timeout=30)
                except subprocess.SubprocessError:
                    raise AssertionError("MCP cache probe failed") from None
                self.assertEqual(child.returncode, 0)
                self.assertEqual(json.loads(child.stdout), [0, 0])

    def test_launcher_simulation_and_changed_backend_in_one_session(self):
        self.simulation()
        self.start(self.config)
        self.discover()
        with patch.object(Local, "bindings", side_effect=AssertionError("would resolve the base")) as bindings:
            data = self.status()
            bindings.assert_not_called()
        self.assertEqual(self.available(data), {"simulation", "run"})
        self.assertEqual(data["backend"], "simulation")
        self.assertEqual(data["platform_version"], "sim-7.70.027")
        self.assertEqual(data["modes"]["suite"]["code"], "suite_unbound")
        self.assertEqual(data["modes"]["native"]["code"], "other_backend")
        self.stand.write_text('schema_version=1\n[stand]\nname="s"\nbackend="import"\n'
                              'import_protocol="sample.txt"\n[stand.base]\npath="unused"\n', encoding="utf-8")
        self.status("protocol_missing")
        (self.root / "sample.txt").write_text(SECRET, encoding="utf-8")
        self.assertEqual(self.available(self.status()), {"run", "import"})
        self.connect(LINT)
        self.assertEqual(self.available(self.status()), {"lint"})

    def test_launcher_refreshes_cli_defaults_even_after_an_earlier_call(self):
        self.simulation()
        native = self.native_profile(self.root)
        self.connect(dict(PROJECT, stand="../native.toml"))
        self.start(self.config)
        self.discover()

        def intercept(call):
            return {"isError": False, "argv": call.tool.argv(call.arguments)}

        with (patch.object(self.server, "_execute", side_effect=intercept) as execute,
              patch("subprocess.Popen", side_effect=AssertionError(SECRET)) as child):
            self.assertEqual(self.available(self.status()), {"native", "run"})
            lint = self.request("tools/call", name="lint", arguments={"paths": ["input.1s"]})
            self.assertFalse(lint["isError"])
            self.assertEqual(execute.call_count, 1)
            self.connect(PROJECT)
            self.assertEqual(self.available(self.status()), {"simulation", "run"})
            run = self.request("tools/call", name="run")
            self.assertFalse(run["isError"])
            self.assertIn(f"--stand={self.stand}", run["argv"])
            self.assertIn(f"--project={self.project}", run["argv"])
            self.assertIn(f"--output-root={self.home / 'results'}", run["argv"])
            self.assertNotIn(f"--stand={native}", run["argv"])
            self.config.write_text(SECRET, encoding="utf-8")
            blocked = self.request("tools/call", name="run")
            self.assertTrue(blocked["isError"])
            self.assertNotIn(SECRET, json.dumps(blocked))
            self.assertEqual(execute.call_count, 2)
            self.assertEqual(child.call_count, 0)

    def test_launcher_explicit_lint_does_not_resolve_an_external_stand(self):
        self.simulation()
        external = self.native_profile(self.parent)
        bindings = connect77.connection_bindings(self.root, self.home, None, self.project, external, None)
        self.connect(bindings)
        local = Local(self.config)
        local.load()
        self.assertEqual(local.bindings()["stand"], str(external))
        self.start(self.config)
        self.discover()
        self.denied_before_lookup(external.name)
        self.assert_cli_denied("unsafe_path")
        args = {"paths": ["input.1s"]}
        with (patch.object(Local, "path", side_effect=AssertionError(SECRET)) as bound,
              patch.object(self.server, "_execute", return_value={"isError": False}) as execute,
              patch("subprocess.Popen", side_effect=AssertionError(SECRET)) as child):
            self.assertFalse(self.request("tools/call", name="lint", arguments=args)["isError"])
            execute.assert_called_once()
            call = execute.call_args.args[0]
            self.assertEqual((call.tool.name, call.arguments), ("lint", args))
            self.marker.unlink()
            disabled = self.request("tools/call", name="lint", arguments=args)
            self.assertTrue(disabled["isError"])
            self.assertIn("disabled", disabled["content"][0]["text"])
            self.assertEqual(execute.call_count, 1)
            bound.assert_not_called()
            self.assertEqual(child.call_count, 0)

    def test_launcher_resolves_only_the_missing_run_and_suite_profiles(self):
        self.simulation()
        manifest = self.root / "suite.toml"
        manifest.write_text('schema_version=1\n[suite]\nid="one"\n[[scenarios]]\nid="s"\n'
                            'project="project.toml"\n', encoding="utf-8")
        profiles = {"project": self.project, "suite": manifest, "stand": self.stand}
        external = {"project": write_project(self.parent), "stand": self.native_profile(self.parent),
                    "suite": self.parent / "outside.toml"}
        external["suite"].write_bytes(manifest.read_bytes())
        self.start(self.config)
        self.discover()

        def intercept(call):
            call.tool.argv(call.arguments)  # Validate without launching the CLI.
            return {"isError": False}

        for outside in ("stand", "project", "suite", None):
            paths = profiles.copy()
            if outside:
                paths[outside] = external[outside]
            bindings = connect77.connection_bindings(self.root, self.home, None, **paths)
            self.connect(bindings)
            local = Local(self.config)
            local.load()
            self.assertEqual(local.bindings(), {k: str(v) for k, v in paths.items()})
            self.status("unsafe_path" if outside else None)
            for name, role in (("run", "project"), ("suite", "suite")):
                for explicit in ((role, "stand"), ("stand",), (role,), ()):
                    with self.subTest(name=name, outside=outside, explicit=explicit):
                        args = {key: profiles[key].name for key in explicit}
                        if len(explicit) == 2:
                            args["output_root"] = "local-results"
                        needed = {role, "stand"} - args.keys()
                        with (patch.object(Local, "path", autospec=True, side_effect=Local.path) as bound,
                              patch.object(self.server, "_execute", side_effect=intercept) as execute):
                            reply = self.request("tools/call", name=name, **({"arguments": args} if args else {}))
                        reads = [call.args[1] for call in bound.call_args_list]
                        self.assertTrue(set(reads) <= {bindings[key] for key in needed})
                        if outside in needed:
                            self.assertTrue(reply["isError"])
                            self.assertIn("unsafe_path", reply["content"][0]["text"])
                            execute.assert_not_called()
                        else:
                            self.assertFalse(reply["isError"])
                            self.assertCountEqual(reads, [bindings[key] for key in needed])
                            execute.assert_called_once()
                            expected = {key: str(profiles[key]) for key in needed}
                            expected.update(output_root=str(self.home / "results"))
                            self.assertEqual(execute.call_args.args[0].arguments, {**expected, **args})

    def test_other_cli_tools_use_no_profile_with_or_without_arguments(self):
        self.connect(dict(PROJECT, stand="../../outside.toml"))
        self.start(self.config)
        self.discover()
        self.status("unsafe_path")
        with (patch.object(Local, "path", side_effect=AssertionError(SECRET)) as bound,
              patch("subprocess.Popen", side_effect=AssertionError(SECRET)) as child):
            for tool in mcp77.TOOLS:
                if tool.name in ("run", "suite", "project-status"):
                    continue
                with self.subTest(tool=tool.name):
                    args = {a.name: ["input.1s"] if a.kind == "array" else "local" for a in tool.args if a.required}
                    tool.argv(args)
                    with patch.object(self.server, "_execute", return_value={"isError": False}) as execute:
                        reply = self.request("tools/call", name=tool.name, arguments=args)
                    self.assertFalse(reply["isError"])
                    execute.assert_called_once()
                    self.assertEqual(execute.call_args.args[0].arguments, args)
                    missing = self.request("tools/call", name=tool.name)
                    self.assertTrue(missing["isError"])
                    self.assertIn("нет обязательного аргумента", missing["content"][0]["text"])
            self.assertEqual(bound.call_count, 0)
            self.assertEqual(child.call_count, 0)

    def test_invalid_cli_arguments_do_not_fall_back_to_overridden_profiles(self):
        self.connect(dict(PROJECT, suite="../suite.toml", stand="../../outside.toml"))
        self.start(self.config)
        with (patch.object(Local, "path", side_effect=AssertionError(SECRET)) as bound,
              patch("subprocess.Popen", side_effect=AssertionError(SECRET)) as child):
            for name, role in (("run", "project"), ("suite", "suite")):
                for args in ([], {role: "local.toml", "stand": None}):
                    with self.subTest(name=name, malformed_object=isinstance(args, list)):
                        reply = self.request("tools/call", name=name, arguments=args)
                        self.assertTrue(reply["isError"])
                        self.assertIn("ожидается", reply["content"][0]["text"])
            self.assertEqual(bound.call_count, 0)
            self.assertEqual(child.call_count, 0)

    def test_launcher_checks_binding_values_only_when_used_but_status_checks_all(self):
        self.simulation()
        self.connect(dict(PROJECT, stand=[SECRET]))
        self.start(self.config)
        self.discover()
        self.status("bindings_invalid")
        self.assert_cli_denied("bindings_invalid")
        with patch.object(self.server, "_execute", return_value={"isError": False}) as execute:
            reply = self.request("tools/call", name="run", arguments={"stand": "stand.toml"})
            self.assertFalse(reply["isError"])
            execute.assert_called_once()
            self.assertEqual(execute.call_args.args[0].arguments,
                             {"project": str(self.project), "stand": "stand.toml",
                              "output_root": str(self.home / "results")})
        self.status("bindings_invalid")

    def assert_cli_denied(self, code, name="run", **arguments):
        with (patch("subprocess.Popen", side_effect=AssertionError(SECRET)) as child,
              patch.object(self.server, "_schedule", side_effect=AssertionError(SECRET)) as schedule):
            result = self.request("tools/call", name=name, arguments=arguments)
            # Never dump Popen kwargs (in particular its environment) on failure.
            self.assertEqual(child.call_count, 0)
            schedule.assert_not_called()
        self.assertTrue(result["isError"])
        self.assertIn(code, result["content"][0]["text"])
        self.assertFalse(SECRET in json.dumps(result) + self.log.getvalue())
        self.assertIsNone(self.server.cancel_dir)
        self.assertFalse(self.server.calls)

    def test_launcher_redirect_cannot_replace_the_project_marker_or_connection(self):
        self.simulation()
        self.start(self.config)
        self.addCleanup(self.server._close)
        self.discover()
        self.assertEqual(self.available(self.status()), {"simulation", "run"})
        foreign = self.parent / "other"
        home = foreign / ".harness77"
        home.mkdir(parents=True)
        (foreign / "harness77.txt").touch()
        write_project(foreign)
        self.native_profile(foreign)
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["bindings"]["stand"] = "../native.toml"
        (home / self.config.name).write_text(json.dumps(data), encoding="utf-8")
        self.marker.unlink()
        self.home.rename(self.root / "original")
        self.directory_link(self.home, home)
        with (patch.object(Local, "load", autospec=True, side_effect=Local.load) as load,
              patch.object(status77, "_open_fd", wraps=status77._open_fd) as raw,
              patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as resolve):
            self.status("disabled")
            self.assert_cli_denied("disabled")
            self.assertFalse(any(call.args[1] == self.home.name for call in raw.call_args_list))
            self.marker.touch()
            self.status("unsafe_path")
            self.assert_cli_denied("unsafe_path")
            load.assert_not_called()
            resolve.assert_not_called()
        self.assertEqual(self.request("ping"), {})

    def test_launcher_version_change_blocks_new_defaults_and_explicit_cli_arguments(self):
        self.simulation()
        self.start(self.config)
        self.addCleanup(self.server._close)
        self.discover()
        self.assertEqual(self.available(self.status()), {"simulation", "run"})
        self.native_profile(self.root)
        self.connect(dict(PROJECT, stand="../native.toml"), version="99.0.0")
        with (patch.object(_InputPath, "open", autospec=True, side_effect=_InputPath.open) as opened,
              patch.object(Local, "path", autospec=True, side_effect=Local.path) as bound):
            self.assertEqual(self.status("version_mismatch")["pinned_version"], "99.0.0")
            self.assert_cli_denied("version_mismatch")
            self.assert_cli_denied("version_mismatch", project="project.toml", stand="stand.toml")
            self.assert_cli_denied("version_mismatch", name="suite", suite="suite.toml")
            self.assert_cli_denied("version_mismatch", name="lint", paths=["input.1s"])
            bound.assert_not_called()
            self.assertEqual([call.args[0] for call in opened.call_args_list], [self.config] * 5)
        self.connect(PROJECT)
        with patch.object(self.server, "_execute", return_value={"isError": False}) as execute:
            self.assertFalse(self.request("tools/call", name="run")["isError"])
            self.assertEqual(execute.call_args.args[0].arguments["stand"], str(self.stand))

    def test_launcher_unknown_tool_precedes_connection_errors(self):
        self.start(self.config)
        self.discover()
        for state in ("valid", "version_mismatch", "config_invalid"):
            with self.subTest(state=state):
                if state == "version_mismatch":
                    self.connect(LINT, version="99.0.0")
                elif state == "config_invalid":
                    self.config.write_text(SECRET, encoding="utf-8")
                self.status(None if state == "valid" else state)
                with (patch.object(Local, "load", autospec=True, side_effect=Local.load) as load,
                      patch("subprocess.Popen", side_effect=AssertionError(SECRET)) as child):
                    reply = self.rpc("tools/call", name="catalog", arguments={"project": SECRET})
                self.assertEqual(child.call_count, 0)
                self.assertEqual(reply.get("error", {}).get("code"), -32602)
                self.assertNotIn("result", reply)
                self.assertEqual(load.call_count, 0)
                self.assertFalse(SECRET in json.dumps(reply) + self.log.getvalue())
                self.assertEqual(self.request("ping"), {})

    def test_launcher_rechecks_connection_and_stand_at_open(self):
        self.simulation()
        profiles = self.root / "profiles"
        profiles.mkdir()
        stand = write_sim_stand(profiles, base_scenario())
        self.connect(dict(PROJECT, stand="../profiles/stand.toml"))
        self.start(self.config)
        self.addCleanup(self.server._close)
        self.discover()
        self.status()
        for path in (self.config, stand):
            with self.subTest(name=path.name):
                self.assert_swap_refused(path, self.assert_cli_denied)
        self.status()
        stand.write_text(SECRET, encoding="utf-8")
        self.status("stand_invalid")
        self.assert_cli_denied("stand_invalid")

    def test_relative_launcher_activation_is_relative_to_the_same_server_root(self):
        self.simulation()
        self.start(self.config.relative_to(self.root))
        self.assertEqual(self.available(self.status()), {"simulation", "run"})
        with (patch.object(self.server, "_execute", return_value={"isError": False}) as execute,
              patch("subprocess.Popen", side_effect=AssertionError(SECRET)) as child):
            self.server._handle(b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"run"}}')
            for worker in self.server.workers:
                worker.join(timeout=5)
            execute.assert_called_once()
            self.assertEqual(execute.call_args.args[0].arguments["stand"], str(self.stand))
            self.assertEqual(child.call_count, 0)

    def test_suite_only_and_joint_bindings(self):
        self.simulation()
        manifest = self.root / "suite.toml"
        manifest.write_text('schema_version=1\n[suite]\nid="one"\n[[scenarios]]\nid="s"\n'
                            'project="project.toml"\nsources=["module.1s"]\n', encoding="utf-8")
        self.connect({"stand": "../stand.toml", "suite": "../suite.toml"})
        self.assertEqual(self.available(self.status()), {"suite", "simulation"})
        self.connect(dict(PROJECT, suite="../suite.toml"))
        self.assertEqual(self.available(self.status()), {"suite", "run", "simulation"})
        manifest.write_text("schema_version=1", encoding="utf-8")
        self.status("suite_invalid")

    def test_native_declarations_do_not_certify_or_probe_machine_paths(self):
        self.simulation()
        text = ('schema_version=1\n[stand]\nname="s"\nbackend="native"\nplatform_version="7.70.027"\n'
                f'launcher="../launcher-{SECRET}"\n[stand.paths]\nexe="../exe-{SECRET}"\n'
                f'[stand.base]\npath="../base-{SECRET}"\nuser="{SECRET}"\n')
        self.stand.write_text(text, encoding="utf-8")
        original = Path.stat
        paths = []

        def observe(path, *args, **kwargs):
            paths.append(path.name)
            return original(path, *args, **kwargs)

        with (patch.object(Path, "stat", observe),
              patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as resolve,
              patch.object(status77, "_open_fd", wraps=status77._open_fd) as opened,
              patch.object(status77, "_info", wraps=status77._info) as info):
            data = self.status()
        self.assertEqual(self.available(data), {"native", "run"})
        self.assertEqual(data["platform_version"], "7.70.027")
        paths.extend(call.args[0].name for call in resolve.call_args_list)
        paths.extend(call.args[1] for reader in (opened, info) for call in reader.call_args_list)
        self.assertFalse(any(name.startswith(("base-", "exe-", "launcher-")) for name in paths))
        self.stand.write_text(text.replace('exe="../exe-' + SECRET + '"', ''), encoding="utf-8")
        self.status("native_incomplete")

    def runtime_stand(self, runtime, *, copy_path=True):
        text = ('schema_version=1\n[stand]\nname="s"\nbackend="native"\n'
                f'runtime="{runtime}"\n[stand.paths]\nexe="../exe-{SECRET}"\n'
                f'[stand.base]\npath="../base-{SECRET}"\n')
        if copy_path:
            text += f'copy_path="../copy-{SECRET}"\n'
        self.stand.write_text(text, encoding="utf-8")

    def test_runtime_requires_both_copy_declarations_without_probing_the_stand(self):
        self.simulation()
        _, schema = self.discover()
        original = self.project.read_text(encoding="utf-8")
        modules = '[configuration]\nmodules="modules"\n'
        forms = '[[configuration.print_forms]]\nert="form.ert"\ndocuments=["Документ.Проба"]\n'
        with (patch("harness77.native_runtime77.inspect_runtime", side_effect=AssertionError(SECRET)) as inspect,
              patch("harness77.doctor77.diagnose", side_effect=AssertionError(SECRET)) as diagnose,
              patch("subprocess.Popen", side_effect=AssertionError(SECRET)) as child):
            for runtime in ("headless", "forms"):
                for copy_path, declaration in ((False, ""), (False, modules), (True, ""),
                                                (True, modules), (True, forms)):
                    with self.subTest(runtime=runtime, copy_path=copy_path, project_copy=bool(declaration)):
                        self.runtime_stand(runtime, copy_path=copy_path)
                        self.project.write_text(original + declaration, encoding="utf-8")
                        configured = copy_path and bool(declaration)
                        code = None if configured else "runtime_requires_copy"
                        data = self.status(code)
                        self.assertEqual(data["backend"], "native")
                        self.assertIn(code, schema["properties"]["code"]["enum"])
                        self.assertEqual(self.available(data), {"native", "run"} if configured else set())
                        if copy_path:
                            self.denied_before_lookup("copy-" + SECRET, code)
            for guard in (inspect, diagnose, child):
                self.assertEqual(guard.call_count, 0)

    def test_runtime_requires_copy_for_every_suite_project(self):
        self.simulation()
        self.runtime_stand("forms")
        other = write_project(self.root / "second")
        modules = '[configuration]\nmodules="modules"\n'
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write(modules)
        (self.root / "suite.toml").write_text(
            'schema_version=1\n[suite]\nid="both"\n[[scenarios]]\nid="one"\nproject="project.toml"\n'
            '[[scenarios]]\nid="two"\nproject="second/project.toml"\n', encoding="utf-8")
        self.connect(dict(PROJECT, suite="../suite.toml"))
        self.start(self.config)
        self.discover()
        self.status("runtime_requires_copy")
        with other.open("a", encoding="utf-8") as stream:
            stream.write(modules)
        self.assertEqual(self.available(self.status()), {"native", "run", "suite"})

    def test_launcher_requires_copy_path_only_for_projects_using_a_copy(self):
        self.simulation()
        stand = self.native_profile(self.root)
        self.connect(dict(PROJECT, stand="../native.toml"))
        self.start(self.config)
        _, schema = self.discover()
        original = self.project.read_text(encoding="utf-8")
        launcher = stand.read_text(encoding="utf-8")
        for declaration in ('[configuration]\nmodules="modules"\n',
                            '[[configuration.print_forms]]\nert="form.ert"\ndocuments=["Документ.Проба"]\n'):
            with self.subTest(configuration=declaration):
                stand.write_text(launcher, encoding="utf-8")
                self.project.write_text(original, encoding="utf-8")
                self.assertEqual(self.available(self.status()), {"native", "run"})
                self.project.write_text(original + declaration, encoding="utf-8")
                data = self.status("copy_not_configured")
                self.assertEqual(data["backend"], "native")
                self.assertIn(data["code"], schema["properties"]["code"]["enum"])
                self.assertIn("copy_path", data["reason"])
                self.assertEqual(self.available(data), set())
                stand.write_text(launcher + f'copy_path="../copy-{SECRET}"\n', encoding="utf-8")
                self.denied_before_lookup("copy-" + SECRET, None)
                self.assertEqual(self.available(self.status()), {"native", "run"})

    def test_copy_paths_must_be_disjoint_by_declaration_without_probing_either(self):
        self.simulation()
        _, schema = self.discover()
        launcher = self.native_profile(self.root).read_text(encoding="utf-8")
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[configuration]\nmodules="modules"\n')
        cases = [
            ("store", "store"), ("store", "store/copy"), ("store/db", "store"),
            ("store", "other/../store/copy"), ("../store/db", "../store/./db"),
            ("store", (self.root / "store" / "copy").as_posix()),
        ]
        if os.name == "nt":
            cases.append(("Store", "STORE/copy"))
        with patch("harness77.basecopy77.copy_paths", side_effect=AssertionError(SECRET)) as probe:
            for base, target in cases + [("store", "store-copy"), ("../store/db", "../store/copy")]:
                with self.subTest(base=base, target=target):
                    self.stand.write_text(launcher.replace('"unused"', f'"{base}"') +
                                          f'copy_path="{target}"\n', encoding="utf-8")
                    code = "copy_path_overlap" if (base, target) in cases else None
                    self.denied_before_lookup(base.split("/")[0] if not base.startswith(".") else "store", code)
                    data = self.status(code)
                    self.assertEqual(self.available(data), set() if code else {"native", "run"})
            probe.assert_not_called()
        self.assertIn("copy_path_overlap", schema["properties"]["code"]["enum"])

    def test_distinct_windows_directory_names_can_hold_base_and_copy_or_fixture(self):
        self.simulation()
        self.discover()
        launcher = self.native_profile(self.root).read_text(encoding="utf-8").replace('"unused"', '"straße"')
        original = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 3")
        self.stand.write_text(launcher + 'copy_path="strasse"\n', encoding="utf-8")
        self.project.write_text(original + '[configuration]\nmodules="modules"\n', encoding="utf-8")
        self.denied_before_lookup("strasse", None)
        self.assertEqual(self.available(self.status()), {"native", "run"})

        self.stand.write_text(launcher, encoding="utf-8")
        folder = self.root / "strasse"
        folder.mkdir()
        (folder / "setup.1s").write_text(SECRET, encoding="utf-8")
        fixture = '[platform.parameters]\nfixture_setup_file="strasse/setup.1s"\n'
        self.project.write_text(original + fixture, encoding="utf-8")
        self.denied_before_lookup("straße", None)
        self.project.write_text(original + fixture.replace("strasse", "straße"), encoding="utf-8")
        self.denied_before_lookup("straße", "base_input")

    def test_stand_binding_cannot_probe_base_or_copy_before_parsing_declarations(self):
        self.simulation()
        text = self.stand.read_text(encoding="utf-8").replace("../base-" + SECRET, "store")
        self.stand.write_text(text + 'copy_path="replica"\n', encoding="utf-8")
        for directory in ("store", "replica"):
            (self.root / directory).mkdir()
            for activation in ("", self.config):
                self.start(activation)
                self.discover()
                for prefix in ("..", self.root.as_posix()):
                    with self.subTest(directory=directory, launcher=bool(activation), absolute=prefix != ".."):
                        self.connect(dict(PROJECT, stand=f"{prefix}/{directory}/../stand.toml"))
                        self.denied_before_lookup(directory)
                self.connect(PROJECT)
                self.assertEqual(self.available(self.status()), {"simulation", "run"})

    def test_invalid_windows_drive_is_never_a_configured_native_stand(self):
        self.simulation()
        self.discover()
        launcher = self.native_profile(self.root).read_text(encoding="utf-8")
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[configuration]\nmodules="modules"\n')
        for drive in ("*", "?", "7", "Я"):
            for key in ("path", "copy_path"):
                with self.subTest(drive=drive, key=key):
                    base, copy = ("bad", "copy") if key == "path" else ("store", "bad")
                    text = launcher.replace('"unused"', f'"{base}"') + f'copy_path="{copy}"\n'
                    self.stand.write_text(text.replace('"bad"', f'"{drive}:/bad"'), encoding="utf-8")
                    self.denied_before_lookup("bad", "base_path_invalid")
        self.stand.write_text(launcher.replace('"unused"', '"Z:/store"') + 'copy_path="z:/copy"\n',
                              encoding="utf-8")
        self.denied_before_lookup("store", None)

    def test_base_and_copy_are_excluded_before_looking_up_any_nested_input(self):
        self.simulation()
        self.discover()
        launcher = self.native_profile(self.root).read_text(encoding="utf-8")
        self.stand.write_text(launcher.replace('"unused"', '"dir/../store"') +
                              f'copy_path="{(self.root / "replica").as_posix()}"\n', encoding="utf-8")
        original = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        for directory in ("store", "replica"):
            folder = self.root / directory
            folder.mkdir()
            (folder / "1SJOURN.DBF").write_bytes(b"synthetic")
            for field in (
                '[platform.parameters]\nfixture_setup_file="{}/1SJOURN.DBF"',
                '[platform.parameters]\nfixture_verify_file="{}/1SJOURN.DBF"',
                '[platform.parameters]\nsteps_file="{}/steps.json"',
                '[[platform.tests]]\nname="p"\nexpect="passed"\nexpect_json_file="{}/expected.json"',
                '[[configuration.print_forms]]\nert="{}/form.ert"\ndocuments=["Документ.Проба"]',
                '[configuration]\nmodules="{}/modules"',
                '[analysis]\nglobals=["{}/../module.1s"]',
            ):
                with self.subTest(directory=directory, field=field):
                    self.project.write_text(original + field.format(directory), encoding="utf-8")
                    self.denied_before_lookup(directory, "base_input")
            if os.name == "nt":
                self.project.write_text(original.replace("module.1s", directory.upper() + "/module.1s"),
                                        encoding="utf-8")
                self.denied_before_lookup(directory.upper(), "base_input")
        self.project.write_text(original.replace("module.1s", "store-assets/module.1s"), encoding="utf-8")
        self.assertEqual(self.available(self.status()), {"native", "run"})

    def test_ambiguous_machine_directories_fail_closed_without_a_probe(self):
        self.simulation()
        _, schema = self.discover()
        self.assertIn("base_path_invalid", schema["properties"]["code"]["enum"])
        launcher = self.native_profile(self.root).read_text(encoding="utf-8")
        invalid = ["Q:ambiguous", "directory.", "//invalid.example/share/store"]
        if os.name == "nt":
            invalid.append("STORAG~1")
        for name in invalid:
            for field in ("path", "copy_path"):
                with self.subTest(field=field, name=name):
                    text = (launcher.replace('"unused"', f'"{name}"') if field == "path"
                            else launcher + f'copy_path="{name}"\n')
                    self.stand.write_text(text, encoding="utf-8")
                    self.denied_before_lookup(name.split("/")[-1], "base_path_invalid")

    def test_protected_directories_include_implicit_fixture_lookups(self):
        self.simulation()
        launcher = self.native_profile(self.root).read_text(encoding="utf-8")
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 3")
        self.project.write_text(text + '[platform.parameters]\nfixture_setup_file="input.1s"', encoding="utf-8")
        for probe in (config77.FIXTURE_RECIPE_FILE, config77.FIXTURE_REFRESH_LOCK):
            with self.subTest(probe=probe):
                self.stand.write_text(launcher.replace('"unused"', f'"{probe}"'), encoding="utf-8")
                self.denied_before_lookup(probe, "base_input")

    def test_stand_exclusions_precede_binding_suite_and_backend_lookups(self):
        self.simulation()
        self.start(self.config)
        self.discover()
        text = self.stand.read_text(encoding="utf-8").replace("../base-" + SECRET, "store")
        text += 'copy_path="replica"\n'
        self.stand.write_text(text, encoding="utf-8")
        for directory in ("store", "replica"):
            with self.subTest(directory=directory):
                for role in ("project", "suite"):
                    self.connect({role: f"../{directory}/file.toml", "stand": "../stand.toml"})
                    self.denied_before_lookup(directory, "base_input")
                self.connect(dict(PROJECT, suite="../suite.toml"))
                for fields in (f'project="{directory}/a.toml"', f'project="project.toml"\nsources=["{directory}/x"]'):
                    (self.root / "suite.toml").write_text(
                        'schema_version=1\n[suite]\nid="s"\n[[scenarios]]\nid="p"\n' + fields, encoding="utf-8")
                    self.denied_before_lookup(directory, "base_input")
                self.connect(PROJECT)
                for backend, key in (("simulation", "scenario"), ("import", "import_protocol")):
                    self.stand.write_text(text.replace("simulation", backend).replace(
                        'scenario = "scenario.json"', f'{key} = "{directory}/file"'), encoding="utf-8")
                    self.denied_before_lookup(directory, "base_input")
                self.stand.write_text(text, encoding="utf-8")

    def test_suite_copy_path_is_required_before_backend_selection(self):
        self.simulation()
        self.discover()
        other = write_project(self.root / "second")
        with other.open("a", encoding="utf-8") as stream:
            stream.write('[configuration]\nmodules="modules"\n')
        (self.root / "suite.toml").write_text(
            'schema_version=1\n[suite]\nid="both"\n[[scenarios]]\nid="one"\nproject="project.toml"\n'
            '[[scenarios]]\nid="two"\nproject="second/project.toml"\n', encoding="utf-8")
        self.connect({"stand": "../stand.toml", "suite": "../suite.toml"})
        for backend, profile in (
            ("native", self.native_profile(self.root).read_text(encoding="utf-8")),
            ("simulation", self.stand.read_text(encoding="utf-8")),
            ("import", 'schema_version=1\n[stand]\nname="s"\nbackend="import"\n'
                       'import_protocol="input.1s"\n[stand.base]\npath="unused"\n'),
        ):
            with self.subTest(backend=backend):
                self.stand.write_text(profile, encoding="utf-8")
                self.assertEqual(self.status("copy_not_configured")["backend"], backend)
                self.stand.write_text(profile + 'copy_path="unused-copy"\n', encoding="utf-8")
                self.assertEqual(self.available(self.status()), {backend, "suite"})

    def test_keep_copy_is_forbidden_only_for_projects_in_the_suite(self):
        self.simulation()
        self.runtime_stand("forms")
        _, schema = self.discover()
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[configuration]\nmodules="modules"\nkeep_copy=true\n')
        manifest = self.root / "suite.toml"
        header = 'schema_version=1\n[suite]\nid="s"\n'
        scenario = '[[scenarios]]\nid="kept"\nproject="project.toml"\n'
        manifest.write_text(header + scenario, encoding="utf-8")
        self.connect({"stand": "../stand.toml", "suite": "../suite.toml"})
        data = self.status("suite_keep_copy")
        self.assertIn(data["code"], schema["properties"]["code"]["enum"])
        self.assertIn("keep_copy", data["reason"])
        self.assertEqual(self.available(data), set())
        self.connect(PROJECT)
        self.assertEqual(self.available(self.status()), {"native", "run"})
        other = write_project(self.root / "second")
        with other.open("a", encoding="utf-8") as stream:
            stream.write('[configuration]\nmodules="modules"\nkeep_copy=false\n')
        first = '[[scenarios]]\nid="other"\nproject="second/project.toml"\n'
        self.connect(dict(PROJECT, suite="../suite.toml"))
        manifest.write_text(header + first, encoding="utf-8")
        self.assertEqual(self.available(self.status()), {"native", "run", "suite"})
        manifest.write_text(header + first + scenario, encoding="utf-8")
        self.status("suite_keep_copy")
        self.project.write_text(self.project.read_text(encoding="utf-8").replace("true", "false"), encoding="utf-8")
        self.assertEqual(self.available(self.status()), {"native", "run", "suite"})

    def test_invalid_config_then_recovery_and_version_mismatch(self):
        self.config.write_text("{" + SECRET, encoding="utf-8")
        self.start(self.config)
        self.discover()
        self.status("config_invalid")
        self.connect(LINT, sha256=SECRET)
        self.status("config_invalid")
        self.connect(LINT, version="1.2.3/" + SECRET)
        self.status("config_invalid")
        self.connect(LINT, version="123.4.5")
        self.assertEqual(self.status("version_mismatch")["pinned_version"], "123.4.5")
        self.connect(LINT)
        self.status()
        self.config.unlink()
        self.status("config_missing")

    def test_invalid_profiles_and_sensitive_values(self):
        self.simulation()
        self.discover()
        text = self.stand.read_text(encoding="utf-8")
        for bad in (text.replace("simulation", SECRET), text + f'\npassword="{SECRET}"',
                    text.replace('scenario = "scenario.json"', ''), f"bad = '{SECRET}"):
            self.stand.write_text(bad, encoding="utf-8")
            self.status("stand_invalid")
        self.stand.write_text(text.replace("sim-7.70.027", "7.70.027 " + SECRET), encoding="utf-8")
        self.assertIsNone(self.status()["platform_version"])
        self.project.write_text(f'[project]\nid="{SECRET}"', encoding="utf-8")
        self.status("project_invalid")
        with patch.object(config77.tomllib, "load", side_effect=RuntimeError(SECRET)) as load:
            self.status("stand_invalid")
            load.assert_called_once()

    def test_marker_gate_precedes_all_config_access_in_both_sessions(self):
        for activation in ("", self.config):
            with self.subTest(launcher=bool(activation)), patch.object(Local, "load", wraps=Local.load) as load:
                self.marker.unlink()
                with (patch.object(_InputPath, "open", side_effect=AssertionError(SECRET)) as opened,
                      patch.object(status77, "_open_fd", wraps=status77._open_fd) as raw,
                      patch.object(status77, "_info", wraps=status77._info) as info):
                    self.start(activation)
                    self.discover()
                    self.status("disabled")
                    self.status("disabled", arguments={"root": SECRET})
                    opened.assert_not_called()
                    for reader in (raw, info):
                        self.assertFalse(any(call.args[1] in (self.home.name, self.config.name)
                                             for call in reader.call_args_list))
                load.assert_not_called()
            self.marker.touch()
            self.status()
            self.marker.unlink()
            with patch.object(Local, "load") as load:
                self.status("disabled")
                load.assert_not_called()
            self.marker.touch()

    @contextmanager
    def marker_metadata_only(self):
        marker_id = self.marker.stat().st_ino
        raw, attempts = status77._open_fd, []

        def guard(parent, name, *, read=False):
            fd = raw(parent, name, read=read)
            if read and os.fstat(fd).st_ino == marker_id:
                os.close(fd)
                attempts.append(True)
                raise AssertionError(SECRET)
            return fd

        with patch.object(status77, "_open_fd", guard):
            try:
                yield
            finally:
                self.assertFalse(attempts, "The permission marker was opened for data")

    def test_marker_is_never_a_binding_even_with_an_alternate_spelling(self):
        self.simulation()
        paths = ["../harness77.txt", ".././harness77.txt", str(self.marker)]
        alternate = self.root / "HARNESS77.TXT"
        if alternate.exists() and alternate.samefile(self.marker):
            paths.append("../HARNESS77.TXT")
            if os.name == "nt":
                paths.append(r"..\.\Harness77.Txt")
        for activation in ("", self.config):
            self.start(activation)
            self.discover()
            self.marker.write_bytes(self.stand.read_bytes())
            for role in ("stand", "project", "suite", "lint"):
                for index, path in enumerate(paths):
                    with self.subTest(launcher=bool(activation), role=role, spelling=index), self.marker_metadata_only():
                        self.connect({**({} if role == "lint" else PROJECT), role: path})
                        data = self.status("unsafe_path")
                        if role == "stand":
                            self.assertIsNone(data["backend"])
                            self.assertIsNone(data["platform_version"])
                            if activation:
                                self.assert_cli_denied("unsafe_path")
            self.connect(PROJECT)
            self.assertEqual(self.available(self.status()), {"simulation", "run"})

    def test_marker_is_never_a_nested_input(self):
        self.simulation()
        original = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        stand = self.stand.read_text(encoding="utf-8")
        manifest = self.root / "suite.toml"
        suite = 'schema_version=1\n[suite]\nid="s"\n[[scenarios]]\nid="p"\n'
        for activation in ("", self.config):
            self.start(activation)
            self.discover()
            self.connect(PROJECT)
            with self.marker_metadata_only():
                for extra in ('[platform.parameters]\nfixture_setup_file="harness77.txt"',
                              '[platform.parameters]\nfixture_verify_file="./harness77.txt"',
                              '[platform.parameters]\nsteps_file=".harness77/../harness77.txt"',
                              '[[platform.tests]]\nname="p"\nexpect="passed"\nexpect_json_file="harness77.txt"',
                              '[[configuration.print_forms]]\nert="harness77.txt"\ndocuments=["Документ.Проба"]'):
                    with self.subTest(launcher=bool(activation), field=extra.splitlines()[1].split("=")[0]):
                        self.project.write_text(original + extra, encoding="utf-8")
                        self.status("unsafe_path")
                self.project.write_text(original.replace("module.1s", "harness77.txt"), encoding="utf-8")
                self.status("unsafe_path")
                self.project.write_text(original, encoding="utf-8")
                for backend, field in (("simulation", "scenario"), ("import", "import_protocol")):
                    self.stand.write_text(stand.replace("simulation", backend).replace(
                        'scenario = "scenario.json"', f'{field} = "harness77.txt"'), encoding="utf-8")
                    self.status("unsafe_path")
                self.stand.write_text(stand, encoding="utf-8")
                self.connect({"suite": "../suite.toml", "stand": "../stand.toml"})
                for fields in ('project="harness77.txt"', 'project="project.toml"\nsources=["harness77.txt"]'):
                    manifest.write_text(suite + fields, encoding="utf-8")
                    self.status("unsafe_path")

    def test_an_unrelated_file_named_like_the_marker_is_a_valid_input(self):
        self.simulation()
        other = self.home / self.marker.name
        other.write_text(SECRET, encoding="utf-8")
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        self.project.write_text(text + '[platform.parameters]\nfixture_setup_file=".harness77/harness77.txt"',
                                encoding="utf-8")
        for activation in ("", self.config):
            self.start(activation)
            with self.marker_metadata_only():
                self.assertEqual(self.available(self.status()), {"simulation", "run"})

    def test_marker_moved_over_stand_at_open_is_rejected_before_stream_creation(self):
        self.simulation()
        self.start(self.config)
        raw, fdopen = status77._open_fd, os.fdopen

        def swap(parent, name, *, read=False):
            if read and name == self.stand.name:
                self.marker.replace(self.stand)
            return raw(parent, name, read=read)

        for check in (self.status, self.assert_cli_denied):
            self.marker.write_bytes(self.stand.read_bytes())
            with (patch.object(status77, "_open_fd", swap), patch("os.fdopen", wraps=fdopen) as opened):
                check("unsafe_path")
                self.assertFalse(self.marker.exists())
                self.assertEqual(opened.call_count, 1)  # only Local config

    def test_no_parent_search_or_fallback_from_foreign_launcher(self):
        foreign = self.parent / ".harness77" / "config.json"
        foreign.parent.mkdir()
        foreign.write_bytes(self.config.read_bytes())
        (self.parent / "harness77.txt").touch()
        with (patch.object(_InputPath, "open", side_effect=AssertionError(SECRET)) as opened,
              patch.object(Local, "load") as load):
            self.start(foreign)
            self.status("foreign_activation")
            self.assert_cli_denied("foreign_activation")
            self.start()
            self.config.unlink()
            self.status("config_missing")
            opened.assert_not_called()
            load.assert_not_called()

    def test_arguments_are_rejected_without_echo_or_config_access(self):
        self.start(self.config)
        with patch.object(Local, "load") as load:
            for arguments in ({"root": SECRET}, {"config": SECRET}, {SECRET: 1}, {"stand": SECRET},
                              {"project": "../elsewhere"}, [], None, False, SECRET):
                self.status("invalid_arguments", arguments=arguments)
            self.status("invalid_arguments", project=SECRET)
            load.assert_not_called()

    def test_invalid_bindings_and_missing_inputs(self):
        for bindings in ({}, {"stand": "x"}, dict(PROJECT, **LINT), {"project": "x"}, {SECRET: "x"},
                         {"lint": ""}, {"lint": [SECRET]}, None):
            self.connect(bindings)
            self.status("bindings_invalid")
        self.connect({"lint": "../missing"})
        self.status("lint_missing")
        self.connect(PROJECT)
        self.status("stand_missing")
        write_sim_stand(self.root, base_scenario(), base="unused")
        self.status("project_missing")
        self.simulation()
        (self.root / "scenario.json").unlink()
        self.status("scenario_missing")
        self.stand.unlink()
        self.status("stand_missing")

    def test_external_binding_is_rejected_before_lookup(self):
        self.simulation()
        outside = self.parent / "secret.toml"
        outside.write_text(SECRET, encoding="utf-8")
        for role in ("lint", "stand", "project", "suite"):
            for value in ("../../secret.toml", str(outside), "//invalid.example/share/secret.toml"):
                with self.subTest(role=role, value=value):
                    self.connect({**({} if role == "lint" else PROJECT), role: value})
                    self.denied_before_lookup(outside.name)

    def test_nested_profile_files_cannot_escape_to_a_sibling(self):
        self.simulation()
        original = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        outside = self.parent / "secret.ert"
        outside.write_text(SECRET, encoding="utf-8")
        for extra in ('[platform.parameters]\nfixture_setup_file="../secret.ert"',
                      '[platform.parameters]\nfixture_verify_file="../secret.ert"',
                      '[platform.parameters]\nsteps_file="../secret.ert"',
                      '[[platform.tests]]\nname="p"\nexpect="passed"\nexpect_json_file="../secret.ert"',
                      '[[configuration.print_forms]]\nert="../secret.ert"\ndocuments=["Документ.Проба"]'):
            with self.subTest(extra=extra):
                self.project.write_text(original + extra, encoding="utf-8")
                self.denied_before_lookup(outside.name)
        self.project.write_text(original.replace("module.1s", "../secret.ert"), encoding="utf-8")
        self.denied_before_lookup(outside.name)
        self.connect(dict(PROJECT, suite="../suite.toml"))
        for fields in ('project="../secret.ert"', 'project="project.toml"\nsources=["../secret.ert"]'):
            (self.root / "suite.toml").write_text(
                'schema_version=1\n[suite]\nid="s"\n[[scenarios]]\nid="p"\n' + fields, encoding="utf-8")
            self.denied_before_lookup(outside.name)

    def test_backend_inputs_stay_inside_the_project_before_any_lookup(self):
        self.simulation()
        outside = self.parent / "foreign.json"
        outside.write_text(SECRET, encoding="utf-8")
        for backend, field in (("simulation", "scenario"), ("import", "import_protocol")):
            with self.subTest(backend=backend):
                self.stand.write_text(f'schema_version=1\n[stand]\nname="s"\nbackend="{backend}"\n'
                                      f'{field}="../foreign.json"\n[stand.base]\npath="unused"\n', encoding="utf-8")
                self.denied_before_lookup(outside.name)

    def test_valid_nested_file_uses_core_validation_on_every_call(self):
        self.simulation()
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        self.project.write_text(text + '[platform.parameters]\nsteps_file="steps.json"', encoding="utf-8")
        steps = self.root / "steps.json"
        steps.write_text('[{"action":"test"}]', encoding="utf-8")
        self.status()
        steps.write_text(SECRET, encoding="utf-8")
        self.status("project_invalid")

    def test_core_reads_exact_checked_inputs_relative_to_nested_profile(self):
        self.simulation()
        with self.stand.open("a", encoding="utf-8") as stream:
            stream.write('copy_path="unused-copy"\n')
        profiles = self.root / "profiles"
        profile = write_project(profiles)
        steps = self.root / "steps.json"
        expected = profiles / "expected.json"
        steps.write_text('[{"action":"test"}]', encoding="utf-8")
        expected.write_text('{"control":42}', encoding="utf-8")
        text = profile.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        profile.write_text(text + '[platform.parameters]\nfixture_setup_file="../input.1s"\n'
                           f'steps_file="{steps.as_posix()}"\n[[platform.tests]]\nname="check"\n'
                           'expect="passed"\nexpect_json_file="expected.json"\n'
                           '[[configuration.print_forms]]\nert="../form.ert"\ndocuments=["Документ.Проба"]\n',
                           encoding="utf-8")
        self.connect(dict(PROJECT, project="../profiles/project.toml"))
        with patch.object(_InputPath, "open", autospec=True, side_effect=_InputPath.open) as opened:
            self.assertEqual(self.available(self.status()), {"simulation", "run"})
        files = [self.config, self.stand, profile, self.root / "input.1s", steps, expected, self.root / "form.ert"]
        self.assertCountEqual([call.args[0].parts for call in opened.call_args_list], [p.parts for p in files])
        # A fresh call must still apply the core's semantic checks.
        for path in (expected, self.root / "input.1s", self.root / "form.ert"):
            with self.subTest(path=path.name):
                saved = path.read_bytes()
                path.write_bytes(b"\0")
                self.status("project_invalid")
                path.write_bytes(saved)

    def test_one_snapshot_per_profile_even_with_shared_suite_project(self):
        self.simulation()
        manifest = self.root / "suite.toml"
        original = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        profiles = {
            self.project: original + '[platform.parameters]\nsteps_file="steps.json"\n',
            manifest: ('schema_version=1\n[suite]\nid="s"\n[[scenarios]]\nid="a"\nproject="project.toml"\n'
                       'sources=["steps.json"]\n[[scenarios]]\nid="b"\nproject="./project.toml"\n'),
        }
        self.connect(dict(PROJECT, suite="../suite.toml"))
        (self.root / "steps.json").write_text('[{"action":"test"}]', encoding="utf-8")
        outside = self.parent / "foreign.json"
        outside.write_text('[{"action":"foreign"}]', encoding="utf-8")
        original_open, original_resolve = _InputPath.open, _InputPath.resolve
        for changed in profiles:
            with self.subTest(profile=changed.name):
                for path, text in profiles.items():
                    path.write_text(text, encoding="utf-8")
                replacement = profiles[changed].replace("steps.json", "../foreign.json")
                opened, resolved = [], []

                def observe_open(path, *args, **kwargs):
                    # If the loader reopens the checked TOML it sees different bytes.
                    opened.append(path)
                    if path == changed and opened.count(changed) > 1:
                        return io.BytesIO(replacement.encode())
                    return original_open(path, *args, **kwargs)

                def observe_resolve(path, *args, **kwargs):
                    resolved.append(path.name)
                    return original_resolve(path, *args, **kwargs)

                with (patch.object(_InputPath, "open", observe_open),
                      patch.object(_InputPath, "resolve", observe_resolve)):
                    self.status()
                self.assertNotIn(outside.name, resolved)
                self.assertNotIn(outside, opened)
                for path in (self.config, self.stand, manifest, self.project):
                    self.assertEqual(opened.count(path), 1, path.name)
                changed.write_text(replacement, encoding="utf-8")
                self.denied_before_lookup(outside.name)

    def test_one_toml_bound_as_both_stand_and_project(self):
        self.simulation()
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write(self.stand.read_text(encoding="utf-8").partition("\n")[2])
        self.connect({"stand": "../project.toml", "project": str(self.project)})
        with patch.object(_InputPath, "open", autospec=True, side_effect=_InputPath.open) as opened:
            self.assertEqual(self.available(self.status()), {"simulation", "run"})
        self.assertCountEqual([call.args[0] for call in opened.call_args_list], [self.config, self.project])

    def test_nested_json_cannot_reopen_a_profile_after_replacement(self):
        self.simulation()
        self.discover()
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        stand = self.stand.read_bytes()
        original = _InputPath.open
        replacement = self.root / "replacement.json"
        names = ["./stand.toml"]
        alternate = self.root / "STAND.TOML"
        if alternate.exists() and alternate.samefile(self.stand):
            names.append(alternate.name)

        @contextmanager
        def replace_after_close(path, *args, **kwargs):
            with original(path, *args, **kwargs) as stream:
                yield stream
            if path == self.stand:
                reads.append(path.name)
                if replacement.exists():
                    replacement.replace(self.stand)

        for name in names:
            with self.subTest(name=name):
                self.stand.write_bytes(stand)
                self.project.write_text(text + f'[platform.parameters]\nsteps_file="{name}"', encoding="utf-8")
                self.status("project_invalid")
                replacement.write_bytes(b'[{"action":"test"}]')
                reads = []
                with patch.object(_InputPath, "open", replace_after_close):
                    self.status("project_invalid")
                self.assertEqual(reads, [self.stand.name])
                self.status("stand_invalid")

    def test_one_snapshot_across_nested_loaders_and_suite_projects(self):
        self.simulation()
        self.discover()
        shared = self.root / "shared.json"
        shared.write_bytes(b'[{"action":"test"}]')
        other = write_project(self.root / "second")
        for path, parameters in ((self.project, 'fixture_setup_file="shared.json"'),
                                 (other, 'steps_file="../shared.json"')):
            text = path.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
            path.write_text(text + '[platform.parameters]\n' + parameters + '\n', encoding="utf-8")
        (self.root / "suite.toml").write_text(
            'schema_version=1\n[suite]\nid="s"\n[[scenarios]]\nid="a"\nproject="project.toml"\n'
            '[[scenarios]]\nid="b"\nproject="second/project.toml"\n', encoding="utf-8")
        self.connect(dict(PROJECT, suite="../suite.toml"))
        raw, reads = status77._open_fd, []

        def count(parent, name, *, read=False):
            if read and name == shared.name:
                reads.append(name)
            return raw(parent, name, read=read)

        parse = config77.tomllib.load

        def change_before_second(stream):
            data = parse(stream)
            if reads and "project" in data:
                shared.write_bytes(b"\0")
            return data

        with (patch.object(status77, "_open_fd", count),
              patch.object(config77.tomllib, "load", change_before_second)):
            self.assertEqual(self.available(self.status()), {"simulation", "suite", "run"})
        self.assertEqual(reads, [shared.name])
        self.assertEqual(shared.read_bytes(), b"\0")
        self.status("project_invalid")

    def test_nested_json_limit_applies_to_fresh_and_cached_bytes(self):
        self.simulation()
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        steps = self.root / "steps.json"
        steps.write_bytes(b'[{"action":"test"}]' + b" " * status77.MAX_BYTES)
        original = _InputPath.open

        @contextmanager
        def record_limit(path, *args, **kwargs):
            with original(path, *args, **kwargs) as stream:
                if path != steps:
                    yield stream
                    return
                with patch.object(stream, "read", wraps=stream.read) as read:
                    yield stream
                    limits.extend(call.args[0] for call in read.call_args_list)

        for fixture in ("", 'fixture_setup_file="steps.json"\n'):
            with self.subTest(cached=bool(fixture)):
                self.project.write_text(text + '[platform.parameters]\n' + fixture + 'steps_file="steps.json"',
                                        encoding="utf-8")
                limits = []
                with patch.object(_InputPath, "open", record_limit):
                    self.status("project_invalid")
                self.assertEqual(limits, [-1] if fixture else [status77.MAX_BYTES + 1])

    def test_replacing_a_nested_file_before_open_cannot_change_its_identity(self):
        self.simulation()
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        self.project.write_text(text + '[platform.parameters]\nsteps_file="steps.json"', encoding="utf-8")
        steps, replacement = self.root / "steps.json", self.root / "new.json"
        steps.write_bytes(b"\0")
        replacement.write_bytes(b'[{"action":"test"}]')
        raw = status77._open_fd

        def swap(parent, name, *, read=False):
            if read and name == steps.name:
                replacement.replace(steps)
            return raw(parent, name, read=read)

        with patch.object(status77, "_open_fd", swap):
            self.status("input_changed")
        self.assertFalse(replacement.exists())
        self.assertEqual(self.available(self.status()), {"simulation", "run"})

    def test_unicode_uppercase_collision_does_not_merge_distinct_profiles(self):
        self.simulation()
        first = self.root / "straße.toml"
        second = self.root / "strasse.toml"
        self.assertEqual(first.name.upper(), second.name.upper())
        first.write_bytes(self.stand.read_bytes())
        second.write_bytes(self.project.read_bytes())
        self.assertFalse(first.samefile(second))
        self.connect({"stand": "../" + first.name, "project": "../" + second.name})
        self.assertEqual(self.available(self.status()), {"simulation", "run"})

    def test_moved_scenario_cannot_be_rebound_to_the_previous_stand_snapshot(self):
        self.simulation()
        self.discover()
        project = self.project.read_bytes()
        self.stand.write_bytes(project + self.stand.read_bytes().partition(b"\n")[2] + b'copy_path="copy"\n')
        other = self.root / "second.toml"
        other.write_bytes(project + b'[configuration]\nmodules="modules"\nkeep_copy=true\n')
        (self.root / "suite.toml").write_text(
            'schema_version=1\n[suite]\nid="s"\n[[scenarios]]\nid="b"\nproject="second.toml"\n',
            encoding="utf-8")
        self.connect({"suite": "../suite.toml", "stand": "../stand.toml"})
        self.status("suite_keep_copy")
        original, observations = _InputPath.stat, []

        def move_after_lookup(path):
            info = original(path)
            if path == other:
                observations.append(info.st_ino)
                if len(observations) == 2:
                    other.replace(self.stand)
            return info

        with patch.object(_InputPath, "stat", move_after_lookup):
            data = self.status("input_changed")
        self.assertEqual(len(observations), 2)
        self.assertEqual(self.available(data), set())
        self.assertFalse(other.exists())
        self.status("stand_invalid")

    def test_case_alias_cannot_mix_two_revisions_of_a_shared_profile(self):
        self.simulation()
        self.discover()
        alternate = self.stand.with_name("STAND.TOML")
        self.connect(dict(PROJECT, project="../STAND.TOML"))
        project_only = self.project.read_bytes()
        if not alternate.exists():
            # A case-sensitive directory can hold two unrelated profiles.
            alternate.write_bytes(project_only)
            self.assertFalse(alternate.samefile(self.stand))
            self.assertEqual(self.available(self.status()), {"simulation", "run"})
            return
        self.assertTrue(alternate.samefile(self.stand))
        stand_only = self.stand.read_bytes()
        parse = config77.tomllib.load

        def replace_after_read(stream):
            data = parse(stream)
            if "stand" in data:
                self.stand.write_bytes(project_only)
            return data

        with patch.object(config77.tomllib, "load", side_effect=replace_after_read) as reads:
            self.status("project_invalid")
            self.assertEqual(reads.call_count, 1)
        self.status("stand_invalid")
        self.stand.write_bytes(project_only + stand_only.partition(b"\n")[2])
        with patch.object(config77.tomllib, "load", wraps=parse) as reads:
            self.assertEqual(self.available(self.status()), {"simulation", "run"})
            self.assertEqual(reads.call_count, 1)

    def test_replacing_shared_toml_after_close_cannot_combine_incompatible_profiles(self):
        self.simulation()
        self.discover()
        initial = self.stand.read_bytes()
        replacement = self.root / "replacement.toml"
        original_open, original_stat = _InputPath.open, _InputPath.stat
        names = [self.stand.name]
        alternate = self.stand.with_name("STAND.TOML")
        if alternate.exists() and alternate.samefile(self.stand):
            names.append(alternate.name)

        @contextmanager
        def observe_read(path, *args, **kwargs):
            with original_open(path, *args, **kwargs) as stream:
                yield stream
            if path.name in names:
                reads.append(path.name)
                if len(reads) == 1 and timing == "after_close":
                    replacement.replace(self.stand)

        def observe_stat(path):
            info = original_stat(path)
            # Replace immediately after the manifest spelling is looked up.
            # No second lookup of the original spelling is required.
            if timing == "during_suite_lookup" and reads and path.name == name and replacement.exists():
                replacement.replace(self.stand)
            return info

        for name in names:
            cases = [("project", "after_close"), ("suite", "after_close")]
            if name != self.stand.name:
                cases.append(("suite", "during_suite_lookup"))
            for role, timing in cases:
                with self.subTest(name=name, role=role, timing=timing):
                    self.stand.write_bytes(initial)
                    before = self.stand.stat()
                    replacement.write_bytes(self.project.read_bytes())
                    if role == "project":
                        self.connect(dict(PROJECT, project="../" + name))
                    else:
                        (self.root / "suite.toml").write_text(
                            'schema_version=1\n[suite]\nid="s"\n[[scenarios]]\nid="a"\n'
                            f'project="{name}"\n', encoding="utf-8")
                        self.connect({"suite": "../suite.toml", "stand": "../stand.toml"})
                    reads = []
                    with (patch.object(_InputPath, "open", observe_read),
                          patch.object(_InputPath, "stat", observe_stat)):
                        data = self.status("project_invalid")
                    self.assertFalse(os.path.samestat(before, self.stand.stat()))
                    self.assertEqual(reads, [self.stand.name])
                    self.assertEqual(self.available(data), set())
                    self.status("stand_invalid")

    def test_different_case_root_is_rejected_before_lookup(self):
        # WindowsPath equality folds case even for case-sensitive NTFS directories.
        self.simulation()
        alternate = self.root.with_name(self.root.name.swapcase())
        self.assertNotEqual(alternate.parts, self.root.parts)
        self.start(alternate / ".harness77" / "config.json")
        self.denied_before_lookup(alternate.name, "foreign_activation")
        self.start()
        self.connect({"lint": str(alternate / "input.1s")})
        self.denied_before_lookup(alternate.name)

    def test_profile_inputs_do_not_use_case_folded_absolute_prefixes(self):
        self.simulation()
        alternate = self.root.with_name(self.root.name.swapcase())
        (self.root / "steps.json").write_text('[{"action":"test"}]', encoding="utf-8")
        project = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        manifest = self.root / "suite.toml"
        suite = 'schema_version=1\n[suite]\nid="s"\n[[scenarios]]\nid="a"\n'
        self.connect(dict(PROJECT, suite="../suite.toml"))
        for role in ("steps", "source", "project"):
            with self.subTest(role=role):
                def path_for(key, name):
                    return ((alternate if role == key else self.root) / name).as_posix()

                self.project.write_text(project + '[platform.parameters]\nsteps_file="' +
                                        path_for("steps", "steps.json") + '"', encoding="utf-8")
                manifest.write_text(suite + 'project="' + path_for("project", "project.toml") +
                                    '"\nsources=["' + path_for("source", "module.1s") + '"]', encoding="utf-8")
                self.denied_before_lookup(alternate.name)

    def test_hard_link_does_not_authorize_marker_config_or_input(self):
        outside = self.parent / "foreign"
        outside.write_text(SECRET, encoding="utf-8")
        for path in (self.marker, self.config, self.root / "input.1s"):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.unlink()
                path.hardlink_to(outside)
                self.status("unsafe_path")
                path.unlink()
                path.write_bytes(original)

    def directory_link(self, path, target, cleanup=None):
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(path))
            (cleanup.callback if cleanup else self.addCleanup)(path.rmdir)
        else:
            path.symlink_to(target, target_is_directory=True)
            if cleanup:
                cleanup.callback(path.unlink)

    def assert_swap_refused(self, path, check):
        saved = self.root / ("saved-" + path.name)
        outside = self.parent / ("foreign-" + path.name)
        outside.mkdir()
        foreign = outside / path.name
        foreign.write_bytes(path.read_bytes())
        foreign_id = foreign.stat().st_ino
        swaps, opened = [], []
        original, raw = _InputPath.open, status77._open_fd

        def swap_before_read(candidate, *args, **kwargs):
            if candidate == path and not swaps:
                path.parent.rename(saved)
                cleanup.callback(saved.rename, path.parent)
                swaps.append(path)
                self.directory_link(path.parent, outside, cleanup)
            return original(candidate, *args, **kwargs)

        def track(parent, name, **kwargs):
            fd = raw(parent, name, **kwargs)
            opened.append(os.fstat(fd).st_ino)
            return fd

        with (ExitStack() as cleanup, patch.object(_InputPath, "open", swap_before_read),
              patch.object(status77, "_open_fd", track)):
            check("unsafe_path")
            self.assertEqual(swaps, [path])
            self.assertNotIn(foreign_id, opened)

    def test_directory_swap_before_read_never_opens_external_file(self):
        self.simulation()
        stand_dir = self.root / "profiles"
        stand_dir.mkdir()
        stand = write_sim_stand(stand_dir, base_scenario())
        with stand.open("a", encoding="utf-8") as stream:
            stream.write('copy_path="unused-copy"\n')
        self.connect(dict(PROJECT, stand="../profiles/stand.toml"))
        inputs = self.root / "inputs"
        inputs.mkdir()
        steps = inputs / "steps.json"
        steps.write_text('[{"action":"test"}]', encoding="utf-8")
        fixture, expected, form = inputs / "setup.1s", inputs / "expected.json", inputs / "form.ert"
        fixture.write_text(SECRET, encoding="utf-8")
        expected.write_text('{"check":42}', encoding="utf-8")
        form.write_bytes((self.root / "form.ert").read_bytes())
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        self.project.write_text(text + '[platform.parameters]\nsteps_file="inputs/steps.json"\n'
                                'fixture_setup_file="inputs/setup.1s"\n[[platform.tests]]\n'
                                'name="t"\nexpect="passed"\nexpect_json_file="inputs/expected.json"\n'
                                '[[configuration.print_forms]]\nert="inputs/form.ert"\n'
                                'documents=["Документ.Проба"]\n', encoding="utf-8")
        self.status()
        for path in (self.config, stand, steps, fixture, expected, form):
            with self.subTest(name=path.name):
                self.assert_swap_refused(path, self.status)

    def test_parent_replaced_after_open_still_reads_only_from_held_directory(self):
        self.simulation()
        inputs = self.root / "inputs"
        inputs.mkdir()
        steps = inputs / "steps.json"
        steps.write_text('[{"action":"test"}]', encoding="utf-8")
        expected_id = steps.stat().st_ino
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        self.project.write_text(text + '[platform.parameters]\nsteps_file="inputs/steps.json"', encoding="utf-8")
        foreign = self.parent / "foreign"
        foreign.mkdir()
        (foreign / steps.name).write_text(SECRET, encoding="utf-8")
        raw, opened = status77._open_fd, []

        def switch(parent, name, *, read=False):
            if read and name == steps.name:
                # The descriptor for inputs is already open. Swap the directory
                # before the OS is asked for the leaf, without any timing loop.
                inputs.rename(self.root / "saved-inputs")
                self.directory_link(inputs, foreign)
            fd = raw(parent, name, read=read)
            if read and name == steps.name:
                opened.append(os.fstat(fd).st_ino)
            return fd

        with patch.object(status77, "_open_fd", switch):
            self.status()
        self.assertEqual(opened, [expected_id])
        self.status("unsafe_path")

    def test_leaf_replaced_by_hard_link_is_rejected_before_reading_bytes(self):
        outside = self.parent / "foreign.json"
        outside.write_bytes(self.config.read_bytes())
        raw, swaps = status77._open_fd, []

        def switch(parent, name, *, read=False):
            if read and name == self.config.name:
                self.config.unlink()
                self.config.hardlink_to(outside)
                swaps.append(name)
            return raw(parent, name, read=read)

        with (patch.object(status77, "_open_fd", switch),
              patch("os.fdopen", side_effect=AssertionError(SECRET)) as stream):
            self.status("unsafe_path")
            self.assertEqual(swaps, [self.config.name])
            stream.assert_not_called()

    def test_linked_server_root_is_never_resolved(self):
        link = self.parent / "linked-root"
        self.directory_link(link, self.root)
        with (patch.object(Path, "resolve", side_effect=AssertionError(SECRET)) as resolve,
              patch.object(Local, "load") as load):
            self.start(cwd=link)
            self.discover()
            self.status("unsafe_path")
            resolve.assert_not_called()
            load.assert_not_called()

    def test_link_above_root_is_rejected_before_accessing_descendants(self):
        target = self.root / "nested"
        (target / ".harness77").mkdir(parents=True)
        (target / "harness77.txt").touch()
        (target / ".harness77" / "config.json").write_bytes(self.config.read_bytes())
        link = self.parent / "linked-parent"
        self.directory_link(link, self.root)
        redirected = link / target.name
        with (patch.object(Path, "stat", autospec=True, side_effect=Path.stat) as stat,
              patch.object(Path, "lstat", autospec=True, side_effect=Path.lstat) as lstat,
              patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as resolve,
              patch.object(status77, "_open_fd", wraps=status77._open_fd) as raw,
              patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened):
            self.start(cwd=redirected)
            self.discover()
            self.status("unsafe_path")
        for method in (stat, lstat):
            self.assertFalse(any(call.args[0].is_relative_to(redirected) for call in method.call_args_list))
        self.assertEqual(raw.call_args.args[1], link.name)
        resolve.assert_not_called()
        opened.assert_not_called()

    def test_unc_root_is_refused_before_any_lookup(self):
        with (patch.object(Path, "resolve", side_effect=AssertionError(SECRET)) as resolve,
              patch.object(status77, "_open_fd", side_effect=AssertionError(SECRET)) as raw,
              patch.object(Path, "stat", side_effect=AssertionError(SECRET)) as stat):
            self.start(cwd="//invalid.example/share/" + SECRET)
            self.status("unsafe_path")
            resolve.assert_not_called()
            raw.assert_not_called()
            stat.assert_not_called()

    def test_directory_link_in_home_and_nested_input(self):
        foreign = self.parent / "foreign"
        foreign.mkdir()
        (foreign / "steps.json").write_text(SECRET, encoding="utf-8")
        self.simulation()
        self.directory_link(self.root / "redirect", foreign)
        self.connect({"lint": "../redirect/../input.1s"})
        self.status("unsafe_path")
        self.connect(PROJECT)
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nsteps_file="redirect/steps.json"')
        self.status("unsafe_path")
        self.home.rename(self.root / "saved")
        self.directory_link(self.home, foreign)
        with patch.object(Local, "load") as load:
            self.start(self.config)
            self.status("unsafe_path")
            load.assert_not_called()

    def test_stdio_status_neither_writes_nor_executes_or_probes(self):
        self.simulation()

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.root.rglob("*")}

        before = snapshot()
        messages = [
            ("initialize", {"protocolVersion": "2025-11-25"}),
            ("tools/list", {}),
            ("tools/call", {"name": "project-status", "arguments": {}, "_meta": {"progressToken": SECRET}}),
            ("tools/call", {"name": "project-status"}),
            ("tools/call", {"name": "project-status", "arguments": {SECRET: SECRET}}),
        ]
        reader = io.BytesIO(b"".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": method,
                                               "params": params}).encode() + b"\n"
                                     for i, (method, params) in enumerate(messages)))
        forbidden = (
            "subprocess.Popen", "socket.socket", "socket.getaddrinfo", "urllib.request.urlopen",
            "harness77.local_launcher77.Local.status", "harness77.local_launcher77.Local.prepare",
            "harness77.local_launcher77.Local.select", "harness77.local_launcher77.command",
            "harness77.doctor77.diagnose", "harness77.basecopy77.open_in_1c", "harness77.native77.NativeBackend.run",
            "harness77.backends77.load_backend", "harness77.run77.execute", "harness77.suite77.execute",
            "harness77.mcp77.Server._execute", "harness77.mcp77.Server._cancel_path",
            "os.scandir", "os.listdir", "os.mkdir", "os.remove", "os.unlink", "os.rename", "os.replace",
        )
        allowed = {path.stat().st_ino for path in (self.config, self.stand, self.project)}
        opened = []
        original = io.open
        raw_open = os.open
        unsafe_open = []

        def open_descriptor(name, flags, *args, **kwargs):
            if (os.name == "nt" or not flags & os.O_NOFOLLOW
                    or flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND)):
                unsafe_open.append(name)
                raise AssertionError(SECRET)
            return raw_open(name, flags, *args, **kwargs)

        def read_only(file, mode="r", *args, **kwargs):
            inode = os.fstat(file).st_ino if isinstance(file, int) else None
            opened.append((inode, mode))
            if inode not in allowed or mode not in ("r", "rb"):
                raise AssertionError(SECRET)
            return original(file, mode, *args, **kwargs)

        with ExitStack() as stack:
            guards = [stack.enter_context(patch(target, side_effect=AssertionError(SECRET))) for target in forbidden]
            stack.enter_context(patch("os.open", open_descriptor))
            stack.enter_context(patch("io.open", read_only))
            stack.enter_context(patch("builtins.open", read_only))
            self.start(self.config)
            self.server.reader = reader
            self.assertEqual(self.server.serve(), 0)
        for guard in guards:
            self.assertEqual(guard.call_count, 0)
        self.assertEqual(unsafe_open, [])
        self.assertCountEqual([file for file, _ in opened], list(allowed) * 2)
        self.assertTrue(all(mode in ("r", "rb") for _, mode in opened))
        self.assertEqual(snapshot(), before)
        self.assertFalse(self.server.calls)
        self.assertFalse(any(worker.is_alive() for worker in self.server.workers))
        self.assertIsNone(self.server.cancel_dir)
        replies = [json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertCountEqual([r["id"] for r in replies], [0, 1, 2, 3, 4])
        replies = {r["id"]: r for r in replies}
        self.assertEqual(replies[2]["result"]["structuredContent"]["backend"], "simulation")
        self.assertFalse(replies[2]["result"]["isError"])
        self.assertEqual(replies[3]["result"], replies[2]["result"])
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertFalse(SECRET in json.dumps(replies) + self.log.getvalue())


if __name__ == "__main__":
    unittest.main()
