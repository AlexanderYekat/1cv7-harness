"""Windows AppContainer with no capabilities. Assign the job before user code runs."""

from contextlib import contextmanager, ExitStack
import ctypes as C
from ctypes import wintypes as W
import msvcrt
import os
from pathlib import Path
import subprocess
import sys
import threading
import uuid

K = C.WinDLL("kernel32", use_last_error=True)
U = C.WinDLL("userenv")
A = C.WinDLL("advapi32")
P, D, H, Size = C.c_void_p, W.DWORD, W.HANDLE, C.c_size_t
K.CreateProcessW.argtypes = (W.LPCWSTR, W.LPWSTR, P, P, W.BOOL, D, P, W.LPCWSTR, P, P)


class Capabilities(C.Structure):
    _fields_ = [("sid", P), ("capabilities", P), ("count", D), ("reserved", D)]


class Startup(C.Structure):
    _fields_ = [("cb", D), ("reserved", P), ("desktop", P), ("title", P),
                ("dimensions", D * 7), ("flags", D), ("show", W.WORD), ("size", W.WORD),
                ("data", P), ("stdin", H), ("stdout", H), ("stderr", H), ("attributes", P)]


class Process(C.Structure):
    _fields_ = [("process", H), ("thread", H), ("pid", D), ("tid", D)]


class Limits(C.Structure):
    _fields_ = [("times", C.c_int64 * 2), ("flags", D), ("working", Size * 2),
                ("active", D), ("affinity", Size), ("priority", D), ("scheduling", D),
                ("io", C.c_uint64 * 6), ("memory", Size * 4)]


def _check(ok):
    if not ok:
        raise C.WinError(C.get_last_error())


def _hr(code):
    if code < 0:
        raise OSError(code)


def check_token():
    """Run inside the disposable process, before any project code is allowed."""
    for field, expected in ((29, 1), (30, 0)):  # TokenIsAppContainer, TokenCapabilities.GroupCount
        buffer = C.create_string_buffer(4096)
        size = D()
        _check(A.GetTokenInformation(H(-4), field, buffer, C.sizeof(buffer), C.byref(size)))
        if size.value < C.sizeof(D) or D.from_buffer(buffer).value != expected:
            raise PermissionError


@contextmanager
def profile(runtime, work):
    """Grant rights only on two freshly created, private trees, never on the originals."""
    name = "h77." + uuid.uuid4().hex
    sid = P()
    _hr(U.CreateAppContainerProfile(name, name, name, None, 0, C.byref(sid)))
    try:
        text = W.LPWSTR()
        _check(A.ConvertSidToStringSidW(sid, C.byref(text)))
        try:
            acl = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
            for directory, rights in ((runtime, "RX"), (work, "M")):
                subprocess.run([acl, directory, "/grant", f"*{text.value}:(OI)(CI)({rights})"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               check=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
        finally:
            K.LocalFree(text)
        yield sid
    finally:
        A.FreeSid(sid)
        _hr(U.DeleteAppContainerProfile(name))


@contextmanager
def _job():
    K.CreateJobObjectW.restype = H
    job = H(K.CreateJobObjectW(None, None))
    _check(job)
    try:
        # KILL_ON_JOB_CLOSE | ACTIVE_PROCESS | DIE_ON_UNHANDLED_EXCEPTION | JOB_MEMORY
        limits = Limits(flags=0x2000 | 8 | 0x400 | 0x200, active=24)
        limits.memory[1] = 512 << 20
        _check(K.SetInformationJobObject(job, 9, C.byref(limits), C.sizeof(limits)))
        restrictions = D(0xff)  # No clipboard, other windows or desktop changes.
        _check(K.SetInformationJobObject(job, 4, C.byref(restrictions), C.sizeof(restrictions)))
        yield job
    finally:
        K.CloseHandle(job)


@contextmanager
def _attributes(sid, handles, job):
    items = (
        (0x20009, Capabilities(sid)),  # SECURITY_CAPABILITIES: no network or device capabilities
        (0x20002, (H * 3)(*handles)),  # HANDLE_LIST: only the three streams
        (0x2000d, job),                # JOB_LIST: no uncontained interval
    )
    size = Size()
    K.InitializeProcThreadAttributeList(None, len(items), 0, C.byref(size))
    buffer = C.create_string_buffer(size.value)
    _check(K.InitializeProcThreadAttributeList(buffer, len(items), 0, C.byref(size)))
    try:
        for attribute, value in items:
            _check(K.UpdateProcThreadAttribute(buffer, 0, Size(attribute), C.byref(value),
                                               Size(C.sizeof(value)), None, None))
        yield C.addressof(buffer)
    finally:
        K.DeleteProcThreadAttributeList(buffer)


def _spawn(sid, job, runtime, work, entry, streams):
    system = Path(os.environ["SystemRoot"])
    env = {"SYSTEMROOT": system, "WINDIR": system, "TEMP": work, "TMP": work,
           "SYSTEMDRIVE": system.drive, "USERPROFILE": work, "LOCALAPPDATA": work, "APPDATA": work,
           "PATH": f"{runtime};{system / 'System32'}", "COMSPEC": system / "System32" / "cmd.exe"}
    block = C.create_unicode_buffer("".join(f"{k}={v}\0" for k, v in sorted(env.items())))
    exe = str(runtime / "python.exe")
    command = [str(work / entry)] if entry else ["-m", "harness77", "mcp", "--offline"]
    args = C.create_unicode_buffer(subprocess.list2cmdline([exe, "-I", "-B", "-X", "utf8", *command]))
    process = Process()
    handles = [msvcrt.get_osfhandle(fd) for fd in streams]
    with _attributes(sid, handles, job) as attributes:
        startup = Startup(cb=C.sizeof(Startup), flags=0x100, stdin=handles[0], stdout=handles[1],
                          stderr=handles[2], attributes=attributes)
        for fd in streams:
            os.set_inheritable(fd, True)
        flags = subprocess.CREATE_NO_WINDOW | 0x80000 | 0x400  # EXTENDED_STARTUPINFO | UNICODE_ENVIRONMENT
        _check(K.CreateProcessW(exe, args, None, None, True, flags, block, str(work),
                                C.byref(startup), C.byref(process)))
    K.CloseHandle(H(process.thread))
    return H(process.process)


def run(sid, runtime, work, entry, timeout):
    """The server requires a stdio pipe. Never pass a host file, log, or console handle."""
    with ExitStack() as stack:
        job = stack.enter_context(_job())
        read_fd, write_fd = os.pipe()
        stack.callback(os.close, read_fd)
        with ExitStack() as streams:
            streams.callback(os.close, write_fd)
            if entry:
                stdin = os.open(os.devnull, os.O_RDONLY)
            else:
                stdin = os.dup(sys.stdin.fileno())
            streams.callback(os.close, stdin)
            if not entry and K.GetFileType(H(msvcrt.get_osfhandle(stdin))) != 3:
                raise ValueError
            stderr = os.open(os.devnull, os.O_WRONLY)
            streams.callback(os.close, stderr)
            process = _spawn(sid, job, runtime, work, entry, (stdin, write_fd, stderr))
            stack.callback(K.CloseHandle, process)

        # Bound untrusted output. No automatic import of writable artifacts or stderr.
        failed = threading.Event()

        def forward():
            remaining = 8 << 20
            try:
                while data := os.read(read_fd, 65536):
                    remaining -= len(data)
                    if remaining < 0:
                        raise ValueError
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
            except (OSError, ValueError):
                failed.set()
                K.TerminateJobObject(job, 2)

        output = threading.Thread(target=forward, daemon=True)
        output.start()
        wait = K.WaitForSingleObject(process, timeout * 1000)
        _check(K.TerminateJobObject(job, 2))
        output.join(5)
        if wait == 258:
            raise TimeoutError
        if wait != 0 or failed.is_set() or output.is_alive():
            raise OSError
        code = D()
        _check(K.GetExitCodeProcess(process, C.byref(code)))
        return code.value if code.value in (0, 1) else 2
