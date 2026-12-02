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

The disposable verifier explicitly sets `GRADLE_USER_HOME` to `$HOME/.gradle`
inside its private temporary root, overriding inherited paths. Wrapper
distributions, lock files and Gradle caches can be written there without
making the container root or host SDK writable. The directory is removed
with the verifier; no shared Gradle cache or dependency mirror is provisioned.
It also sets `ANDROID_USER_HOME` to `$HOME/.android` and appends
`-Duser.home=$HOME` to `JAVA_TOOL_OPTIONS` so Android tooling and child JVMs
(including Gradle daemons) default to the same writable private home.
Existing Java options are retained; explicit project JVM arguments can
still override defaults, but cannot make the read-only root writable.

The CI image smoke runs as `mcpuser` with a read-only root and bounded writable
tmpfs. It verifies Java, `adb`, Android 36's `android.jar`, Build Tools
`aapt2`, creation of representative wrapper lock and Android metrics files, the
actual JVM `user.home` property, and the read-only SDK mount flags. It does
not download Gradle or execute a project
build. A missing or incomplete host SDK fails this gate before release.
