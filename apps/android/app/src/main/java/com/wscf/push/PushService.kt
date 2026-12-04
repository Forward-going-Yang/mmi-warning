package com.wscf.push

import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.util.Log
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.ServiceCompat
import java.util.Locale

/**
 * 前台推送服务：持有一条到中心的 WebSocket 长连接，收到线索就弹通知。
 *
 * 组成（对应 docs/push-design.md §8「安卓端设计」）：
 * 1. 前台服务 + 常驻通知：startForeground 带一条常驻通知（标题由 NotificationHelper
 *    统一给出，应用名「警务通指挥中心」），
 *    通知正文实时显示连接状态，小屏下拉通知栏也能看到；
 * 2. 连接：WsClient 负责 GET /v1/push/stream?token= 的 WebSocket；
 * 3. 通知：只有 L1 才交给 NotificationHelper——高优先级（横幅 + 响铃 + 震动 +
 *    「签收 / 忽略」action）；L2 / L3 收到后只记日志，不弹通知、不播报、不加入本地列表
 *    （手机端只处理 L1，L2 不下发到手机）；
 * 4. 断线重连：指数退避 1s / 2s / 4s / 8s / 16s / 30s（封顶 30 秒），
 *    实现在 WsClient.scheduleReconnect() + WsClient.backoffSeconds()，服务这里不重复造轮子，
 *    只把 WsClient.Listener 的 onConnecting / onDisconnected 状态透传到通知与界面；
 * 5. 不做历史补拉：连接成功后不拉 /v1/push/pending、不补弹断线期间的消息，
 *    只处理连上之后 WS 实时收到的 clue.push（有消息才推，没有就不同步历史）；
 * 6. 心跳：WS 心跳由 WsClient 完成（OkHttp 协议层 pingInterval 30 秒 + 应用层
 *    每 30 秒发 {"type":"ping"}）；本服务另有 30 秒通知刷新心跳，避免常驻通知长时间
 *    不更新被系统视为空闲，同时让连接状态保持新鲜。
 *
 * 启动方式（MainActivity 使用）：
 *   Intent(this, PushService::class.java).setAction(PushService.ACTION_START).also {
 *       ContextCompat.startForegroundService(this, it)
 *   }
 *   Intent(this, PushService::class.java).setAction(PushService.ACTION_STOP).also { startService(it) }
 *
 * 前台服务类型：AndroidManifest.xml 已声明
 *   android:foregroundServiceType="dataSync"
 * 并已声明 FOREGROUND_SERVICE_DATA_SYNC 权限，本服务 startForeground 时显式传
 * ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC 与之对齐。
 * 若哪天 manifest 里漏了这个属性，Android 14+ 会抛 MissingForegroundServiceTypeException，
 * 需要在 <service> 上补回 android:foregroundServiceType="dataSync"（本任务不改 manifest）。
 */
class PushService : Service() {

    private lateinit var config: ConfigStore
    private lateinit var notifications: NotificationHelper

    private var wsClient: WsClient? = null

    /** 主线程 Handler：WsClient 回调本身就在主线程，这里统一用它做延时任务 */
    private val mainHandler = Handler(Looper.getMainLooper())

    /** 已经弹过通知的 push_id（同一条推送重复到达时只提醒一次） */
    private val notifiedPushIds = HashSet<String>()

    /** 服务是否已进入前台运行状态（只有它为 true 才刷新前台通知） */
    @Volatile
    private var running = false

    /** 是否已经 post 过前台通知（决定退出时是否需要 stopForeground 撤掉它） */
    private var foregroundPosted = false

    /** 最近一次连接成功的时间戳，用于在常驻通知里显示「已在线 N 分钟」 */
    private var connectedAt = 0L

    /** 当前状态文案（同时写 PushState 给界面看） */
    private var currentStatus = "正在启动推送服务…"

    /** 自动重新注册已尝试次数（4401 / 未注册时用固定身份自动注册，最多 3 次） */
    private var reRegisterAttempts = 0

    // ===== L1 自动语音播报（TextToSpeech，系统 API，无新增依赖）=====

    /** TTS 引擎；初始化失败 / 引擎缺失时保持 null，静默降级不崩溃 */
    private var tts: TextToSpeech? = null

    /** TTS 是否初始化完成且中文可用（未就绪不播报） */
    @Volatile
    private var ttsReady = false

    /** 最新一条待播文案：TTS 未就绪时暂存，初始化完成后补播；就绪时作为延迟播报的载荷 */
    private var pendingTtsText: String? = null

    /** 延迟播放任务：先让通知提示音响起来，避免 TTS 和提示音重叠听不清 */
    private val ttsSpeakTask = Runnable {
        val text = pendingTtsText ?: return@Runnable
        if (!ttsReady) return@Runnable
        pendingTtsText = null
        speakNow(text)
    }

    /** 30 秒通知刷新心跳（WS 心跳在 WsClient 里，见类注释第 6 点） */
    private val heartbeatTask = object : Runnable {
        override fun run() {
            if (!running) return
            Log.d(TAG, "心跳：刷新常驻通知，当前状态=" + currentStatus)
            refreshServiceNotification()
            mainHandler.postDelayed(this, HEARTBEAT_INTERVAL_MS)
        }
    }

    override fun onCreate() {
        super.onCreate()
        config = ConfigStore(applicationContext)
        notifications = NotificationHelper(applicationContext)
        // 渠道必须在 startForeground 之前建好（幂等，重复调用无害）
        notifications.createChannels()
        // L1 语音播报引擎：异步初始化，初始化完成前收到 L1 会先暂存文案
        initTts()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action
        if (action == ACTION_STOP) {
            Log.i(TAG, "收到 STOP：停止前台推送服务")
            shutdown("推送服务已停止")
            return START_NOT_STICKY
        }

        if (!running) {
            currentStatus = "正在连接中心…"
            if (!startAsForeground(currentStatus)) {
                PushState.update("前台服务启动失败，请检查通知权限后重试")
                stopSelf()
                return START_NOT_STICKY
            }
            running = true
            connectedAt = 0L
            mainHandler.postDelayed(heartbeatTask, HEARTBEAT_INTERVAL_MS)
            PushState.update(currentStatus)
            Log.i(TAG, "前台推送服务已启动")
            if (config.isRegistered()) {
                ensureWsClient()
                wsClient?.start()
            } else {
                // 没有 token：不再直接退出，用固定身份自动注册后再连
                attemptAutoRegister("本机尚未注册设备")
            }
        } else {
            // 重复 START：WsClient.start() 幂等（token 未变且已有连接时直接复用；
            // token 变了会自动用新 token 重连）
            Log.i(TAG, "重复 START，复用已有连接")
            if (config.isRegistered()) {
                ensureWsClient()
                wsClient?.start()
            } else {
                attemptAutoRegister("本机尚未注册设备")
            }
        }
        // START_STICKY：被系统杀掉后重建（intent 为 null）也会走上面的启动逻辑
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        running = false
        mainHandler.removeCallbacks(heartbeatTask)
        wsClient?.stop()
        wsClient = null
        // 服务销毁必须释放 TTS，否则引擎资源泄漏且可能后台继续说话
        releaseTts()
        PushState.update("推送服务已停止")
        Log.i(TAG, "推送服务 onDestroy")
        super.onDestroy()
    }

    /** 进入前台：常驻通知 + Android 14+ 要求的 dataSync 类型 */
    private fun startAsForeground(statusText: String): Boolean {
        if (running) {
            refreshServiceNotification()
            return true
        }
        val notification = notifications.buildServiceNotification(statusText)
        // FOREGROUND_SERVICE_TYPE_DATA_SYNC 常量来自 API 29；低版本传 0 即可
        val serviceType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        } else {
            0
        }
        return try {
            ServiceCompat.startForeground(
                this,
                NotificationHelper.NOTIFICATION_ID_SERVICE,
                notification,
                serviceType
            )
            foregroundPosted = true
            true
        } catch (error: Exception) {
            // 常见原因：manifest 没声明类型（Android 14+）、后台启动前台服务被拒（Android 12+）
            Log.e(TAG, "startForeground 失败", error)
            false
        }
    }

    /** 停止服务：关连接、撤常驻通知、停自己 */
    private fun shutdown(statusText: String) {
        running = false
        mainHandler.removeCallbacks(heartbeatTask)
        wsClient?.stop()
        wsClient = null
        if (foregroundPosted) {
            stopForeground(STOP_FOREGROUND_REMOVE)
            foregroundPosted = false
        }
        PushState.update(statusText)
        Log.i(TAG, "推送服务退出：" + statusText)
        stopSelf()
    }

    private fun ensureWsClient() {
        if (wsClient != null) return
        wsClient = WsClient(config, wsListener)
    }

    /** WsClient 回调（全部在主线程，直接改通知与 PushState） */
    private val wsListener = object : WsClient.Listener {

        override fun onConnecting(retry: Int) {
            if (retry <= 0) {
                updateStatus("正在连接中心…")
            } else {
                updateStatus("第 " + retry + " 次重连中（退避 1/2/4/8/16/30 秒）…")
            }
        }

        override fun onConnected() {
            connectedAt = System.currentTimeMillis()
            // 连接成功说明设备令牌有效，重置自动重注册计数
            reRegisterAttempts = 0
            updateStatus("已连接中心，推送通道正常")
            // 按需求：连上只确认通道，不补拉历史未签收消息（有消息才推，没有就不同步旧的）
        }

        override fun onDisconnected(message: String) {
            connectedAt = 0L
            updateStatus(message)
        }

        override fun onTokenInvalid(message: String) {
            Log.w(TAG, "令牌失效：" + message)
            connectedAt = 0L
            // 令牌无效（WS 4401 / HTTP 401 / 本机无 token）：清掉本地 token，
            // 用固定身份 900003 自动重新注册并重连，不再让用户手动操作。
            config.clearToken()
            config.clearDeviceId()
            attemptAutoRegister(message)
        }

        override fun onPush(message: PushMessage) {
            // 手机端只处理 L1：L2 / L3 只记日志，不弹通知、不播报、不加入本地列表
            // （NotificationHelper.notifyPush() 里还有一层同样的兜底）
            if (message.level != 1) {
                Log.i(
                    TAG,
                    "忽略非 L1 推送：level=" + message.level + "（" + message.levelLabel() +
                        "）push=" + message.pushId
                )
                return
            }
            notifiedPushIds.add(message.pushId)
            if (notifiedPushIds.size > NOTIFIED_CACHE_LIMIT) {
                // 演示场景：缓存满了整体清空即可，最多极少数消息可能重复弹一次
                notifiedPushIds.clear()
            }
            // L1 强提醒：横幅 + 响铃 + 震动 + 通知栏「签收 / 忽略」action
            notifications.notifyPush(message)
            // L1 自动语音播报
            speakL1(message)
            updateStatus("收到 L1 推送 " + message.pushId)
        }
    }

    /**
     * 用固定身份自动重新注册设备（最多 [MAX_RE_REGISTER_ATTEMPTS] 次），成功后让 WS 用新 token 重连。
     *
     * 触发场景：
     * - WS 关闭码 4401 / HTTP 401（旧 device token 失效，或旧版本把 token 绑到了 900001）；
     * - 服务被系统拉起时本机还没有 token。
     *
     * 仍失败才提示用户（通知 + 状态文案），避免一次网络抖动就永久退出。
     */
    private fun attemptAutoRegister(reason: String) {
        if (reRegisterAttempts >= MAX_RE_REGISTER_ATTEMPTS) {
            reRegisterAttempts = 0
            val detail = "自动重新注册失败（已重试 " + MAX_RE_REGISTER_ATTEMPTS + " 次）：" + reason
            Log.w(TAG, detail)
            notifications.notifyReRegister(detail + "，请检查中心服务与网络后打开 App 重试")
            updateStatus("设备令牌失效且自动重新注册失败，请打开 App 点「重新注册并重连」")
            shutdown("自动重新注册失败，推送服务已退出")
            return
        }
        reRegisterAttempts += 1
        val attempt = reRegisterAttempts
        val staffId = config.staffId.orEmpty().ifBlank { ConfigStore.DEMO_STAFF_ID }
        config.staffId = staffId
        updateStatus("正在第 " + attempt + " 次重新注册设备（staff_id=" + staffId + "）…")
        Log.i(TAG, "自动重新注册第 " + attempt + " 次：staff_id=" + staffId + "，原因=" + reason)

        RegisterApi.register(
            serverUrl = config.serverUrl,
            staffId = staffId,
            deviceName = RegisterApi.defaultDeviceName()
        ) { result ->
            result.onSuccess { registered ->
                config.saveRegistration(
                    token = registered.token,
                    staffId = registered.staffId ?: staffId,
                    deviceId = registered.deviceId
                )
                Log.i(TAG, "自动重新注册成功，设备=" + (registered.deviceId ?: "-") + "，准备重连")
                updateStatus("重新注册成功，正在恢复推送连接…")
                ensureWsClient()
                wsClient?.restart()
            }.onFailure { error ->
                val detail = error.message ?: "网络异常"
                Log.w(TAG, "自动重新注册失败（第 " + attempt + " 次）：" + detail)
                updateStatus("重新注册失败（第 " + attempt + " 次），稍后自动重试：" + detail)
                // 退避：3s / 6s / 9s，避免中心不可用时高频打点
                mainHandler.postDelayed(
                    { attemptAutoRegister(detail) },
                    REGISTER_RETRY_DELAY_MS * attempt
                )
            }
        }
    }

    /** 同时更新 PushState（界面）与常驻通知 */
    private fun updateStatus(text: String) {
        currentStatus = text
        PushState.update(text)
        refreshServiceNotification()
    }

    /** 刷新常驻通知正文：连接状态 + 已在线时长 */
    private fun refreshServiceNotification() {
        if (!running) return
        val text = if (connectedAt > 0L) {
            val onlineMinutes = (System.currentTimeMillis() - connectedAt) / 60_000L
            currentStatus + " · 已在线 " + onlineMinutes + " 分钟"
        } else {
            currentStatus
        }
        try {
            NotificationManagerCompat.from(this).notify(
                NotificationHelper.NOTIFICATION_ID_SERVICE,
                notifications.buildServiceNotification(text)
            )
        } catch (error: SecurityException) {
            // Android 13+ 没给通知权限时更新会失败，但前台服务本身仍在跑
            Log.w(TAG, "刷新常驻通知失败（可能没有通知权限）", error)
        }
    }

    // ===== TTS 实现（L1 自动语音播报）=====

    /** 初始化 TextToSpeech：Locale.CHINA；回调里才允许播报 */
    private fun initTts() {
        try {
            tts = TextToSpeech(applicationContext) { status -> onTtsInitialized(status) }
        } catch (error: Throwable) {
            // 个别 ROM 没有 TTS 引擎 / 服务绑定失败：静默降级，绝不影响推送与通知
            Log.w(TAG, "TTS 引擎初始化失败，L1 语音播报降级为静默", error)
            tts = null
            ttsReady = false
        }
    }

    /** TTS 初始化回调：成功且中文可用后标记就绪，并补播初始化期间暂存的文案 */
    private fun onTtsInitialized(status: Int) {
        if (status != TextToSpeech.SUCCESS) {
            Log.w(TAG, "TTS 初始化未成功（status=" + status + "），L1 语音播报降级为静默")
            ttsReady = false
            pendingTtsText = null
            return
        }
        val engine = tts ?: return
        try {
            val languageResult = engine.setLanguage(Locale.CHINA)
            if (languageResult == TextToSpeech.LANG_MISSING_DATA ||
                languageResult == TextToSpeech.LANG_NOT_SUPPORTED
            ) {
                Log.w(TAG, "TTS 缺少中文语音包，L1 语音播报降级为静默")
                ttsReady = false
                pendingTtsText = null
                runCatching { engine.shutdown() }
                tts = null
                return
            }
            engine.setSpeechRate(1.0f)
            ttsReady = true
            Log.i(TAG, "TTS 已就绪（Locale.CHINA），L1 推送将自动语音播报")

            // 初始化完成前收到的 L1：补播最新一条
            val pending = pendingTtsText
            if (!pending.isNullOrBlank()) {
                pendingTtsText = null
                mainHandler.removeCallbacks(ttsSpeakTask)
                speakNow(pending)
            }
        } catch (error: Throwable) {
            Log.w(TAG, "TTS 设置中文语音失败，L1 语音播报降级为静默", error)
            ttsReady = false
            pendingTtsText = null
        }
    }

    /**
     * 收到 L1 推送时自动播报一句：
     * 「一级告警。{风险方向中文}。位置：{room 或 node_id}。请立即确认。」
     */
    private fun speakL1(message: PushMessage) {
        val text = buildL1Speech(message)
        if (!ttsReady) {
            // 引擎尚未初始化完成：暂存最新一条，初始化完成后补播（不阻塞通知与 UI）
            pendingTtsText = text
            return
        }
        pendingTtsText = text
        mainHandler.removeCallbacks(ttsSpeakTask)
        // 稍等一下再播，先让 L1 通知的提示音响起来，避免两者重叠听不清
        mainHandler.postDelayed(ttsSpeakTask, TTS_START_DELAY_MS)
    }

    private fun buildL1Speech(message: PushMessage): String {
        val risk = riskDirSpeech(message.riskDir)
        val location = message.locationText().ifBlank { "未知位置" }
        return "一级告警。" + risk + "。位置：" + location + "。请立即确认。"
    }

    /** 风险方向中文映射（与详情页展示口径一致，未知一律「待判」） */
    private fun riskDirSpeech(riskDir: String): String = when (riskDir.lowercase()) {
        "suicide" -> "疑似自杀"
        "self_harm" -> "疑似自伤"
        "assault" -> "疑似伤人"
        else -> "待判"
    }

    /** 真正调用 TTS 播报：QUEUE_FLUSH 保证新告警顶掉上一条未播完的内容 */
    private fun speakNow(text: String) {
        val engine = tts ?: return
        try {
            engine.speak(text, TextToSpeech.QUEUE_FLUSH, null, UTTERANCE_ID_L1)
            Log.i(TAG, "TTS 播报：" + text)
        } catch (error: Throwable) {
            Log.w(TAG, "TTS 播报失败，静默降级", error)
        }
    }

    /** 释放 TTS（服务销毁时调用） */
    private fun releaseTts() {
        mainHandler.removeCallbacks(ttsSpeakTask)
        pendingTtsText = null
        ttsReady = false
        val engine = tts
        tts = null
        if (engine != null) {
            runCatching { engine.stop() }
            runCatching { engine.shutdown() }
        }
    }

    companion object {
        private const val TAG = "PushService"

        /** 启动前台推送服务（MainActivity 使用） */
        const val ACTION_START = "com.wscf.push.action.START_PUSH"

        /** 停止前台推送服务（MainActivity 使用） */
        const val ACTION_STOP = "com.wscf.push.action.STOP_PUSH"

        /** 通知刷新心跳间隔：30 秒（WS 心跳同样是 30 秒，见 WsClient.PING_INTERVAL_SECONDS） */
        private const val HEARTBEAT_INTERVAL_MS = 30_000L

        /** 已提醒 push_id 的缓存上限 */
        private const val NOTIFIED_CACHE_LIMIT = 200

        /** L1 播报延迟：等通知提示音先起，TTS 再说话（毫秒） */
        private const val TTS_START_DELAY_MS = 800L

        /** TTS 播报的 utteranceId（用于日志与状态跟踪） */
        private const val UTTERANCE_ID_L1 = "wscf_l1_alarm"

        /** WS 4401 / 未注册时自动重新注册的最大尝试次数 */
        private const val MAX_RE_REGISTER_ATTEMPTS = 3

        /** 自动重新注册失败后的退避基数（毫秒，按尝试次数线性放大） */
        private const val REGISTER_RETRY_DELAY_MS = 3_000L
    }
}
