// 根构建脚本：只锁插件版本，模块配置在 app/build.gradle.kts
// AGP 8.5.2 要求 Gradle 8.7 + JDK 17（见 gradle/wrapper/gradle-wrapper.properties）
plugins {
    id("com.android.application") version "8.5.2" apply false
    id("org.jetbrains.kotlin.android") version "1.9.24" apply false
}
