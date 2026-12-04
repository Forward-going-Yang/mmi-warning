package com.wscf.push

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.widget.Button
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat

/**
 * 唯一页面（启动页）：单身份演示 App，没有登录页。
 *
 * 流程（用户零操作）：
 * 1. [ConfigStore.adoptDemoIdentity] 固定身份 staff_id=900003（值班民警，在岗），
 *    若发现旧身份 / 旧令牌（例如老版本以 900001 登录留下的 device token）则清掉；
 * 2. 绑定视图 -> 展示固定身份卡 / 连接状态 / 设备信息 / 通知权限；
 * 3. Android 13+ 申请 POST_NOTIFICATIONS（不再「问过一次就不再问」）；
 * 4. 需要重注册则自动调 /v1/devices/register（带 X-Service-Token 旁路，不需要 JWT），
 *    注册成功自动拉起 PushService；已注册则直接拉起 PushService。
 *
 * 排障按钮「重新注册并重连」：清本地 token -> 重新注册 -> 让服务用新 token 重连。
 */
class MainActivity : AppCompatActivity() {

    /** 本地配置（服务器地址 / token / staff_id / device_id） */
    private lateinit var config: ConfigStore

    private lateinit var tvIdentity: TextView
    private lateinit var tvStatus: TextView
    private lateinit var tvDeviceId: TextView
    private lateinit var tvTokenInfo: TextView
    private lateinit var tvPermissionHint: TextView
    private lateinit var btnRegister: Button
    private lateinit var btnGrant: Button

    /** 是否正在注册（防止连点重复注册） */
    private var registering = false

    /** PushState 回调（主线程触发，直接刷 UI） */
    private val statusListener: (String) -> Unit = { text -> tvStatus.text = text }

    /**
     * Android 13+ 通知权限申请结果。
     * 必须用 registerForActivityResult 注册（属性初始化阶段完成，早于 onCreate）。
     */
    private val notificationPermissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
            refreshPermissionHint()
            if (!granted) {
                Toast.makeText(
                    this,
                    getString(R.string.hint_notification_missing),
                    Toast.LENGTH_LONG
                ).show()
            }
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        config = ConfigStore(this)
        bindViews()
        setupActions()

        // 先固定身份：老版本残留的 900001 + 旧 device token 必须在这里清掉
        val needsRegister = config.adoptDemoIdentity()
        renderIdentity()
        updateDeviceInfo()
        updateTokenInfo()
        refreshPermissionHint()
        tvStatus.text = PushState.status
        handleOpenFromPush(intent)

        // Android 13+ 主动申请通知权限（用户拒绝后仍可通过下方按钮去系统设置开启）
        requestNotificationPermissionOnLaunch()

        if (needsRegister || !config.isRegistered()) {
            registerDevice(autoStartService = true)
        } else {
            // 已注册：直接恢复推送连接，用户零操作
            startPushService()
        }
    }

    /** 绑定 activity_main.xml 里的控件（id 与布局保持一致） */
    private fun bindViews() {
        tvIdentity = findViewById(R.id.tv_identity)
        tvStatus = findViewById(R.id.tv_status)
        tvDeviceId = findViewById(R.id.tv_device_id)
        tvTokenInfo = findViewById(R.id.tv_token_info)
        tvPermissionHint = findViewById(R.id.tv_permission_hint)
        btnRegister = findViewById(R.id.btn_register)
        btnGrant = findViewById(R.id.btn_grant)
    }

    private fun setupActions() {
        btnRegister.setOnClickListener { reRegisterAndReconnect() }
        btnGrant.setOnClickListener { onGrantClicked() }
    }

    /** 固定身份卡：演示值班员 · 值班民警 · 警号 900003 · 在岗 */
    private fun renderIdentity() {
        tvIdentity.text = getString(
            R.string.identity_card_format,
            ConfigStore.DEMO_STAFF_NAME,
            ConfigStore.DEMO_STAFF_ROLE,
            ConfigStore.DEMO_STAFF_ID
        )
    }

    /**
     * 注册设备：固定身份 + 服务令牌旁路，成功后自动启动前台推送服务。
     * 不依赖 authToken / 登录态；staffId 缺失时回退 DEMO_STAFF_ID。
     */
    private fun registerDevice(autoStartService: Boolean) {
        if (registering) return
        val staffId = config.staffId.orEmpty().ifBlank { ConfigStore.DEMO_STAFF_ID }
        config.staffId = staffId
        registering = true
        btnRegister.isEnabled = false
        tvStatus.text = getString(R.string.status_registering, staffId)

        RegisterApi.register(
            serverUrl = config.serverUrl,
            staffId = staffId,
            deviceName = RegisterApi.defaultDeviceName()
        ) { result ->
            // ApiClient.deliver 已切回主线程，可以直接改 UI
            registering = false
            btnRegister.isEnabled = true
            result.onSuccess { registered ->
                config.saveRegistration(
                    token = registered.token,
                    staffId = registered.staffId ?: staffId,
                    deviceId = registered.deviceId
                )
                updateTokenInfo()
                updateDeviceInfo()
                tvStatus.text = getString(R.string.status_register_ok)
                Toast.makeText(this, getString(R.string.status_register_ok), Toast.LENGTH_SHORT)
                    .show()
                if (autoStartService) startPushService()
            }.onFailure { error ->
                val detail = error.message ?: getString(R.string.error_unknown)
                tvStatus.text = getString(R.string.status_register_failed) + detail
                Toast.makeText(
                    this,
                    getString(R.string.status_register_failed) + detail,
                    Toast.LENGTH_LONG
                ).show()
            }
        }
    }

    /**
     * 排障：清掉本地令牌与设备号 -> 重新注册 -> 让服务用新 token 重连。
     * 用于换了中心库 / 设备令牌失效 / 中心日志里 staff 不对的场景。
     */
    private fun reRegisterAndReconnect() {
        config.clearToken()
        config.clearDeviceId()
        config.staffId = ConfigStore.DEMO_STAFF_ID
        updateTokenInfo()
        updateDeviceInfo()
        registerDevice(autoStartService = true)
    }

    /** 请求通知权限（Android 13+；已授权则什么都不做） */
    private fun requestNotificationPermissionOnLaunch() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        if (notificationPermissionGranted()) return
        notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
    }

    /** 点「开启通知权限 / 打开通知设置」按钮 */
    private fun onGrantClicked() {
        if (!notificationPermissionGranted()) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
                shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS)
            ) {
                // 用户拒绝过一次但仍可再次弹窗：再申请一次
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
                return
            }
            // 已被永久拒绝（系统不再弹窗）或 Android 12 及以下：只能引导去系统设置
            openNotificationSettings()
            return
        }
        // 已授权：按钮变成「打开通知设置」，方便检查渠道是否被单独关掉
        openNotificationSettings()
    }

    private fun openNotificationSettings() {
        // Android 8.0+ 有「应用通知设置」页，直接跳过去；7.x 退到应用详情页
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val notificationSettings = Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                .putExtra(Settings.EXTRA_APP_PACKAGE, packageName)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            try {
                startActivity(notificationSettings)
                return
            } catch (error: Exception) {
                // 个别 ROM 没有该页面，继续走下面的兜底
            }
        }
        val appDetails = Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS)
            .setData(Uri.fromParts("package", packageName, null))
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        try {
            startActivity(appDetails)
        } catch (error: Exception) {
            Toast.makeText(
                this,
                getString(R.string.hint_open_notification_settings),
                Toast.LENGTH_LONG
            ).show()
        }
    }

    /** 通知权限是否可用：13+ 看运行时权限，所有版本再看系统通知总开关 */
    private fun notificationPermissionGranted(): Boolean {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) return false
        }
        return NotificationManagerCompat.from(this).areNotificationsEnabled()
    }

    private fun refreshPermissionHint() {
        val granted = notificationPermissionGranted()
        tvPermissionHint.text = getString(
            if (granted) R.string.hint_notification_granted else R.string.hint_notification_missing
        )
        btnGrant.text = getString(
            if (granted) R.string.btn_notification_settings else R.string.btn_grant_notification
        )
    }

    /** 启动前台推送服务（Intent action = PushService.ACTION_START） */
    private fun startPushService() {
        if (!config.isRegistered()) {
            Toast.makeText(this, getString(R.string.hint_need_register), Toast.LENGTH_LONG).show()
            return
        }
        val intent = Intent(this, PushService::class.java).setAction(PushService.ACTION_START)
        try {
            // Android 8+ 必须用 startForegroundService 启动带常驻通知的服务
            ContextCompat.startForegroundService(this, intent)
            tvStatus.text = getString(R.string.status_service_starting)
        } catch (error: Exception) {
            tvStatus.text = getString(R.string.status_service_failed) +
                (error.message ?: getString(R.string.error_unknown))
        }
    }

    /**
     * 点通知打开 App 时 NotificationHelper 会带 EXTRA_PUSH_ID。
     * 这里只提示单号，方便和中心日志对照；签收仍由详情页 / 通知按钮完成。
     */
    private fun handleOpenFromPush(intent: Intent?) {
        val pushId = intent?.getStringExtra(EXTRA_PUSH_ID).orEmpty()
        if (pushId.isBlank()) return
        val text = getString(R.string.status_from_push) + pushId
        tvStatus.text = text
        Toast.makeText(this, text, Toast.LENGTH_LONG).show()
        // 消费掉 extra，避免屏幕旋转重建后重复提示
        intent?.removeExtra(EXTRA_PUSH_ID)
    }

    override fun onStart() {
        super.onStart()
        // 注册时立即回放当前状态（PushState 内部切主线程）
        PushState.addListener(statusListener)
    }

    override fun onStop() {
        super.onStop()
        PushState.removeListener(statusListener)
    }

    override fun onResume() {
        super.onResume()
        // 从系统设置页返回后刷新通知权限提示与令牌信息
        refreshPermissionHint()
        updateTokenInfo()
        updateDeviceInfo()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleOpenFromPush(intent)
    }

    /** 显示设备 ID（中心分配）与本机随机标识，排障时对日志用 */
    private fun updateDeviceInfo() {
        val parts = ArrayList<String>()
        val deviceId = config.deviceId
        if (!deviceId.isNullOrBlank()) {
            parts.add(getString(R.string.device_id_prefix) + deviceId)
        }
        parts.add(getString(R.string.client_id_prefix) + config.clientId)
        tvDeviceId.text = parts.joinToString(" · ")
    }

    /** 显示令牌（打码），token 等于设备身份证，界面上不要全文显示 */
    private fun updateTokenInfo() {
        val token = config.token
        tvTokenInfo.text = if (token.isNullOrBlank()) {
            getString(R.string.token_none)
        } else {
            getString(R.string.token_prefix) + maskToken(token)
        }
    }

    private fun maskToken(token: String): String =
        if (token.length <= 12) "****" else token.substring(0, 8) + "……" + token.substring(token.length - 6)

    companion object {
        /** 通知点开时携带的推送单号（NotificationHelper 里读取本常量） */
        const val EXTRA_PUSH_ID = "extra_push_id"
    }
}
