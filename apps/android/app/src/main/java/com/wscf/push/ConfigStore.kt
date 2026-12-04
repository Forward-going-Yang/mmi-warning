package com.wscf.push

import android.content.Context
import android.content.SharedPreferences
import java.util.UUID

/**
 * 本地配置存储（SharedPreferences）。
 *
 * 演示版是「单身份 App」：不登录，固定使用中心已 seed 的值班民警 [DEMO_STAFF_ID]。
 * 保存：中心服务器地址、注册拿到的设备令牌 token、人员 ID staff_id、
 * 中心返回的 device_id、本机随机标识 client_id。
 *
 * 安全说明：token 等于设备身份证，演示阶段放在普通 SharedPreferences；
 * 生产建议换 EncryptedSharedPreferences（见 README「待确认项」）。
 */
class ConfigStore(context: Context) {

    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    /** 中心服务器地址，例如 http://192.168.1.142:8080（保存时自动补前缀、去尾部斜杠） */
    var serverUrl: String
        get() {
            val saved = prefs.getString(KEY_SERVER_URL, null)
            return if (saved.isNullOrBlank()) DEFAULT_SERVER_URL else saved
        }
        set(value) {
            prefs.edit().putString(KEY_SERVER_URL, normalizeUrl(value)).apply()
        }

    /** 设备令牌：WS 连接（?token=）与签收鉴权共用 */
    var token: String?
        get() {
            val saved = prefs.getString(KEY_TOKEN, null)
            return if (saved.isNullOrBlank()) null else saved
        }
        set(value) {
            prefs.edit().putString(KEY_TOKEN, value).apply()
        }

    /** 人员 ID（staff_id）：设备注册与 ack 签收都要用 */
    var staffId: String?
        get() {
            val saved = prefs.getString(KEY_STAFF_ID, null)
            return if (saved.isNullOrBlank()) null else saved
        }
        set(value) {
            prefs.edit().putString(KEY_STAFF_ID, value).apply()
        }

    /** 中心分配的 device_id（形如 D-xxxxxxxxxxxx），仅用于展示与排障 */
    var deviceId: String?
        get() {
            val saved = prefs.getString(KEY_DEVICE_ID, null)
            return if (saved.isNullOrBlank()) null else saved
        }
        set(value) {
            prefs.edit().putString(KEY_DEVICE_ID, value).apply()
        }

    /** 本机随机标识（卸载重装会变），用于日志区分多台测试机 */
    val clientId: String
        get() {
            val saved = prefs.getString(KEY_CLIENT_ID, null)
            if (!saved.isNullOrBlank()) return saved
            val generated = "android-" + UUID.randomUUID().toString().substring(0, 8)
            prefs.edit().putString(KEY_CLIENT_ID, generated).apply()
            return generated
        }

    /** 是否已注册（有 token 才能连 WS） */
    fun isRegistered(): Boolean = !token.isNullOrBlank()

    /**
     * 采用固定演示身份 [DEMO_STAFF_ID]（值班民警）。
     *
     * 升级/换装后必须清掉老身份与老设备令牌：老版本可能以 900001（指挥中心）登录并绑定过
     * device token，如果继续用它连 WS，中心只会把该连接当成 command_center，永远收不到
     * 只投 duty_officer 的 L1 推送。
     *
     * 判定为「需要重新注册」的三种情况（任一命中）：
     * 1. staffId 不是 900003（老版本登录留下的 900001）；
     * 2. 本机没有设备令牌（首装 / 清过数据）；
     * 3. 本机没有本版身份标记 [IDENTITY_SCHEME]（升级自老版本：即使 staffId 恰好是 900003，
     *    旧 device token 也不能信，一律清掉重注册，避免仍以 900001 连 WS）。
     *
     * @return true = 身份/令牌已变化，需要重新注册设备；false = 已是固定身份且令牌可用。
     */
    fun adoptDemoIdentity(): Boolean {
        val schemeAdopted = prefs.getString(KEY_IDENTITY_SCHEME, null) == IDENTITY_SCHEME
        if (staffId == DEMO_STAFF_ID && !token.isNullOrBlank() && schemeAdopted) return false
        // 清令牌 + 清中心分配的 device_id，强制重新走一次 /v1/devices/register
        prefs.edit()
            .putString(KEY_STAFF_ID, DEMO_STAFF_ID)
            .putString(KEY_IDENTITY_SCHEME, IDENTITY_SCHEME)
            .remove(KEY_TOKEN)
            .remove(KEY_DEVICE_ID)
            .apply()
        return true
    }

    /** 保存注册结果：token 必填，其余字段有值才覆盖 */
    fun saveRegistration(token: String, staffId: String?, deviceId: String?) {
        val editor = prefs.edit().putString(KEY_TOKEN, token)
        editor.putString(KEY_STAFF_ID, staffId.orEmpty().ifBlank { DEMO_STAFF_ID })
        editor.putString(KEY_IDENTITY_SCHEME, IDENTITY_SCHEME)
        if (!deviceId.isNullOrBlank()) editor.putString(KEY_DEVICE_ID, deviceId)
        editor.apply()
    }

    /** 清除令牌（收到 4401 / 401 后要求重新注册），保留地址与人员 ID */
    fun clearToken() {
        prefs.edit().remove(KEY_TOKEN).apply()
    }

    /** 清除中心分配的 device_id（重新注册前调用，避免界面显示过期设备号） */
    fun clearDeviceId() {
        prefs.edit().remove(KEY_DEVICE_ID).apply()
    }

    companion object {
        /** 固定演示身份：中心已 seed 的值班民警（duty_officer，在岗），L1 只投这个角色 */
        const val DEMO_STAFF_ID = "900003"

        /** 固定演示身份展示名 */
        const val DEMO_STAFF_NAME = "演示值班员"

        /** 固定演示身份角色展示名 */
        const val DEMO_STAFF_ROLE = "值班民警"

        /**
         * 中心旁路鉴权用的服务令牌（app/main.py auth_guard：X-Service-Token）。
         * 服务端默认值，systemd 未覆盖该变量时生效；APK 内置仅为演示环境妥协。
         */
        const val DEMO_SERVICE_TOKEN = "wscf-service-local"

        /** 默认中心地址：局域网演示环境 */
        const val DEFAULT_SERVER_URL = "http://192.168.1.142:8080"

        /**
         * 身份方案标记：单身份演示版（固定 900003 + 服务令牌旁路）。
         * 老版本没有这个键，升级时 adoptDemoIdentity() 会据此强制清掉旧 device token。
         */
        private const val IDENTITY_SCHEME = "demo-single-identity-900003-v1"

        private const val PREFS_NAME = "wscf_push_config"
        private const val KEY_SERVER_URL = "server_url"
        private const val KEY_TOKEN = "device_token"
        private const val KEY_STAFF_ID = "staff_id"
        private const val KEY_DEVICE_ID = "server_device_id"
        private const val KEY_CLIENT_ID = "client_id"
        private const val KEY_IDENTITY_SCHEME = "identity_scheme"

        /**
         * 规范化服务器地址：补全 http:// 前缀、去掉结尾斜杠。
         * 例："192.168.1.142:8080/" -> "http://192.168.1.142:8080"
         */
        fun normalizeUrl(raw: String): String {
            var url = raw.trim()
            if (url.isEmpty()) return DEFAULT_SERVER_URL
            if (!url.startsWith("http://") && !url.startsWith("https://")) {
                url = "http://" + url
            }
            while (url.endsWith("/")) {
                url = url.substring(0, url.length - 1)
            }
            return url
        }
    }
}
