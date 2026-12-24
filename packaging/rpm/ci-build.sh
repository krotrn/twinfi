#!/usr/bin/env bash
# Build the Fedora package from git HEAD into packaging/rpm/out/.
# Used by .github/workflows/packages.yml; also runs in a fedora container.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
root=$(git -C "$here" rev-parse --show-toplevel)
out="$here/out"

version=$(sed -n 's/^Version: *//p' "$here/twinfi.spec")
if [[ ${GITHUB_REF_NAME:-} == v* && $GITHUB_REF_NAME != "v$version" ]]; then
    echo "Tag $GITHUB_REF_NAME does not match twinfi.spec $version (run scripts/bump_version.py)" >&2
    exit 1
fi

rm -rf "$out"
mkdir -p "$out"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
git -C "$root" archive --prefix="twinfi-$version/" -o "$work/twinfi-$version.tar.gz" HEAD
rpmbuild -bb --define "_topdir $work" --define "_sourcedir $work" "$here/twinfi.spec"
cp "$work"/RPMS/noarch/*.rpm "$out/"
ls -1 "$out"
