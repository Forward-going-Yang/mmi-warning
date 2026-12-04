// 警务通指挥中心 · app 模块
plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.wscf.push"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.wscf.push"
        minSdk = 24
        targetSdk = 34
        versionCode = 1
        versionName = "0.1.0"

        // 默认中心地址（局域网演示）：App 界面里可改；生产请改成 https 地址
        // 与 ConfigStore.DEFAULT_SERVER_URL 保持一致
        resValue("string", "default_server_url", "http://192.168.1.142:8080")
    }

    buildTypes {
        release {
            // 骨架阶段不混淆；如需上架再打开 minify 并补 proguard 规则
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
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
    // AndroidX 基础
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.0")
    implementation("com.google.android.material:material:1.12.0")

    // WebSocket + HTTP（OkHttp 4.12.0 仍是 4.x 最新稳定版）
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
}
