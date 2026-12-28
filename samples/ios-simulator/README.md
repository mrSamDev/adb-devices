# ios-simulator sample app

Two-screen SwiftUI app used as the device-farm test fixture for iOS simulators.
Bundle ID `dev.devicefarm.sample`, iOS 17 or newer.

Screens and accessibility identifiers:

- Login: `login_title`, `username_input`, `login_button`
- Profile: `profile_title`, `logout_button`

Deep links are `dfsample://route/{name}` where `name` is `login` or `profile`.

## Build

```bash
./build.sh   # writes build/SampleApp.app; needs Xcode
```

## Run it through the farm

1. Install [AXe](https://github.com/cameroncooke/AXe) and boot one simulator.
2. Copy this directory, after building, into the farm's `build.worktree_root`.
3. Point `repo_config` in the farm file (see `docs/farm.example.toml`) at `devicefarm.yaml`
   here, and give the farm its own `data_dir`.
4. Call `app.build` with that copy as `worktree` and `build/SampleApp.app` as `project_file`.
