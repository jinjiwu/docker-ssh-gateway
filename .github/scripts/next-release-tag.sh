#!/usr/bin/env bash
set -euo pipefail

prefix=$(TZ=Asia/Shanghai date +'%Y.%-m')
tags=$(git tag --list "$prefix.*")
next_micro=0

while IFS= read -r tag; do
    micro=${tag#"$prefix."}
    if [[ $micro =~ ^(0|[1-9][0-9]*)$ ]] && (( micro >= next_micro )); then
        next_micro=$((micro + 1))
    fi
done <<< "$tags"

printf '%s.%s\n' "$prefix" "$next_micro"
