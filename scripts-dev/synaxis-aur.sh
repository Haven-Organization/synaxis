#!/bin/bash
# Assemble the AUR repository contents of one Synaxis package into a directory.
#
#   scripts-dev/synaxis-aur.sh <synaxis|synaxis-bin|synaxis-git> <directory> [pkgver]
#
# The directory gets the package's PKGBUILD, the shared support files from
# packaging/arch, LICENSE and a fresh .SRCINFO. Files there that the package
# does not use are removed (the .git directory of an AUR clone is kept), so it
# can be run inside a clone of ssh://aur@aur.archlinux.org/<package>.git.
# With pkgver, the PKGBUILD's pkgver= line is set to it (synaxis-git).
set -euo pipefail

pkg=${1:?package name}
out=${2:?output directory}
newver=${3:-}
root=$(cd "$(dirname "$0")/.." && pwd)

case "$pkg" in
  synaxis) dir=arch; support=1 ;;
  synaxis-git) dir=arch-git; support=1 ;;
  synaxis-bin) dir=arch-bin; support=0 ;;
  *) echo "unknown package: $pkg" >&2; exit 1 ;;
esac

files=(PKGBUILD LICENSE synapse.install)
if [ "$support" = 1 ]; then
  files+=(generic_worker.yaml.example synapse.service synapse.target
          synapse-worker@.service sysusers-synapse.conf tmpfiles-synapse.conf
          override-hardened.conf)
fi

mkdir -p "$out"
# An AUR package is flat: refuse a directory with subdirectories (other than
# .git), and only ever remove plain files at its top level.
if [ -n "$(find "$out" -mindepth 1 -maxdepth 1 -type d ! -name .git)" ]; then
  echo "$out has subdirectories; not an AUR package directory" >&2
  exit 1
fi
find "$out" -mindepth 1 -maxdepth 1 -type f -delete
cp "$root/packaging/$dir/PKGBUILD" "$out/"
cp "$root/packaging/arch/LICENSE-0BSD" "$out/LICENSE"
for f in "${files[@]:2}"; do
  cp "$root/packaging/arch/$f" "$out/"
done
if [ -n "$newver" ]; then
  sed -i "s/^pkgver=.*/pkgver=$newver/" "$out/PKGBUILD"
fi
(cd "$out" && makepkg --printsrcinfo > .SRCINFO)
