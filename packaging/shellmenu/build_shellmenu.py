"""Build the Windows 11 first-level context menu: DLL, sparse package and certificate.

Run on Windows with the Visual Studio C++ build tools and the Windows SDK:

    python packaging/shellmenu/build_shellmenu.py

It writes packaging/shellmenu/out/ImgConverterMenu.dll, .msix and .cer, which
ImgConverter.spec bundles. The package is signed with a self-signed key made
for this build only; the key is deleted right after signing, so the public
certificate that `--register-shell` trusts can never sign anything else.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = HERE / "out"
NAME = "ImgConverterMenu"
PACKAGE_NAME = "ImgConverter.ShellMenu"
PUBLISHER = "CN=ImgConverter Local Menu"
CLSID = "7A3E5C1D-2B4F-4E8A-9C61-3F0D2B7E9A15"


def _run(args, **kwargs):
    print("[shellmenu]", " ".join(str(a) for a in args[:3]), "...", flush=True)
    subprocess.run(args, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                   stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr, **kwargs)


def _vcvars() -> Path:
    vswhere = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / \
        "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if vswhere.exists():
        found = subprocess.run(
            [str(vswhere), "-latest", "-products", "*", "-find", r"VC\Auxiliary\Build\vcvars64.bat"],
            capture_output=True, text=True, check=False).stdout.strip().splitlines()
        if found:
            return Path(found[0])
    raise SystemExit("Visual Studio C++ build tools not found (vcvars64.bat)")


def _sdk_tool(name: str) -> Path:
    kits = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10" / "bin"
    candidates = sorted(glob.glob(str(kits / "10.*" / "x64" / name)))
    if not candidates:
        raise SystemExit(f"Windows SDK tool {name} not found under {kits}")
    return Path(candidates[-1])


def _app_version() -> str:
    text = (ROOT / "imgconverter.py").read_text(encoding="utf-8")
    version = re.search(r'^APP_VERSION\s*=\s*"([0-9.]+)"', text, re.M).group(1)
    parts = (version.split(".") + ["0", "0", "0"])[:3]
    return ".".join(parts) + ".0"


def _image_extensions() -> list[str]:
    sys.path.insert(0, str(ROOT))
    import imgconverter  # noqa: E402  (needs the app's dependencies, like the exe build)
    extensions = set()
    for exts, _available in imgconverter.FORMAT_FAMILIES.values():
        extensions.update(exts)
    return sorted(extensions)


def build_dll() -> Path:
    OUT.mkdir(exist_ok=True)
    script = OUT / "build_dll.cmd"
    script.write_text(
        "@echo off\r\n"
        f'call "{_vcvars()}" >nul || exit /b 1\r\n'
        f'cl /nologo /O2 /EHsc /std:c++17 /W4 /MT /LD "{HERE / "menu.cpp"}" '
        f'/Fo"{OUT}\\\\" /link /DEF:"{HERE / "menu.def"}" /OUT:"{OUT / (NAME + ".dll")}" '
        "shlwapi.lib ole32.lib uuid.lib\r\n",
        encoding="utf-8",
    )
    _run(["cmd.exe", "/d", "/c", str(script)], cwd=str(OUT))
    return OUT / f"{NAME}.dll"


def manifest(version: str, extensions: list[str]) -> str:
    item_types = "".join(
        f'\n              <desktop5:ItemType Type="{ext}"><desktop5:Verb Id="ImgConverterConvert" Clsid="{CLSID}"/></desktop5:ItemType>'
        for ext in extensions
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
  xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10"
  xmlns:uap10="http://schemas.microsoft.com/appx/manifest/uap/windows10/10"
  xmlns:desktop4="http://schemas.microsoft.com/appx/manifest/desktop/windows10/4"
  xmlns:desktop5="http://schemas.microsoft.com/appx/manifest/desktop/windows10/5"
  xmlns:com="http://schemas.microsoft.com/appx/manifest/com/windows10"
  xmlns:rescap="http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities"
  IgnorableNamespaces="uap uap10 desktop4 desktop5 com rescap">
  <Identity Name="{PACKAGE_NAME}" Publisher="{PUBLISHER}" Version="{version}" ProcessorArchitecture="x64"/>
  <Properties>
    <DisplayName>ImgConverter context menu</DisplayName>
    <PublisherDisplayName>ImgConverter</PublisherDisplayName>
    <Logo>Assets\\logo150.png</Logo>
    <uap10:AllowExternalContent>true</uap10:AllowExternalContent>
  </Properties>
  <Resources>
    <Resource Language="en-us"/>
  </Resources>
  <Dependencies>
    <TargetDeviceFamily Name="Windows.Desktop" MinVersion="10.0.22000.0" MaxVersionTested="10.0.26100.0"/>
  </Dependencies>
  <Capabilities>
    <rescap:Capability Name="runFullTrust"/>
    <rescap:Capability Name="unvirtualizedResources"/>
  </Capabilities>
  <Applications>
    <Application Id="ImgConverterMenu" Executable="{NAME}.exe" uap10:TrustLevel="mediumIL" uap10:RuntimeBehavior="win32App">
      <uap:VisualElements AppListEntry="none" DisplayName="ImgConverter context menu"
        Description="Convert with ImgConverter" BackgroundColor="transparent"
        Square150x150Logo="Assets\\logo150.png" Square44x44Logo="Assets\\logo44.png"/>
      <Extensions>
        <desktop4:Extension Category="windows.fileExplorerContextMenus">
          <desktop4:FileExplorerContextMenus>{item_types}
              <desktop5:ItemType Type="Directory"><desktop5:Verb Id="ImgConverterConvertFolder" Clsid="{CLSID}"/></desktop5:ItemType>
          </desktop4:FileExplorerContextMenus>
        </desktop4:Extension>
        <com:Extension Category="windows.comServer">
          <com:ComServer>
            <com:SurrogateServer DisplayName="ImgConverter context menu">
              <com:Class Id="{CLSID}" Path="{NAME}.dll" ThreadingModel="STA"/>
            </com:SurrogateServer>
          </com:ComServer>
        </com:Extension>
      </Extensions>
    </Application>
  </Applications>
</Package>
"""


def build_package() -> Path:
    from PIL import Image

    stage = Path(tempfile.mkdtemp(prefix="shellmenu-"))
    try:
        (stage / "Assets").mkdir()
        with Image.open(ROOT / "icon.png") as icon:
            for size in (150, 44):
                icon.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS).save(
                    stage / "Assets" / f"logo{size}.png")
        (stage / "AppxManifest.xml").write_text(
            manifest(_app_version(), _image_extensions()), encoding="utf-8")
        package = OUT / f"{NAME}.msix"
        package.unlink(missing_ok=True)
        _run([str(_sdk_tool("makeappx.exe")), "pack", "/o", "/nv", "/d", str(stage), "/p", str(package)])
        return package
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def sign(package: Path) -> Path:
    certificate = OUT / f"{NAME}.cer"
    script = OUT / "sign.ps1"
    script.write_text(f"""$ErrorActionPreference = 'Stop'
$cert = New-SelfSignedCertificate -Type Custom -Subject '{PUBLISHER}' -KeyUsage DigitalSignature `
  -FriendlyName 'ImgConverter context menu (throwaway)' -CertStoreLocation 'Cert:\\CurrentUser\\My' `
  -TextExtension @('2.5.29.37={{text}}1.3.6.1.5.5.7.3.3', '2.5.29.19={{text}}') -NotAfter (Get-Date).AddYears(50)
try {{
  Export-Certificate -Cert $cert -FilePath '{certificate}' | Out-Null
  & '{_sdk_tool("signtool.exe")}' sign /q /fd SHA256 /sha1 $cert.Thumbprint '{package}'
  if ($LASTEXITCODE -ne 0) {{ throw "signtool failed with $LASTEXITCODE" }}
}} finally {{
  Remove-Item -Path ('Cert:\\CurrentUser\\My\\' + $cert.Thumbprint) -DeleteKey
}}
""", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    _run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
          "-File", str(script)], env=env)
    return certificate


def main() -> int:
    if os.name != "nt":
        raise SystemExit("The Windows 11 context menu builds on Windows only")
    build_dll()
    sign(build_package())
    for leftover in OUT.glob("*"):
        if leftover.suffix.lower() not in (".dll", ".msix", ".cer"):
            leftover.unlink()
    print("[shellmenu] built", ", ".join(sorted(p.name for p in OUT.iterdir())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
