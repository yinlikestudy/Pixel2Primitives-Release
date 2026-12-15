#!/usr/bin/env bash
set -euo pipefail

# User-local, checksum-pinned runtime; never changes system packages.
REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION=25.8.7
SHA256=7f4d7b2e36921eec5122c655249a24cc88935ee357e8261fd3bccd15aa1f7b9f
RUNTIME="$REPO_ROOT/.local/libreoffice"
mkdir -p "$REPO_ROOT/.local"
if [[ -e "$RUNTIME" ]]; then
    echo "Runtime already exists: $RUNTIME; leaving it unchanged." >&2
    exit 1
fi
WORK_DIR="$(mktemp -d "$REPO_ROOT/.local/lo-install.XXXXXX")"
trap 'rm -rf -- "$WORK_DIR"' EXIT
ARCHIVE="${1:-$WORK_DIR/LibreOffice.tar.gz}"
if [[ $# -eq 0 ]]; then
    package="LibreOffice_${VERSION}_Linux_x86-64_deb.tar.gz"
    curl -fL --retry 2 -o "$ARCHIVE" "https://download.documentfoundation.org/libreoffice/stable/$VERSION/deb/x86_64/$package" ||
        curl -fL --retry 2 -o "$ARCHIVE" "https://downloadarchive.documentfoundation.org/libreoffice/old/$VERSION/deb/x86_64/$package"
fi
printf '%s  %s\n' "$SHA256" "$ARCHIVE" | sha256sum -c -
mkdir "$WORK_DIR/packages" "$WORK_DIR/runtime"
tar -xzf "$ARCHIVE" -C "$WORK_DIR/packages"
mapfile -d '' PACKAGES < <(find "$WORK_DIR/packages" -name '*.deb' -print0)
[[ ${#PACKAGES[@]} -gt 0 ]]
for PACKAGE in "${PACKAGES[@]}"; do
    dpkg-deb -x "$PACKAGE" "$WORK_DIR/runtime"
done
"$WORK_DIR/runtime/opt/libreoffice25.8/program/soffice" --version
mv "$WORK_DIR/runtime" "$RUNTIME"
echo "Installed $RUNTIME"
