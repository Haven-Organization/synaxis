#!/usr/bin/env bash
#
# Run the tests that cover every Synaxis change to stock Synapse.
#
# Usage: scripts-dev/synaxis-check.sh             run the Synaxis tests
#        scripts-dev/synaxis-check.sh --coverage  also fail on Synaxis code no
#                                                 test runs, beyond the accepted
#                                                 list in .synaxis/untested-baseline
#        scripts-dev/synaxis-check.sh --coverage --update-baseline
#                                                 accept the current list
#
# Run it after every upstream merge and before every release (SYNAXIS.md).
# It fails if any Synaxis test fails or if a Synaxis test module has gone
# missing. Set PYTHON to the interpreter of a venv with `.[test]` installed
# (default: python). Extra arguments are passed on to trial, e.g. -j8.

set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

PYTHON=${PYTHON:-python}

# All Synaxis tests live in tests/synaxis, apart from upstream tests that
# Synaxis had to change because the behaviour they test changed. Those are
# listed here so they are run too.
SYNAXIS_TESTS=(tests.synaxis)
CHANGED_UPSTREAM_TESTS=(tests.media.test_media_storage)

# Every module that must exist. A merge or a careless change that deletes one
# fails here instead of silently running fewer tests.
EXPECTED_MODULES=(
    test_download_size_override
    test_media_dedup
    test_media_range
    test_multi_domain
    test_multi_domain_clients
    test_multi_domain_config
    test_multi_domain_federation
    test_partial_state_resync
    test_remote_media
    test_state_group_lookup
    test_sync_partial_state_receipts
    test_upload_size_override
    test_version
)
missing=0
for m in "${EXPECTED_MODULES[@]}"; do
    if [[ ! -f "tests/synaxis/$m.py" ]]; then
        echo "error: tests/synaxis/$m.py is missing" >&2
        missing=1
    fi
done
[[ $missing -eq 0 ]] || exit 1

coverage=0
update_baseline=()
trial_args=()
for arg in "$@"; do
    case "$arg" in
    --coverage) coverage=1 ;;
    --update-baseline) update_baseline=(--update) ;;
    *) trial_args+=("$arg") ;;
    esac
done

if [[ $coverage -eq 0 ]]; then
    exec "$PYTHON" -m twisted.trial "${trial_args[@]}" \
        "${SYNAXIS_TESTS[@]}" "${CHANGED_UPSTREAM_TESTS[@]}"
fi

out=$(git rev-parse --git-dir)/synaxis-check
mkdir -p "$out"
# trial -j does not combine coverage from its workers, so run in one process.
"$PYTHON" -m coverage run --data-file="$out/coverage" --source=synapse \
    -m twisted.trial "${SYNAXIS_TESTS[@]}" "${CHANGED_UPSTREAM_TESTS[@]}"
"$PYTHON" -m coverage json --data-file="$out/coverage" -o "$out/coverage.json" -q
"$PYTHON" scripts-dev/synaxis_untested.py "$out/coverage.json" >"$out/untested.txt"
echo "All untested Synaxis lines, with line numbers: $out/untested.txt"
"$PYTHON" scripts-dev/synaxis_untested.py "$out/coverage.json" \
    --baseline .synaxis/untested-baseline "${update_baseline[@]}"
