package com.wscf.push

import okhttp3.Call
import okhttp3.Callback
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONObject
import java.io.IOException
import java.net.URLEncoder

/**
 * 签收（手机端唯一会调的中心写接口）。
 *
 * POST /v1/push/{push_id}/ack      body: {"staff_id","action","note"}，action = accept / dismiss
 * 说明：连上 WS 后不再拉 /v1/push/pending 补历史——有消息才推，没有就不同步旧消息
 * （见 PushService.onPush / WsClient）。
 *
 * 鉴权：演示版不登录，ApiClient 统一带 X-Service-Token 旁路；中心在无登录态时
 * 用 body.staff_id 定位人员，所以没有 JWT 也能签收。
 */
object AckApi {

    /** 通知栏「签收」按钮 */
    const val ACTION_ACCEPT = "accept"

    /** 通知栏「忽略」按钮（中心记为 dismiss，不再升级） */
    const val ACTION_DISMISS = "dismiss"

    /** 签收 / 忽略一条推送 */
    fun ack(
        serverUrl: String,
        pushId: String,
        staffId: String,
        action: String,
        note: String = "",
        onResult: (Result<Unit>) -> Unit
    ) {
        val effectiveStaffId = staffId.ifBlank { ConfigStore.DEMO_STAFF_ID }
        val url = ConfigStore.normalizeUrl(serverUrl) + "/v1/push/" + encode(pushId) + "/ack"
        val payload = JSONObject()
            .put("staff_id", effectiveStaffId)
            .put("action", action)
        if (note.isNotBlank()) payload.put("note", note)

        val request = Request.Builder()
            .url(url)
            .post(payload.toString().toRequestBody(ApiClient.JSON))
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
                        Result.failure(ApiClient.httpError("签收失败", code, body))
                    )
                    return
                }
                ApiClient.deliver(onResult, Result.success(Unit))
            }
        })
    }

    private fun encode(value: String): String = URLEncoder.encode(value, "UTF-8")
}
