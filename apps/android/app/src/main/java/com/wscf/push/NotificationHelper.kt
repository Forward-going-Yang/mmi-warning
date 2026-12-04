package com.wscf.push

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioAttributes
import android.os.Build
import android.provider.Settings
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.TaskStackBuilder
import androidx.core.content.ContextCompat

/**
 * 通知渠道与通知构建。
 *
 * 两个渠道（对应 docs/push-design.md §7）：
 * - channel_l1：IMPORTANCE_HIGH —— 横幅 + 响铃 + 震动；L1 待签收时通知常驻，
 *               带「签收」「忽略」两个 action
 * - channel_l2：IMPORTANCE_DEFAULT 且静默（setSound(null,null) + enableVibration(false)，
 *               构建通知时再 setSilent(true)）—— 手机端只处理 L1，该渠道现在只给
 *               前台服务的常驻通知复用（L2 线索不再推送到手机）
 *
 * 注意：渠道创建后重要性/声音/震动由系统（用户）持久化控制，代码里改参数对已安装设备
 * 不生效；调试时卸载重装或改渠道 id。
 */
class NotificationHelper(private val context: Context) {

    /** 创建（或补建）通知渠道；App 启动与前台服务启动各调一次，幂等 */
    fun createChannels() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

        // L1 强提醒：横幅 + 响铃 + 震动
        val l1 = NotificationChannel(
            CHANNEL_L1,
            "L1 一级预警（强提醒）",
            NotificationManager.IMPORTANCE_HIGH
        ).apply {
            description = "L1 线索：横幅 + 响铃 + 震动，需要签收"
            enableLights(true)
            lightColor = ContextCompat.getColor(context, R.color.wscf_l1)
            enableVibration(true)
            vibrationPattern = longArrayOf(0, 500, 200, 500)
            setSound(
                Settings.System.DEFAULT_NOTIFICATION_URI,
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_NOTIFICATION_EVENT)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                    .build()
            )
            setShowBadge(true)
            lockscreenVisibility = Notification.VISIBILITY_PUBLIC
        }

        // 静默渠道：留给前台服务常驻通知（手机端不再推 L2 线索）
        val l2 = NotificationChannel(
            CHANNEL_L2,
            "静默通知（服务常驻）",
            NotificationManager.IMPORTANCE_DEFAULT
        ).apply {
            description = "前台服务常驻状态通知，静默不响铃"
            setSound(null, null)
            enableVibration(false)
            enableLights(false)
            setShowBadge(true)
            lockscreenVisibility = Notification.VISIBILITY_PRIVATE
        }

        manager.createNotificationChannels(listOf(l1, l2))
        Log.i(TAG, "通知渠道已就绪：channel_l1 / channel_l2")
    }

    /** 前台服务常驻通知（复用静默渠道，避免打扰） */
    fun buildServiceNotification(statusText: String): Notification {
        return NotificationCompat.Builder(context, CHANNEL_L2)
            .setSmallIcon(R.drawable.ic_stat_wscf)
            .setContentTitle("警务通指挥中心")
            .setContentText(statusText)
            .setContentIntent(openAppIntent(null))
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .build()
    }

    /**
     * 展示一条 L1 线索推送（强提醒）。
     *
     * 手机端只处理 L1：L2 / L3 在 PushService.onPush() 已被过滤，这里再兜一层，
     * 非 L1 只记日志、不弹通知。
     */
    fun notifyPush(message: PushMessage) {
        if (message.level != 1) {
            Log.i(TAG, "非 L1 推送不通知：level=" + message.level + " push=" + message.pushId)
            return
        }
        val title = "【L1 紧急】" + message.riskDirLabel()

        // 通知折叠后显示的一行正文
        val contentText = buildString {
            if (message.summary.isNotBlank()) append(message.summary)
            if (message.room.isNotBlank()) {
                if (isNotEmpty()) append(" · ")
                append("位置 ").append(message.room)
            }
            if (isEmpty()) append(message.riskDirLabel())
        }

        // 展开后的完整内容（含证据摘要与签收时限）
        val bigText = buildString {
            append(contentText)
            append("\n线索 ").append(message.clueId).append(" · ").append(message.levelLabel())
            if (message.confidence.isNotBlank()) {
                append(" · 置信度 ").append(message.confidenceLabel())
            }
            if (message.evidenceBrief.isNotEmpty()) {
                append("\n\n证据摘要：")
                for (item in message.evidenceBrief) {
                    append("\n· ").append(item)
                }
            }
            append("\n\n推送单号 ").append(message.pushId)
            if (message.needAck) {
                append("\n请在 ").append(message.ackDeadlineMs / 1000).append(" 秒内签收")
            }
        }

        val builder = NotificationCompat.Builder(context, CHANNEL_L1)
            .setSmallIcon(R.drawable.ic_stat_wscf)
            .setContentTitle(title)
            .setContentText(contentText)
            .setStyle(NotificationCompat.BigTextStyle().bigText(bigText))
            .setContentIntent(openDetailIntent(message))
            .setWhen(if (message.ts > 0L) message.ts else System.currentTimeMillis())
            .setShowWhen(true)
            .setCategory(NotificationCompat.CATEGORY_ALARM)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setColor(ContextCompat.getColor(context, R.color.wscf_l1))
            .setAutoCancel(!message.needAck)
            .setOngoing(message.needAck)
            // API 24/25 没有渠道：声音/震动/优先级写在通知上；API 26+ 由渠道控制
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setDefaults(NotificationCompat.DEFAULT_ALL)
            .setVibrate(longArrayOf(0, 500, 200, 500))

        // 需要签收时，通知栏直接给出「签收」「忽略」两个按钮
        if (message.needAck) {
            builder.addAction(
                R.drawable.ic_stat_wscf,
                "签收",
                ackActionIntent(message.pushId, AckReceiver.ACTION_ACCEPT)
            )
            builder.addAction(
                R.drawable.ic_stat_wscf,
                "忽略",
                ackActionIntent(message.pushId, AckReceiver.ACTION_DISMISS)
            )
        }

        post(message.pushId.hashCode(), builder.build())
    }

    /** 令牌失效 / 未注册提示：走 L1 渠道，必须让用户看到并重新注册 */
    fun notifyReRegister(detail: String) {
        val notification = NotificationCompat.Builder(context, CHANNEL_L1)
            .setSmallIcon(R.drawable.ic_stat_wscf)
            .setContentTitle("设备令牌失效，请重新注册")
            .setContentText(detail)
            .setStyle(NotificationCompat.BigTextStyle().bigText(detail))
            .setContentIntent(openAppIntent(null))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setDefaults(NotificationCompat.DEFAULT_ALL)
            .setAutoCancel(true)
            .setOngoing(false)
            .build()
        post(NOTIFICATION_ID_TOKEN_INVALID, notification)
    }

    /** 通知栏签收失败提示（静默，避免打扰；原 L1 通知仍保留可重试） */
    fun notifyAckFailed(pushId: String, detail: String) {
        val text = "推送 " + pushId + " 签收失败：" + detail + "，请点通知上的「签收」重试，或打开 App 检查网络"
        val notification = NotificationCompat.Builder(context, CHANNEL_L2)
            .setSmallIcon(R.drawable.ic_stat_wscf)
            .setContentTitle("签收未送达中心")
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text))
            .setContentIntent(openAppIntent(pushId))
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .setSilent(true)
            .setAutoCancel(true)
            .build()
        post(pushId.hashCode() * 31 + 7, notification)
    }

    /** 取消某条推送的通知（签收 / 忽略成功后调用） */
    fun cancel(pushId: String) {
        NotificationManagerCompat.from(context).cancel(pushId.hashCode())
    }

    private fun canPostNotifications(): Boolean {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) return false
        }
        return NotificationManagerCompat.from(context).areNotificationsEnabled()
    }

    private fun post(id: Int, notification: Notification) {
        if (!canPostNotifications()) {
            Log.w(TAG, "通知权限未授予，通知被丢弃 id=" + id)
            return
        }
        try {
            NotificationManagerCompat.from(context).notify(id, notification)
        } catch (t: SecurityException) {
            Log.e(TAG, "发送通知失败", t)
        }
    }

    /** 通知栏「签收 / 忽略」按钮 -> BroadcastReceiver（不打开 App） */
    private fun ackActionIntent(pushId: String, action: String): PendingIntent {
        val intent = Intent(context, AckReceiver::class.java).apply {
            this.action = AckReceiver.ACTION_ACK_BROADCAST
            putExtra(AckReceiver.EXTRA_PUSH_ID, pushId)
            putExtra(AckReceiver.EXTRA_ACTION, action)
        }
        val requestCode = pushId.hashCode() * 31 + if (action == AckReceiver.ACTION_ACCEPT) 1 else 2
        return PendingIntent.getBroadcast(context, requestCode, intent, PENDING_FLAGS)
    }

    /**
     * 点推送通知内容 -> 打开推送详情页，并携带完整 payload JSON（键 push_payload）。
     *
     * 用 TaskStackBuilder 把 MainActivity 补成上级页面，详情页按返回键能回到配置页，
     * 而不是直接退出 App。解析与展示见 PushDetailActivity。
     */
    private fun openDetailIntent(message: PushMessage): PendingIntent {
        val intent = Intent(context, PushDetailActivity::class.java).apply {
            putExtra(PushDetailActivity.EXTRA_PUSH_PAYLOAD, message.toJson())
        }
        val requestCode = message.pushId.hashCode() * 31 + 3
        return TaskStackBuilder.create(context)
            .addNextIntentWithParentStack(intent)
            .getPendingIntent(requestCode, PENDING_FLAGS)
            ?: PendingIntent.getActivity(context, requestCode, intent, PENDING_FLAGS)
    }

    /** 点通知内容 -> 打开 App（服务常驻通知、令牌失效、签收失败等非推送通知使用） */
    private fun openAppIntent(pushId: String?): PendingIntent {
        val intent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or
                Intent.FLAG_ACTIVITY_CLEAR_TOP or
                Intent.FLAG_ACTIVITY_SINGLE_TOP
            if (!pushId.isNullOrBlank()) putExtra(MainActivity.EXTRA_PUSH_ID, pushId)
        }
        val requestCode = pushId?.hashCode()?.times(31)?.plus(3) ?: REQUEST_OPEN_APP
        return PendingIntent.getActivity(context, requestCode, intent, PENDING_FLAGS)
    }

    companion object {
        private const val TAG = "NotificationHelper"

        /** L1 强提醒渠道 */
        const val CHANNEL_L1 = "channel_l1"

        /** L2 静默渠道 */
        const val CHANNEL_L2 = "channel_l2"

        /** 前台服务常驻通知 id */
        const val NOTIFICATION_ID_SERVICE = 1001

        private const val NOTIFICATION_ID_TOKEN_INVALID = 2001
        private const val REQUEST_OPEN_APP = 3001
        private val PENDING_FLAGS: Int =
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
    }
}
