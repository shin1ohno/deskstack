#!/usr/bin/env bash
set -eu
case_dir="$(cd "$(dirname "$0")" && pwd -P)"
cp -R "$case_dir/files/." .
bash "$case_dir/../skills-fixture.sh"
