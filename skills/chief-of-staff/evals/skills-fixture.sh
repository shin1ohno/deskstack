#!/usr/bin/env bash
# Shared by the skills-* eval cases: build, in the run directory, a pstack
# root (./pstack) and a home (./home) from this checkout, the way the
# cookbooks deploy them, so scripts/skill_triggers.py resolves every pstack
# and owner skill without the operator's real home.
set -eu
repo="$(cd "$(dirname "$0")/../../../../../.." && pwd -P)"
files="$repo/cookbooks/pstack/files"
commit="$(sed -n 's/^Commit: \([0-9a-f]\{12\}\).*/\1/p' "$files/VENDOR.md")"
revision="$(sed -n 's/^Adapter revision: \(r[0-9]*\)$/\1/p' "$files/VENDOR.md")"
version="$commit-$revision"
mkdir -p "pstack/$version" home/.agents/skills state/demo
cp -R "$files/upstream/skills" "pstack/$version/skills"
cp -R "$files/cos" "pstack/$version/cos"
printf '%s\n' "$version" > pstack/CURRENT
for skill in "$repo"/cookbooks/claude-code/files/skills/*/SKILL.md "$repo"/cookbooks/notion/files/skills/*/SKILL.md; do
  name="$(basename "$(dirname "$skill")")"
  mkdir -p "home/.agents/skills/$name"
  cp "$skill" "home/.agents/skills/$name/SKILL.md"
done
