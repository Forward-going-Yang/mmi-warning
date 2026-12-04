package com.wscf.push

import android.os.Build
import okhttp3.Call
import okhttp3.Callback
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONObject
import java.io.IOException

/** 设备注册结果（token 必填，其余字段中心有返回才有） */
data class RegisterResult(
    val token: String,
    val staffId: String?,
    val deviceId: String?
)

/**
 * POST /v1/devices/register：App 注册设备，换取 WS 连接用的 token。
 *
 * 请求体（与中心 app/main.py 的 DeviceRegisterIn 对齐）：
 *   { "staff_id": "900003", "platform": "android", "device_name": "Android Pixel 7" }
 *
 * 鉴权：演示版不登录，请求由 ApiClient 统一带 X-Service-Token 旁路，
 * 此时中心按请求体里的 staff_id 绑定设备（main.py register_device:1154-1179），
 * 不再强制绑定「当前登录身份」。因此不传 Authorization / JWT 也能注册。
 *
 * 响应体（中心统一包装）：data = { device_id, staff_id, platform, device_name,
 * token, last_seen, created_at }；token 永不过期，是 WS 连接的唯一凭证。
 */
object RegisterApi {

    fun register(
        serverUrl: String,
        staffId: String,
        deviceName: String = defaultDeviceName(),
        onResult: (Result<RegisterResult>) -> Unit
    ) {
        val effectiveStaffId = staffId.ifBlank { ConfigStore.DEMO_STAFF_ID }
        val url = ConfigStore.normalizeUrl(serverUrl) + "/v1/devices/register"
        val payload = JSONObject()
            .put("staff_id", effectiveStaffId)
            .put("platform", "android")
            .put("device_name", deviceName)
            .toString()
        val request = Request.Builder()
            .url(url)
            .post(payload.toRequestBody(ApiClient.JSON))
            .build()

        ApiClient.http.newCall(request).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) {
                ApiClient.deliver(onResult, Result.failure(e))
            }

            override fun onResponse(call: Call, response: Response) {
                var code = 0
                var body = ""
                response.use { resp ->
                    code = resp.code
                    body = resp.body?.string().orEmpty()
                }
                if (code !in 200..299) {
                    ApiClient.deliver(
                        onResult,
                        Result.failure(ApiClient.httpError("注册失败", code, body))
                    )
                    return
                }
                ApiClient.deliver(onResult, runCatching { parse(body, effectiveStaffId) })
            }
        })
    }

    /** 可读设备名（写进中心 devices.device_name，便于排障） */
    fun defaultDeviceName(): String {
        val model = Build.MODEL
        return if (model.isNullOrBlank()) "Android 手机" else "Android " + model
    }

    private fun parse(body: String, requestedStaffId: String): RegisterResult {
        val root = JSONObject(body)
        // 中心统一包装 {ok,data,error}；同时兼容直接返回对象的情况
        val data = root.optJSONObject("data") ?: root
        val token = firstNonBlank(data.optString("token", ""), root.optString("token", ""))
        if (token.isBlank()) {
            throw ApiException("注册响应里没有 token 字段：" + briefBody(body))
        }
        return RegisterResult(
            token = token,
            staffId = firstNonBlank(
                data.optString("staff_id", ""),
                root.optString("staff_id", ""),
                requestedStaffId
            ),
            deviceId = data.optString("device_id", "").takeIf { it.isNotBlank() }
        )
    }
}
