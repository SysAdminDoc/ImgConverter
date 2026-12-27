"""Build the Linux binary, .deb and Flatpak inside a throwaway Debian 12 guest under QEMU.

    python packaging/linux/build_in_vm.py [--qemu PATH] [--try-on ubuntu-22.04] [--flathub] [--no-build]
                                          [--memory MB] [--cpus N] [--keep]

Downloads the distro's cloud image once and checks it against the distro's
checksum list. Each guest boots a copy-on-write disk on top of it and gets its
job from cloud-init through a small HTTP server on 127.0.0.1, which the guest
reaches as 10.0.2.2. The build guest fetches the source (tracked files, with
uncommitted edits), runs packaging/linux/build.sh and sends the binary, the
.deb, the Flatpak, screenshots and its log back to dist/linux/. With
--try-on, a fresh guest of another distro then installs the binary and .deb
from there with packaging/linux/try_packages.sh. With --flathub, another
Debian 12 guest builds the Flatpak from source with Flathub's runtime, the way
Flathub would (packaging/linux/build_flathub.sh); the runtimes it fetches stay
in flatpak.qcow2 in the image cache. No SSH, containers or WSL.

Needs git and QEMU (qemu-system-x86_64 and qemu-img), and about 6 GB of disk
for the image cache. A build takes about 40 minutes with a hypervisor (KVM,
WHPX or HVF) and much longer without one.
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "dist" / "linux"
# Cloud images: where they are, the file, and the checksum list next to it.
IMAGES = {
    "debian-12": ("https://cloud.debian.org/images/cloud/bookworm/latest/",
                  "debian-12-genericcloud-amd64.qcow2", "SHA512SUMS"),
    "ubuntu-22.04": ("https://cloud-images.ubuntu.com/releases/jammy/release/",
                     "ubuntu-22.04-server-cloudimg-amd64.img", "SHA256SUMS"),
}
BUILD_ON = "debian-12"
# Jobs that run a script of their own on BUILD_ON; any other job name is a distro to try the build on.
JOB_SCRIPTS = {"build": "build.sh", "flathub": "build_flathub.sh"}
BINARY = "ImgConverter-Linux-x86_64"
GUEST_HOST = "10.0.2.2"  # QEMU's user network maps this address to the host's 127.0.0.1
UPLOAD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
UPLOAD_LIMIT = 1 << 30


def cache_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "imgconverter-vm"


def accelerators(platform: str = sys.platform) -> list[str]:
    """Hypervisors to try, in order. TCG (pure emulation) always works, slowly."""
    if platform == "win32":
        return ["whpx", "tcg"]
    if platform == "darwin":
        return ["hvf", "tcg"]
    return (["kvm"] if os.access("/dev/kvm", os.R_OK | os.W_OK) else []) + ["tcg"]


def meta_data(name: str = "build") -> str:
    return f"instance-id: imgconverter-{name}\nlocal-hostname: imgconverter-{name}\n"


def user_data(port: int, name: str = "build") -> str:
    """cloud-config that runs the job once, sends its log and exit code back, and powers off.

    Jobs in JOB_SCRIPTS run their script; any other name is a distro to try the build on.
    """
    url = f"http://{GUEST_HOST}:{port}"
    command = f"{JOB_SCRIPTS[name]} {url}" if name in JOB_SCRIPTS else f"try_packages.sh {url} {name}"
    script = f"""\
set -o pipefail
# The build's output goes to the serial console, which the host shows, so
# the login prompt mustn't hang it up halfway.
systemctl stop serial-getty@ttyS0.service || true
mkdir -p /root/src
curl -fsS --retry 5 {url}/source.tar.gz | tar -xz -C /root/src
bash /root/src/packaging/linux/{command} 2>&1 | tee --output-error=warn /root/{name}.log > /dev/ttyS0
echo "${{PIPESTATUS[0]}}" > /root/status
curl -fsS --retry 3 -T /root/{name}.log {url}/out/{name}.log
curl -fsS --retry 3 -T /root/status {url}/out/{name}-status
poweroff
"""
    body = "".join(f"      {line}\n" for line in script.splitlines())
    return ("#cloud-config\n"
            "write_files:\n"
            f"  - path: /root/run-{name}.sh\n"
            "    permissions: '0755'\n"
            "    content: |\n"
            f"{body}"
            "runcmd:\n"
            f"  - [bash, /root/run-{name}.sh]\n")


def checksums(text: str) -> dict[str, str]:
    """A SHA512SUMS or SHA256SUMS list, by file name."""
    sums = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{64}|[0-9a-f]{128}", parts[0]):
            sums[parts[1].lstrip("*")] = parts[0]
    return sums


def fetch(url: str, dest: Path | None = None) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "imgconverter-linux-build"})
    with urllib.request.urlopen(request, timeout=60) as response:
        if dest is None:
            return response.read()
        partial = dest.with_suffix(dest.suffix + ".part")
        with open(partial, "wb") as fp:
            shutil.copyfileobj(response, fp, 1 << 20)
        partial.replace(dest)
        return b""


def file_digest(path: Path, algorithm: str) -> str:
    digest = hashlib.new(algorithm)
    with open(path, "rb") as fp:
        for block in iter(lambda: fp.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def base_image(cache: Path, distro: str) -> Path:
    """The distro's cloud image, downloaded again only when the distro publishes a new one."""
    folder, file, sums = IMAGES[distro]
    expected = checksums(fetch(folder + sums).decode("ascii", "replace")).get(file)
    if not expected:
        raise SystemExit(f"{folder}{sums} doesn't list {file}")
    algorithm = "sha512" if len(expected) == 128 else "sha256"
    image = cache / file
    if image.exists() and file_digest(image, algorithm) == expected:
        return image
    print(f"downloading {folder}{file}", flush=True)
    fetch(folder + file, image)
    if file_digest(image, algorithm) != expected:
        image.unlink()
        raise SystemExit(f"{file} doesn't match {folder}{sums}, so it was deleted")
    return image


def source_archive(dest: Path) -> None:
    """The tracked files as they are now, uncommitted edits included, with Unix line endings."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True,
                              text=True).stdout.strip()
    ref = git("stash", "create") or "HEAD"
    git("-c", "core.autocrlf=false", "archive", "--format=tar.gz", "-o", str(dest), ref)


class Job:
    """What one guest is served, and what it has sent back.

    ``served`` maps URL paths (without the leading slash) to files; ``name``
    is "build", "flathub" or the distro the build is tried on. ``disks`` are
    extra qcow2 disks the guest gets after its own.
    """

    def __init__(self, port_holder: dict, served: dict[str, Path], out: Path, name: str = "build",
                 disks: tuple[Path, ...] = ()):
        self.port_holder, self.served, self.out, self.name, self.disks = port_holder, served, out, name, disks
        self.status: int | None = None
        self.finished = threading.Event()


def make_handler(job: Job):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002 - the base class's name
            pass

        def _reply(self, code: int, body: bytes = b"") -> None:
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 - http.server's name
            if self.path == "/meta-data":
                return self._reply(200, meta_data(job.name).encode())
            if self.path == "/user-data":
                return self._reply(200, user_data(job.port_holder["port"], job.name).encode())
            if self.path == "/vendor-data":
                return self._reply(200)
            path = job.served.get(self.path.removeprefix("/"))
            if path is None:
                return self._reply(404)
            self.send_response(200)
            self.send_header("Content-Length", str(path.stat().st_size))
            self.end_headers()
            with open(path, "rb") as fp:
                shutil.copyfileobj(fp, self.wfile, 1 << 20)

        def do_PUT(self):  # noqa: N802 - http.server's name
            name = self.path.removeprefix("/out/")
            length = int(self.headers.get("Content-Length") or -1)
            if not 0 <= length <= UPLOAD_LIMIT:
                return self._reply(400)
            if not self.path.startswith("/out/") or not UPLOAD_NAME.fullmatch(name):
                # Read the refused body anyway: closing with it unread resets the
                # connection on Windows before the client sees the 400.
                while length > 0 and (chunk := self.rfile.read(min(length, 1 << 20))):
                    length -= len(chunk)
                return self._reply(400)
            data = self.rfile.read(length)
            (job.out / name).write_bytes(data)
            print(f"received {name} ({len(data):,} bytes)", flush=True)
            if name == f"{job.name}-status":
                job.status = int(data.strip() or b"1")
                job.finished.set()
            self._reply(201)

    return Handler


def qemu_tool(qemu: str | None, name: str) -> str:
    for candidate in ([str(Path(qemu).with_name(name + Path(qemu).suffix))] if qemu else []) + [name]:
        if found := shutil.which(candidate):
            return found
    folder = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "qemu"
    if (folder / f"{name}.exe").exists():
        return str(folder / f"{name}.exe")
    raise SystemExit(f"{name} not found: install QEMU, or pass --qemu /path/to/qemu-system-x86_64")


def boot(qemu: str, accel: str, disks: list[Path], port: int, memory: int, cpus: int, console: Path, errors: Path):
    command = [
        qemu, "-machine", "q35", "-accel", accel, "-cpu", "max", "-m", str(memory), "-smp", str(cpus),
        *[arg for disk in disks for arg in ("-drive", f"file={disk.as_posix()},if=virtio,format=qcow2")],
        "-nic", "user,model=virtio-net-pci",
        "-smbios", f"type=1,serial=ds=nocloud-net;s=http://{GUEST_HOST}:{port}/",
        "-chardev", f"file,id=console,path={console.as_posix()}", "-serial", "chardev:console",
        "-display", "none", "-no-reboot",
    ]
    return subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=open(errors, "wb"))


def follow(console: Path, offset: int) -> int:
    """Print what the guest wrote to its console since ``offset``."""
    if console.exists():
        with open(console, "rb") as fp:
            fp.seek(offset)
            text = fp.read()
        if text:
            sys.stdout.write(text.decode("utf-8", "replace").replace("\r", ""))
            sys.stdout.flush()
        return offset + len(text)
    return offset


def run_guest(job: Job, image: Path, qemu: str, qemu_img: str, cache: Path, args) -> int:
    """Boot a guest on ``image`` for ``job``, show its console, and return its exit code."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(job))
    job.port_holder["port"] = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    disk = cache / f"{job.name}.qcow2"
    console, errors = cache / f"{job.name}-console.log", cache / "qemu-errors.log"
    process = None
    try:
        for accel in accelerators():
            disk.unlink(missing_ok=True)
            console.unlink(missing_ok=True)
            subprocess.run([qemu_img, "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", image.as_posix(),
                            disk.as_posix(), "20G"], check=True)
            process = boot(qemu, accel, [disk, *job.disks], job.port_holder["port"], args.memory, args.cpus, console, errors)
            try:
                process.wait(15)
            except subprocess.TimeoutExpired:
                print(f"{job.name} guest booting with {accel}", flush=True)
                break
            print(f"QEMU couldn't start with {accel}: {errors.read_text(errors='replace').strip()}", flush=True)
        else:
            return 1
        deadline, offset = time.monotonic() + args.timeout * 60, 0
        while not job.finished.is_set() and process.poll() is None and time.monotonic() < deadline:
            job.finished.wait(5)
            offset = follow(console, offset)
        if not job.finished.is_set():
            why = "timed out" if process.poll() is None else f"QEMU stopped (exit code {process.returncode})"
            print(f"the {job.name} guest didn't finish: {why}. Console log: {console}", flush=True)
            return 1
        try:
            process.wait(180)
        except subprocess.TimeoutExpired:
            pass
        print(f"{job.name} guest exit code {job.status}")
        return job.status or 0
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        server.shutdown()
        server.server_close()
        if not args.keep:
            disk.unlink(missing_ok=True)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--qemu", help="path to qemu-system-x86_64 (default: on PATH)")
    parser.add_argument("--try-on", action="append", default=[], choices=[name for name in IMAGES if name != BUILD_ON],
                        help="then install and try the binary and .deb on this distro too (repeatable)")
    parser.add_argument("--flathub", action="store_true",
                        help="also build the Flatpak from source in its own guest, the way Flathub would")
    parser.add_argument("--no-build", action="store_true", help="skip the binary build and use what's in dist/linux")
    parser.add_argument("--memory", type=int, default=3072, help="guest memory in MB (default 3072)")
    parser.add_argument("--cpus", type=int, default=2, help="guest CPUs (default 2)")
    parser.add_argument("--timeout", type=int, default=180, help="minutes before giving up on a guest (default 180)")
    parser.add_argument("--keep", action="store_true", help="keep the guests' disks afterwards")
    args = parser.parse_args(argv)
    # The guest's console is UTF-8; a Windows console or log file may not be.
    sys.stdout.reconfigure(errors="replace")

    qemu = qemu_tool(args.qemu, "qemu-system-x86_64")
    qemu_img = qemu_tool(args.qemu, "qemu-img")
    cache = cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / "source.tar.gz"
    source_archive(archive)
    status = 0
    if not args.no_build:
        image = base_image(cache, BUILD_ON)
        shutil.rmtree(OUT, ignore_errors=True)
        OUT.mkdir(parents=True)
        status = run_guest(Job({}, {"source.tar.gz": archive}, OUT), image, qemu, qemu_img, cache, args)
    if args.flathub:
        OUT.mkdir(parents=True, exist_ok=True)
        # The runtimes and SDKs stay on their own disk between runs, so they download once.
        flatpak_cache = cache / "flatpak.qcow2"
        if not flatpak_cache.exists():
            subprocess.run([qemu_img, "create", "-q", "-f", "qcow2", flatpak_cache.as_posix(), "40G"], check=True)
        flathub = Job({}, {"source.tar.gz": archive}, OUT, "flathub", (flatpak_cache,))
        status = run_guest(flathub, base_image(cache, BUILD_ON), qemu, qemu_img, cache, args) or status
    if status == 0 and args.try_on:
        debs = sorted(OUT.glob("imgconverter_*_amd64.deb"))
        if not (OUT / BINARY).exists() or len(debs) != 1:
            raise SystemExit(f"{OUT} needs {BINARY} and one imgconverter_*_amd64.deb to try")
        served = {"source.tar.gz": archive, f"dist/{BINARY}": OUT / BINARY, "dist/imgconverter.deb": debs[0]}
        for distro in args.try_on:
            image = base_image(cache, distro)
            status = run_guest(Job({}, served, OUT, distro), image, qemu, qemu_img, cache, args) or status
    print(f"results in {OUT}")
    for path in sorted(OUT.iterdir()):
        print(f"  {path.name}  {path.stat().st_size:,} bytes")
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
