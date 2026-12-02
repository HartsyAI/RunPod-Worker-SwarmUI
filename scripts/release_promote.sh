#!/usr/bin/env bash
# Checks and performs the promotion of one backend's release candidate. Run by the Release workflow.
#   release_promote.sh check   # every check, nothing is copied
#   release_promote.sh copy    # the same checks, then the copy
#
# Needs REPO (docker.io/<namespace>/<image>), BACKEND, GITHUB_REF_NAME (v<version>) and GITHUB_SHA in the
# environment, and skopeo logged in to the registry.
#
# The release tag is never replaced by a different image. A release tag that already points at this very
# candidate is fine (a re-run after the copy of the series tag failed), so the copy can be finished.
# The series tag (<major>.<minor>-<backend>) only moves forward: releasing 1.0.1 after 1.0.5 leaves it alone.
set -euo pipefail

mode="${1:?check or copy}"
case "$mode" in check|copy) ;; *) echo "Unknown mode '$mode'" >&2; exit 2 ;; esac

version="${GITHUB_REF_NAME#v}"
if ! [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "::error::A release tag is v and three numbers, like v1.0.0 (got '$GITHUB_REF_NAME')."
    exit 1
fi
candidate="$REPO:rc-$version-$BACKEND"
release="$REPO:$version-$BACKEND"
series="$REPO:${version%.*}-$BACKEND"
err="$(mktemp)"
trap 'rm -f "$err"' EXIT

inspect() { skopeo inspect --override-os linux --override-arch amd64 "docker://$1" 2> "$err"; }
# Only "there is no such tag" counts as absent. Any other failure (the registry is down, the login
# failed) is not proof that a tag is free, and going on could replace a release.
absent() { grep -qi "manifest unknown" "$err"; }

if ! info="$(inspect "$candidate")"; then
    if absent; then
        echo "::error::There is no candidate $candidate. Run the CI workflow from main with release version $version, and test its images first."
    else
        echo "::error::Could not read the candidate $candidate: $(cat "$err")"
    fi
    exit 1
fi
digest="$(jq -r .Digest <<< "$info")"
revision="$(jq -r '.Labels["org.opencontainers.image.revision"] // ""' <<< "$info")"
built_as="$(jq -r '.Labels["org.opencontainers.image.version"] // ""' <<< "$info")"
if [ "$revision" != "$GITHUB_SHA" ]; then
    echo "::error::$candidate was built from commit $revision, but $GITHUB_REF_NAME points at $GITHUB_SHA. Tag the commit the candidate was built from, or build a new candidate."
    exit 1
fi
if [ "$built_as" != "$version" ]; then
    echo "::error::$candidate says it is version '$built_as', not $version."
    exit 1
fi

if existing="$(inspect "$release")"; then
    if [ "$(jq -r .Digest <<< "$existing")" != "$digest" ]; then
        echo "::error::$release already exists and is not this candidate. A release is never replaced; release a new version instead."
        exit 1
    fi
    echo "$release is already this candidate; finishing the promotion."
elif ! absent; then
    echo "::error::Could not tell whether $release exists: $(cat "$err")"
    exit 1
fi

move_series=true
if existing="$(inspect "$series")"; then
    current="$(jq -r '.Labels["org.opencontainers.image.version"] // ""' <<< "$existing")"
    if [ -n "$current" ] && [ "$(printf '%s\n%s\n' "$current" "$version" | sort -V | tail -n1)" != "$version" ]; then
        echo "::notice::$series is at $current, newer than $version, so it is left alone."
        move_series=false
    fi
elif ! absent; then
    echo "::error::Could not tell whether $series exists: $(cat "$err")"
    exit 1
fi

if [ "$mode" = "check" ]; then
    echo "$BACKEND: $candidate ($digest) can be promoted to $release$([ "$move_series" = true ] && echo " and $series")."
    exit 0
fi

# By digest: the candidate tag could be moved by a new candidate build between the checks above and the copy.
skopeo copy --all "docker://$REPO@$digest" "docker://$release"
if [ "$move_series" = true ]; then
    skopeo copy --all "docker://$REPO@$digest" "docker://$series"
fi
{
    echo "### $BACKEND"
    echo "Promoted \`$candidate\` (\`$digest\`, commit \`$revision\`) to \`$release\`$([ "$move_series" = true ] && echo " and \`$series\`")."
} >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
