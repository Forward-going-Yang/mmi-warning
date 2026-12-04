package com.wscf.push

import android.os.Handler
import android.os.Looper
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.net.URLEncoder
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit

/**
 * OkHttp WebSocket 封装：GET /v1/push/stream?token=xxx
 *
 * 设计要点（docs/push-design.md §6/§7）：
 * 1. 心跳：OkHttp 协议层 pingInterval 30 秒 + 应用层每 30 秒发 {"type":"ping"}
 * 2. 断线重连：指数退避 1s / 2s / 4s / 8s / 16s / 30s（封顶 30 秒），连上后归零
 * 3. 服务端 close(4401) 表示 token 无效：停止自动重连，通知上层重新注册
 * 4. 所有回调切回主线程，PushService 不用自己处理线程
 */
class WsClient(
    private val config: ConfigStore,
    private val listener: Listener
) {

    /** 连接状态与消息回调（全部在主线程触发） */
    interface Listener {
        /** 正在连接；retry 为当前已重试次数（0 表示首次） */
        fun onConnecting(retry: Int)

        /** 连接成功（不补拉历史消息，只等之后的实时推送） */
        fun onConnected()

        /** 连接断开，message 里带退避说明 */
        fun onDisconnected(message: String)

        /** 令牌无效（WS 4401 / HTTP 401），需要重新注册 */
        fun onTokenInvalid(message: String)

        /** 收到一条推送 */
        fun onPush(message: PushMessage)
    }

    private val httpClient: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(CONNECT_TIMEOUT_SECONDS, TimeUnit.SECONDS)
        // WebSocket 必须关掉读超时，否则连接空闲时会被 OkHttp 断开；
        // 连接是否存活靠 30 秒 ping 心跳 + 服务端 pong 判定。
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .pingInterval(PING_INTERVAL_SECONDS, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    private val mainHandler = Handler(Looper.getMainLooper())
    private val scheduler: ScheduledExecutorService =
        Executors.newSingleThreadScheduledExecutor { runnable ->
            Thread(runnable, "wscf-ws-timer").apply { isDaemon = true }
        }
    private val reconnectLock = Any()

    @Volatile private var stopped = true
    @Volatile private var webSocket: WebSocket? = null
    @Volatile private var activeToken: String? = null
    @Volatile private var reconnectTask: ScheduledFuture<*>? = null
    @Volatile private var heartbeatTask: ScheduledFuture<*>? = null
    private var retryCount = 0

    /** 启动（幂等）：token 没变且已有连接时直接复用 */
    fun start() {
        val token = config.token
        if (token.isNullOrBlank()) {
            mainHandler.post { listener.onTokenInvalid("本机没有设备令牌，请先注册设备") }
            return
        }
        if (webSocket != null && activeToken == token) return
        cancelReconnect()
        closeSocket(CLOSE_NORMAL, "reconnect")
        stopped = false
        retryCount = 0
        connectOnce()
    }

    /** 重新连接（token 变更 / 用户重新注册后调用） */
    fun restart() {
        stop()
        start()
    }

    /** 主动停止：关闭连接且不再重连 */
    fun stop() {
        stopped = true
        cancelReconnect()
        stopHeartbeat()
        closeSocket(CLOSE_NORMAL, "client stop")
        retryCount = 0
        mainHandler.post { listener.onDisconnected("推送服务已停止") }
    }

    private fun connectOnce() {
        if (stopped) return
        val token = config.token
        if (token.isNullOrBlank()) {
            mainHandler.post { listener.onTokenInvalid("本机没有设备令牌，请先注册设备") }
            return
        }
        val url = buildStreamUrl(config.serverUrl, token)
        Log.i(TAG, "连接 WS：" + maskUrl(url))
        activeToken = token
        mainHandler.post { listener.onConnecting(retryCount) }
        val request = Request.Builder().url(url).build()
        webSocket = httpClient.newWebSocket(request, socketListener)
    }

    /** 把 serverUrl 转成 ws/wss 地址并拼上 token 查询参数 */
    private fun buildStreamUrl(serverUrl: String, token: String): String {
        val base = ConfigStore.normalizeUrl(serverUrl)
        val wsBase = when {
            base.startsWith("https://") -> "wss://" + base.removePrefix("https://")
            base.startsWith("http://") -> "ws://" + base.removePrefix("http://")
            else -> "ws://" + base
        }
        return wsBase + "/v1/push/stream?token=" + URLEncoder.encode(token, "UTF-8")
    }

    private fun scheduleReconnect(reason: String) {
        if (stopped) return
        synchronized(reconnectLock) {
            if (stopped) return
            val pending = reconnectTask
            if (pending != null && !pending.isDone) return
            val delaySeconds = backoffSeconds(retryCount)
            retryCount += 1
            val attempt = retryCount
            val text = reason + "；" + delaySeconds + " 秒后重连（第 " + attempt + " 次）"
            Log.w(TAG, text)
            mainHandler.post { listener.onDisconnected(text) }
            reconnectTask = scheduler.schedule(
                { mainHandler.post { connectOnce() } },
                delaySeconds,
                TimeUnit.SECONDS
            )
        }
    }

    private fun cancelReconnect() {
        synchronized(reconnectLock) {
            reconnectTask?.cancel(false)
            reconnectTask = null
        }
    }

    private fun closeSocket(code: Int, reason: String) {
        val socket = webSocket
        webSocket = null
        activeToken = null
        socket?.close(code, reason)
    }

    /** 应用层心跳：每 30 秒发一条 {"type":"ping"}（中心 WS 循环会忽略它） */
    private fun startHeartbeat() {
        stopHeartbeat()
        heartbeatTask = scheduler.scheduleAtFixedRate({
            val socket = webSocket
            if (!stopped && socket != null) {
                val ping = JSONObject()
                    .put("type", "ping")
                    .put("ts", System.currentTimeMillis())
                    .toString()
                if (!socket.send(ping)) {
                    Log.w(TAG, "应用层心跳发送失败，连接可能已断开")
                }
            }
        }, PING_INTERVAL_SECONDS, PING_INTERVAL_SECONDS, TimeUnit.SECONDS)
    }

    private fun stopHeartbeat() {
        heartbeatTask?.cancel(false)
        heartbeatTask = null
    }

    private fun handleTerminated(code: Int, reason: String) {
        webSocket = null
        activeToken = null
        stopHeartbeat()
        if (stopped) return
        if (code == CLOSE_TOKEN_INVALID) {
            handleTokenInvalid("设备令牌已失效（WS 关闭码 4401），请重新注册设备")
            return
        }
        val suffix = if (reason.isNotBlank()) " reason=" + reason else ""
        scheduleReconnect("连接已断开 code=" + code + suffix)
    }

    private fun handleTokenInvalid(message: String) {
        // 令牌无效时不再自动重连，等用户在 App 里重新注册
        stopped = true
        cancelReconnect()
        stopHeartbeat()
        closeSocket(CLOSE_NORMAL, "invalid token")
        Log.w(TAG, message)
        mainHandler.post { listener.onTokenInvalid(message) }
    }

    private fun handleText(text: String) {
        Log.d(TAG, "WS 收到：" + text.take(512))
        val json = runCatching { JSONObject(text) }.getOrNull()
        if (json == null) {
            Log.w(TAG, "收到非 JSON 消息，忽略")
            return
        }
        when (json.optString("type")) {
            "clue.push" -> deliverPush(json)
            "ping" -> Log.d(TAG, "收到服务端应用层 ping")
            "pong" -> Log.d(TAG, "收到服务端应用层 pong")
            else -> {
                // 兼容：没有 type 但带 push_id 的消息
                if (json.has("push_id")) {
                    deliverPush(json)
                } else {
                    Log.d(TAG, "忽略未知类型消息")
                }
            }
        }
    }

    private fun deliverPush(json: JSONObject) {
        val message = PushMessage.fromJsonOrNull(json.toString())
        if (message == null) {
            Log.w(TAG, "推送缺少 push_id，忽略")
            return
        }
        mainHandler.post { listener.onPush(message) }
    }

    /** 日志里隐藏 token（只留前后各 4 位） */
    private fun maskUrl(url: String): String {
        val marker = "token="
        val index = url.indexOf(marker)
        if (index < 0) return url
        val head = url.substring(0, index + marker.length)
        val tail = url.substring(index + marker.length)
        val masked = if (tail.length <= 8) {
            "****"
        } else {
            tail.substring(0, 4) + "****" + tail.substring(tail.length - 4)
        }
        return head + masked
    }

    /** 指数退避：1 / 2 / 4 / 8 / 16 / 30（封顶）秒 */
    private fun backoffSeconds(retry: Int): Long {
        val seconds = when (retry) {
            0 -> 1L
            1 -> 2L
            2 -> 4L
            3 -> 8L
            4 -> 16L
            else -> MAX_BACKOFF_SECONDS
        }
        return minOf(seconds, MAX_BACKOFF_SECONDS)
    }

    private val socketListener = object : WebSocketListener() {

        override fun onOpen(webSocket: WebSocket, response: Response) {
            Log.i(TAG, "WS 已连接")
            retryCount = 0
            startHeartbeat()
            mainHandler.post { listener.onConnected() }
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            handleText(text)
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            // 服务端发起关闭：先按协议回一个正常关闭帧，再按业务码处理
            webSocket.close(CLOSE_NORMAL, null)
            handleTerminated(code, reason)
        }

        override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
            handleTerminated(code, reason)
        }

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            val httpCode = response?.code ?: 0
            val detail = t.message ?: t.javaClass.simpleName
            Log.w(TAG, "WS 连接失败：http=" + httpCode + " " + detail)
            webSocket.cancel()
            stopHeartbeat()
            if (httpCode == 401) {
                handleTokenInvalid("WebSocket 鉴权失败（HTTP 401），请重新注册设备")
                return
            }
            scheduleReconnect("连接失败：" + detail)
        }
    }

    companion object {
        private const val TAG = "WsClient"

        /** 30 秒心跳（协议层 ping + 应用层 ping 都用这个间隔） */
        private const val PING_INTERVAL_SECONDS = 30L
        private const val CONNECT_TIMEOUT_SECONDS = 10L

        /** 重连退避封顶 30 秒 */
        private const val MAX_BACKOFF_SECONDS = 30L
        private const val CLOSE_NORMAL = 1000

        /** 服务端约定：令牌无效时的 WebSocket 关闭码 */
        const val CLOSE_TOKEN_INVALID = 4401
    }
}
