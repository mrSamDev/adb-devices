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

Needs a JDK 17 and an Android SDK (`ANDROID_HOME`) with platform 34 and build-tools.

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
