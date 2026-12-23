# Gradle build image and network setup

The `android-native` provider runs `build-apk` in this image. Gradle wrappers execute
repository code, so the container is the sandbox. By default the container has **no
network** (`--network=none`) and a build that needs dependencies fails. To let it fetch
dependencies without giving repo code open internet access, an operator sets up an
egress allowlist once per host. The farm does not create any of this.

## Operator setup

1. Create an internal network (no route to the outside):

   ```bash
   docker network create --internal devicefarm-build
   ```

2. Run one egress-proxy container attached to both `devicefarm-build` and a normal
   bridge network, configured to allow CONNECT only to:
   `services.gradle.org`, `repo.maven.apache.org`, `dl.google.com`,
   `maven.google.com`, `plugins.gradle.org`. Everything else is denied.
3. Configure the farm with `gradle_network="devicefarm-build"` and
   `https_proxy="http://<proxy-container-name>:<port>"` (the port is required). The farm
   passes the proxy as `HTTPS_PROXY`, and `build-apk` turns it into both `http.*` and
   `https.*` proxy host/port properties in `GRADLE_OPTS`.
4. Pin the image by digest (`name@sha256:...`); the farm refuses tags.

`bridge`, `host` and `container:*` are rejected as network names. Before each Gradle
build the farm runs `docker network inspect` and refuses a network whose `Internal`
flag is not `true`.

## Persistent Gradle cache (optional)

Without a cache every build starts from an empty `GRADLE_USER_HOME` on tmpfs and
downloads the Gradle distribution and all dependencies again, which is the usual cause of
build timeouts. Set `gradle_cache_dir` in the `[build]` table to a directory owned by the
farm user; it is mounted read-write at `/gradle-cache` and `build-apk` uses it as
`GRADLE_USER_HOME` and enables Gradle's build cache (`--build-cache`).

Trade-offs:

- A build can write to the cache, so a hostile repository could poison dependencies or
  build-cache entries that a later build reads. Use one farm (or one cache) per set of
  mutually trusted repositories.
- The directory must be writable by `container_user` (default `1000:1000`) while also
  private to the farm user, so run the farm as that uid or chown accordingly.
- Concurrent builds share the cache through Gradle's file locks. Not verified on
  Docker Desktop bind mounts, where file locking can be unreliable.
- The aapt2 verification container never mounts it.

## Status

Not verified. The image was not built, `build-apk` was only syntax-checked, and neither
the internal network, the proxy allowlist nor the `GRADLE_OPTS` proxy translation was
exercised. Real network isolation: **needs hardware**. Note that the network stays
attached for the whole build, not only for dependency restore; the allowlist is the
control, not a restore-only phase.
