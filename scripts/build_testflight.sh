#!/bin/bash
# Build iOS + watchOS app and upload to TestFlight
# Builds on mac2 with automatic signing (see ios_signed_build.sh)

set -e

MAC_HOST="mac2"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOCAL_SWIFT_DIR="$SCRIPT_DIR/../swift"
REMOTE_PROJECT_DIR="~/project/windsurfer-tracker/swift"

source "$SCRIPT_DIR/ios_signed_build.sh"

echo "=== Syncing Swift code to $MAC_HOST ==="
rsync -av --delete \
    --exclude='.git' \
    --exclude='build' \
    --exclude='*.xcodeproj' \
    --exclude='DerivedData' \
    "$LOCAL_SWIFT_DIR/" "$MAC_HOST:$REMOTE_PROJECT_DIR/"

GIT_HASH=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")
ios_archive_export "$REMOTE_PROJECT_DIR/WindsurferTracker" APPSTORE app-store-connect "$GIT_HASH"

echo "=== Uploading to TestFlight ==="
# Workaround for macOS 26.2: altool's NSURLSession times out fetching
# Defaults.properties from Apple's servers. Setting ITunesTransporterDefaultsURL
# to a non-existent file:// URL makes it fail fast instead of hanging, and
# altool continues uploading successfully despite the errors.
ssh "$MAC_HOST" "defaults write com.apple.itunes.altool ITunesTransporterDefaultsURL 'file:///dev/null/Defaults.properties' && \
    xcrun altool --upload-app \
    -f $REMOTE_PROJECT_DIR/WindsurferTracker/build/export/Windsurfer\ Tracker.ipa \
    -t ios \
    --apiKey $API_KEY_ID \
    --apiIssuer $API_KEY_ISSUER"

echo ""
echo "=== Done! ==="
echo "Check App Store Connect for the new build"
echo "TestFlight testers will be notified automatically"
