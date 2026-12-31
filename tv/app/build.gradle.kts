import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Release signing: keystore lives OUTSIDE the repo. %USERPROFILE%/.dragon/keystore.properties holds
// storeFile, storePassword, keyAlias, keyPassword. Absent = release builds unsigned (debug unaffected).
val releaseProps = Properties().apply {
    val f = File(System.getProperty("user.home"), ".dragon/keystore.properties")
    if (f.isFile) f.inputStream().use { load(it) }
}

android {
    namespace = "os.benito.dragon"
    compileSdk = 34

    defaultConfig {
        applicationId = "os.benito.dragon"
        minSdk = 31
        targetSdk = 34
        versionCode = 3
        versionName = "0.3.0"
    }

    buildFeatures {
        // BuildConfig.VERSION_NAME goes into the WebView user agent (DragonShell/<version>).
        buildConfig = true
    }

    signingConfigs {
        val storePath = releaseProps.getProperty("storeFile")
        if (storePath != null && !File(storePath).isFile) {
            logger.warn("WARNING: keystore.properties names storeFile=$storePath, which does not exist; " +
                "release APK will be UNSIGNED.")
        }
        if (storePath != null && File(storePath).isFile) {
            create("release") {
                storeFile = File(storePath)
                storePassword = releaseProps.getProperty("storePassword")
                keyAlias = releaseProps.getProperty("keyAlias")
                keyPassword = releaseProps.getProperty("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            // Not debuggable: no run-as (token in shared_prefs stays private) and no WebView DevTools (audit M6).
            isDebuggable = false
            signingConfig = signingConfigs.findByName("release")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    testImplementation("junit:junit:4.13.2")
}
