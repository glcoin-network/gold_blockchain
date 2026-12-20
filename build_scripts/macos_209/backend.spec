# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import importlib.metadata
import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

source = Path(os.environ["GOLD_SOURCE"])
sys.path.insert(0, str(source))
entries = {
    "gold": source / "chia/cmds/chia.py",
    "gold_daemon": source / "chia/daemon/server.py",
    **{
        "gold_" + service: source / ("chia/server/start_" + service + ".py")
        for service in ("data_layer", "wallet", "full_node", "harvester", "farmer", "introducer", "timelord")
    },
    "gold_crawler": source / "chia/seeder/start_crawler.py",
    "gold_seeder": source / "chia/seeder/dns_server.py",
    "gold_data_layer_http": source / "chia/data_layer/data_layer_server.py",
    "gold_data_layer_s3_plugin": source / "chia/data_layer/s3_plugin_service.py",
    "gold_timelord_launcher": source / "chia/timelord/timelord_launcher.py",
}
hidden = collect_submodules("chia", filter=lambda name: not name.startswith("chia._tests"))
hidden += collect_submodules("keyring.backends")
hidden += ["jaraco.functools", "jaraco.context", "jaraco.classes"]
data = []
for item in (source / "chia").rglob("*"):
    if item.is_file() and "_tests" not in item.parts and "__pycache__" not in item.parts:
        if item.suffix not in (".py", ".pyc"):
            data.append((str(item), str(item.parent.relative_to(source))))
for item in (source / "mozilla-ca").rglob("*"):
    if item.is_file() and not any(part.startswith(".git") for part in item.parts):
        data.append((str(item), str(Path("mozilla-ca") / item.parent.relative_to(source / "mozilla-ca"))))
for dist in importlib.metadata.distributions():
    path = Path(dist._path)
    if path.is_dir() and path.name.endswith(".dist-info"):
        data.append((str(path), path.name))

import chiavdf

native = [
    (str(path), ".")
    for name in ("vdf_client", "vdf_bench")
    if (path := Path(chiavdf.__file__).parent / name).is_file()
]
analysis = Analysis(
    [str(path) for path in entries.values()],
    pathex=[str(source)],
    binaries=native, datas=data, hiddenimports=hidden,
    hookspath=[], runtime_hooks=[],
    excludes=["chia._tests", "pytest", "tkinter", "matplotlib", "numpy", "pandas"],
    noarchive=False,
)
pyz = PYZ(analysis.pure)
entry_stems = {entry.stem for entry in entries.values()}
runtime_hooks = [item for item in analysis.scripts if item[0] not in entry_stems]
executables = []
for name, entry in entries.items():
    matching = [item for item in analysis.scripts if item[0] == entry.stem]
    if len(matching) != 1:
        raise RuntimeError("Cannot select entry point: " + name)
    executables.append(EXE(
        pyz, runtime_hooks + matching, [], exclude_binaries=True,
        name=name, debug=False, bootloader_ignore_signals=False,
        strip=False, upx=False, console=True, contents_directory="_internal",
    ))
collection = COLLECT(*executables, analysis.binaries, analysis.datas, strip=False, upx=False, name="daemon")
