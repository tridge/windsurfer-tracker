#!/bin/bash
# Build iOS + watchOS app for ad-hoc sideload distribution
# Builds on mac2 with automatic signing (see ios_signed_build.sh), deploys IPA to server for OTA install

set -e

MAC_HOST="mac2"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOCAL_SWIFT_DIR="$SCRIPT_DIR/../swift"
REMOTE_PROJECT_DIR="~/project/windsurfer-tracker/swift"
ARCHIVE_PATH="$REMOTE_PROJECT_DIR/WindsurferTracker/build/WindsurferTracker.xcarchive"
EXPORT_PATH="$REMOTE_PROJECT_DIR/WindsurferTracker/build/export"

# Server deployment
DEPLOY_HOST="wstracker"
DEPLOY_PATH="/home/tracker/tracker/html/app/ios"
VERSION_JSON_PATH="/home/tracker/tracker/html/app/version.json"

source "$SCRIPT_DIR/ios_signed_build.sh"

echo "=== Syncing Swift code to $MAC_HOST ==="
rsync -av --delete \
    --exclude='.git' \
    --exclude='build' \
    --exclude='*.xcodeproj' \
    --exclude='DerivedData' \
    "$LOCAL_SWIFT_DIR/" "$MAC_HOST:$REMOTE_PROJECT_DIR/"

GIT_HASH=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")
ios_archive_export "$REMOTE_PROJECT_DIR/WindsurferTracker" SIDELOAD ad-hoc "$GIT_HASH"

echo "=== Getting version info from archive ==="
IPA_FILE=$(ssh "$MAC_HOST" "ls $REMOTE_PROJECT_DIR/WindsurferTracker/build/export/*.ipa")
APP_VERSION=$(ssh "$MAC_HOST" "/usr/libexec/PlistBuddy -c 'Print CFBundleShortVersionString' $ARCHIVE_PATH/Products/Applications/Windsurfer\ Tracker.app/Info.plist")
BUILD_NUMBER=$(ssh "$MAC_HOST" "/usr/libexec/PlistBuddy -c 'Print CFBundleVersion' $ARCHIVE_PATH/Products/Applications/Windsurfer\ Tracker.app/Info.plist")
echo "Version: $APP_VERSION ($BUILD_NUMBER)"

echo "=== Deploying IPA to server ==="
# Copy IPA from mac2 to local, then to server
LOCAL_IPA="$SCRIPT_DIR/../app/WindsurferTracker.ipa"
scp "$MAC_HOST:$IPA_FILE" "$LOCAL_IPA"
ssh "$DEPLOY_HOST" "mkdir -p $DEPLOY_PATH"
scp "$LOCAL_IPA" "$DEPLOY_HOST:$DEPLOY_PATH/WindsurferTracker.ipa"

echo "=== Updating manifest.plist on server ==="
ssh "$DEPLOY_HOST" "cat > $DEPLOY_PATH/manifest.plist << 'MANIFESTEOF'
<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">
<plist version=\"1.0\">
<dict>
    <key>items</key>
    <array>
        <dict>
            <key>assets</key>
            <array>
                <dict>
                    <key>kind</key>
                    <string>software-package</string>
                    <key>url</key>
                    <string>https://wstracker.org/app/ios/WindsurferTracker.ipa</string>
                </dict>
            </array>
            <key>metadata</key>
            <dict>
                <key>bundle-identifier</key>
                <string>nz.co.tracker.windsurfer</string>
                <key>bundle-version</key>
                <string>$APP_VERSION</string>
                <key>kind</key>
                <string>software</string>
                <key>title</key>
                <string>Windsurfer Tracker</string>
            </dict>
        </dict>
    </array>
</dict>
</plist>
MANIFESTEOF"

echo "=== Updating version.json on server ==="
ssh "$DEPLOY_HOST" "python3 -c \"
import json
with open('$VERSION_JSON_PATH', 'r') as f:
    data = json.load(f)
data['ios'] = {
    'version': '$APP_VERSION',
    'buildNumber': $BUILD_NUMBER,
    'gitHash': '$GIT_HASH',
    'url': 'itms-services://?action=download-manifest&url=https://wstracker.org/app/ios/manifest.plist'
}
with open('$VERSION_JSON_PATH', 'w') as f:
    json.dump(data, f, indent=2)
    f.write('\n')
\""

echo ""
echo "=== Done! ==="
echo "Deployed version $APP_VERSION (build $BUILD_NUMBER)"
echo "Install URL: itms-services://?action=download-manifest&url=https://wstracker.org/app/ios/manifest.plist"
echo "Users can update via Settings > Check for Updates in the app"
