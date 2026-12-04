"""One guarded Windows session for the pinned shutdown qualification.

The legacy research controller keeps its diagnostic switches and verdicts.
This controller has no register edits, skipped instructions or arbitrary script
input in its CLI. The shared Win32 primitives never identify ownership by PID
alone, and an unverified handle must not be passed to TerminateProcess.
"""
from contextlib import ExitStack
import ctypes as C
from ctypes import wintypes as W
import datetime as dt
import json
import math
import os
from pathlib import Path
import subprocess
import time

from marker_read77 import MarkerReadError, read_marker
from shutdown77 import Deadline, atomic_json, read_events, sha256
from win32_session77 import kernel, processes, register_cleanup_helper, registration_lock
from startup77 import StartupTrace, command_marker, commands_processed


def run_session(base, exe, cdb, helper_dll, user, out, report, desktop=None, identity_dll=None, pinned=None,
                *, progress=None):
    """pinned: the expected hashes when not shutdown77.PINNED — a run's copy of the base with
    the configuration it built (task 021); every other file stays the stand's."""
    def hashes():
        return {name: sha256(path) for name, path in {
            "exe": exe, "helper": helper_dll,
            **{name: base / name for name in ("1Cv7.MD", "1Cv7.DD", "1CPP.dll", "FormEx.dll")},
        }.items()}

    report.update(started_at=dt.datetime.now().astimezone().isoformat(),
                  forced_cleanup=False, cleanup_errors=[], debugger_ready=False,
                  debugger_stops_at_first_chance_av=True, shutdown_started_observed=False,
                  diagnostic_execution_modified=False, shutdown_execution_modified=True,
                  timeout_seconds=145, shutdown_timeout_seconds=10)
    commands = out / "debugger.txt"
    observer = ""
    if identity_dll is not None:
        from proxy_debug77 import DEFAULT_OBSERVER, prepare_observer, observed_identity, observer_retired, observer_binding
        profile = report.setdefault("identity_observer_profile", DEFAULT_OBSERVER)
        observer, report["identity_challenge"] = prepare_observer(out, report["run_id"], profile)
        report["identity_observer_hashes_before"] = {p.name: sha256(p) for p in out.glob("identity-*.txt")}
    commands.write_text(
        'sxe -c ".echo HARNESS77_FIRST_CHANCE_AV; .exr -1; r; kv; ~*kv; lm; '
        '.dump /ma ' + (out / "first-av.dmp").as_posix() + '; q" av\n'
        + observer + '.echo ' + command_marker(report['run_id']) + '\n.echo HARNESS77_DEBUGGER_READY\ng\n', encoding="ascii")
    report["debugger_commands_sha256"] = sha256(commands)
    started = time.monotonic()
    startup_trace = StartupTrace(out, report['run_id'], publish=False)
    report['startup'] = startup_trace.data
    deadline = Deadline(started)
    debugger = client = registration_cleanup = None
    identity_cleanup = baseline = None
    handle = None
    owned = False
    if desktop is not None:
        report["private_desktop"] = desktop
        report["desktop_switch_requested"] = False
    operation_started = {}

    def caller_cancelled():
        """A caller's cancellation request takes the same owned-only cleanup as a deadline."""
        if report.get("cancel_path") and Path(report["cancel_path"]).exists():
            report["user_cancelled"] = True
            raise RuntimeError("cancelled by the caller")

    def check_marker_read():
        caller_cancelled()
        expired = deadline.expired(time.monotonic())
        if expired:
            report["timeout_phase"] = expired
            raise TimeoutError(expired + " deadline")

    def check_challenge_read():
        check_marker_read()
        opening = report.get("open_timeout_seconds")
        if opening and time.monotonic() - started >= opening:
            report["timeout_phase"] = "open"
            raise TimeoutError("open deadline while reading proxy challenge")

    marker_read_retries = report["marker_read_retries"] = []
    recovery_until = None
    open_started = None
    shutdown_observed_at = None
    report["shutdown_observations"] = []
    # Starting CDB and 1C is part of opening; a caller may give it the open deadline (task 015).
    # Without one the accepted research limits stay: ownership by 20 s, debugger ready by 30 s.
    startup = report.get("startup_timeout_seconds")
    ownership_until = started + (startup or 20)
    ready_until = started + (startup or 30)

    def startup_wait_ms():
        caller_cancelled()
        now = time.monotonic()
        expired = deadline.expired(now)
        if expired or now >= ownership_until:
            report["timeout_phase"] = expired or "open"
            raise TimeoutError(report["timeout_phase"] + " deadline before launch")
        return min(100, math.ceil(1000 * (min(ownership_until, deadline.total_at) - now)))

    def check_trace_write():
        caller_cancelled()
        now = time.monotonic()
        expired = deadline.expired(now)
        limit = min(deadline.total_at, deadline.shutdown_at or deadline.total_at)
        phase = expired or 'open'
        if 'server_owned' not in startup_trace.seen:
            limit = min(limit, ownership_until)
            phase = expired or ('open' if startup else 'ownership')
        elif 'activation_ready' not in startup_trace.seen:
            limit = min(limit, ready_until)
            phase = expired or startup_trace.data['waiting_for'].replace('_', '-')
        first = out / ('ert-' + report['ert_commands'][0] + '-started') if report.get('ert_commands') else None
        if report.get('open_timeout_seconds') and (first is None or not first.exists()):
            limit = min(limit, started + report['open_timeout_seconds'])
            if now-started >= report['open_timeout_seconds']:
                phase = expired or 'open'
        if expired or now >= limit:
            report['timeout_phase'] = phase
            raise TimeoutError(phase + ' deadline while publishing startup trace')
        return limit-now

    startup_trace.check = check_trace_write

    def note(role, pid, process_handle):
        """Record a started process in the owner record of both temporary registrations."""
        for registration in (identity_cleanup, registration_cleanup):
            if registration is not None:
                registration.note_process(role, pid, process_handle)

    def shutdown_started(events):
        return any(isinstance(e, dict) and e.get("run_id") == report["run_id"]
                   and e.get("name") == "modules_released" for e in events)

    def launch(command, stdout, cwd=None):
        if desktop is not None:
            from desktop77 import DesktopProcess
            return DesktopProcess(command, desktop, stdout, cwd)
        return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=stdout,
            stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW, cwd=cwd)

    def debug_text():
        path = out / "debugger.log"
        return path.read_text(errors="replace") if path.exists() else ""

    def open_windows():
        """The windows of the owned 1C when opening outlasts its deadline, read only (task 021):
        a dialog 1C waits on before the base opens is named in the report, not guessed."""
        try:
            from win32_modal77 import OwnedModal
            modal = OwnedModal(handle, report["server"], report["proxy_identity"]["tid"], desktop, report["run_id"])
            snapshot = {"run_id": report["run_id"], "windows": modal.snapshot()}
        except Exception as error:  # noqa: BLE001 - a diagnostic never replaces the timeout
            snapshot = {"run_id": report["run_id"], "error": f"{type(error).__name__}: {error}"}
        atomic_json(out / "open-timeout-windows.json", snapshot)
        report["open_timeout_windows"] = snapshot

    def observe_timing(now, step):
        from win32_session77 import process_cpu_ms
        report["shutdown_observations"].append({
            "elapsed_seconds": round(now - shutdown_observed_at, 3), "last_step": step,
            "cpu_ms": {name: process_cpu_ms(h) for name, h in
                       (("server", handle), ("client", int(client._handle)), ("debugger", int(debugger._handle)))},
            "debugger_log_bytes": (out / "debugger.log").stat().st_size})

    lock = ExitStack()
    acquired = False
    contention_started = None
    report['registration_wait'] = {'acquired': False, 'elapsed_s': 0.0,
                                   'contended': False, 'contention_elapsed_s': 0.0}
    try:
        startup_trace.save()
        # Both COM registrations and the process inventory belong to one session.
        wait_started = time.monotonic()
        try:
            def on_wait():
                nonlocal contention_started
                contention_started = time.monotonic()
                if progress is not None:
                    progress("waiting")

            lock.enter_context(registration_lock(wait_ms=startup_wait_ms, on_wait=on_wait))
            acquired = True
        finally:
            finished = time.monotonic()
            report["registration_wait"] = {"acquired": acquired, "elapsed_s": round(finished - wait_started, 3),
                                           "contended": contention_started is not None,
                                           "contention_elapsed_s": round(finished - contention_started, 3)
                                           if contention_started is not None else 0.0}
        report["hashes_before"] = hashes()
        if report.get("open_failure_probe"):
            from win32_session77 import base_titles_fingerprint
            report["base_titles_before"] = base_titles_fingerprint()
        # Capture the baseline only after the previous session has cleaned up.
        report["processes_before"] = processes()
        if identity_dll is not None:
            if not desktop:
                raise ValueError("concurrent sessions require a private desktop")
            from win32_session77 import BaselineProcesses
            from concurrent77 import IDENTITY_SHA, unexpected_processes, validate_proxy
            baseline = BaselineProcesses(report["processes_before"])
            report["baseline_identity"] = baseline.evidence()
            report["concurrent_mode"] = "verified-proxy-v1"
            report["identity_hash_before"] = sha256(identity_dll)
            if report["identity_hash_before"] != IDENTITY_SHA:
                raise ValueError("proxy inspector changed after preflight")
            identity_cleanup = register_cleanup_helper(identity_dll, report, identity=True)
        elif report["processes_before"]:
            raise RuntimeError("existing 1C process; no process was started")
        # Establish retained baseline handles before a diagnostic publication can
        # fail. Then even a pre-launch refusal has evidence that others survived,
        # and suite continuation can retain its existing strict cleanup gate.
        startup_trace.note('registration_acquired', waiting_for='debugger_create')
        from shutdown77 import PINNED
        if report["hashes_before"] != (pinned or PINNED):
            raise RuntimeError("pinned files changed since preflight")
        registration_cleanup = register_cleanup_helper(helper_dll, report)
        startup_wait_ms()
        with (out / "cdb-stdout.txt").open("wb") as debug_stdout, (out / "client-stdout.txt").open("wb") as client_stdout:
            debugger = launch(
                [str(cdb), "-hd", "-G", "-sins", "-y", str(out), "-logo",
                 str(out / "debugger.log"), "-cf", str(commands), str(exe), "-Embedding"],
                stdout=debug_stdout, cwd=str(exe.parent))
            report["debugger_pid"] = debugger.pid
            startup_trace.note('debugger_created', waiting_for='server_ownership', pid=debugger.pid, image_name=Path(cdb).name)
            note("debugger", debugger.pid, int(debugger._handle))
            if progress is not None:
                progress("starting")
            while time.monotonic() < ownership_until:
                children = [p for p in processes() if p["parent_pid"] == debugger.pid]
                if len(children) == 1:
                    candidate = children[0]
                    handle = kernel.OpenProcess(0x100000 | 0x1000 | 1, False, candidate["pid"])
                    if not handle:
                        raise C.WinError(C.get_last_error())
                    buf = C.create_unicode_buffer(32768)
                    size = W.DWORD(len(buf))
                    if not kernel.QueryFullProcessImageNameW(handle, 0, buf, C.byref(size)):
                        raise C.WinError(C.get_last_error())
                    if Path(buf.value).resolve() != exe:
                        raise RuntimeError("server executable mismatch; handle not owned")
                    times = [W.FILETIME() for _ in range(4)]
                    if not kernel.GetProcessTimes(handle, *[C.byref(t) for t in times]):
                        raise C.WinError(C.get_last_error())
                    server_time = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                    debug_times = [W.FILETIME() for _ in range(4)]
                    if not kernel.GetProcessTimes(int(debugger._handle), *[C.byref(t) for t in debug_times]):
                        raise C.WinError(C.get_last_error())
                    debug_time = (debug_times[0].dwHighDateTime << 32) | debug_times[0].dwLowDateTime
                    # Recheck ancestry after acquiring the handle, ruling out a
                    # recycled Toolhelp PID between enumeration and OpenProcess.
                    if server_time < debug_time or candidate not in processes():
                        raise RuntimeError("server identity changed; handle not owned")
                    owned = True
                    report["server"] = dict(candidate, image=buf.value,
                        creation_filetime=server_time, ownership_verified=True,
                        ownership="direct CDB child; image/time verified; retained HANDLE")
                    report["startup_elapsed_seconds"] = {"ownership": round(time.monotonic() - started, 3)}
                    startup_trace.note('server_owned', waiting_for='debugger_commands',
                                       **{k: report['server'][k] for k in ('pid', 'parent_pid', 'creation_filetime', 'ownership_verified')},
                                       image_name=exe.name, debugger_creation_filetime=debug_time)
                    note("server", candidate["pid"], handle)
                    atomic_json(out / "owner.json", report)
                    break
                if debugger.poll() is not None:
                    raise RuntimeError("CDB exited before ownership was established")
                caller_cancelled()
                time.sleep(0.1)
            else:
                report["timeout_phase"] = "ownership"
                raise TimeoutError("server ownership deadline")
            while time.monotonic() < ready_until:
                startup_log = debug_text()
                if "Couldn't resolve error" in startup_log:
                    raise RuntimeError("debugger observer could not resolve COM entry point")
                processed = commands_processed(startup_log, report['run_id'])
                try:
                    binding = observer_binding(startup_log, report['run_id']) if identity_dll is not None else None
                except ValueError:
                    startup_trace.data['waiting_for'] = 'observer_binding'
                    raise
                if processed and not report['debugger_ready']:
                    report["debugger_ready"] = True
                    report["startup_elapsed_seconds"]["debugger_ready"] = round(time.monotonic() - started, 3)
                    startup_trace.note('debugger_commands', waiting_for='observer_binding' if identity_dll is not None else 'activation')
                if processed and binding:
                    startup_trace.note('observer_bound', waiting_for='factory_registration', **binding)
                factory = "\nHARNESS77_FACTORY_WATCH\n" in startup_log
                if processed and binding and factory:
                    startup_trace.note('factory_observed', waiting_for='activation')
                if processed and (identity_dll is None or (binding and factory)):
                    startup_trace.note('activation_ready', waiting_for='client_create')
                    break
                if debugger.poll() is not None:
                    raise RuntimeError("CDB exited before ready")
                caller_cancelled()
                time.sleep(0.1)
            else:
                report["timeout_phase"] = startup_trace.data['waiting_for'].replace('_', '-')
                raise TimeoutError('startup deadline: ' + startup_trace.data['waiting_for'])
            # Allow the OLE class factory to register before activation.
            time.sleep(1)
            current = processes()
            expected = report["processes_before"] + [{"pid": report["server"]["pid"], "parent_pid": debugger.pid}]
            if sorted(current, key=lambda p: p["pid"]) != sorted(expected, key=lambda p: p["pid"]):
                raise RuntimeError("process inventory changed before OLE activation")
            client = launch(
                # An MCP client may start the server with a reduced environment without WINDIR (task 014).
                [os.path.join(os.environ.get("WINDIR") or os.environ["SYSTEMROOT"], "SysWOW64", "cscript.exe"),
                 # A long application report raises the client limit; the default stays 140 s.
                 "//B", "//NoLogo", "//T:" + str(int(report.get("client_timeout_seconds", 140))), str(out / "client.vbs"),
                 str(base), user, str(out / "client.log"), str(report["server"]["pid"]),
                 "activation-only" if report.get("activation_only") else "ert"],
                stdout=client_stdout)
            report["helper_pid"] = client.pid
            startup_trace.note('client_created', waiting_for='proxy_verification' if identity_dll is not None else 'initialize', pid=client.pid)
            note("client", client.pid, int(client._handle))
            # How long the polling rounds take: under load a round lasted over 10 s (task 015, R1).
            # Each step is timed too, to name what stretches a round (task 017); perf_counter
            # is fine-grained on every Windows Python and not the monotonic tests replace.
            rounds = report["poll_rounds"] = {"count": 0, "max_seconds": 0.0, "step_max_seconds": {}, "slowest": None}
            previous_round = None
            steps, lap_start = {}, [0.0]

            def lap(step):
                at = time.perf_counter()
                steps[step] = steps.get(step, 0.0) + at - lap_start[0]
                lap_start[0] = at
                top = rounds["step_max_seconds"]
                top[step] = max(top.get(step, 0.0), round(steps[step], 3))

            while True:
                now = time.monotonic()
                if previous_round is not None:
                    rounds["count"] += 1
                    if round(now - previous_round, 3) > rounds["max_seconds"]:
                        rounds["max_seconds"] = round(now - previous_round, 3)
                        rounds["slowest"] = {step: round(seconds, 3) for step, seconds in steps.items()}
                previous_round = now
                steps.clear()
                lap_start[0] = time.perf_counter()
                if identity_dll is not None and not report.get("proxy_verified_before_initialize"):
                    challenge_path = out / "proxy-challenge-complete"
                    identity = observed_identity(debug_text(), report["run_id"], report["server"])
                    retired = (profile != "challenge-only-v2" or
                               observer_retired(debug_text(), report["run_id"], report["server"]))
                    if identity and retired and challenge_path.exists():
                        challenge = read_marker(challenge_path, marker_read_retries,
                                                check=check_challenge_read, operation="proxy-challenge-read")
                        if challenge != report["run_id"]:
                            raise ValueError(f"foreign client challenge: {challenge_path}")
                        validate_proxy(identity, report["run_id"], report["server"])
                        if kernel.WaitForSingleObject(handle, 0) != 0x102:
                            raise RuntimeError("owned server exited before Initialize")
                        from desktop77 import verify_server_desktop
                        verify_server_desktop(identity["tid"], identity["pid"], desktop)
                        check_challenge_read()
                        report["server_desktop_verified"] = True
                        report["proxy_identity"] = identity
                        if profile == "challenge-only-v2":
                            report["identity_observer_retired_before_initialize"] = True
                        report["proxy_verified_before_initialize"] = True
                        startup_trace.note('proxy_verified', waiting_for='initialize_permission', pid=identity['pid'], tid=identity['tid'])
                        atomic_json(out / "proxy-verified.json", {"identity": identity, "server": report["server"], "desktop": desktop})
                        permit = out / "initialize-permit.tmp"
                        permit.write_text(report["run_id"], encoding="ascii")
                        permit.replace(out / "initialize-permit")
                        startup_trace.note('initialize_permitted', waiting_for='initialize')
                lap("identity")
                for state in ('started', 'finished'):
                    marker = out / ('ert-initialize-' + state)
                    stage = 'initialize_' + state
                    if marker.exists() and stage not in startup_trace.seen:
                        value = read_marker(marker, marker_read_retries, check=check_marker_read,
                                            operation='startup-initialize-' + state)
                        if value != report['run_id']:
                            raise ValueError('foreign Initialize startup marker')
                        if identity_dll is not None and not report.get('proxy_verified_before_initialize'):
                            raise ValueError('Initialize marker before proxy verification')
                        startup_trace.note(stage, waiting_for='initialize' if state == 'started' else 'ert_command')
                try:
                    events = read_events(out)
                except (OSError, UnicodeError, ValueError):
                    # Appended last line may be incomplete. Final validation is strict.
                    events = []
                events_read_at = time.monotonic()
                lap("events")
                if shutdown_started(events):
                    deadline.observe_shutdown(now)
                    report["shutdown_started_observed"] = True
                    if shutdown_observed_at is None:
                        shutdown_observed_at = now
                    step = events[-1].get("name")
                    if not report["shutdown_observations"] or report["shutdown_observations"][-1]["last_step"] != step:
                        observe_timing(now, step)
                expired = deadline.expired(now)
                if expired:
                    if shutdown_observed_at is not None:
                        observe_timing(now, "deadline")
                    report["timeout_phase"] = expired
                    raise TimeoutError(expired + " deadline")
                caller_cancelled()
                # Opening ends when the first ERT command starts; reindexing happens before it.
                if report.get("open_timeout_seconds") and report.get("ert_commands"):
                    first = out / ("ert-" + report["ert_commands"][0] + "-started")
                    if not first.exists() and now - started >= report["open_timeout_seconds"]:
                        report["timeout_phase"] = "open"
                        open_windows()
                        raise TimeoutError("open deadline")
                lap("markers")
                log = debug_text()
                if "\nHARNESS77_FIRST_CHANCE_AV\n" in log:
                    raise RuntimeError("first chance AV; guarded session stopped")
                if any(message in log for message in (
                        "Numeric expression missing", "Syntax error at", "Unable to insert breakpoint", "Couldn't resolve error")):
                    raise RuntimeError("debugger command failed")
                lap("debugger_log")
                inventory = processes()
                if identity_dll is not None:
                    if not baseline.preserved() or unexpected_processes(inventory, report["processes_before"], report["server"]):
                        raise RuntimeError("concurrent process inventory changed; stop only owned session")
                elif any(p["pid"] != report["server"]["pid"] for p in inventory):
                    raise RuntimeError("foreign 1C process appeared; stop only owned session")
                lap("inventory")
                if report.get("open_failure_probe") and (out / "base-open-started").exists():
                    if (out / "base-open-started").read_text(encoding="ascii").strip() != report["run_id"]:
                        raise ValueError("foreign base-open marker")
                    if open_started is None:
                        open_started = now
                    if not (out / "base-open-finished").exists():
                        if now - open_started >= 2 and not report.get("open_windows_snapshot_saved"):
                            from win32_modal77 import OwnedModal
                            modal = OwnedModal(handle, report["server"], report["proxy_identity"]["tid"], desktop, report["run_id"])
                            windows = modal.snapshot()
                            atomic_json(out / "base-open-windows.json", {"run_id": report["run_id"], "windows": windows})
                            report["open_windows_snapshot_saved"] = True
                            target = out / ("absent-base-" + report["run_id"])
                            if target.exists():
                                raise RuntimeError("missing database path unexpectedly appeared")
                            report["registration_cancel"] = modal.cancel_registration(windows, target)
                        if (now - open_started >= 4 and report.get("registration_cancel")
                                and not report.get("open_after_cancel_snapshot_saved")):
                            from win32_modal77 import OwnedModal
                            modal = OwnedModal(handle, report["server"], report["proxy_identity"]["tid"], desktop, report["run_id"])
                            windows = modal.snapshot()
                            atomic_json(out / "base-open-after-cancel.json", {"run_id": report["run_id"], "windows": windows})
                            report["open_after_cancel_snapshot_saved"] = True
                            report["launcher_cancel"] = modal.cancel_launcher(windows,
                                out / ("absent-base-" + report["run_id"]), report["registration_cancel"])
                        if now - open_started >= 30:
                            report["timeout_phase"] = "open-base"
                            raise TimeoutError("Initialize did not return for missing database path")
                if report.get("ert_operation_timeout_seconds"):
                    for command in report["ert_commands"]:
                        marker = out / ("ert-" + command + "-started")
                        finished = out / ("ert-" + command + "-finished")
                        if marker.exists():
                            if read_marker(marker, marker_read_retries, check=check_marker_read) != report["run_id"]:
                                raise ValueError("foreign ERT operation marker")
                            operation_started.setdefault(command, now)
                        if command not in operation_started:
                            continue
                        if finished.exists():
                            if read_marker(finished, marker_read_retries, check=check_marker_read) != report["run_id"]:
                                raise ValueError("foreign ERT completion marker")
                            if command == "wait" and recovery_until is not None:
                                report["wait_call_returned_after_dismissal"] = True
                                recovery_until = None
                            continue
                        if recovery_until is not None:
                            if now >= recovery_until:
                                report["timeout_phase"] = "modal-recovery"
                                raise TimeoutError("modal call did not return after dismissal")
                            continue
                        if time.monotonic() - operation_started[command] < report["ert_operation_timeout_seconds"]:
                            continue
                        report["timeout_phase"] = "ert-operation"
                        report["timeout_operation"] = command
                        if command != "wait" or report.get("case") != "wait" or not report.get("proxy_verified_before_initialize"):
                            raise TimeoutError("native ERT operation deadline")
                        from win32_modal77 import OwnedModal
                        modal = OwnedModal(handle, report["server"], report["proxy_identity"]["tid"], desktop, report["run_id"])
                        windows = modal.snapshot()
                        snapshot = {"run_id": report["run_id"], "elapsed_seconds": round(now - operation_started[command], 3),
                            "call_finished": finished.exists(), "protocol_finished": (out / report.get("ert_protocol_paths", {}).get("wait", "wait.txt")).exists(),
                            "events": [json.loads(line) for line in (out / "ert-events.jsonl").read_text(encoding="utf-16").splitlines()],
                            "windows": windows}
                        report["wait_timeout"] = snapshot
                        atomic_json(out / "wait-timeout.json", snapshot)
                        if snapshot["call_finished"] or snapshot["protocol_finished"]:
                            raise RuntimeError("modal wait already returned before dismissal")
                        report["modal_dismissal"] = modal.dismiss(windows)
                        recovery_until = time.monotonic() + 10
                lap("markers")
                if client.poll() is not None and client.returncode != 0:
                    raise RuntimeError("client failed with code " + str(client.returncode))
                if debugger.poll() is not None and client.poll() is not None:
                    if shutdown_observed_at is None:
                        # A fast shutdown can fall between this round's read of the events and
                        # the exit check (N1c, task 014). Read them once more. Like any observation
                        # it arms the shutdown deadline when seen: the processes have exited, so it
                        # can no longer hang (a round under load outlasted the 10 s limit, task 015 R1).
                        exited = time.monotonic()
                        try:
                            events = read_events(out)
                        except (OSError, UnicodeError, ValueError):
                            events = []
                        if shutdown_started(events):
                            deadline.observe_shutdown(exited)
                            report["shutdown_started_observed"] = True
                            report["shutdown_observed_after_exit"] = True
                            report["shutdown_exit_after_read_seconds"] = round(exited - events_read_at, 3)
                    if shutdown_observed_at is not None:
                        report["shutdown_elapsed_seconds"] = round(now - shutdown_observed_at, 3)
                        observe_timing(now, "processes-exited")
                    break
                lap("exit_check")
                time.sleep(0.1)
                lap("sleep")
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
        if isinstance(error, MarkerReadError):
            report["marker_read_failure"] = error.detail
    finally:
        # Every cleanup step is independent; a failed step must not skip the rest.
        def attempt(label, action):
            try:
                action()
            except Exception as error:
                report["cleanup_errors"].append(f"{label}: {type(error).__name__}: {error}")

        def stop_client():
            if client is not None and client.poll() is None:
                (out / "cancel").write_text("release owned OLE session\n", encoding="ascii")
                report["cancellation_requested"] = True
                try:
                    client.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    report["forced_cleanup"] = True
                    client.kill()
                    client.wait(timeout=5)

        def stop_server():
            if handle and owned:
                waited = kernel.WaitForSingleObject(handle, 5000)
                if waited == 0x102:
                    report["forced_cleanup"] = True
                    if not kernel.TerminateProcess(handle, 0xE0000077):
                        raise C.WinError(C.get_last_error())
                    waited = kernel.WaitForSingleObject(handle, 5000)
                if waited != 0:
                    raise RuntimeError("owned server did not exit; wait=" + str(waited))
                code = W.DWORD()
                if not kernel.GetExitCodeProcess(handle, C.byref(code)):
                    raise C.WinError(C.get_last_error())
                report["server_exit_code"] = code.value

        def stop_debugger():
            if debugger is not None:
                if debugger.poll() is None:
                    try:
                        debugger.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        report["forced_cleanup"] = True
                        debugger.kill()
                        debugger.wait(timeout=5)
                if debugger.stdin:
                    debugger.stdin.close()

        attempt("client", stop_client)
        attempt("server", stop_server)
        attempt("debugger", stop_debugger)
        if handle:
            attempt("server handle", lambda: kernel.CloseHandle(handle))
        if registration_cleanup:
            attempt("registration", registration_cleanup)
        if identity_cleanup:
            attempt("identity registration", identity_cleanup)
        if baseline is not None:
            attempt("baseline identity", lambda: report.update(baseline_preserved=baseline.preserved()))
            attempt("baseline handles", baseline.close)
        if identity_dll is not None:
            attempt("identity hash", lambda: report.update(identity_hash_after=sha256(identity_dll)))
            attempt("observer hashes", lambda: report.update(identity_observer_hashes_after={p.name: sha256(p) for p in out.glob("identity-*.txt")}))
            # Without an owned server there was no observer to retire (a refusal or a startup
            # timeout before ownership); checking it would be a spurious cleanup error (task 015, L5).
            if profile == "challenge-only-v2" and report.get("server"):
                attempt("observer retirement", lambda: report.update(
                    identity_observer_retired_verified=observer_retired(debug_text(), report["run_id"], report["server"])))
        attempt("client exit code", lambda: report.update(helper_exit_code=client.poll() if client else None))
        attempt("debugger exit code", lambda: report.update(debugger_exit_code=debugger.poll() if debugger else None))
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        if acquired:
            attempt("hashes", lambda: report.update(hashes_after=hashes()))
        if "base_titles_before" in report:
            attempt("user database list", lambda: report.update(base_titles_after=base_titles_fingerprint()))
        if "processes_before" in report:
            attempt("process inventory", lambda: report.update(processes_after=processes()))
        attempt("registration lock", lock.close)
        attempt("debugger log", lambda: report.update(
            first_chance_av_observed="\nHARNESS77_FIRST_CHANCE_AV\n" in debug_text()))
        report["av_dump_saved"] = (out / "first-av.dmp").exists()
        # The durable gate is removed only after independently verifiable cleanup.
        registration = report.get("temporary_com_registration")
        expected_after = report.get("processes_before", []) if identity_dll is not None else []
        report["cleanup_verified"] = (not report["cleanup_errors"]
            and sorted(report.get("processes_after", []), key=lambda p: p["pid"]) == sorted(expected_after, key=lambda p: p["pid"])
            and (registration is None or registration.get("removed") is True)
            and (identity_cleanup is None or report.get("identity_registration", {}).get("removed") is True)
            and (debugger is None or report.get("debugger_exit_code") is not None)
            and (client is None or report.get("helper_exit_code") is not None))
        try:
            startup_trace.finish(report.get('error'), bool(report.get('user_cancelled')))
        except Exception as error:
            # A locked trace must neither mask the primary error nor skip cleanup.
            publication_error = f'{type(error).__name__}: {error}'
            report['startup_publication_error'] = publication_error
            if not report.get('error'):
                report['error'] = publication_error
            startup_trace.data.update(status='blocked', error=report['error'],
                                      publication_error=publication_error)
        report['elapsed_seconds'] = round(time.monotonic() - started, 3)
    return report
