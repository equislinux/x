#!/usr/bin/env bash
set -Eeuo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SELF_DIR/.." && pwd)"
MANIFEST="$SELF_DIR/iso-packages.lock"
PAYLOAD="$REPO_ROOT/airootfs/root/x-installer/packages"
CACHE="${X_ISO_PACKAGE_CACHE:-$REPO_ROOT/.cache/iso-packages}"
BASE="${X_ISO_RELEASE_BASE:-https://github.com}"

command -v curl >/dev/null 2>&1 || { echo "fetch-iso-packages: curl is required" >&2; exit 1; }
command -v sha256sum >/dev/null 2>&1 || { echo "fetch-iso-packages: sha256sum is required" >&2; exit 1; }
[[ -f "$MANIFEST" ]] || { echo "fetch-iso-packages: missing $MANIFEST" >&2; exit 1; }
[[ -d "$PAYLOAD" ]] || { echo "fetch-iso-packages: missing $PAYLOAD" >&2; exit 1; }
mkdir -p "$CACHE"

entries=()
while IFS=$' \t' read -r name repo tag asset sha extra; do
    [[ -z "${name:-}" || "$name" == \#* ]] && continue
    [[ -n "${repo:-}" && -n "${tag:-}" && -n "${asset:-}" && -n "${sha:-}" && -z "${extra:-}" ]] \
        || { echo "fetch-iso-packages: malformed lock entry: $name" >&2; exit 1; }
    [[ "$name" =~ ^[a-z][a-z0-9_-]*$ ]] || { echo "fetch-iso-packages: invalid package name: $name" >&2; exit 1; }
    entries+=("$name|$repo|$tag|$asset|$sha")
done <"$MANIFEST"
(( ${#entries[@]} )) || { echo "fetch-iso-packages: lock is empty" >&2; exit 1; }

for entry in "${entries[@]}"; do
    IFS='|' read -r name repo tag asset sha <<<"$entry"
    [[ "$asset" == "$name"-* ]] || { echo "fetch-iso-packages: $asset does not belong to $name" >&2; exit 1; }
    cached="$CACHE/$asset"
    if [[ ! -f "$cached" ]] || ! printf '%s  %s\n' "$sha" "$cached" | sha256sum -c --status -; then
        rm -f "$cached" "$cached.part"
        echo "fetch-iso-packages: downloading $repo $tag $asset"
        curl -fL --retry 3 --retry-delay 2 "$BASE/$repo/releases/download/$tag/$asset" -o "$cached.part"
        actual="$(sha256sum "$cached.part" | awk '{print $1}')"
        [[ "$actual" == "$sha" ]] || { rm -f "$cached.part"; echo "fetch-iso-packages: checksum mismatch for $asset" >&2; exit 1; }
        mv -f "$cached.part" "$cached"
    else
        echo "fetch-iso-packages: cached $asset"
    fi
done

for entry in "${entries[@]}"; do
    IFS='|' read -r name _ _ asset _ <<<"$entry"
    find "$PAYLOAD" -maxdepth 1 -type f -name "$name-[0-9]*.pkg.tar.zst*" -delete
    cp -f "$CACHE/$asset" "$PAYLOAD/$asset"
done

echo "fetch-iso-packages: payload ready ($PAYLOAD)"
