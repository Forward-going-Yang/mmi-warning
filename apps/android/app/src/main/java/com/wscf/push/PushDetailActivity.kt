package com.wscf.push

import android.os.Bundle
import android.view.View
import android.widget.Button
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * 推送详情页：从通知点击进入，展示一条线索推送的完整字段，并支持在页面内签收 / 忽略。
 *
 * 数据来源：Intent extra [EXTRA_PUSH_PAYLOAD]，即 NotificationHelper 放入的推送载荷 JSON
 * （PushMessage.toJson() 生成，与中心 /v1/push/stream 的 clue.push 同构）。
 * 解析失败只显示错误文案，不崩溃，也不让用户误操作（签收按钮置灰）。
 *
 * 签收 / 忽略复用 AckApi（POST /v1/push/{push_id}/ack），成功后撤掉对应通知并关闭本页。
 */
class PushDetailActivity : AppCompatActivity() {

    private lateinit var config: ConfigStore

    private lateinit var tvError: TextView
    private lateinit var tvLevel: TextView
    private lateinit var tvConfidence: TextView
    private lateinit var tvRisk: TextView
    private lateinit var tvLocation: TextView
    private lateinit var tvTime: TextView
    private lateinit var tvPushId: TextView
    private lateinit var tvClueId: TextView
    private lateinit var tvSummary: TextView
    private lateinit var tvEvidence: TextView
    private lateinit var btnAccept: Button
    private lateinit var btnDismiss: Button

    /** 当前展示的推送；解析失败时为 null */
    private var message: PushMessage? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_push_detail)
        config = ConfigStore(this)

        bindViews()
        setupActions()
        render(intent?.getStringExtra(EXTRA_PUSH_PAYLOAD).orEmpty())
    }

    private fun bindViews() {
        tvError = findViewById(R.id.tv_detail_error)
        tvLevel = findViewById(R.id.tv_detail_level)
        tvConfidence = findViewById(R.id.tv_detail_confidence)
        tvRisk = findViewById(R.id.tv_detail_risk)
        tvLocation = findViewById(R.id.tv_detail_location)
        tvTime = findViewById(R.id.tv_detail_time)
        tvPushId = findViewById(R.id.tv_detail_push_id)
        tvClueId = findViewById(R.id.tv_detail_clue_id)
        tvSummary = findViewById(R.id.tv_detail_summary)
        tvEvidence = findViewById(R.id.tv_detail_evidence)
        btnAccept = findViewById(R.id.btn_detail_accept)
        btnDismiss = findViewById(R.id.btn_detail_dismiss)
    }

    private fun setupActions() {
        btnAccept.setOnClickListener { submitAck(AckApi.ACTION_ACCEPT) }
        btnDismiss.setOnClickListener { submitAck(AckApi.ACTION_DISMISS) }
    }

    /** 解析 payload 并渲染；任何异常都落到错误文案，界面不崩溃 */
    private fun render(payload: String) {
        if (payload.isBlank()) {
            showError(getString(R.string.detail_error_payload_missing))
            return
        }
        val parsed = PushMessage.fromJsonOrNull(payload)
        if (parsed == null) {
            showError(getString(R.string.detail_error_payload_invalid))
            return
        }
        message = parsed
        hideError()

        tvLevel.text = parsed.levelLabel()
        tvLevel.setTextColor(
            ContextCompat.getColor(
                this,
                when (parsed.level) {
                    1 -> R.color.wscf_l1
                    2 -> R.color.wscf_l2
                    else -> R.color.wscf_text_primary
                }
            )
        )
        tvConfidence.text = parsed.confidenceLabel().ifBlank { getString(R.string.detail_empty) }
        tvRisk.text = parsed.riskDirLabel().ifBlank { getString(R.string.detail_empty) }
        tvLocation.text = parsed.locationText().ifBlank { getString(R.string.detail_location_unknown) }
        tvTime.text = formatTime(parsed.ts)
        tvPushId.text = parsed.pushId.ifBlank { getString(R.string.detail_empty) }
        tvClueId.text = parsed.clueId.ifBlank { getString(R.string.detail_empty) }
        tvSummary.text = parsed.summary.ifBlank { getString(R.string.detail_summary_empty) }
        tvEvidence.text = if (parsed.evidenceBrief.isEmpty()) {
            getString(R.string.detail_evidence_empty)
        } else {
            parsed.evidenceBrief.joinToString("\n") { "· " + it }
        }

        val canAck = parsed.pushId.isNotBlank()
        btnAccept.isEnabled = canAck
        btnDismiss.isEnabled = canAck
        if (!canAck) showError(getString(R.string.detail_ack_no_push))
    }

    /** 调 AckApi 签收 / 忽略；成功后撤通知、提示并关闭页面 */
    private fun submitAck(action: String) {
        val current = message
        if (current == null) {
            showError(getString(R.string.detail_error_payload_invalid))
            return
        }
        if (current.pushId.isBlank()) {
            showError(getString(R.string.detail_ack_no_push))
            return
        }
        // 固定演示身份兜底：没有登录态、staff_id 还没写回时也能签收
        val staffId = config.staffId.orEmpty().ifBlank { ConfigStore.DEMO_STAFF_ID }
        config.staffId = staffId

        btnAccept.isEnabled = false
        btnDismiss.isEnabled = false
        hideError()
        // 鉴权由 ApiClient 统一加 X-Service-Token，不需要 JWT / authToken
        AckApi.ack(config.serverUrl, current.pushId, staffId, action, "") { result ->
            result.onSuccess {
                NotificationHelper(this).cancel(current.pushId)
                val text = getString(
                    if (action == AckApi.ACTION_ACCEPT) {
                        R.string.detail_ack_ok_accept
                    } else {
                        R.string.detail_ack_ok_dismiss
                    }
                )
                Toast.makeText(this, text, Toast.LENGTH_SHORT).show()
                finish()
            }.onFailure { error ->
                btnAccept.isEnabled = true
                btnDismiss.isEnabled = true
                val detail = error.message ?: getString(R.string.error_unknown)
                showError(getString(R.string.detail_ack_failed) + detail)
            }
        }
    }

    /** 时间戳（毫秒）格式化；缺失时用当前时间兜底 */
    private fun formatTime(ts: Long): String {
        val millis = if (ts > 0L) ts else System.currentTimeMillis()
        return SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.CHINA).format(Date(millis))
    }

    private fun showError(text: String) {
        tvError.text = text
        tvError.visibility = View.VISIBLE
        if (message == null) {
            btnAccept.isEnabled = false
            btnDismiss.isEnabled = false
        }
    }

    private fun hideError() {
        tvError.visibility = View.GONE
    }

    companion object {
        /** 通知点击时携带的推送载荷 JSON（与 NotificationHelper 约定） */
        const val EXTRA_PUSH_PAYLOAD = "push_payload"
    }
}
