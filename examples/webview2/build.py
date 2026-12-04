"""Build the optional x86 WebView2 sample with the .NET Framework compiler and the pinned SDK."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import zipfile


HERE = Path(__file__).resolve().parent
SDK_SHA256 = "5ea526bbd728adda0da4d31219267e96460494a427e4894c4e09d9f320f4b9aa"


def build(sdk, output):
    if hashlib.sha256(sdk.read_bytes()).hexdigest() != SDK_SHA256:
        raise ValueError("Expected Microsoft.Web.WebView2 1.0.3537.50 from NuGet")
    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
    output.mkdir(parents=True, exist_ok=False)
    (output / "page").mkdir()
    shutil.copyfile(HERE / "page.html", output / "page/page.html")
    with zipfile.ZipFile(sdk) as archive:
        for member in ("lib/net462/Microsoft.Web.WebView2.Core.dll", "runtimes/win-x86/native/WebView2Loader.dll"):
            (output / Path(member).name).write_bytes(archive.read(member))
    subprocess.run([str(csc), "/nologo", "/target:library", "/platform:x86", "/out:Harness77.WebView.dll",
                    "/r:System.Drawing.dll", "/r:System.Windows.Forms.dll", "/r:Microsoft.Web.WebView2.Core.dll",
                    str(HERE / "Viewer.cs")], cwd=output, check=True)
    subprocess.run([str(csc), "/nologo", "/platform:x86", "/out:CheckHost.exe", "/r:System.Windows.Forms.dll",
                    "/r:Microsoft.CSharp.dll", str(HERE / "CheckHost.cs")], cwd=output, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.sdk, args.output.resolve())
