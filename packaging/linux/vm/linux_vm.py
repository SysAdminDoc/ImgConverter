"""Build and check the Linux packages inside a throwaway Debian 13 QEMU guest.

Downloads Debian's official cloud image once, boots a copy-on-write overlay of
it with cloud-init (NoCloud, served from a web server on 127.0.0.1), copies the
committed source in over ssh, runs build_linux.sh and smoke_linux.sh there and
copies dist/linux back into this checkout. Needs QEMU (WHPX on Windows, KVM on
Linux), OpenSSH and git on the host. Nothing is uploaded anywhere.

    python packaging/linux/vm/linux_vm.py --qemu path/to/qemu-system-x86_64
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
IMAGE_URL = "https://cloud.debian.org/images/cloud/trixie/latest/"
IMAGE = "debian-13-genericcloud-amd64.qcow2"
USER = "builder"
# The xcb and xkbcommon libraries are what Qt's xcb plugin links to; installed
# here, PyInstaller bundles them, so the binary runs on desktops without them.
PACKAGES = ("python3-venv", "python3-dev", "binutils", "dpkg-dev", "flatpak",
            "flatpak-builder", "xvfb", "xauth", "libxcb-cursor0", "libxcb-icccm4",
            "libxcb-image0", "libxcb-keysyms1", "libxcb-render-util0", "libxcb-util1",
            "libxcb-xkb1", "libxkbcommon-x11-0")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def log(message: str) -> None:
    print(f"[linux-vm] {message}", flush=True)


def sha512(path: Path) -> str:
    digest = hashlib.sha512()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def base_image(vm_dir: Path, refresh: bool) -> Path:
    """The Debian cloud image, checked against Debian's SHA512SUMS on download."""
    base = vm_dir / IMAGE
    if base.exists() and not refresh:
        return base
    sums = urllib.request.urlopen(IMAGE_URL + "SHA512SUMS", timeout=60).read().decode()
    want = next(line.split()[0] for line in sums.splitlines() if line.split()[-1] == IMAGE)
    part = base.with_name(base.name + ".part")
    log(f"downloading {IMAGE_URL}{IMAGE}")
    with urllib.request.urlopen(IMAGE_URL + IMAGE, timeout=60) as response, part.open("wb") as handle:
        shutil.copyfileobj(response, handle, 1 << 20)
    if sha512(part) != want:
        part.unlink()
        raise SystemExit(f"{IMAGE} doesn't match Debian's SHA512SUMS")
    part.replace(base)
    for stale in ("work.qcow2", "known_hosts"):
        (vm_dir / stale).unlink(missing_ok=True)
    return base


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def seed_server(files: dict[str, bytes]) -> http.server.ThreadingHTTPServer:
    """cloud-init's NoCloud data source reads user-data and meta-data from here."""
    class Seed(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = files.get(self.path.split("?")[0].strip("/"))
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Seed)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Guest:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.vm_dir = Path(args.vm_dir).expanduser().resolve()
        self.vm_dir.mkdir(parents=True, exist_ok=True)
        self.ssh = shutil.which("ssh") or sys.exit("ssh isn't on PATH")
        keygen = Path(self.ssh).with_name("ssh-keygen" + Path(self.ssh).suffix)
        self.key = self.vm_dir / "id_ed25519"
        if not self.key.exists():
            subprocess.run([str(keygen), "-q", "-t", "ed25519", "-N", "", "-C", "imgconverter-build",
                            "-f", str(self.key)], check=True)
        self.ssh_port = free_port()
        self.qemu: subprocess.Popen | None = None

    def ssh_args(self) -> list[str]:
        return [self.ssh, "-p", str(self.ssh_port), "-i", str(self.key),
                "-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={self.vm_dir / 'known_hosts'}",
                "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30",
                f"{USER}@127.0.0.1"]

    def run(self, command: str, **kwargs) -> subprocess.CompletedProcess:
        return subprocess.run(self.ssh_args() + [command], creationflags=NO_WINDOW, **kwargs)

    def boot(self) -> None:
        base_image(self.vm_dir, self.args.refresh_image)
        overlay = self.vm_dir / "work.qcow2"
        if self.args.fresh:
            overlay.unlink(missing_ok=True)
        if not overlay.exists():
            (self.vm_dir / "known_hosts").unlink(missing_ok=True)
            qemu_img = Path(self.args.qemu).with_name("qemu-img" + Path(self.args.qemu).suffix)
            # A relative backing file resolves next to the overlay.
            subprocess.run([str(qemu_img), "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", IMAGE,
                            overlay.name, "24G"], cwd=self.vm_dir, check=True, creationflags=NO_WINDOW)
            (self.vm_dir / "instance-id").write_text(f"imgconverter-{int(time.time())}\n")
        public_key = self.key.with_name(self.key.name + ".pub").read_text().strip()
        instance = (self.vm_dir / "instance-id").read_text().strip()
        server = seed_server({
            "meta-data": f"instance-id: {instance}\nlocal-hostname: imgconverter-build\n".encode(),
            "user-data": (
                "#cloud-config\n"
                "ssh_pwauth: false\n"
                # Swap lets a small guest get through the PyInstaller analysis.
                "swap:\n"
                "  filename: /swapfile\n"
                "  size: 2147483648\n"
                "users:\n"
                f"  - name: {USER}\n"
                "    sudo: 'ALL=(ALL) NOPASSWD:ALL'\n"
                "    shell: /bin/bash\n"
                "    lock_passwd: true\n"
                f"    ssh_authorized_keys: ['{public_key}']\n"
            ).encode(),
            "vendor-data": b"",
        })
        windows = sys.platform == "win32"
        accel = "whpx,kernel-irqchip=on" if windows else ("kvm" if Path("/dev/kvm").exists() else "tcg")
        cpu = self.args.cpu or ("max,-vmx" if windows else "host" if accel == "kvm" else "max")
        command = [
            self.args.qemu, "-name", "imgconverter-linux", "-machine", "q35", "-accel", accel,
            "-cpu", cpu, "-smp", str(self.args.smp), "-m", str(self.args.mem),
            "-drive", "if=virtio,file=work.qcow2,format=qcow2,cache=writeback,discard=unmap",
            "-nic", f"user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:{self.ssh_port}-:22",
            "-smbios", f"type=1,serial=ds=nocloud;s=http://10.0.2.2:{server.server_address[1]}/",
            "-display", "none", "-serial", "file:serial.log", "-monitor", "none", "-no-reboot",
        ]
        log(f"booting Debian 13 ({self.args.mem} MB, {self.args.smp} CPUs, {accel})")
        with (self.vm_dir / "qemu.log").open("wb") as qemu_log:
            self.qemu = subprocess.Popen(command, cwd=self.vm_dir, stdin=subprocess.DEVNULL,
                                         stdout=qemu_log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            if self.qemu.poll() is not None:
                raise SystemExit(f"qemu stopped with exit code {self.qemu.returncode}; see {self.vm_dir / 'qemu.log'}")
            if self.run("cloud-init status --wait >/dev/null; true", stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL).returncode == 0:
                log(f"guest is up (qemu pid {self.qemu.pid}, ssh port {self.ssh_port})")
                return
            time.sleep(5)
        raise SystemExit(f"the guest never answered on ssh; see {self.vm_dir / 'serial.log'}")

    def build(self) -> int:
        flag = "" if self.args.no_flatpak else " --flatpak"
        # The working tree as git sees it: tracked files plus new ones that aren't ignored.
        listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "-co", "--exclude-standard"],
                                capture_output=True, check=True, creationflags=NO_WINDOW).stdout
        unpack = subprocess.Popen(self.ssh_args() + ["rm -rf src && mkdir src && tar -x -C src"],
                                  stdin=subprocess.PIPE, creationflags=NO_WINDOW)
        with tarfile.open(fileobj=unpack.stdin, mode="w|") as archive:
            for name in filter(None, listed.decode("utf-8").split("\0")):
                if (REPO / name).is_file():
                    archive.add(REPO / name, arcname=name)
        unpack.stdin.close()
        if unpack.wait():
            raise SystemExit("copying the source into the guest failed")
        script = (
            "set -e; sudo apt-get update -q; "
            f"sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q {' '.join(PACKAGES)}; "
            f"bash src/packaging/linux/build_linux.sh{flag}; "
            f"bash src/packaging/linux/smoke_linux.sh{flag}"
        )
        log("building in the guest (log: build.log)")
        with (self.vm_dir / "build.log").open("wb") as build_log:
            build = subprocess.Popen(self.ssh_args() + [script], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
            for line in build.stdout:
                build_log.write(line)
                build_log.flush()
                sys.stdout.write(line.decode("utf-8", "replace"))
            build.wait()
        if build.returncode:
            log(f"the build failed with exit code {build.returncode}")
            return build.returncode
        target = REPO / "dist" / "linux"
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(exist_ok=True)
        fetch = subprocess.Popen(self.ssh_args() + ["tar -C src/dist -c linux"], stdout=subprocess.PIPE,
                                 creationflags=NO_WINDOW)
        with tarfile.open(fileobj=fetch.stdout, mode="r|") as archive:
            archive.extractall(target.parent, filter="data")
        fetch.wait()
        for artifact in sorted(target.iterdir()):
            log(f"{artifact.relative_to(REPO)} ({artifact.stat().st_size:,} bytes)")
        return 0

    def shutdown(self) -> None:
        if self.qemu is None or self.qemu.poll() is not None:
            return
        self.run("sudo systemctl poweroff", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.qemu.wait(timeout=120)
        except subprocess.TimeoutExpired:
            self.qemu.kill()
            self.qemu.wait()
        log("guest shut down")


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--qemu", default=os.environ.get("QEMU") or shutil.which("qemu-system-x86_64"),
                        help="qemu-system-x86_64 to run (default: $QEMU, then PATH)")
    parser.add_argument("--vm-dir", default=str(Path.home() / "VMs" / "imgconverter-linux"),
                        help="where the cloud image, overlay disk, ssh key and logs live")
    parser.add_argument("--mem", type=int, default=1536, help="guest memory in MB")
    parser.add_argument("--smp", type=int, default=2, help="guest CPUs")
    parser.add_argument("--cpu", help="QEMU CPU model (default: max,-vmx on WHPX, host on KVM)")
    parser.add_argument("--fresh", action="store_true", help="start from a clean overlay disk")
    parser.add_argument("--refresh-image", action="store_true", help="download the latest Debian image again")
    parser.add_argument("--no-flatpak", action="store_true", help="skip the Flatpak build and check")
    parser.add_argument("--keep", action="store_true", help="leave the guest running afterwards")
    args = parser.parse_args(argv)
    if not args.qemu:
        parser.error("QEMU not found; pass --qemu")
    guest = Guest(args)
    try:
        guest.boot()
        code = guest.build()
    finally:
        if args.keep and guest.qemu and guest.qemu.poll() is None:
            log("guest left running: " + " ".join(guest.ssh_args()))
        else:
            guest.shutdown()
    return code


if __name__ == "__main__":
    sys.exit(main())
