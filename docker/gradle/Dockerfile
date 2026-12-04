# JDK + Android SDK image for the android-native provider.
# Not built or run by WP-06 (SDK download was too slow); versions are placeholders to
# be pinned by digest and checked by a human before the first real build.
FROM eclipse-temurin:17-jdk-jammy@sha256:REPLACE_WITH_DIGEST

ARG ANDROID_CMDLINE_TOOLS_URL
ARG ANDROID_CMDLINE_TOOLS_SHA256
ARG ANDROID_PLATFORM=android-34
ARG ANDROID_BUILD_TOOLS=34.0.0
ENV ANDROID_HOME=/opt/android-sdk
ENV ANDROID_SDK_ROOT=/opt/android-sdk
ENV PATH="$PATH:/opt/android-sdk/build-tools/${ANDROID_BUILD_TOOLS}"

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# hadolint ignore=DL3008  # base image is pinned by digest; apt versions rotate
RUN apt-get update \
 && apt-get install -y --no-install-recommends unzip curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL "$ANDROID_CMDLINE_TOOLS_URL" -o /tmp/tools.zip \
 && echo "$ANDROID_CMDLINE_TOOLS_SHA256  /tmp/tools.zip" | sha256sum -c - \
 && mkdir -p "$ANDROID_HOME/cmdline-tools" \
 && unzip -q /tmp/tools.zip -d "$ANDROID_HOME/cmdline-tools" \
 && mv "$ANDROID_HOME/cmdline-tools/cmdline-tools" "$ANDROID_HOME/cmdline-tools/latest" \
 && rm /tmp/tools.zip \
 && yes | "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" --licenses >/dev/null \
 && "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" \
      "platforms;$ANDROID_PLATFORM" "build-tools;$ANDROID_BUILD_TOOLS" \
 && chmod -R a+rX "$ANDROID_HOME"

COPY build-apk /usr/local/bin/build-apk
RUN chmod 0755 /usr/local/bin/build-apk

# aapt2 is on PATH because the farm also runs it here, with no network, to read APKs.
# No signing keys are baked in; debug APKs are signed with Gradle's generated debug key.
USER 1000:1000
WORKDIR /work
