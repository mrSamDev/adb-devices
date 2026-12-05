plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "dev.devicefarm.sample"
    compileSdk = 34

    defaultConfig {
        applicationId = "dev.devicefarm.sample"
        minSdk = 26
        targetSdk = 34
        versionCode = 1
        versionName = "1.0"
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

// AGP checks that Java and Kotlin emit the same JVM target. Without this the Kotlin
// plugin derives its target from the JDK running Gradle (22 on JDK 24), while
// compileOptions stays at 17 and the build fails on the mismatch.
kotlin {
    jvmToolchain(17)
}
