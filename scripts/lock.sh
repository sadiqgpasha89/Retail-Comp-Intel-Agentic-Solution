#!/usr/bin/env bash
# Builds the dependency lock files from pyproject.toml.
#   scripts/lock.sh             keeps the pinned versions and adds or removes what pyproject.toml changed
#   scripts/lock.sh --upgrade   moves every pin to the newest allowed version
#   scripts/lock.sh --check     fails when a lock file does not match pyproject.toml
set -euo pipefail
cd "$(dirname "$0")/.."

UV="${UV:-python -m uv}"
mode="${1:-}"
case "$mode" in "" | --upgrade | --check) ;; *) echo "usage: scripts/lock.sh [--upgrade|--check]" >&2; exit 2 ;; esac

out=requirements
if [[ "$mode" == "--check" ]]; then
    out="$(mktemp -d)"
    cp requirements/*.lock "$out/"
fi

compile() {  # compile <name> [uv arguments]
    local name="$1"
    shift
    $UV pip compile pyproject.toml --universal --python-version 3.10 --generate-hashes --quiet \
        --custom-compile-command "scripts/lock.sh" --output-file "$out/$name.lock" "$@" >/dev/null
}

upgrade=()
[[ "$mode" == "--upgrade" ]] && upgrade=(--upgrade)

# All profiles are resolved together first, so that each one holds the same shared versions.
compile all --all-extras ${upgrade[@]+"${upgrade[@]}"}
compile runtime --constraint "$out/all.lock" ${upgrade[@]+"${upgrade[@]}"}
for profile in dev gcp ann; do
    compile "$profile" --extra "$profile" --constraint "$out/all.lock" ${upgrade[@]+"${upgrade[@]}"}
done

if [[ "$mode" == "--check" ]]; then
    # The header and the "via" comments name file paths, so only the pins and hashes are compared.
    status=0
    for name in all runtime dev gcp ann; do
        if ! diff <(grep -vE '^\s*#' "requirements/$name.lock") <(grep -vE '^\s*#' "$out/$name.lock"); then
            echo "requirements/$name.lock is out of date: run scripts/lock.sh" >&2
            status=1
        fi
    done
    rm -r "$out"
    exit "$status"
fi
