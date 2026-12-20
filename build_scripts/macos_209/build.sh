#!/usr/bin/env bash
set -euo pipefail

phase="$1"
arch="$2"
source_dir="$PWD"
scripts="$source_dir/build_scripts/macos_209"
scratch="$RUNNER_TEMP/gold-macos"
release="$RUNNER_TEMP/gold-macos-release"
backend="$scratch/dist/daemon"
mkdir -p "$scratch" "$release"

case "$arch" in
    arm64) machine=arm64 ;;
    x64) machine=x86_64 ;;
    *) exit 2 ;;
esac
test "$(uname -m)" = "$machine"

case "$phase" in
dependencies)
    python -m pip install pip==24.3.1 setuptools==69.5.1 wheel==0.45.1 \
        maturin==1.7.8 pyinstaller==6.7.0 pyinstaller-hooks-contrib==2024.6
    rustup toolchain install 1.85.1 --profile minimal
    if ! compgen -G "$scratch/wheels/gold_rs-0.9.0-*.whl" >/dev/null; then
        git init "$scratch/gold_rs"
        git -C "$scratch/gold_rs" fetch --depth 1 https://github.com/glcoin-network/gold_rs.git e771838ee4cf255d622c1dac0f372ec541aeaa2b
        git -C "$scratch/gold_rs" checkout --detach FETCH_HEAD
        if [[ "$arch" == x64 ]]; then
            # Upstream BLST fix: make runtime-switch assembly labels private on Mach-O.
            cargo fetch --locked --manifest-path "$scratch/gold_rs/wheel/Cargo.toml"
            blst="$(find "${CARGO_HOME:-$HOME/.cargo}/git/checkouts" -type d -name 0d46eef -print -quit)"
            test "$(git -C "$blst" rev-parse HEAD)" = 0d46eefa45fc1e57aceb42bba0e84eab3a7a9725
            curl --fail --location --retry 3 https://github.com/supranational/blst/commit/77c724441dfcf4e9ca3cb61db1aa103167835b6f.patch \
                -o "$scratch/blst-macos.patch"
            git -C "$blst" apply "$scratch/blst-macos.patch"
            for generator in "$blst"/src/asm/*-x86_64.pl; do
                perl "$generator" macosx > "$blst/build/mach-o/$(basename "$generator" .pl).s"
            done
        fi
        maturin build --release --locked --manifest-path "$scratch/gold_rs/wheel/Cargo.toml" \
            --interpreter "$(command -v python)" --out "$scratch/wheels"
    fi
    python -m pip install --no-deps "$scratch"/wheels/*.whl
    python -m pip install -c "$scripts/constraints.txt" .
    python -m pip check
    python -c 'import gold_rs, chia_rs, chiapos, chiavdf; from importlib.metadata import version; assert version("gold-blockchain") == "2.0.9"'
    ;;
freeze)
    GOLD_SOURCE="$source_dir" python -m PyInstaller --clean --noconfirm \
        --distpath "$scratch/dist" --workpath "$scratch/pyinstaller" "$scripts/backend.spec"
    test "$("$backend/gold" version)" = 2.0.9
    ;;
package)
    curl --fail --location --retry 3 \
        https://github.com/glcoin-network/gold_blockchain/releases/download/v2.0.9/gold-blockchain_2.0.9_amd64.deb \
        -o "$scratch/frontend.deb"
    printf '%s  %s\n' e003be02f1fc0822a01aa043c740c92a4ea48e6cac5e91e61feaa80fd28952ac "$scratch/frontend.deb" | shasum -a 256 -c -
    member="$(ar -t "$scratch/frontend.deb" | grep '^data\.tar')"
    ar -p "$scratch/frontend.deb" "$member" > "$scratch/$member"
    tar -xOf "$scratch/$member" ./opt/gold-gui/resources/app.asar > "$scratch/app.asar"
    printf '%s  %s\n' f09e0fa9d19798cb4829a27e15ebfcc3d181a6077060d718bb2026324f461962 "$scratch/app.asar" | shasum -a 256 -c -
    electron=electron-v30.0.9-darwin-"$arch".zip
    curl --fail --location --retry 3 "https://github.com/electron/electron/releases/download/v30.0.9/$electron" -o "$scratch/$electron"
    curl --fail --location --retry 3 https://github.com/electron/electron/releases/download/v30.0.9/SHASUMS256.txt -o "$scratch/SHASUMS256.txt"
    (cd "$scratch" && python -c '
import hashlib, pathlib, sys
filename = sys.argv[1]
checksums = dict((name.lstrip("*"), checksum) for checksum, name in
                 (line.split(maxsplit=1) for line in pathlib.Path("SHASUMS256.txt").read_text().splitlines() if line.strip()))
with open(filename, "rb") as stream:
    actual = hashlib.file_digest(stream, "sha256").hexdigest()
assert actual == checksums[filename], filename
print(filename, "SHA256 OK")
' "$electron")
    mkdir -p "$scratch/frontend" "$scratch/dmg"
    printf '%s\n' '{"name":"gold-blockchain","version":"2.0.9","main":"build/electron/main.js"}' > "$scratch/frontend/package.json"
    npm exec --yes --package=@electron/packager@18.3.6 -- electron-packager \
        "$scratch/frontend" Gold --platform=darwin --arch="$arch" --electron-version=30.0.9 \
        --electron-zip-dir="$scratch" --prebuilt-asar="$scratch/app.asar" \
        --icon="$source_dir/chia-blockchain-gui/packages/gui/src/assets/img/gold.icns" \
        --app-bundle-id=net.glcoin.blockchain --app-version=2.0.9 --build-version=2.0.9 \
        --out="$scratch/packager" --overwrite
    mv "$scratch/packager/Gold-darwin-$arch/Gold.app" "$scratch/dmg/Gold.app"
    app="$scratch/dmg/Gold.app"
    ditto "$backend" "$app/Contents/Resources/app.asar.unpacked/daemon"
    xattr -cr "$app"
    codesign --force --deep --sign - --timestamp=none "$app"
    codesign --verify --deep --strict "$app"
    test "$("$app/Contents/Resources/app.asar.unpacked/daemon/gold" version)" = 2.0.9
    ln -s /Applications "$scratch/dmg/Applications"
    hdiutil create -fs HFS+ -srcfolder "$scratch/dmg" -volname "Gold Blockchain 2.0.9" \
        -format UDZO "$release/gold-blockchain-2.0.9-$arch.dmg"

    stage="$scratch/pkg"
    mkdir -p "$stage/usr/local/bin" "$stage/usr/local/lib/gold-blockchain" "$stage/usr/local/share/doc/gold-blockchain-cli"
    ditto "$backend" "$stage/usr/local/lib/gold-blockchain/daemon"
    install -m 644 LICENSE "$stage/usr/local/share/doc/gold-blockchain-cli/LICENSE"
    printf '%s\n' '#!/bin/sh' 'exec /usr/local/lib/gold-blockchain/daemon/gold "$@"' > "$stage/usr/local/bin/gold"
    chmod 755 "$stage/usr/local/bin/gold"
    pkgbuild --root "$stage" --identifier net.glcoin.blockchain.cli --version 2.0.9 \
        --install-location / --ownership recommended "$release/gold-blockchain-cli-2.0.9-$arch.pkg"
    ;;
*) exit 2 ;;
esac
