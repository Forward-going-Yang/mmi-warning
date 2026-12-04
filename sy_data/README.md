# sy_data —— 现场数据根目录

这个目录放**运行时数据**，不进版本库（.gitignore 里只放行本 README）。
代码默认从这里读，可用环境变量覆盖：

| 环境变量 | 默认 | 内容 |
|---|---|---|
| WSCF_EMOTION_BASELINE_DIR | sy_data/emotion_baselines | 主链路设备基线（一台设备一份 JSON，key = device.node_id） |
| （Demo 参数 --dir） | sy_data/emotion_demo | 采集/调试用的多档案（profiles/名字/） |

目录结构：

    sy_data/
    ├── emotion_baselines/           # 主链路：设备 → 基线（设备管理页校准/删除）
    │   └── <sha1(node_id)[:20]>.json
    └── emotion_demo/                # Demo：多档案采集
        ├── active_profile.txt
        ├── exports/                 # 导出的 JSON
        └── profiles/<名字>/{samples/,tests/,samples.jsonl,baseline.json}

每个基线文件的内容（emotion_baselines 下）：

    {
      "version": 1,
      "key": "cell-07-bed-01",
      "node_id": "cell-07-bed-01",
      "inmate_id": "P-001",
      "source": "device-page",
      "sample_count": 7,
      "quality": "ok",
      "baseline": {"version": 1, "sample_count": 7, "quality": "ok",
                   "feature_stats": {"f0_median": {"median": 125.1, "mad": 6.7}, ...}},
      "created_at": 1796359000000,
      "updated_at": 1796359000000
    }

## 备份

- 整体：直接打包整个 sy_data/；
- 单份：拷 emotion_baselines/ 下对应文件，或用 Demo 的 px 导出档案 JSON。

## 迁移

旧版本数据在 data/emotion_baselines/ 与 data/emotion_demo/：
新代码首次启动会自动搬过来（只搬一次，不覆盖已有文件）。
搬完确认无误后，旧目录可自行删除。
