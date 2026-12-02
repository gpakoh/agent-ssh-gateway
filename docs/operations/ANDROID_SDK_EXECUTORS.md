# Android SDK in SSH Gateway executors

Android Gradle builds run in the SSH executor image, including isolated candidate
verification. The Android SDK itself stays on the Docker host and is mounted
read-only at `/opt/android-sdk`; it is not copied into the image or writable
from a build.

## Host configuration

Install and license the required SDK packages on the Docker daemon host. The
current Gateway build profile uses Android platform 36, Build Tools 36.0.0, and
Platform Tools. The default SDK root is `/opt/android-sdk`.

If the SDK is installed elsewhere, set `ANDROID_SDK_HOST_PATH` in
`docker/.env` to its absolute host path. Compose mounts the configured path
read-only in both `sshd` and `agent-sshd`. The one-shot candidate verifier
receives the same source path through `MCP_ANDROID_SDK_HOST_PATH`; its Docker
daemon mount is also read-only.

The executor image provides OpenJDK 17, `ANDROID_HOME`,
`ANDROID_SDK_ROOT`, and the Android Platform Tools path. Gradle can then run
normally from the project checkout, for example:

```bash
./gradlew :app-legacy:assembleDebug :app-modern:assembleDebug
```

The CI image smoke verifies Java, `adb`, Android 36's `android.jar`, Build
Tools `aapt2`, and that the SDK bind mount rejects writes. A missing or
incomplete host SDK fails this gate before release.
