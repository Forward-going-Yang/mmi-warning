package com.wscf.push

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

/**
 * 通知栏「签收 / 忽略」按钮的接收器。
 *
 * 由 NotificationHelper 里的 PendingIntent 触发，**不打开 App**，
 * 直接在后台调 POST /v1/push/{push_id}/ack；成功后撤掉通知。
 * 网络请求用 goAsync() 延长广播生命周期（onReceive 只有约 10 秒）。
 */
class AckReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != ACTION_ACK_BROADCAST) return
        val pushId = intent.getStringExtra(EXTRA_PUSH_ID).orEmpty()
        val ackAction = intent.getStringExtra(EXTRA_ACTION).orEmpty()
        if (pushId.isBlank() || ackAction.isBlank()) {
            Log.w(TAG, "通知按钮缺少 push_id / action，忽略")
            return
        }

        val config = ConfigStore(context)
        val serverUrl = config.serverUrl
        // 固定演示身份兜底：设备还没注册完就从通知栏签收也不会失败
        val staffId = config.staffId.orEmpty().ifBlank { ConfigStore.DEMO_STAFF_ID }
        config.staffId = staffId

        val pendingResult = goAsync()
        Log.i(TAG, "通知栏操作 push=" + pushId + " action=" + ackAction + " staff=" + staffId)
        // 鉴权由 ApiClient 统一加 X-Service-Token，不需要 JWT / authToken
        AckApi.ack(serverUrl, pushId, staffId, ackAction, "") { result ->
            result.onSuccess {
                NotificationHelper(context).cancel(pushId)
                val label = if (ackAction == ACTION_ACCEPT) "已签收" else "已忽略"
                PushState.update(label + "推送 " + pushId)
                Log.i(TAG, label + " push=" + pushId)
            }.onFailure { error ->
                val detail = error.message ?: "网络异常"
                Log.w(TAG, "签收失败 push=" + pushId + "：" + detail)
                NotificationHelper(context).notifyAckFailed(pushId, detail)
            }
            pendingResult.finish()
        }
    }

    companion object {
        private const val TAG = "AckReceiver"

        /** 通知 action 的广播 action 名（与 AndroidManifest 里的 intent-filter 一致） */
        const val ACTION_ACK_BROADCAST = "com.wscf.push.action.ACK"
        const val EXTRA_PUSH_ID = "extra_push_id"
        const val EXTRA_ACTION = "extra_action"

        /** 签收（与 AckApi.ACTION_ACCEPT 一致） */
        const val ACTION_ACCEPT = AckApi.ACTION_ACCEPT

        /** 忽略（与 AckApi.ACTION_DISMISS 一致） */
        const val ACTION_DISMISS = AckApi.ACTION_DISMISS
    }
}
