# Shared by build_testflight.sh and build_ios_sideload.sh (source it, don't run it).
#
# Archives and exports the iOS + watchOS app on the Mac with automatic signing.
# Xcode uses the App Store Connect API key to create and renew certificates and
# provisioning profiles itself, so nothing needs renewing by hand each year.
# The API key needs the Admin role for Xcode to create distribution certificates.
#
# Signing keys live in the Mac's login keychain, which is locked over ssh, and an
# unlock only lasts for the ssh session that did it. So the unlock, archive and
# export all run in one session. The login password is read from
# scripts/keys/mac_login_password (gitignored) and sent on ssh's stdin, so it
# never appears on a command line.

MAC_HOST="${MAC_HOST:-mac2}"
TEAM_ID="76AR6DVKBC"
API_KEY_ID="87N266B8J3"
API_KEY_ISSUER="05c0921d-a6cd-4fa6-8e45-a57d22250f7a"
API_KEY_PATH="~/.appstoreconnect/private_keys/AuthKey_$API_KEY_ID.p8"

# ios_archive_export REMOTE_DIR CONDITION METHOD GIT_HASH
#   REMOTE_DIR: XcodeGen project dir on the Mac (may start with ~)
#   CONDITION:  extra Swift compilation condition (APPSTORE or SIDELOAD)
#   METHOD:     export method (app-store-connect or ad-hoc)
# Leaves build/WindsurferTracker.xcarchive and build/export/*.ipa in REMOTE_DIR.
ios_archive_export() {
    local remote_dir="$1" condition="$2" method="$3" git_hash="$4"
    local pw_file
    pw_file="$(dirname "${BASH_SOURCE[0]}")/keys/mac_login_password"
    if [ ! -s "$pw_file" ]; then
        echo "ERROR: $pw_file not found"
        echo "Put the $MAC_HOST login password in it (one line), then chmod 600 it."
        return 1
    fi
    local auth="-allowProvisioningUpdates -authenticationKeyPath $API_KEY_PATH -authenticationKeyID $API_KEY_ID -authenticationKeyIssuerID $API_KEY_ISSUER"

    # System PATH: the export runs Apple's rsync, which breaks if it finds
    # Homebrew's rsync on PATH for its receiving side.
    ssh "$MAC_HOST" "set -e
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
read -r PW
security unlock-keychain -p \"\$PW\" ~/Library/Keychains/login.keychain-db
unset PW
cd $remote_dir
/opt/homebrew/bin/xcodegen generate
rm -rf build/WindsurferTracker.xcarchive build/export
cat > build-ExportOptions.plist <<'PLISTEOF'
<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">
<plist version=\"1.0\">
<dict>
    <key>method</key>
    <string>$method</string>
    <key>destination</key>
    <string>export</string>
    <key>signingStyle</key>
    <string>automatic</string>
    <key>teamID</key>
    <string>$TEAM_ID</string>
</dict>
</plist>
PLISTEOF
echo '=== Archiving iOS + watchOS app ($condition) ==='
xcodebuild archive $auth \
    -project WindsurferTracker.xcodeproj \
    -scheme WindsurferTracker \
    -configuration Release \
    -destination 'generic/platform=iOS' \
    -archivePath build/WindsurferTracker.xcarchive \
    DEVELOPMENT_TEAM=$TEAM_ID \
    GIT_HASH=$git_hash \
    SWIFT_ACTIVE_COMPILATION_CONDITIONS='\$(inherited) $condition'
if [ ! -d 'build/WindsurferTracker.xcarchive/Products/Applications/Windsurfer Tracker.app/Watch' ]; then
    echo 'ERROR: watch app missing from archive'
    exit 1
fi
echo '=== Exporting IPA ($method) ==='
xcodebuild -exportArchive $auth \
    -archivePath build/WindsurferTracker.xcarchive \
    -exportOptionsPlist build-ExportOptions.plist \
    -exportPath build/export
ls build/export/*.ipa" < "$pw_file"
}
