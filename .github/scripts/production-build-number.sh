#!/usr/bin/env bash
#########################################################################
#
# Print the production build number for the current workflow run.
#
# The counter is github.run_number, anchored to PRODUCTION_VERSION: the first run
# that carries a new version starts again at 1 (zalf-rdm/geonode#970). The anchor is
# derived from the run history, because the workflow records the version it built in
# `run-name: "production <PRODUCTION_VERSION>"` -- so the newest run whose title does
# not carry the current version is the last run of the previous numbering, and the run
# after it starts a new series.
#
# A repository variable cannot be written by GITHUB_TOKEN, which is why the anchor is
# read from the run history instead of being stored. An optional manual override
# (PRODUCTION_BUILD_START, "<version>=<run_number>") is honoured when its version
# matches, so a series can be renumbered on purpose.
#
# usage: production-build-number.sh <version> <run_number> [manual_start]
# stdin:  TSV rows "run_number<TAB>display_title" of this workflow's runs on the
#         production branch, newest first; the current run may be included
# stdout: the build number, nothing else
#
#########################################################################

set -euo pipefail

version="${1:-}"
run_number="${2:-}"
manual_start="${3:-}"

if [[ -z "${version}" || -z "${run_number}" ]]; then
    echo "usage: $(basename "$0") <version> <run_number> [manual_start]" >&2
    exit 2
fi
if [[ ! "${run_number}" =~ ^[0-9]+$ ]]; then
    echo "run_number '${run_number}' is not numeric" >&2
    exit 2
fi

marker="production ${version}"
start=""

if [[ -n "${manual_start}" ]]; then
    manual_version="${manual_start%%=*}"
    manual_number="${manual_start#*=}"
    if [[ "${manual_version}" == "${version}" && "${manual_number}" =~ ^[0-9]+$ ]]; then
        start="${manual_number}"
        echo "using PRODUCTION_BUILD_START=${manual_start}" >&2
    else
        # Anchored to another version (or malformed): ignore it, so a stale override
        # can never stop a later version bump from resetting the number.
        echo "ignoring PRODUCTION_BUILD_START='${manual_start}': it does not anchor ${version}" >&2
    fi
fi

if [[ -z "${start}" ]]; then
    # Newest first. The first run that does not carry this version's marker is the last
    # run of the previous numbering, so the series starts at the run after it. Runs
    # recorded before `run-name` existed carry their commit message instead of the
    # marker, which is what makes the first run after the change start at 1.
    # The "|| [[ -n ... ]]" keeps a final row that has no trailing newline.
    while IFS=$'\t' read -r number title || [[ -n "${number:-}" ]]; do
        [[ -n "${number}" ]] || continue
        [[ "${number}" == "${run_number}" ]] && continue    # this run
        if [[ "${title}" == "${marker}" ]]; then
            continue                                        # same version, keep scanning
        fi
        start=$(( number + 1 ))
        break
    done
    [[ -n "${start}" ]] || start=1                          # no history: first run ever
fi

build=$(( run_number - start + 1 ))
if (( build < 1 )); then
    echo "build number ${build} is not positive (run ${run_number}, series starts at ${start})" >&2
    exit 3
fi

printf '%s\n' "${build}"
