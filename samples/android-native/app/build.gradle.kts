import org.jetbrains.kotlin.gradle.dsl.JvmTarget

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

kotlin {
    compilerOptions {
        // Without this the Kotlin plugin targets the JDK running Gradle (22 on a stock
        // JDK 21 host) while javac targets 17, and the build fails on the mismatch.
        jvmTarget = JvmTarget.JVM_17
    }
}
