# android-native sample app

Two-screen Kotlin app (plain Android views) used as the device-farm test fixture.
Package `dev.devicefarm.sample`; AGP 8.5.2, Kotlin 2.0.20, Gradle 8.9, compileSdk 34, JDK 17.

Screens and resource ids (all `dev.devicefarm.sample:id/...`):

- Login: `login_title`, `username_input`, `password_input`, `login_error`, `login_button`
- Profile: `profile_title`, `profile_display_name`, `profile_bio`, `logout_button`

## Build

```bash
./gradlew assembleDebug
# app/build/outputs/apk/debug/app-debug.apk
```

Needs an Android SDK (`ANDROID_HOME`) with platform 34 and build-tools 34. Gradle runs on
any JDK 17 or newer: `kotlin { jvmToolchain(17) }` makes Kotlin and Java emit the same JVM
target, and Gradle 8.9 auto-provisions a JDK 17 toolchain if the host has none.

## Install and run

```bash
adb -s "$SERIAL" install -r app/build/outputs/apk/debug/app-debug.apk
adb -s "$SERIAL" shell am start -n dev.devicefarm.sample/.LoginActivity
```

## Deep links

`dfsample://route/{name}` where `name` is `login` or `profile`:

```bash
adb -s "$SERIAL" shell am start -a android.intent.action.VIEW -d dfsample://route/login
adb -s "$SERIAL" shell am start -a android.intent.action.VIEW -d dfsample://route/profile
```

## Clip flag

The `clip_bio` boolean extra limits `profile_bio` to one line with an end ellipsis.
Without it the label wraps and shows its full text.

```bash
adb -s "$SERIAL" shell am start -a android.intent.action.VIEW -d dfsample://route/profile --ez clip_bio true
```
