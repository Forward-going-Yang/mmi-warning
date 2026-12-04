"""从中心 API 拉取线索与台账，生成自包含 HTML 报告（零第三方依赖）。

用途：演示结束后离线留存 / 发给不看板的人。实时看板仍是 Streamlit（:8501）。

用法（在中心执行）：
    python scripts/make_report.py --out demo-inputs/report.html
    python scripts/make_report.py --url http://192.168.1.142:8080 --limit 50
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import sys
import urllib.error
import urllib.request

LEVEL_STYLE = {
    1: ('L1 立即处置', '#c62828'),
    2: ('L2 复核队列', '#f9a825'),
    3: ('L3 仅统计', '#2e7d32'),
}


def fetch(url: str, timeout: float = 10.0) -> dict:
    """GET 一个 JSON 接口，失败时抛出带提示的异常。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.URLError as exc:
        raise SystemExit(
            f'无法访问 {url}：{exc}\n'
            '可能原因与处理：\n'
            '  1. 服务未启动   -> systemctl status wscf-api\n'
            '  2. 端口不对     -> 确认 --url，跨机用 http://192.168.1.142:8080\n'
            '  3. 防火墙拦截   -> sudo ufw status，确认放行 8080'
        )


def level_badge(level: int) -> str:
    """渲染级别徽标。"""
    label, color = LEVEL_STYLE.get(level, (f'L{level}', '#616161'))
    return f'<span class="badge" style="background:{color}">{html.escape(label)}</span>'


def render(items: list, ledger: list, api: str) -> str:
    """生成完整 HTML。"""
    now = dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    counts = {1: 0, 2: 0, 3: 0}
    for it in items:
        counts[it.get('level', 3)] = counts.get(it.get('level', 3), 0) + 1

    rows = []
    for it in items:
        evidence = it.get('evidence') or []
        ev_html = '<br>'.join(
            f'<span class="ev">[{html.escape(e.get("modality", ""))}] '
            f'{html.escape((e.get("proposition") or "")[:90])}</span>'
            for e in evidence[:4]
        ) or '<span class="muted">无</span>'
        votes = it.get('votes') or {}
        vote_html = ' '.join(
            f'<span class="vote">{html.escape(k[0].upper())}:'
            f'{html.escape(str((v or {}).get("decision", "-")))}</span>'
            for k, v in votes.items() if k in ('reviewer_a', 'reviewer_b', 'reviewer_c')
        ) or '<span class="muted">-</span>'
        rows.append(
            '<tr>'
            f'<td class="mono">{html.escape(it.get("clue_id", ""))}</td>'
            f'<td>{level_badge(it.get("level", 3))}</td>'
            f'<td>{html.escape(it.get("confidence", ""))}</td>'
            f'<td>{html.escape(it.get("risk_dir", ""))}</td>'
            f'<td>{html.escape(it.get("status", ""))}</td>'
            f'<td>{vote_html}</td>'
            f'<td class="small">{ev_html}</td>'
            f'<td class="small">{html.escape((it.get("suggested_action") or "")[:80])}</td>'
            '</tr>'
        )

    ledger_rows = ''.join(
        f'<tr><td class="mono">{html.escape(str(l.get("ts", "")))}</td>'
        f'<td>{html.escape(l.get("action", ""))}</td>'
        f'<td>{html.escape(str(l.get("clue_id", "")))}</td></tr>'
        for l in ledger[:30]
    )

    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>WSCF 线索报告</title>
<style>
body{{font-family:-apple-system,Segoe UI,Microsoft YaHei,sans-serif;margin:0;padding:24px;background:#fafafa;color:#212121}}
h1{{font-size:20px;margin:0 0 4px}}
.meta{{color:#757575;font-size:12px;margin-bottom:16px}}
.cards{{display:flex;gap:12px;margin-bottom:20px}}
.card{{background:#fff;border:1px solid #e0e0e0;border-radius:8px;padding:12px 18px;min-width:110px}}
.card .n{{font-size:26px;font-weight:600}}
.card .t{{font-size:12px;color:#757575}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e0e0e0;border-radius:8px;overflow:hidden}}
th,td{{padding:8px 10px;border-bottom:1px solid #eee;text-align:left;vertical-align:top;font-size:13px}}
th{{background:#f5f5f5;font-weight:600;font-size:12px;color:#616161}}
.badge{{color:#fff;padding:2px 8px;border-radius:10px;font-size:11px;white-space:nowrap}}
.mono{{font-family:ui-monospace,Consolas,monospace;font-size:12px}}
.small{{font-size:12px}}
.ev{{color:#424242}}
.vote{{background:#e8eaf6;color:#283593;padding:1px 6px;border-radius:8px;font-size:11px}}
.muted{{color:#9e9e9e}}
h2{{font-size:15px;margin:26px 0 8px}}
</style></head><body>
<h1>WSCF 线索报告</h1>
<div class="meta">生成时间 {now} ｜ 数据源 {html.escape(api)} ｜ 共 {len(items)} 条线索</div>
<div class="cards">
<div class="card"><div class="n" style="color:#c62828">{counts.get(1,0)}</div><div class="t">L1 立即处置</div></div>
<div class="card"><div class="n" style="color:#f9a825">{counts.get(2,0)}</div><div class="t">L2 复核队列</div></div>
<div class="card"><div class="n" style="color:#2e7d32">{counts.get(3,0)}</div><div class="t">L3 仅统计</div></div>
<div class="card"><div class="n">{len(items)}</div><div class="t">线索合计</div></div>
</div>
<table><thead><tr>
<th>线索号</th><th>级别</th><th>置信度</th><th>风险方向</th><th>状态</th><th>三员投票</th><th>证据</th><th>建议</th>
</tr></thead><tbody>{''.join(rows) or '<tr><td colspan="8" class="muted">暂无线索</td></tr>'}</tbody></table>
<h2>台账（最近 30 条）</h2>
<table><thead><tr><th>时间戳</th><th>动作</th><th>线索号</th></tr></thead><tbody>{ledger_rows or '<tr><td colspan="3" class="muted">暂无记录</td></tr>'}</tbody></table>
</body></html>'''


def main() -> int:
    """入口。"""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--url', default='http://127.0.0.1:8080')
    ap.add_argument('--limit', type=int, default=50)
    ap.add_argument('--out', default='demo-inputs/report.html')
    args = ap.parse_args()

    clues = fetch(f'{args.url}/v1/clues?limit={args.limit}')
    items = (clues.get('data') or {}).get('items') or []
    try:
        ledger = (fetch(f'{args.url}/v1/ledger?limit=30').get('data') or {}).get('items') or []
    except SystemExit:
        ledger = []

    doc = render(items, ledger, args.url)
    with open(args.out, 'w', encoding='utf-8') as fh:
        fh.write(doc)
    print(f'[OK] 报告已生成：{args.out}（{len(items)} 条线索，{len(ledger)} 条台账）')
    return 0


if __name__ == '__main__':
    sys.exit(main())
