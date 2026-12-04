package com.wscf.push

import android.os.Handler
import android.os.Looper
import okhttp3.Interceptor
import okhttp3.MediaType
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/**
 * 统一的 HTTP 客户端与回调线程分发。
 *
 * 注册（RegisterApi）、签收（AckApi）共用同一个 OkHttpClient，
 * 避免每个接口各建一个连接池。WebSocket 在 WsClient 里单独配置（需要心跳）。
 *
 * 鉴权：演示版不登录，所有 REST 请求统一带 X-Service-Token 走中心旁路
 * （app/main.py auth_guard，main.py:396-399），因此不再需要 JWT。
 * WS 的 ?token= 仍然只认设备令牌，与这里无关。
 */
internal object ApiClient {

    /** JSON 请求体类型 */
    val JSON: MediaType = "application/json; charset=utf-8".toMediaType()

    /**
     * 给所有 REST 请求补上服务令牌旁路头。
     * 中心默认 WSCF_SERVICE_TOKEN=wscf-service-local（systemd 未覆盖时生效）。
     */
    private val serviceTokenInterceptor = Interceptor { chain ->
        val request = chain.request().newBuilder()
            .header("X-Service-Token", ConfigStore.DEMO_SERVICE_TOKEN)
            .build()
        chain.proceed(request)
    }

    /** 共享 REST 客户端 */
    val http: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(20, TimeUnit.SECONDS)
            .writeTimeout(20, TimeUnit.SECONDS)
            .retryOnConnectionFailure(true)
            .addInterceptor(serviceTokenInterceptor)
            .build()
    }

    private val mainHandler = Handler(Looper.getMainLooper())

    /** 把结果切回主线程再回调，调用方可以直接改 UI / 发通知 */
    fun <T> deliver(callback: (Result<T>) -> Unit, result: Result<T>) {
        mainHandler.post { callback(result) }
    }

    /**
     * 把中心统一错误包装 {"ok":false,"error":{"code","message"}} 转成可读异常。
     * 解析不出来时退化为「HTTP 码 + 响应片段」。
     */
    fun httpError(prefix: String, code: Int, body: String): ApiException {
        val detail = runCatching {
            JSONObject(body).optJSONObject("error")?.optString("message", "").orEmpty()
        }.getOrDefault("")
        return if (detail.isNotBlank()) {
            ApiException(prefix + "：" + detail + "（HTTP " + code + "）")
        } else {
            ApiException(prefix + "：HTTP " + code + " " + briefBody(body))
        }
    }
}

/** 业务接口异常：HTTP 非 2xx、响应缺字段等 */
class ApiException(message: String) : IOException(message)

/** 取第一个非空字符串（兼容字段出现在外层或 payload 里的情况） */
internal fun firstNonBlank(vararg values: String): String {
    for (value in values) {
        if (value.isNotBlank()) return value
    }
    return ""
}

/** 截断响应体，避免把整段 JSON 塞进通知或日志 */
internal fun briefBody(text: String, limit: Int = 200): String =
    if (text.length <= limit) text else text.substring(0, limit) + "…"
