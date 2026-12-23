// XIAO ESP32S3 Sense —— 监所音频感知节点固件（骨架，待硬件联调）
//
// 对应 docs/node-integration.md：
//   1) 能量双门限触发；2) 触发前 2 秒环形缓冲；3) 首传 4 秒；
//   4) 收到 need_extended 后续传（静音满 2 秒收尾，60 秒仅硬上限）；5) 断网重试；6) 心跳（预留）
//
// 依赖：Arduino-ESP32 core 3.x（ESP_I2S.h）、WiFi、HTTPClient、mbedtls
// 麦克风：XIAO ESP32S3 Sense 板载 PDM 麦克风，CLK=42 / DATA=41

#include <WiFi.h>
#include <HTTPClient.h>
#include <ESP_I2S.h>
#include <mbedtls/base64.h>
#include <esp_heap_caps.h>
#include <esp_task_wdt.h>
#include <WebServer.h>   // 板载 HTTP 状态页（ESP32 没有 SSH，用 /status 代替）

// ---------------- 配置 ----------------
static const char *WIFI_SSID = "xb";
static const char *WIFI_PASS = "xb123456!";
static const char *EDGE_URL  = "http://192.168.1.156:8765/v1/node/audio";
static const char *NODE_ID   = "cell-07-bed-01";

#define SAMPLE_RATE      16000
#define FRAME_MS         20
#define FRAME_SAMPLES    (SAMPLE_RATE * FRAME_MS / 1000)
#define PRE_ROLL_MS      2000     // 触发前保留
#define POST_ROLL_MS     2000     // 触发后至少录满
#define PRIMARY_MS       (PRE_ROLL_MS + POST_ROLL_MS)   // 4 秒首传
#define MAX_CLIP_MS      60000    // 首传 + 续传上限
#define TRIGGER_DBFS     -55.0f   // 触发门限（实测现场语音 RMS 约 -45 dBFS，-40 基本收不到）
#define RELEASE_DBFS     -60.0f   // 释放门限（迟滞）
#define RELEASE_FRAMES   100      // 连续 2 秒静音就收尾并发送（60 秒只是硬上限）
#define TRIGGER_FRAMES   3        // 连续 3 帧（60ms）超限才触发，防咳嗽/关门误报

#define RING_SAMPLES     (SAMPLE_RATE * PRE_ROLL_MS / 1000)
#define MAX_SAMPLES      (SAMPLE_RATE * MAX_CLIP_MS / 1000)

// ---------------- 采集模式（2026-11-30）----------------
// STREAM_MODE=1：节点只做"持续采集 + 每 4 秒分片上传"，有没有关键词/声学事件、
//                要不要报中心，全部交给边缘盒判断（推荐：演示、有线供电点位）。
// STREAM_MODE=0：回退旧的"本地能量触发才发 4 秒"（电池点位/弱网，覆盖率会下降）。
#define STREAM_MODE      1
#define CHUNK_MS         4000
#define CHUNK_SAMPLES    (SAMPLE_RATE * CHUNK_MS / 1000)
// 流式模式用固定数字增益，不做 AGC 归一化：
// AGC 会把底噪也拉到 -20 dBFS，边缘就无法用能量区分"有人说话"和"只有风扇声"。
#define FIXED_GAIN       4.0f

I2SClass i2s;   // core 4.0.0 的 ESP_I2S 库只提供 I2SClass，需自行实例化
static int16_t *g_ring = nullptr;      // 环形缓冲（PSRAM）
static int16_t *g_clip = nullptr;      // 触发后的片段（PSRAM）
static size_t g_ring_w = 0;
static size_t g_clip_len = 0;
static bool g_capturing = false;
static int g_quiet = 0;
static volatile bool g_wifi_ok = false;
static uint32_t g_seq = 0;
static volatile int g_trigger_hint = 0;   // 流式模式下只作提示：本片是否比底噪高（不决定发不发）
static int g_streak = 0;                  // 连续超触发门限的帧数（仅用于 trigger_hint）
static uint32_t g_chunks = 0;             // 流式模式累计切片数
static unsigned long g_last_retry = 0;
static float g_floor_db = -60.0f;        // 自适应底噪（慢升快降）
static bool g_primary_sent = false;      // 本段是否已发首传
static bool g_need_ext = false;          // 边缘是否要求续传
static size_t g_prim_samples = 0;        // 首传样本数（续传从这之后开始）
static char g_rid[48] = {0};             // 边缘返回的 request_id
static uint32_t g_triggers = 0;          // 累计触发次数
static uint32_t g_uploads = 0;           // 累计成功上报次数
static int g_last_code = 0;              // 最近一次 HTTP 状态码
static volatile bool g_rec_enabled = true;  // 远程录音开关：/recording?enabled=0|1（false 时只读麦克风不上传）
static WebServer g_web(80);              // 状态页：http://<板子IP>/status

// ---------------- 异步上传（双核）----------------
// 采集在 core1（loop 默认核），上传在 core0 独立任务；队列移交 buffer 所有权，无需共享锁。
struct UploadJob {
  int16_t *pcm;          // PSRAM 里的音频副本（上传完由上传任务释放）
  size_t   n;            // 样本数
  float    energy_db;    // 增益前的真实电平（dBFS），用于上报与现场排障
  bool     extended;     // false=首传, true=续传
  char     rid[48];      // 续传时带 request_id
  volatile bool done;    // 上传任务完成后置 true
  volatile bool ok;      // 是否成功
  volatile bool need_ext;// 首传响应里的 need_extended
  volatile int  code;    // HTTP 状态码
  volatile bool auto_free; // true=上传任务自己释放本结构（流式模式，主循环不回收句柄）
};
static QueueHandle_t g_up_q = nullptr;
static volatile uint32_t g_up_dropped = 0;   // 队列满导致的丢弃数
static uint32_t g_last_primary_samples = 0;

static void upload_task(void *arg) {
  (void)arg;
  UploadJob *job = nullptr;
  for (;;) {
    if (xQueueReceive(g_up_q, &job, portMAX_DELAY) != pdTRUE || !job) continue;
    bool need = false;
    char rid[48] = {0};
    bool ok;
    // 断网时等 WiFi 恢复（最多 30 s）再发，不再把整段丢掉
    for (int i = 0; i < 60 && !g_wifi_ok; i++) delay(500);
    if (job->extended) {
      ok = post_pcm(job->pcm, job->n, "extended", job->rid, nullptr, nullptr, 0, job->energy_db);
      for (int i = 0; i < 3 && !ok; i++) {
        delay(1000);
        ok = post_pcm(job->pcm, job->n, "extended", job->rid, nullptr, nullptr, 0, job->energy_db);
      }
    } else {
      ok = post_pcm(job->pcm, job->n, "primary", "", &need, rid, sizeof(rid), job->energy_db);
      for (int i = 0; i < 3 && !ok; i++) {
        delay(1000);
        ok = post_pcm(job->pcm, job->n, "primary", "", &need, rid, sizeof(rid), job->energy_db);
      }
      if (ok) memcpy(job->rid, rid, sizeof(job->rid) - 1);
      job->need_ext = need;
    }
    job->ok = ok;
    job->code = g_last_code;
    if (job->pcm) free(job->pcm);
    job->pcm = nullptr;
    if (job->auto_free) {
      free(job);            // 流式模式：主循环不持有句柄，由上传任务自行回收
    } else {
      job->done = true;
    }
  }
}

static UploadJob *enqueue_clip(const int16_t *src, size_t n, bool extended, const char *rid,
                             float energy_db, bool auto_free = false) {
  // 注意：不在这里按 WiFi 状态丢弃——上传任务会等 WiFi 恢复再发。
  // 只有队列满才丢（保护内存），并计数 g_up_dropped。
  UploadJob *job = (UploadJob *)heap_caps_malloc(sizeof(UploadJob), MALLOC_CAP_SPIRAM);
  int16_t *copy = (int16_t *)heap_caps_malloc(n * sizeof(int16_t), MALLOC_CAP_SPIRAM);
  if (!job || !copy) {
    if (job) free(job);
    if (copy) free(copy);
    Serial.println("[http] 内存不足，丢弃本段");
    return nullptr;
  }
  memcpy(copy, src, n * sizeof(int16_t));
  memset(job, 0, sizeof(UploadJob));
  job->pcm = copy;
  job->n = n;
  job->energy_db = energy_db;
  job->extended = extended;
  job->auto_free = auto_free;
  if (rid) {
    strncpy(job->rid, rid, sizeof(job->rid) - 1);
  }
  if (xQueueSend(g_up_q, &job, 0) != pdTRUE) {
    g_up_dropped++;
    Serial.printf("[http] 上传队列满，丢弃本段（累计 %lu）\n", (unsigned long)g_up_dropped);
    free(copy);
    free(job);
    return nullptr;
  }
  return job;
}


// 2 阶巴特沃斯高通 150 Hz @16 kHz（去低频轰鸣/直流，抬人声）
struct Biquad { float b0, b1, b2, a1, a2, z1, z2; };
static Biquad g_hp = {0.9592031496f, -1.9184062993f, 0.9592031496f,
                      -1.9167412232f, 0.9200713754f, 0.0f, 0.0f};

static inline float hp_process(float x) {
  float y = g_hp.b0 * x + g_hp.z1;
  g_hp.z1 = g_hp.b1 * x - g_hp.a1 * y + g_hp.z2;
  g_hp.z2 = g_hp.b2 * x - g_hp.a2 * y;
  return y;
}

// AGC：把片段整体拉到目标电平（-20 dBFS 左右），上限 8 倍增益
// 固定增益（流式模式用）：只放大、不归一化，保留片与片之间的电平差
static void apply_gain(int16_t *s, size_t n, float gain) {
  if (!n || gain == 1.0f) return;
  for (size_t i = 0; i < n; i++) {
    long v = (long)(s[i] * gain);
    if (v > 32767) v = 32767;
    if (v < -32768) v = -32768;
    s[i] = (int16_t)v;
  }
}

static void agc_normalize(int16_t *s, size_t n) {
  if (!n) return;
  double acc = 0.0;
  for (size_t i = 0; i < n; i++) { double v = s[i] / 32768.0; acc += v * v; }
  double rms = sqrt(acc / (double)n);
  if (rms < 1e-6) return;
  double gain = 0.1 / rms;
  if (gain < 1.0) gain = 1.0;
  if (gain > 8.0) gain = 8.0;
  Serial.printf("[dsp] RMS=%.1f dBFS，AGC 增益 %.2fx\n", 20.0 * log10(rms), gain);
  for (size_t i = 0; i < n; i++) {
    long v = (long)(s[i] * gain);
    if (v > 32767) v = 32767;
    if (v < -32768) v = -32768;
    s[i] = (int16_t)v;
  }
}

static inline float frame_dbfs(const int16_t *s, size_t n) {
  if (!n) return -120.0f;
  double acc = 0.0;
  for (size_t i = 0; i < n; i++) {
    double v = (double)s[i] / 32768.0;
    acc += v * v;
  }
  double rms = sqrt(acc / (double)n);
  return rms > 1e-9 ? 20.0f * log10f((float)rms) : -120.0f;
}

static void ring_push(const int16_t *s, size_t n) {
  for (size_t i = 0; i < n; i++) {
    g_ring[g_ring_w] = s[i];
    g_ring_w = (g_ring_w + 1) % RING_SAMPLES;
  }
}

static size_t ring_copy_ordered(int16_t *dst) {
  size_t tail = RING_SAMPLES - g_ring_w;
  memcpy(dst, g_ring + g_ring_w, tail * sizeof(int16_t));
  memcpy(dst + tail, g_ring, g_ring_w * sizeof(int16_t));
  return RING_SAMPLES;
}

static bool ensure_psram() {
  Serial.printf("[psram] heap8bit=%u spiram_total=%u spiram_free=%u\n",
                (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT),
                (unsigned)heap_caps_get_total_size(MALLOC_CAP_SPIRAM),
                (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
  if (!g_ring) g_ring = (int16_t *)heap_caps_malloc(RING_SAMPLES * sizeof(int16_t), MALLOC_CAP_SPIRAM);
  if (!g_clip) g_clip = (int16_t *)heap_caps_malloc(MAX_SAMPLES * sizeof(int16_t), MALLOC_CAP_SPIRAM);
  Serial.printf("[psram] ring=%p clip=%p (need ring=%u clip=%u bytes)\n",
                (void *)g_ring, (void *)g_clip,
                (unsigned)(RING_SAMPLES * sizeof(int16_t)),
                (unsigned)(MAX_SAMPLES * sizeof(int16_t)));
  return g_ring && g_clip;
}

static void wifi_task(void *) {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(true);   // 省电：modem sleep；上报前会自动唤醒
  while (true) {
    if (WiFi.status() != WL_CONNECTED) {
      g_wifi_ok = false;
      WiFi.begin(WIFI_SSID, WIFI_PASS);
      for (int i = 0; i < 40 && WiFi.status() != WL_CONNECTED; i++) delay(250);
      g_wifi_ok = (WiFi.status() == WL_CONNECTED);
      Serial.printf("[wifi] %s ip=%s\n", g_wifi_ok ? "ok" : "fail", WiFi.localIP().toString().c_str());
    } else {
      g_wifi_ok = true;
      delay(1000);
    }
    delay(500);
  }
}

// 发送一段 PCM16LE，返回 true 表示 HTTP 成功；need_extended/request_id 通过出参带回
static bool post_pcm(const int16_t *pcm, size_t n, const char *phase, const char *request_id,
                     bool *need_extended, char *out_request_id, size_t out_len,
                     float energy_db) {
  if (!g_wifi_ok) return false;
  size_t b64_len = 0;
  mbedtls_base64_encode(nullptr, 0, &b64_len, (const unsigned char *)pcm, n * sizeof(int16_t));
  char *b64 = (char *)heap_caps_malloc(b64_len + 4, MALLOC_CAP_SPIRAM);
  if (!b64) return false;
  if (mbedtls_base64_encode((unsigned char *)b64, b64_len + 4, &b64_len,
                            (const unsigned char *)pcm, n * sizeof(int16_t)) != 0) {
    free(b64);
    return false;
  }
  b64[b64_len] = 0;

  // 电平用"施加固定增益之前"的值上报：否则 edge/中心看到的永远是增益后的 -20 dBFS，
  // 现场无法判断到底是麦克风没收到声音，还是增益把噪声抬上来了。
  float dbfs = energy_db;
  // 请求体放在 PSRAM：4 秒 PCM 的 base64 约 171 KB，内部 RAM 只剩 ~279 KB，
  // 用 String 拼会直接撑爆；续传 60 秒更大，必须走 PSRAM。
  const size_t headroom = 400;
  char *body = (char *)heap_caps_malloc(b64_len + headroom, MALLOC_CAP_SPIRAM);
  if (!body) {
    free(b64);
    return false;
  }
  int written = 0;
  // ts 暂不发送（固件未做 SNTP，millis() 会被中心误判成 1970 年 → 夜间 → 误升 L2）；
  // 省略后由边缘用收到时刻打时间戳。
  written += snprintf(body + written, b64_len + headroom - written,
                      "{\"node_id\":\"%s\",\"energy_db\":%.2f,",
                      NODE_ID, dbfs);
  written += snprintf(body + written, b64_len + headroom - written,
                      "\"sample_rate\":16000,\"channels\":1,\"audio_format\":\"pcm_s16le\","
                      );
  written += snprintf(body + written, b64_len + headroom - written,
                      "\"phase\":\"%s\",\"supports_continuation\":%s",
                      phase, STREAM_MODE ? "false" : "true");
  if (request_id && request_id[0]) {
    written += snprintf(body + written, b64_len + headroom - written,
                        ",\"request_id\":\"%s\"", request_id);
  }
  written += snprintf(body + written, b64_len + headroom - written,
                      ",\"meta\":{\"firmware\":\"xiao-node-0.3\",\"trigger_hint\":%d},\"audio_b64\":\"",
                      g_trigger_hint ? 1 : 0);
  memcpy(body + written, b64, b64_len);
  written += (int)b64_len;
  free(b64);
  body[written++] = '"';
  body[written++] = '}';
  body[written] = 0;

  HTTPClient http;
  http.setTimeout(20000);
  if (!http.begin(EDGE_URL)) { free(body); return false; }
  http.addHeader("Content-Type", "application/json");
  int code = http.POST((uint8_t *)body, (size_t)written);
  g_last_code = code;
  String resp = (code > 0) ? http.getString() : String();
  http.end();
  size_t sent_len = (size_t)written;
  free(body);
  if (code == 200) g_uploads++;
  if (code != 200) {
    Serial.printf("[http] %s code=%d\n", phase, code);
    return false;
  }
  if (need_extended) *need_extended = (resp.indexOf("\"need_extended\":true") >= 0);
  if (out_request_id) {
    static const char *RID_KEY = "\"request_id\":\"";
    int p = resp.indexOf(RID_KEY);
    out_request_id[0] = 0;
    if (p >= 0) {
      p += (int)strlen(RID_KEY);   // 之前写死 15，实际前缀 14 字符，会吃掉 request_id 首字母
      int q = resp.indexOf('"', p);
      if (q > p) {
        size_t ncopy = min((size_t)(q - p), out_len - 1);
        memcpy(out_request_id, resp.c_str() + p, ncopy);
        out_request_id[ncopy] = 0;
      }
    }
  }
  Serial.printf("[http] %s ok bytes=%u need_ext=%d\n", phase, (unsigned)sent_len,
                need_extended && *need_extended);
  return true;
}

static UploadJob *g_prim_job = nullptr;   // 首传任务（异步）
static UploadJob *g_ext_job = nullptr;    // 续传任务（异步）
static char g_prim_rid[48] = {0};         // 首传返回的 request_id（续传用）

static void start_primary_upload() {
  // 首传固定只发前 4 秒（预录 2s + 触发后 2s），后续音频留给续传；
  // 避免「首传发整段、续传又重发后半段」的重复（审查 2026-11-29 第 8 条）。
  const size_t primary_samples = (size_t)(SAMPLE_RATE * PRIMARY_MS / 1000);
  size_t n = g_clip_len < primary_samples ? g_clip_len : primary_samples;
  float pre_db = frame_dbfs(g_clip, n);   // 增益前电平，先算再 AGC
  agc_normalize(g_clip, n);
  Serial.printf("[http] 首传入队 %u 字节 PCM（%.1f 秒，%.1f dBFS）\n",
                (unsigned)n, n / (float)SAMPLE_RATE, pre_db);
  g_prim_job = enqueue_clip(g_clip, n, false, nullptr, pre_db);
  g_primary_sent = true;
  if (!g_prim_job) {
    g_capturing = false; g_primary_sent = false;
    return;
  }
  g_last_primary_samples = n;
}

static void finish_primary_response() {
  if (!g_prim_job) return;
  bool ok = g_prim_job->ok;
  bool need = g_prim_job->need_ext;
  memcpy(g_prim_rid, g_prim_job->rid, sizeof(g_prim_rid) - 1);
  free(g_prim_job);
  g_prim_job = nullptr;
  if (!ok) {
    Serial.println("[http] 首传失败，结束本段");
    g_capturing = false; g_primary_sent = false; g_need_ext = false;
    return;
  }
  if (!need) {
    Serial.println("[seg] 边缘未命中，结束本段");
    g_capturing = false; g_primary_sent = false; g_need_ext = false;
  } else {
    g_need_ext = true;
    Serial.println("[seg] 边缘命中，继续录（静音满 2 秒收尾）");
  }
}

static void start_extended_upload() {
  size_t start = g_last_primary_samples;
  size_t n = g_clip_len > start ? (g_clip_len - start) : 0;
  if (n >= 1600) {
    float pre_db = frame_dbfs(g_clip + start, n);
    Serial.printf("[http] 续传入队 %u 字节 PCM（%.1f 秒，%.1f dBFS）\n",
                  (unsigned)n, n / (float)SAMPLE_RATE, pre_db);
    g_ext_job = enqueue_clip(g_clip + start, n, true, g_prim_rid, pre_db);
  }
  g_capturing = false; g_primary_sent = false; g_need_ext = false;
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println("\n[boot] XIAO ESP32S3 Sense node（仅音频，不用摄像头）");
  // 省电：PDM 采样 + RMS 很轻，80 MHz 足够；WiFi 走 modem sleep
  setCpuFrequencyMhz(80);
  Serial.printf("[boot] CPU %u MHz, PSRAM found=%d size=%u\n",
                (unsigned)getCpuFrequencyMhz(), (int)psramFound(), (unsigned)ESP.getPsramSize());
  if (!ensure_psram()) {
    Serial.println("[fatal] PSRAM 分配失败：请确认编译时启用 PSRAM（build.defines=-DBOARD_HAS_PSRAM）");
    while (true) delay(1000);
  }
  xTaskCreatePinnedToCore(wifi_task, "wifi", 8192, nullptr, 1, nullptr, 0);
  // 上传任务固定跑 core0；采集/loop 在 core1，互不阻塞（队列移交 buffer 所有权，无共享锁）
  g_up_q = xQueueCreate(3, sizeof(UploadJob *));
  xTaskCreatePinnedToCore(upload_task, "upload", 12288, nullptr, 1, nullptr, 0);
  i2s.setPinsPdmRx(42, 41);
  if (!i2s.begin(I2S_MODE_PDM_RX, SAMPLE_RATE, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO)) {
    Serial.println("[fatal] I2S/PDM 初始化失败");
    while (true) delay(1000);
  }
  Serial.println("[boot] PDM 16k 单声道就绪");
#if STREAM_MODE
  Serial.printf("[boot] 流式模式：每 %d ms 发一片（%d 采样），固定增益 %.1fx，由边缘盒判定\n",
                CHUNK_MS, CHUNK_SAMPLES, FIXED_GAIN);
#else
  Serial.printf("[boot] 事件门控模式：触发门限 %.0f dBFS（底噪+6 dB）\n", TRIGGER_DBFS);
#endif

  // 状态页：ESP32 没有 SSH，(1) 浏览器打开 / 看可读状态 (2) /status 给 JSON
  g_web.on("/", []() {
    String html = "<!doctype html><meta charset=utf-8><title>WSCF node</title>";
    html += "<meta http-equiv=\"refresh\" content=\"5\">";
    html += "<h3>WSCF 感知节点</h3><pre>";
    html += "node_id : " + String(NODE_ID) + "\n";
    html += "uptime  : " + String(millis() / 1000) + " s\n";
    html += "wifi    : " + String(g_wifi_ok ? "ok" : "down") + " (" + String(WiFi.RSSI()) + " dBm)\n";
    html += "ip      : " + WiFi.localIP().toString() + "\n";
    html += "temp_c  : " + String(temperatureRead(), 1) + "\n";
    html += "heap    : " + String(ESP.getFreeHeap()) + " bytes\n";
    html += "triggers: " + String(g_triggers) + "  uploads: " + String(g_uploads) + "\n";
    html += "last_http_code: " + String(g_last_code) + "\n";
    html += "</pre><p>JSON: <a href=/status>/status</a></p>";
    g_web.send(200, "text/html; charset=utf-8", html);
  });
  g_web.on("/status", []() {
    String json = "{";
    json += "\"node_id\":\"" + String(NODE_ID) + "\",";
    json += "\"uptime_s\":" + String(millis() / 1000) + ",";
    json += "\"wifi\":" + String(g_wifi_ok ? "true" : "false") + ",";
    json += "\"ip\":\"" + WiFi.localIP().toString() + "\",";
    json += "\"rssi_dbm\":" + String(WiFi.RSSI()) + ",";
    json += "\"heap_free\":" + String(ESP.getFreeHeap()) + ",";
    json += "\"psram_free\":" + String((unsigned long)heap_caps_get_free_size(MALLOC_CAP_SPIRAM)) + ",";
    json += "\"temp_c\":" + String(temperatureRead(), 1) + ",";
    json += "\"triggers\":" + String(g_triggers) + ",";
    json += "\"uploads\":" + String(g_uploads) + ",";
    json += "\"stream_mode\":" + String(STREAM_MODE) + ",";
    json += "\"chunk_ms\":" + String(CHUNK_MS) + ",";
    json += "\"chunks\":" + String(g_chunks) + ",";
    json += "\"trigger_hint\":" + String(g_trigger_hint) + ",";
    json += "\"recording\":" + String(g_rec_enabled ? "true" : "false") + ",";
    json += "\"last_http_code\":" + String(g_last_code) + ",";
    json += "\"up_dropped\":" + String(g_up_dropped) + ",";
    json += "\"up_queue_waiting\":" + String((unsigned)g_up_q ? uxQueueMessagesWaiting(g_up_q) : 0);
    json += "}";
    g_web.send(200, "application/json", json);
  });
  // 现场采基线用：GET /record?seconds=6
  // 返回 JSON（audio_b64，pcm_s16le / 16k / 单声道），Python 端解码成 WAV 即可。
  // 唯一代价：录制这几秒时主循环被占用，流式切片会出现一个空档（人工采基线可接受）。
  g_web.on("/record", []() {
    int seconds = g_web.hasArg("seconds") ? g_web.arg("seconds").toInt() : 6;
    if (seconds < 1) seconds = 1;
    if (seconds > 20) seconds = 20;   // 20 s = 640 KB PSRAM，留足余量
    size_t want = (size_t)SAMPLE_RATE * (size_t)seconds;
    int16_t *buf = (int16_t *)heap_caps_malloc(want * sizeof(int16_t), MALLOC_CAP_SPIRAM);
    if (!buf) {
      g_web.send(503, "application/json", "{\"error\":\"psram_alloc_failed\"}");
      return;
    }
    size_t got = 0;
    unsigned long t0 = millis();
    unsigned long budget = (unsigned long)seconds * 1000UL + 3000UL;
    while (got < want && (millis() - t0) < budget) {
      int16_t frame[FRAME_SAMPLES];
      if (!i2s.readBytes((char *)frame, sizeof(frame))) { delay(2); continue; }
      for (size_t i = 0; i < FRAME_SAMPLES; i++) frame[i] = (int16_t)hp_process((float)frame[i]);
      size_t n = (want - got) < (size_t)FRAME_SAMPLES ? (want - got) : (size_t)FRAME_SAMPLES;
      memcpy(buf + got, frame, n * sizeof(int16_t));
      got += n;
      esp_task_wdt_reset();   // 长阻塞期间喂狗（未订阅时是安全空操作）
    }
    // 与流式链路同一固定增益，保证「采基线」和「在线监测」口径一致
    apply_gain(buf, got, FIXED_GAIN);
    float level_db = frame_dbfs(buf, got);
    size_t b64_len = 0;
    mbedtls_base64_encode(nullptr, 0, &b64_len, (const unsigned char *)buf, got * sizeof(int16_t));
    char *b64 = (char *)heap_caps_malloc(b64_len + 4, MALLOC_CAP_SPIRAM);
    if (!b64) {
      free(buf);
      g_web.send(503, "application/json", "{\"error\":\"psram_alloc_failed\"}");
      return;
    }
    int rc = mbedtls_base64_encode((unsigned char *)b64, b64_len + 4, &b64_len,
                                   (const unsigned char *)buf, got * sizeof(int16_t));
    free(buf);
    if (rc != 0) {
      free(b64);
      g_web.send(500, "application/json", "{\"error\":\"base64_failed\"}");
      return;
    }
    char head[256];
    snprintf(head, sizeof(head),
             "{\"node_id\":\"%s\",\"sample_rate\":16000,\"channels\":1,"
             "\"audio_format\":\"pcm_s16le\",\"seconds\":%.2f,\"level_dbfs\":%.1f,"
             "\"audio_b64\":\"",
             NODE_ID, got / (float)SAMPLE_RATE, level_db);
    // 分块发送：几十万字节的 String 会撑爆内部 RAM，这里走 chunked
    g_web.setContentLength(CONTENT_LENGTH_UNKNOWN);
    g_web.send(200, "application/json", "");
    g_web.sendContent(head);
    // 注意：绝不能在这里开 8 KB 的栈上缓冲——WebServer 的 handler 跑在 loop 任务上
    // （默认栈约 8 KB），会直接栈溢出重启（2026-12-04 实测踩过）。
    // 用 sendContent(ptr, len) 直接从 PSRAM 分片发出，不复制。
    const size_t slice = 4096;
    for (size_t off = 0; off < b64_len; off += slice) {
      size_t n = (b64_len - off) < slice ? (b64_len - off) : slice;
      g_web.sendContent((const char *)(b64 + off), n);
      esp_task_wdt_reset();
    }
    free(b64);
    g_web.sendContent("\"}");
    g_web.sendContent("", 0);
    Serial.printf("[rec] /record %d s -> %u 采样（%.2f s），level %.1f dBFS\n",
                  seconds, (unsigned)got, got / (float)SAMPLE_RATE, level_db);
  });

  // 重启必须显式确认，避免浏览器预取/误触：GET /reboot?confirm=1
  // 远程录音开关：GET /recording?enabled=0|1（不带参数只查询）
  //   enabled=0/false/off -> 暂停采集上传（仍读 I2S 防溢出，但不缓存、不上传）
  //   enabled=1/true/on   -> 恢复采集
  g_web.on("/recording", []() {
    if (g_web.hasArg("enabled")) {
      String v = g_web.arg("enabled");
      v.toLowerCase();
      g_rec_enabled = !(v == "0" || v == "false" || v == "off");
      if (!g_rec_enabled) {
        g_clip_len = 0;   // 丢弃未满一片的缓冲，避免恢复后补传旧音频
        g_streak = 0;
        g_trigger_hint = 0;
      }
      Serial.printf("[rec] 录音开关 -> %s\n", g_rec_enabled ? "on" : "off");
    }
    String body = String("{\"ok\":true,\"recording\":") + (g_rec_enabled ? "true" : "false") + "}";
    g_web.send(200, "application/json", body);
  });
  g_web.on("/reboot", []() {
    if (!g_web.hasArg("confirm") || g_web.arg("confirm") != "1") {
      g_web.send(400, "application/json", "{\"error\":\"need /reboot?confirm=1\"}");
      return;
    }
    g_web.send(200, "application/json", "{\"reboot\":true}");
    delay(100);
    ESP.restart();
  });
  g_web.begin();
  Serial.println("[boot] 状态页就绪：http://<本机IP>/status");
}

void loop() {
  g_web.handleClient();
  static uint32_t last_stat = 0;
  if (millis() - last_stat > 30000) {
    last_stat = millis();
    Serial.printf("[stat] up=%lus rssi=%ddBm heap=%u psram_free=%u temp=%.1fC trig=%lu up_ok=%lu code=%d drop=%lu\n",
                  (unsigned long)(millis() / 1000), (int)WiFi.RSSI(),
                  (unsigned)ESP.getFreeHeap(),
                  (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM),
                  (double)temperatureRead(),
                  (unsigned long)g_triggers, (unsigned long)g_uploads, g_last_code, (unsigned long)g_up_dropped);
  }
  static int16_t frame[FRAME_SAMPLES];
  if (!i2s.readBytes((char *)frame, sizeof(frame))) { delay(2); return; }
  // 远程关闭录音：继续读 I2S（防止 DMA 溢出），但不做能量/缓存/上传
  if (!g_rec_enabled) { delay(1); return; }
  size_t got = FRAME_SAMPLES;
  // 先高通（去低频轰鸣），再做能量判断与缓冲
  for (size_t i = 0; i < got; i++) {
    frame[i] = (int16_t)hp_process((float)frame[i]);
  }
  float db = frame_dbfs(frame, got);

  // 自适应底噪：快速跟随更低值，缓慢抬升（应对风扇/环境噪声）
  if (db < g_floor_db) {
    g_floor_db = db;
  } else {
    g_floor_db += 0.05f;
  }
  // 双条件：高于 -40 dBFS 且 比底噪高 10 dB，稳态噪声仍不触发
  // 门限 = max(绝对门限, 底噪 + 余量)：余量从 10 dB 降到 6 dB，
  // 避免监室底噪一高就把正常说话挡在门限外（流式模式不再依赖它发送，只作 trigger_hint）
  float trig_db = TRIGGER_DBFS > (g_floor_db + 6.0f) ? (float)TRIGGER_DBFS : (g_floor_db + 6.0f);
  float rel_db = RELEASE_DBFS > (g_floor_db + 3.0f) ? (float)RELEASE_DBFS : (g_floor_db + 3.0f);

  // 回收已完成的上传任务（异步，不阻塞采集）
  if (g_ext_job && g_ext_job->done) { free(g_ext_job); g_ext_job = nullptr; }
  if (g_prim_job && g_prim_job->done) { free(g_prim_job); g_prim_job = nullptr; }

#if STREAM_MODE
  // ---------- 流式模式：持续采集 + 每 4 秒一片，本地不再决定"发不发" ----------
  // 关键词/声学事件、要不要报中心，全部由边缘盒判断（见 docs/architecture.md 三层职责）。
  if (db > trig_db) {
    if (++g_streak >= TRIGGER_FRAMES) g_trigger_hint = 1;
  } else {
    g_streak = 0;
    g_trigger_hint = 0;
  }
  if (g_clip_len + got > MAX_SAMPLES) g_clip_len = 0;   // 防御性回绕
  memcpy(g_clip + g_clip_len, frame, got * sizeof(int16_t));
  g_clip_len += got;
  if (g_clip_len >= CHUNK_SAMPLES) {
    float pre_db = frame_dbfs(g_clip, CHUNK_SAMPLES);   // 增益前真实电平
    apply_gain(g_clip, CHUNK_SAMPLES, FIXED_GAIN);      // 固定增益，不归一化
    enqueue_clip(g_clip, CHUNK_SAMPLES, false, nullptr, pre_db, true);
    size_t rest = g_clip_len - CHUNK_SAMPLES;
    if (rest) memmove(g_clip, g_clip + CHUNK_SAMPLES, rest * sizeof(int16_t));
    g_clip_len = rest;
    g_chunks++;
  }
  return;
#endif

  if (!g_capturing) {
    ring_push(frame, got);
    static int streak = 0;
    if (db > trig_db) {
      if (++streak < TRIGGER_FRAMES) return;
      streak = 0;
      g_capturing = true;
      g_quiet = 0;
      g_primary_sent = false;
      g_need_ext = false;
      g_prim_samples = 0;
      g_clip_len = ring_copy_ordered(g_clip);   // 预录 2 秒
      g_triggers++;
      Serial.printf("[trig] %.1f dBFS（阈值 %.1f / 底噪 %.1f），开始录制（含 2 秒预录）\n",
                    db, trig_db, g_floor_db);
    } else {
      streak = 0;
    }
    return;
  }

  // 录制中：累积（此期间上传在 core0 并行进行，不丢帧）
  if (g_clip_len + got <= MAX_SAMPLES) {
    memcpy(g_clip + g_clip_len, frame, got * sizeof(int16_t));
    g_clip_len += got;
  }

  const size_t primary_samples = (size_t)(SAMPLE_RATE * PRIMARY_MS / 1000);

  if (!g_primary_sent) {
    if (g_clip_len >= primary_samples) start_primary_upload();
    return;
  }

  // 等首传响应（轮询，不阻塞）
  if (g_prim_job && g_prim_job->done) {
    finish_primary_response();
    if (!g_capturing) return;
  }
  if (!g_need_ext) return;

  // 续传录制：静音满 2 秒就发；60 秒只是硬上限
  if (db < rel_db) {
    if (++g_quiet >= RELEASE_FRAMES) {
      Serial.printf("[seg] 静音满 2 秒，收尾 %u 字节\n", (unsigned)g_clip_len);
      start_extended_upload();
      return;
    }
  } else {
    g_quiet = 0;
  }
  if (g_clip_len >= MAX_SAMPLES) {
    Serial.println("[seg] 达到 60 秒硬上限，发续传");
    start_extended_upload();
  }
}


