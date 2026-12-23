"""WSCF 边缘服务：音频采集、能量触发、KWS/AED 推理与事件上报。

子模块：
    config    edge.yaml 配置加载与校验
    capture   文件/麦克风音频输入，统一产出 16 kHz 单声道 float32 块
    trigger   能量门限触发与 2 s 预录环形缓冲
    utterance 节点 4 s 分片 -> 整句的连续语音合并（5 s 静音断句、30 s 上限、高通）
    kws       sherpa-onnx KeywordSpotter 流式关键词识别
    aed       PANNs CNN14（onnxruntime）声学事件识别（四类映射）
    cache     AES-256-GCM 加密落盘与 7 天滚动清理
    reporter  按 api-contract §3.1 上报事件，失败重试与断线缓存
    main      CLI 入口与主循环

拆分模式（WSCF_SERVICE_MODE=split，plan/服务拆分-接口合同-2026-12-16.md）：
    ingest_server   节点音频接入（legacy 单进程，内嵌 KWS/AED/缓存/上报）
    ingest_service  音频入口 8765：断句后经 audio_bus 分发 kws/aed + grading
    audio_bus       音频一次编码，并行分发 kws/aed/grading（失败隔离 + 冷却）
    kws_service     KWS 服务 8770：/v1/kws/audio + 命中事件 -> grading /v1/events
    aed_service     AED 服务 8771：/v1/aed/audio + 命中事件 -> grading /v1/events
    service_http    拆分服务共享 HTTP/JSON、WAV、事件构造与异步转发
    service_config  拆分配置（edge.yaml services 段 + WSCF_* 环境变量）
"""

__version__ = "0.1.0"
__all__ = ["__version__"]
