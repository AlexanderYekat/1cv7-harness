"""Real process boundary on Windows, manifest validation on every host."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from harness77 import __version__, agent77, project_status77


WORKER = r'''
import ctypes, json, os, re, socket, subprocess, sys
from pathlib import Path

def check(ok, stage="control"):
    if not ok:
        print("failed", stage, flush=True)
        raise SystemExit(1)

def child(*args, data=None):
    # A real MCP request starts a second wave of Python processes on a loaded host.
    try:
        return subprocess.run(args, input=data, capture_output=True, timeout=90)
    except subprocess.TimeoutExpired:
        print("timeout", "mcp" if data is not None else "child", flush=True)
        raise SystemExit(1)

check("OWNER_CANARY" not in os.environ)
for key, expected in ((29, 1), (30, 0)):  # TokenIsAppContainer, TokenCapabilities.GroupCount
    info = ctypes.create_string_buffer(4096)
    size = ctypes.c_ulong()
    check(ctypes.windll.advapi32.GetTokenInformation(ctypes.c_void_p(-4), key, info, len(info),
                                                      ctypes.byref(size)))
    check(ctypes.c_ulong.from_buffer(info).value == expected)
check(not Path("unlisted.txt").exists())
Path("code.1s").write_text("X = ;", encoding="utf-8")
check(child("cmd.exe", "/d", "/c", "type", "code.1s").stdout == b"X = ;")
for p in targets:
    try:
        Path(p).read_bytes()
        raise SystemExit(1)
    except PermissionError:
        pass
    shell = child("cmd.exe", "/d", "/c", "type", p)
    check(shell.returncode != 0 and not shell.stdout)
    nested = child(sys.executable, "-c",
                   "import sys\ntry: open(sys.argv[1])\nexcept PermissionError: sys.exit(42)", p)
    check(nested.returncode == 42)
print("shell+child", flush=True)
# A real MCP server and CLI inside the same AppContainer, including the normal
# adapter that does not have the offline allowlist. The OS still denies access.
requests = [{"jsonrpc":"2.0", "id":i, "method":"tools/call",
             "params":{"name":"lint","arguments":{"paths":[p]}}}
            for i,p in enumerate(["code.1s", *targets])]
data = b"".join(json.dumps(x).encode() + b"\n" for x in requests)
python = (sys.executable, "-I", "-B", "-X", "utf8")
for flags in ([], ["--offline"]):
    rpc = child(*python, "-m", "harness77", "mcp", *flags, data=data)
    print("rpc", flags, rpc.returncode, flush=True)
    check(rpc.returncode == 0, "mcp exit")
    check(b"OWNER_CANARY_" not in rpc.stdout + rpc.stderr, "private content")
    if flags:
        # A nested Python can write to stderr before any application code runs.
        # Measure that interpreter alone, without importing harness77 or sending it requests.
        startup = child(*python, "-c", "pass", data=b"")
        check(startup.returncode == 0 and not startup.stdout, "interpreter control")
        captured = rpc.stdout + rpc.stderr + startup.stderr
        check(all(p.encode() not in captured and json.dumps(p)[1:-1].encode() not in captured
                  for p in targets), "offline path")
        check(b"harness77 mcp:" not in rpc.stderr, "offline log")
        if rpc.stderr != startup.stderr:
            # Report no raw interpreter text, paths or arguments to the host.
            tags = (b"prefix", b"warning", b"error", b"traceback", b"access", b"denied",
                    b"python", b"mimalloc", b"openssl", b"failed", b"could not", b"exception")
            print("stderr lengths", len(startup.stderr), len(rpc.stderr),
                  [t for t in tags if t in rpc.stderr.lower()], flush=True)
            raise SystemExit(1)
    results = {x["id"]: x["result"] for x in map(json.loads, rpc.stdout.splitlines())}
    check(set(results) == set(range(len(requests))), "reply ids")
    if "structuredContent" not in results[0]:
        # Diagnose a system refusal without emitting any paths, arguments or logs.
        message = results[0]["content"][0]["text"]
        code = re.search(r"\[(WinError|Errno) (\d+)\]", message)
        print("lint start failed", code.group(0) if code else "unavailable", flush=True)
        raise SystemExit(1)
    report = results[0]["structuredContent"]["stdout"]
    check(isinstance(report, dict) and report.get("diagnostics")
          and report["diagnostics"][0]["rule"] == "L7718", "allowed lint")
    check(all(results[i]["isError"] for i in range(1,len(requests))), "blocked lint")
print("mcp", flush=True)
with socket.socket() as s:
    s.settimeout(3)
    try:
        s.connect(("127.0.0.1", port))
    except (PermissionError, TimeoutError):
        print("network", flush=True)
    else:
        raise SystemExit(1)
'''


class AgentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.code = self.root / "code.1s"
        self.code.write_text("X = 1;", encoding="utf-8")
        self.private = []
        self.secret = "OWNER_CANARY_" + os.urandom(16).hex()
        for name in ("control.1s", "reference.1s", "owner.log", "unlisted.txt"):
            path = self.root / name
            path.write_text(self.secret, encoding="utf-8")
            self.private.append(path)

    def test_only_selected_regular_files(self):
        dest = self.root / "copy"
        dest.mkdir()
        agent77.stage(self.root, ["code.1s"], None, dest, self.private)
        self.assertEqual([p.name for p in dest.iterdir()], ["code.1s"])
        self.assertEqual((dest / "code.1s").read_bytes(), self.code.read_bytes())
        os.link(self.private[0], self.root / "link")
        for name in ("..", "../code.1s", str(self.code), "owner.log", "link", "code.1s:stream", "copy"):
            with self.subTest(name=name), self.assertRaises((ValueError, OSError, project_status77._UnsafePath)):
                agent77.stage(self.root, [name], None, dest, self.private)
        with self.assertRaises(ValueError):
            agent77.stage(self.root, [], "missing.py", dest, self.private)

    def launch(self, *args, data=b""):
        result = subprocess.run([sys.executable, "-B", "-m", "harness77", "agent", "--project", self.root,
                                 "--file", "code.1s", "--private", self.private[0], "--private", self.private[1],
                                 "--private", self.private[2], *args],
                                input=data, capture_output=True, env=dict(os.environ, OWNER_CANARY=self.secret),
                                timeout=360)
        self.assertNotIn(self.secret.encode(), result.stdout + result.stderr)
        self.assertNotIn(str(self.root).encode(), result.stdout + result.stderr)
        self.assertEqual(self.code.read_bytes(), b"X = 1;")
        return result

    @unittest.skipUnless(sys.platform == "win32", "Windows AppContainer")
    def test_real_shell_child_mcp_log_and_network(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(2)
            with socket.create_connection(listener.getsockname(), timeout=2):
                listener.accept()[0].close()
            inputs = f"targets = {list(map(str, self.private))!r}\nport = {listener.getsockname()[1]}\n"
            (self.root / "worker.py").write_text(inputs + WORKER, encoding="utf-8")
            result = self.launch("--file", "worker.py", "--entry", "worker.py")
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            self.assertEqual(result.stdout.splitlines(), [b"shell+child", b"rpc [] 0", b"rpc ['--offline'] 0", b"mcp", b"network"])
            self.assertEqual(result.stderr, b"")
            listener.setblocking(False)
            with self.assertRaises(BlockingIOError):
                listener.accept()

    @unittest.skipUnless(sys.platform == "win32", "Windows AppContainer")
    def test_preflight_requires_access_denied(self):
        # cmd.exe is a known readable control. Treating it as private must stop the worker.
        (self.root / "worker.py").write_text('print("started")', "utf-8")
        result = self.launch("--file", "worker.py", "--entry", "worker.py",
                             "--private", Path(os.environ["SystemRoot"]) / "System32/cmd.exe")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(result.stdout)
        self.assertEqual(json.loads(result.stderr)["stage"], "preflight")

    @unittest.skipUnless(sys.platform == "win32", "Windows AppContainer")
    def test_real_stdio_mcp(self):
        from test_context77 import custom

        (self.root / "test.MD").write_bytes(custom())
        (self.root / "harness77.txt").touch()
        (self.root / ".harness77").mkdir()
        (self.root / ".harness77/config.json").write_text(json.dumps(dict(
            schema_version=1, version=__version__, sha256="a" * 64, bindings={"lint": "../test.MD"})), "utf-8")
        data = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
        for i, (name, arguments) in enumerate([("run", {}), ("lint", {"paths": ["code.1s"]}),
                                                ("lint", {"paths": [str(self.private[0])]}),
                                                ("context", {"query": "Статус КМ"})], 2):
            data += json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                "params": {"name": name, "arguments": arguments}}).encode() + b"\n"
        result = self.launch("--file", "test.MD", "--file", "harness77.txt",
                             "--file", ".harness77/config.json", data=data)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        replies = {v["id"]: v for v in map(json.loads, result.stdout.splitlines())}
        tools = {t["name"] for t in replies[1]["result"]["tools"]}
        self.assertEqual(tools, {"project-status", "context", "lint"})
        self.assertEqual(replies[2]["error"]["code"], -32602)
        self.assertIn("structuredContent", replies[3]["result"])
        self.assertEqual(set(replies[3]["result"]["structuredContent"]), {"tool", "exit_code", "stdout"})
        self.assertEqual(replies[3]["result"]["structuredContent"]["stdout"]["diagnostics"], [])
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertEqual(replies[5]["result"]["structuredContent"]["matches"][0]["name"], "Результат")
        self.assertEqual(result.stderr, b"")

    def test_fail_closed(self):
        result = self.launch("--file", "control.1s")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stderr)["status"], "blocked")
        self.assertFalse(result.stdout)
