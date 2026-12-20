import hashlib
import json
import os
import platform
import plistlib
import socket
import subprocess
import sys
import time
from pathlib import Path

import yaml


def run(*args, env=None, timeout=120):
    print("+", *args, flush=True)
    return subprocess.check_output([str(arg) for arg in args], env=env, timeout=timeout, text=True).strip()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def audit_macho(root, expected):
    count = 0
    magic = {bytes.fromhex(value) for value in ("cffaedfe", "feedfacf", "cafebabe", "bebafeca", "cafebabf")}
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as stream:
            if stream.read(4) not in magic:
                continue
        if "Mach-O" not in subprocess.check_output(["file", "-b", str(path)], text=True):
            continue
        architectures = subprocess.check_output(["lipo", "-archs", str(path)], text=True).split()
        if expected not in architectures:
            raise RuntimeError(f"Wrong native architecture: {path}: {architectures}")
        count += 1
    return count


def check_gui(app, state):
    env = {**os.environ, "GOLD_ROOT": str(state / "mainnet"), "GOLD_KEYS_ROOT": str(state / "keys")}
    gold = app / "Contents/Resources/app.asar.unpacked/daemon/gold"
    logfile = state / "gui.log"
    state.mkdir()
    with (app / "Contents/Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    assert info["CFBundleShortVersionString"] == "2.0.9"
    executable = app / "Contents/MacOS" / info["CFBundleExecutable"]
    with logfile.open("w") as log:
        proc = subprocess.Popen([str(executable), "--disable-gpu"], env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"GUI exited with status {proc.returncode}")
                try:
                    with socket.create_connection(("127.0.0.1", 55524), timeout=1):
                        print("GUI started the bundled Gold daemon")
                        return "passed"
                except OSError:
                    time.sleep(2)
            raise RuntimeError("GUI did not start its daemon")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if (state / "mainnet/config/config.yaml").exists():
                try:
                    print(run(gold, "stop", "all", "-d", env=env, timeout=60))
                except subprocess.SubprocessError:
                    pass
            print(logfile.read_text(errors="replace")[-12000:])


arch = sys.argv[1]
expected = {"arm64": "arm64", "x64": "x86_64"}[arch]
assert platform.machine() == expected
temp = Path(os.environ["RUNNER_TEMP"])
release = temp / "gold-macos-release"
dmg = release / f"gold-blockchain-2.0.9-{arch}.dmg"
pkg = release / f"gold-blockchain-cli-2.0.9-{arch}.pkg"
report = {"version": "2.0.9", "architecture": arch, "macos": platform.mac_ver()[0]}
mount = temp / "gold-macos-mount"
mount.mkdir()
run("hdiutil", "verify", dmg)
run("hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", mount, dmg)
try:
    app = mount / "Gold.app"
    run("codesign", "--verify", "--deep", "--strict", app)
    assert digest(app / "Contents/Resources/app.asar") == "f09e0fa9d19798cb4829a27e15ebfcc3d181a6077060d718bb2026324f461962"
    assert run(app / "Contents/Resources/app.asar.unpacked/daemon/gold", "version") == "2.0.9"
    report["gui_macho_files"] = audit_macho(app, expected)
    report["gui_daemon_start"] = check_gui(app, temp / "gold-gui-test")
finally:
    run("hdiutil", "detach", mount)

run("sudo", "installer", "-pkg", pkg, "-target", "/")
gold = "/usr/local/bin/gold"
assert run(gold, "version") == "2.0.9"
report["cli_macho_files"] = audit_macho(Path("/usr/local/lib/gold-blockchain/daemon"), expected)
assert report["cli_macho_files"] > 10
state = temp / "gold-test-state"
state.mkdir()
env = {**os.environ, "GOLD_ROOT": str(state / "mainnet"), "GOLD_KEYS_ROOT": str(state / "keys")}
run(gold, "init", env=env)
config = state / "mainnet/config/config.yaml"
data = yaml.safe_load(config.read_text())
data["full_node"].update(enable_upnp=False, target_outbound_peer_count=0, dns_servers=[])
data["full_node"]["introducer_peer"] = {"host": "127.0.0.1", "port": 1}
config.write_text(yaml.safe_dump(data))
try:
    run(gold, "start", "node", "--skip-keyring", env=env)
    deadline = time.monotonic() + 120
    while True:
        try:
            result = json.loads(run(gold, "rpc", "full_node", "get_blockchain_state", env=env, timeout=15))
            if result.get("success") and "blockchain_state" in result:
                break
        except (subprocess.SubprocessError, json.JSONDecodeError):
            pass
        if time.monotonic() > deadline:
            log = state / "mainnet/log/debug.log"
            if log.exists():
                print(log.read_text(errors="replace")[-16000:])
            raise RuntimeError("Full node RPC did not become ready")
        time.sleep(3)
    print(run(gold, "show", "-s", env=env))
    report["installed_cli_full_node_rpc"] = "passed"
finally:
    print(run(gold, "stop", "all", "-d", env=env, timeout=90))

report["gui_frontend"] = "verified released ASAR and GUI daemon launch; interactive wallet actions not exercised"
report["signing"] = "ad hoc app; unsigned installer; not notarized"
report["files"] = {path.name: digest(path) for path in (dmg, pkg)}
(release / f"verification-{arch}.json").write_text(json.dumps(report, indent=2) + "\n")
(release / f"SHA256SUMS-{arch}.txt").write_text(
    "".join(f"{value}  {name}\n" for name, value in report["files"].items())
)
print(json.dumps(report, indent=2))
