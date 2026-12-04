#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""演示注入器: 把 文本/音频/事件 一键推入完整链路(节点模拟 -> 边缘 -> 中心)。
支持: 列出样例 / 推单条文本 / 推单条音频 / 按类别批量推 / 全量推。
默认读 config.json; 目标不可达时 dry-run(只打印 payload)。

用法见 README，或 python inject.py --help
"""
import argparse, base64, json, pathlib, sys, time, urllib.request, urllib.error

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
CONFIG_PATH = HERE / "config.json"


def load_config():
    cfg = {
        "ingest_url": "",
        "timeout_s": 5,
        "source": {"node_id": "SIM-N01", "edge_id": "EDGE-01",
                   "room_id": "监室-101", "kind": "simulated"},
        "samples_json": "../samples/samples.json",
        "audio_dir": "../audio",
    }
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    return cfg


def load_samples(cfg):
    p = (HERE / cfg["samples_json"]).resolve()
    return json.loads(p.read_text(encoding="utf-8"))["samples"]


def build_payload(cfg, kind, text=None, audio=None, event=None, meta=None):
    src = cfg["source"]
    payload = {
        "schema_version": "1.0",
        "type": kind,
        "ts_ms": int(time.time() * 1000),
        "source": {"node_id": src["node_id"], "edge_id": src["edge_id"],
                   "room_id": src["room_id"], "kind": src["kind"]},
        "meta": meta or {},
    }
    if kind == "text":
        payload["text"] = text
    elif kind == "audio":
        payload["audio"] = audio
    elif kind == "event":
        payload["event"] = event
    return payload


def send(cfg, payload, target=None, dry_run=False):
    url = target or cfg["ingest_url"]
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if dry_run or not url:
        print("[dry-run] -> %s" % url)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout_s"]) as r:
            print("[ok %d] -> %s" % (r.status, url))
            print(r.read().decode("utf-8", "ignore")[:200])
    except urllib.error.URLError as e:
        print("[dry-run(不可达)] %s : %s" % (url, e))
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def audio_payload_from_file(path):
    p = pathlib.Path(path)
    data = p.read_bytes()
    ext = p.suffix.lower().lstrip(".")
    mime = {"wav": "audio/wav", "mp3": "audio/mpeg"}.get(ext, "application/octet-stream")
    sr, nch = 16000, 1
    if ext == "wav":
        import wave
        try:
            with wave.open(str(p), "rb") as f:
                nch, _, sr = f.getnchannels(), f.getframerate(), f.getframerate()
        except Exception:
            pass
    return {"filename": p.name, "sample_rate": sr, "channels": nch,
            "mime": mime, "data_b64": base64.b64encode(data).decode("ascii")}


def cmd_list(cfg, args):
    samples = load_samples(cfg)
    cur = None
    for s in samples:
        if s["category"] != cur:
            cur = s["category"]
            print("\n[%s] %s  (预期 %s)" % (s["category"], s["category_name"], s["expected_level"]))
        print("  %s  %s | %s" % (s["id"], s["speaker"], s["text"]))


def cmd_text(cfg, args):
    p = build_payload(cfg, "text", text=args.text,
                      meta={"category": args.cat or "MANUAL",
                            "speaker": args.speaker or "", "emotion": args.emotion or ""})
    send(cfg, p, target=args.target, dry_run=args.dry_run)


def cmd_file(cfg, args):
    aud = audio_payload_from_file(args.file)
    p = build_payload(cfg, "audio", audio=aud,
                      meta={"category": args.cat or "MANUAL",
                            "speaker": args.speaker or "", "emotion": args.emotion or ""})
    send(cfg, p, target=args.target, dry_run=args.dry_run)


def cmd_run(cfg, args):
    samples = load_samples(cfg)
    if args.cat:
        samples = [s for s in samples if s["category"] == args.cat]
    for i, s in enumerate(samples, 1):
        meta = {"category": s["category"], "expected_level": s["expected_level"],
                "speaker": s.get("speaker", ""), "emotion": s.get("emotion", ""),
                "note": s.get("note", "")}
        aud = None
        if args.with_audio and s.get("audio_path"):
            ap = ROOT / s["audio_path"]
            if ap.exists():
                aud = audio_payload_from_file(ap)
        kind = "audio" if aud else "text"
        p = build_payload(cfg, kind, text=s["text"], audio=aud, meta=meta)
        print("[%d/%d] %s" % (i, len(samples), s["id"]))
        send(cfg, p, target=args.target, dry_run=args.dry_run)
        if args.delay and i < len(samples):
            time.sleep(args.delay)


def main():
    ap = argparse.ArgumentParser(description="演示注入器")
    ap.add_argument("--target", help="覆盖 ingest url")
    ap.add_argument("--dry-run", action="store_true", help="只打印不发送")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("list", help="浏览样例")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("text", help="推一条文本")
    sp.add_argument("text")
    sp.add_argument("--cat")
    sp.add_argument("--speaker")
    sp.add_argument("--emotion")
    sp.set_defaults(func=cmd_text)

    sp = sub.add_parser("file", help="推一条音频")
    sp.add_argument("file")
    sp.add_argument("--cat")
    sp.add_argument("--speaker")
    sp.add_argument("--emotion")
    sp.set_defaults(func=cmd_file)

    sp = sub.add_parser("run", help="批量推样例")
    sp.add_argument("--cat")
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--delay", type=float, default=0)
    sp.add_argument("--with-audio", action="store_true")
    sp.set_defaults(func=cmd_run)

    args = ap.parse_args()
    cfg = load_config()
    if args.cmd == "run" and args.all:
        args.cat = None
    args.func(cfg, args)


if __name__ == "__main__":
    main()
