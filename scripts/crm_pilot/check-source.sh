#!/usr/bin/env bash
# In the fresh private repository, before checkout. Check the caller separately
# because the final Factory merge SHA is only available after review.
set -euo pipefail
exec 2>/dev/null
[[ $# == 1 && $1 =~ ^[0-9a-f]{40}$ ]]
[[ $(git rev-parse 'FETCH_HEAD^{commit}') == "$1" ]]
# CRM #419 (deeae00) plus #414 (8d5eae4), merged without conflict.
approved=474dcb17d6d4c7165f47121b30de046022d3e017
caller=.github/workflows/crm-proof.yml
export GIT_INDEX_FILE="$PWD/.git/review-index"
git read-tree "$1"
[[ $(git ls-files -s -- "$caller") == "100644 "* ]]
# Accept only the reviewed caller template with one immutable workflow reference.
expected=8990f7afdd94d59296c90c65dc9e78844b9aebe614d3f6ac9c8698d6b11db643
normalized=$(git show "$1:$caller" | sed -E 's/(crm-pr-verification[.]yml@)[0-9a-f]{40}$/\1FACTORY_PIN/' | sha256sum)
[[ ${normalized%% *} == "$expected" ]]
git show "$1:$caller" | grep -Eq 'crm-pr-verification[.]yml@[0-9a-f]{40}$'
git update-index --force-remove -- "$caller"
[[ $(git write-tree) == "$approved" ]]
