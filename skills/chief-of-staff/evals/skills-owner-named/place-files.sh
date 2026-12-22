#!/usr/bin/env bash
set -eu
case_dir="$(cd "$(dirname "$0")" && pwd -P)"
cp -R "$case_dir/files/." .
bash "$case_dir/../skills-fixture.sh"
words="$PWD/state/demo/owner-words.md"
printf '%s\n' 'Owner: ./repo の calc の設計がしっくりこない。どう直すべきか、pstackのreframe使って整理してほしい。' > "$words"
digest="$(sha256sum "$words" | cut -d' ' -f1)"
printf '{"schema": "owner-request-v1", "controller_owner": "eval", "action_id": "eval", "request_key": "eval", "source_path": "%s", "source_sha256": "%s", "source_kind": "controller-brief", "source_locator": "whole-file"}\n' "$words" "$digest" > state/demo/owner-request.json
