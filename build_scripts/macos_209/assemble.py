import plistlib
import shutil
import sys
from pathlib import Path


def rebrand(bundle: Path, name: str, main: bool = False) -> None:
    info = bundle / "Contents/Info.plist"
    with info.open("rb") as stream:
        data = plistlib.load(stream)
    old_executable = data["CFBundleExecutable"]
    (bundle / "Contents/MacOS" / old_executable).rename(bundle / "Contents/MacOS" / name)
    data["CFBundleExecutable"] = name
    data["CFBundleName"] = "Gold Blockchain" if main else name
    data["CFBundleDisplayName"] = data["CFBundleName"]
    data["CFBundleIdentifier"] = data["CFBundleIdentifier"].replace("com.github.Electron", "net.glcoin.blockchain")
    if main:
        data.update(
            CFBundleIdentifier="net.glcoin.blockchain",
            CFBundleShortVersionString="2.0.9",
            CFBundleVersion="2.0.9",
            CFBundleIconFile="Gold.icns",
            CFBundleURLTypes=[
                {"CFBundleURLName": "Gold Blockchain", "CFBundleURLSchemes": ["gold", "gl"]}
            ],
        )
    with info.open("wb") as stream:
        plistlib.dump(data, stream)


source, app, asar, icon = map(Path, sys.argv[1:])
shutil.move(source, app)
rebrand(app, "Gold", main=True)
for helper in (app / "Contents/Frameworks").glob("Electron Helper*.app"):
    name = helper.stem.replace("Electron", "Gold", 1)
    rebrand(helper, name)
    helper.rename(helper.with_name(name + ".app"))
resources = app / "Contents/Resources"
shutil.copy2(asar, resources / "app.asar")
shutil.copy2(icon, resources / "Gold.icns")
