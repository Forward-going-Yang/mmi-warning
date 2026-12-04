# 骨架默认不混淆（isMinifyEnabled=false）；
# 如开启混淆，至少保留这些规则，避免 OkHttp / Okio 可选依赖报错。
-dontwarn okhttp3.**
-dontwarn okio.**
-dontwarn org.conscrypt.**
-dontwarn org.bouncycastle.**
-dontwarn org.openjsse.**
-keep class com.wscf.push.** { *; }
