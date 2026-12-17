#!/usr/bin/env bash
set -euo pipefail
export ANDROID_HOME="/Volumes/Samsung/dev/android-sdk"
export ANDROID_SDK_ROOT="/Volumes/Samsung/dev/android-sdk"
export GRADLE_USER_HOME="/Volumes/Samsung/dev/gradle-home"
GRADLE_BIN="/Volumes/Samsung/dev/gradle/gradle-8.10.2/bin/gradle"

cd "$(dirname "$0")/../android"
"$GRADLE_BIN" assembleDebug "$@"
echo "APK built at: $(pwd)/app/build/outputs/apk/debug/app-debug.apk"
