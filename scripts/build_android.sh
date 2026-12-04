#!/usr/bin/env bash
# 警务通指挥中心 · APK 构建脚本（在中心机上执行，无需 root）
#
# 用法：
#   bash scripts/build_android.sh              # 用官方 Maven 源构建
#   bash scripts/build_android.sh --mirror     # 用阿里云镜像构建（国内网络卡住时用）
#
# 前置（已在本机装好）：
#   JDK 17  : ~/toolchain/amazon-corretto-17*/
#   SDK 34  : ~/android-sdk/
#   Gradle  : 首次构建由 wrapper 自动下载到 ~/.gradle
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ANDROID_DIR="$REPO_ROOT/apps/android"
USE_MIRROR=0
[ "${1:-}" = "--mirror" ] && USE_MIRROR=1

# 1) JDK
if [ -z "${JAVA_HOME:-}" ]; then
  CAND=$(ls -d "$HOME"/toolchain/amazon-corretto-* 2>/dev/null | head -1 || true)
  if [ -z "$CAND" ]; then
    echo "[FAIL] 找不到 JDK 17：请设置 JAVA_HOME，或把 JDK 解压到 ~/toolchain/amazon-corretto-*" >&2
    echo "       下载：curl -sSL -o /tmp/jdk17.tar.gz https://corretto.aws/downloads/latest/amazon-corretto-17-x64-linux-jdk.tar.gz"
    exit 1
  fi
  export JAVA_HOME="$CAND"
fi
echo "[1/5] JAVA_HOME=$JAVA_HOME"

# 2) Android SDK
if [ -z "${ANDROID_SDK_ROOT:-}" ]; then
  if [ -d "$HOME/android-sdk" ]; then
    export ANDROID_SDK_ROOT="$HOME/android-sdk"
  else
    echo "[FAIL] 找不到 Android SDK：请设置 ANDROID_SDK_ROOT，或装到 ~/android-sdk" >&2
    echo "       需要：platform-tools、platforms;android-34、build-tools;34.0.0"
    exit 1
  fi
fi
export ANDROID_HOME="$ANDROID_SDK_ROOT"
export PATH="$JAVA_HOME/bin:$PATH"
echo "[2/5] ANDROID_SDK_ROOT=$ANDROID_SDK_ROOT"

if [ ! -d "$ANDROID_SDK_ROOT/platforms/android-34" ]; then
  echo "[FAIL] SDK 缺少 platforms;android-34，执行：" >&2
  echo "       \$ANDROID_SDK_ROOT/cmdline-tools/latest/bin/sdkmanager --install 'platforms;android-34' 'build-tools;34.0.0' 'platform-tools'" >&2
  exit 1
fi

cd "$ANDROID_DIR"
echo "sdk.dir=$ANDROID_SDK_ROOT" > local.properties
echo "[3/5] 已写 local.properties"

# 3) 可选：临时切阿里云镜像（构建结束自动还原）
SETTINGS_BAK=""
if [ "$USE_MIRROR" = "1" ]; then
  SETTINGS_BAK="$(mktemp)"
  cp settings.gradle.kts "$SETTINGS_BAK"
  cat > settings.gradle.kts <<'EOF'
pluginManagement {
    repositories {
        maven { url = uri("https://maven.aliyun.com/repository/google") }
        maven { url = uri("https://maven.aliyun.com/repository/public") }
        maven { url = uri("https://maven.aliyun.com/repository/gradle-plugin") }
        google(); mavenCentral(); gradlePluginPortal()
    }
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories {
        maven { url = uri("https://maven.aliyun.com/repository/google") }
        maven { url = uri("https://maven.aliyun.com/repository/public") }
        google(); mavenCentral()
    }
}
rootProject.name = "WscfPush"
include(":app")
EOF
  echo "[4/5] 已临时切换阿里云 Maven 镜像"
else
  echo "[4/5] 使用工程默认仓库"
fi

restore() {
  if [ -n "$SETTINGS_BAK" ] && [ -f "$SETTINGS_BAK" ]; then
    cp "$SETTINGS_BAK" settings.gradle.kts && rm -f "$SETTINGS_BAK"
    echo "[还原] settings.gradle.kts 已恢复"
  fi
}
trap restore EXIT

# 4) 构建
echo "[5/5] 开始构建：./gradlew assembleDebug"
./gradlew assembleDebug --no-daemon

APK="$ANDROID_DIR/app/build/outputs/apk/debug/app-debug.apk"
if [ ! -f "$APK" ]; then
  echo "[FAIL] 构建结束但没找到 APK：$APK" >&2
  exit 1
fi

mkdir -p "$REPO_ROOT/dist"
OUT="$REPO_ROOT/dist/jingwutong-zhihuizhongxin-debug.apk"
cp "$APK" "$OUT"
echo
echo "==== 构建成功 ===="
echo "APK   : $OUT"
echo "大小  : $(du -h "$OUT" | cut -f1)"
echo "sha256: $(sha256sum "$OUT" | cut -d' ' -f1)"
echo
echo "安装到手机：把该 APK 传到手机点安装；或用 adb install -r $OUT"
