package com.wscf.push

import org.json.JSONArray
import org.json.JSONObject

/**
 * 一条推送消息，字段对应 docs/push-design.md §6「推送消息结构」。
 *
 * 设计文档里的原始结构：
 * {
 *   "type": "clue.push", "push_id": "P-000123", "level": 1, "need_ack": true,
 *   "clue": { "clue_id": "C-000046", "risk_dir": "assault", "confidence": "high",
 *             "room": "cell-07", "ts": 1795603219000, "summary": "...",
 *             "evidence_brief": ["关键词「救命」", "整句转写：「...」"] },
 *   "ack_deadline_ms": 60000
 * }
 *
 * 兼容：旧版 HTTP 补拉记录把同一份内容放在 payload 里
 * （{push_id, level, payload: {...}}），fromJson 仍会自动取 payload 里的字段；
 * 现在手机端不再拉历史（连上只收 WS 实时 clue.push），保留解析只为容错。
 */
data class PushMessage(
    val type: String = "clue.push",
    val pushId: String = "",
    val level: Int = 0,
    val needAck: Boolean = false,
    val ackDeadlineMs: Long = 0L,
    val clueId: String = "",
    val riskDir: String = "",
    val confidence: String = "",
    val room: String = "",
    /** 节点编号（设计 §7 推送载荷里的 node_id）；房间为空时详情页与语音播报用它作为位置 */
    val nodeId: String = "",
    val ts: Long = 0L,
    val summary: String = "",
    val evidenceBrief: List<String> = emptyList()
) {

    /** 级别标签：L1 紧急 / L2 关注 / L3 仅记录（L3 按设计不推手机） */
    fun levelLabel(): String = when (level) {
        1 -> "L1 紧急"
        2 -> "L2 关注"
        3 -> "L3 记录"
        else -> "L" + level
    }

    /** risk_dir 中文标签，未知取值原样展示 */
    fun riskDirLabel(): String = when (riskDir.lowercase()) {
        "assault" -> "伤人风险"
        "suicide" -> "自杀风险"
        "self_harm" -> "自伤风险"
        "medical" -> "体征异常"
        "tamper" -> "设备防拆"
        "crowd" -> "群体事件"
        "fight" -> "冲突打架"
        "abnormal" -> "行为异常"
        else -> if (riskDir.isBlank()) "风险线索" else riskDir
    }

    /** confidence 中文标签 */
    fun confidenceLabel(): String = when (confidence.lowercase()) {
        "high" -> "高置信"
        "medium", "mid" -> "中置信"
        "low" -> "低置信"
        else -> confidence
    }

    /** 位置文案：优先房间名 room，房间为空回退节点编号 node_id */
    fun locationText(): String = firstNonBlank(room, nodeId)

    /**
     * 序列化成原始推送载荷 JSON。
     *
     * 通知点击打开详情页时，把整条载荷作为 push_payload 放进 Intent，
     * PushDetailActivity 再用 fromJsonOrNull() 解析出同样的字段展示。
     */
    fun toJson(): String {
        val clue = JSONObject()
            .put("clue_id", clueId)
            .put("risk_dir", riskDir)
            .put("confidence", confidence)
            .put("room", room)
            .put("node_id", nodeId)
            .put("ts", ts)
            .put("summary", summary)
        val evidence = JSONArray()
        for (item in evidenceBrief) evidence.put(item)
        clue.put("evidence_brief", evidence)
        return JSONObject()
            .put("type", type)
            .put("push_id", pushId)
            .put("level", level)
            .put("need_ack", needAck)
            .put("ack_deadline_ms", ackDeadlineMs)
            .put("clue", clue)
            .toString()
    }

    companion object {
        /** 设计 §6 默认签收时限：L1 60 秒（中心未给 ack_deadline_ms 时使用） */
        const val DEFAULT_ACK_DEADLINE_MS = 60_000L

        /** 从文本解析，失败返回 null，不抛异常 */
        fun fromJsonOrNull(text: String): PushMessage? =
            runCatching { fromJson(JSONObject(text)) }.getOrNull()

        /** 从 JSON 对象解析；缺少 push_id 视为非法消息返回 null */
        fun fromJson(root: JSONObject): PushMessage? {
            val body = pickBody(root)
            val pushId = firstNonBlank(
                root.optString("push_id", ""),
                body.optString("push_id", "")
            )
            if (pushId.isBlank()) return null

            val type = firstNonBlank(
                body.optString("type", ""),
                root.optString("type", ""),
                "clue.push"
            )
            // 外层（旧补拉记录）优先，其次 payload 里
            val level = if (root.has("level")) root.optInt("level", 0) else body.optInt("level", 0)
            val needAck =
                if (root.has("need_ack")) root.optBoolean("need_ack", false)
                else body.optBoolean("need_ack", false)
            val deadline =
                if (root.has("ack_deadline_ms")) root.optLong("ack_deadline_ms", 0L)
                else body.optLong("ack_deadline_ms", 0L)
            val clue = pickJsonObject(body.optJSONObject("clue"), root.optJSONObject("clue"))

            return PushMessage(
                type = type,
                pushId = pushId,
                level = level,
                needAck = needAck,
                // L2 的 need_ack=false、deadline=0，这里补成 0 表示"无需签收"
                ackDeadlineMs = if (deadline > 0L) deadline else if (needAck) DEFAULT_ACK_DEADLINE_MS else 0L,
                clueId = firstNonBlank(clue.optString("clue_id", ""), body.optString("clue_id", "")),
                riskDir = clue.optString("risk_dir", ""),
                confidence = clue.optString("confidence", ""),
                room = clue.optString("room", ""),
                nodeId = clue.optString("node_id", ""),
                ts = clue.optLong("ts", 0L),
                summary = clue.optString("summary", ""),
                evidenceBrief = parseEvidence(clue)
            )
        }

        private fun pickBody(root: JSONObject): JSONObject {
            // 旧补拉记录：payload 是对象
            root.optJSONObject("payload")?.let { return it }
            // 有的实现把 payload 存成 JSON 文本
            val text = root.optString("payload", "")
            if (text.trimStart().startsWith("{")) {
                runCatching { JSONObject(text) }.getOrNull()?.let { return it }
            }
            return root
        }

        private fun pickJsonObject(vararg candidates: JSONObject?): JSONObject {
            for (candidate in candidates) {
                if (candidate != null) return candidate
            }
            return JSONObject()
        }

        private fun parseEvidence(clue: JSONObject): List<String> {
            val array: JSONArray = clue.optJSONArray("evidence_brief") ?: return emptyList()
            val list = ArrayList<String>(array.length())
            for (index in 0 until array.length()) {
                val item = array.optString(index, "")
                if (item.isNotBlank()) list.add(item)
            }
            return list
        }
    }
}
