"""Run a local client while the sample's private x86 COM class is registered for the current user."""

import argparse
from contextlib import ExitStack
from ctypes import POINTER, byref, windll
from ctypes.wintypes import DWORD, HKEY, LPCWSTR, LPVOID
from pathlib import Path
import subprocess
import winreg


CLSID = "{062E4793-7218-43D5-9F8C-E699F6FE83A1}"
PROGID = "Harness77.WebView"
VIEW = winreg.KEY_WOW64_32KEY
ASSEMBLY = "Harness77.WebView, Version=1.0.0.0, Culture=neutral, PublicKeyToken=null"


def new_key(parent, path, cleanup):
    create = windll.advapi32.RegCreateKeyExW
    create.argtypes = (HKEY, LPCWSTR, DWORD, LPVOID, DWORD, DWORD, LPVOID, POINTER(HKEY), POINTER(DWORD))
    raw, disposition = HKEY(), DWORD()
    access = winreg.KEY_READ | winreg.KEY_WRITE | VIEW
    # REG_OPTION_VOLATILE keeps the sample registration out of the saved hive.
    error = create(int(parent), path, 0, None, 1, access, None, byref(raw), byref(disposition))
    if error:
        raise OSError(error, f"RegCreateKeyExW: {path}")
    try:
        if disposition.value != 1:  # REG_CREATED_NEW_KEY
            raise FileExistsError(f"COM registration already exists: {path}")
        cleanup.callback(winreg.DeleteKeyEx, parent, path, VIEW)
        key = winreg.OpenKey(parent, path, 0, access)
    finally:
        winreg.CloseKey(raw.value)
    cleanup.callback(key.Close)
    return key


def set_string(key, name, value):
    winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)


def run(package, command):
    dll = (package / "Harness77.WebView.dll").resolve(strict=True)
    (package / "Microsoft.Web.WebView2.Core.dll").resolve(strict=True)
    (package / "WebView2Loader.dll").resolve(strict=True)
    with ExitStack() as cleanup:
        for path in ("CLSID\\" + CLSID, PROGID):
            try:
                existing = winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, path, 0, winreg.KEY_READ | VIEW)
            except FileNotFoundError:
                continue
            existing.Close()
            raise FileExistsError(f"COM registration already exists: {path}")
        classes = cleanup.enter_context(winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes",
                                                       0, winreg.KEY_READ | winreg.KEY_WRITE | VIEW))
        clsid = new_key(classes, "CLSID\\" + CLSID, cleanup)
        progid = new_key(classes, PROGID, cleanup)
        set_string(new_key(progid, "CLSID", cleanup), "", CLSID)
        set_string(new_key(clsid, "ProgID", cleanup), "", PROGID)
        server = new_key(clsid, "InprocServer32", cleanup)
        for name, value in (("", "mscoree.dll"), ("ThreadingModel", "Both"), ("Class", "Harness77.Viewer"),
                            ("Assembly", ASSEMBLY), ("RuntimeVersion", "v4.0.30319"), ("CodeBase", dll.as_uri())):
            set_string(server, name, value)
        return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER, help="client command with any arguments")
    args = parser.parse_args()
    if not args.command:
        parser.error("a client command is required")
    raise SystemExit(run(args.package, args.command))
