#!/bin/bash
# Xcode Cloud post-clone script
# Runs after Xcode Cloud clones the repo, before building.
#
# This script:
# 1. Installs XcodeGen (project uses XcodeGen instead of a checked-in .xcodeproj)
# 2. Sets GIT_HASH build setting from the current commit
# 3. Generates the Xcode project

set -e

PROJECT_DIR="$CI_PRIMARY_REPOSITORY_PATH/swift/WindsurferTracker"
cd "$PROJECT_DIR"

echo "=== Installing XcodeGen ==="
brew install xcodegen

echo "=== Setting GIT_HASH ==="
GIT_HASH=$(git -C "$CI_PRIMARY_REPOSITORY_PATH" rev-parse --short HEAD)
echo "GIT_HASH: $GIT_HASH"
sed -i '' "s/GIT_HASH: \"\"/GIT_HASH: \"$GIT_HASH\"/" project.yml

echo "=== Generating Xcode project ==="
xcodegen generate

echo "=== Done ==="
