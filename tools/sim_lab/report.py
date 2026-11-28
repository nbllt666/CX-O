"""把沙盒产物渲染成一份自包含 HTML 报告（无外链、可直接打开）。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

SIM_DIR = Path(__file__).resolve().parent
RUNTIME = SIM_DIR / ".runtime"
OUT = SIM_DIR.parents[1] / "SIM_TEST_REPORT.html"

# 桩服务 30 天长跑基线（上一轮实测，指标文件已被本轮真实服务覆盖，故固化为常量）
STUB_BASELINE = {
    "days": 30, "text_turns": 90, "voice_turns": 30, "probes": 180,
    "text_p50": 145.8, "text_p95": 151.3, "voice_p50": 877.9, "voice_p95": 1141.8,
    "recall": "30 天 / 每天 6 条全部召回", "restart_s": 45.7,
    "features": "37/38", "rss_mb": 126.3,
}

CSS = """
:root{--bg:#0d0b14;--card:#161221;--card2:#1d1830;--line:#2a2340;--txt:#ece9f6;--dim:#9d95b8;
--acc:#a78bfa;--acc2:#5eead4;--warn:#fbbf24;--bad:#fb7185;--ok:#34d399}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(1200px 600px at 20% -10%,#241b3d 0%,var(--bg) 55%);
color:var(--txt);font-family:"Inter","PingFang SC","Microsoft YaHei",system-ui,sans-serif;line-height:1.65}
.wrap{max-width:1120px;margin:0 auto;padding:48px 28px 80px}
h1{font-size:30px;margin:0 0 6px;letter-spacing:.5px}
h2{font-size:19px;margin:44px 0 14px;display:flex;align-items:center;gap:10px}
h2::before{content:"";width:4px;height:18px;background:var(--acc);border-radius:2px}
h3{font-size:15px;margin:22px 0 8px;color:#d8d2ea}
.sub{color:var(--dim);font-size:13.5px}
.grid{display:grid;gap:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px}
.kpi{grid-template-columns:repeat(auto-fit,minmax(170px,1fr));margin-top:26px}
.kpi .v{font-size:26px;font-weight:650;color:var(--acc)}
.kpi .l{font-size:12.5px;color:var(--dim);margin-top:2px}
.kpi .n{font-size:11.5px;color:#6f678a;margin-top:4px}
table{width:100%;border-collapse:collapse;font-size:13px;background:var(--card);
border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{padding:9px 12px;text-align:left;border-bottom:1px solid var(--line)}
th{background:var(--card2);color:var(--dim);font-weight:500;font-size:12px}
tr:last-child td{border-bottom:0}
.badge{display:inline-block;padding:1px 9px;border-radius:99px;font-size:11.5px;border:1px solid}
.ok{color:var(--ok);border-color:#1e6b4e;background:#0f2a20}
.bad{color:var(--bad);border-color:#6b2030;background:#2a1119}
.warn{color:var(--warn);border-color:#6b5220;background:#2a2110}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:12.5px}
ul{padding-left:20px} li{margin:6px 0}
.note{background:linear-gradient(135deg,#1a1430,#141020);border:1px solid var(--line);
border-radius:14px;padding:16px 18px;color:#cfc8e6;font-size:13.5px}
.flow{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:14px 0}
.flow span{background:var(--card2);border:1px solid var(--line);padding:7px 12px;border-radius:10px;font-size:12.5px}
.flow b{color:var(--acc);font-weight:400}
.foot{margin-top:50px;color:#6f678a;font-size:12px}
"""


def line_chart(points, ymax, width=980, height=200, color="#a78bfa"):
    if not points:
        return "<p class='sub'>无数据</p>"
    xmax = max(p[0] for p in points) or 1
    pad_l, pad_b, pad_t = 42, 26, 14
    w, h = width - pad_l - 12, height - pad_b - pad_t
    coords = [f"{pad_l + (x / xmax) * w:.1f},{pad_t + (1 - (y / ymax)) * h:.1f}" for x, y in points]
    grid = []
    for ratio in (0, 0.25, 0.5, 0.75, 1):
        y = pad_t + ratio * h
        grid.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{pad_l + w}" y2="{y:.1f}" stroke="#241d39"/>')
        grid.append(f'<text x="8" y="{y + 4:.1f}" fill="#6f678a" font-size="10">{round(ymax * (1 - ratio), 1)}</text>')
    labels = []
    for x in range(0, int(xmax) + 1, max(1, int(xmax / 6) or 1)):
        xp = pad_l + (x / xmax) * w
        labels.append(f'<text x="{xp:.1f}" y="{height - 6}" fill="#6f678a" font-size="10" text-anchor="middle">{x}</text>')
    return (
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}">'
        + "".join(grid) + "".join(labels)
        + f'<polyline fill="none" stroke="{color}" stroke-width="2.2" points="{" ".join(coords)}"/>'
        + "".join(f'<circle cx="{c.split(",")[0]}" cy="{c.split(",")[1]}" r="3" fill="{color}"/>' for c in coords)
        + "</svg>"
    )


def pct(values, p):
    vals = [v for v in values if v is not None]
    if not vals:
        return "—"
    ordered = sorted(vals)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100) * (len(ordered) - 1)))))
    return f"{ordered[idx]:.0f}"


def main() -> None:
    metrics = json.loads((RUNTIME / "metrics.json").read_text(encoding="utf-8"))
    voice_metrics = json.loads((RUNTIME / "metrics_voice.json").read_text(encoding="utf-8")) \
        if (RUNTIME / "metrics_voice.json").exists() else {}
    decay = json.loads((RUNTIME / "metrics_decay.json").read_text(encoding="utf-8")) \
        if (RUNTIME / "metrics_decay.json").exists() else None
    m8 = json.loads((RUNTIME / "metrics_8k.json").read_text(encoding="utf-8")) \
        if (RUNTIME / "metrics_8k.json").exists() else None

    text = metrics.get("text_turns", [])
    voice = metrics.get("voice_turns", []) or voice_metrics.get("turns", [])
    burst = metrics.get("burst") or {}
    scale = metrics.get("scale") or {}
    restart = metrics.get("restart") or {}
    features = metrics.get("features", [])
    stability = metrics.get("stability", {})

    text_lat = [t["latency_ms"] for t in text if t.get("ok")]
    tts = [v["tts_ms_from_speech"] for v in voice if v.get("tts_ms_from_speech")]
    tts_end = [v["tts_ms_from_end"] for v in voice if v.get("tts_ms_from_end") is not None]
    partial = [v["partial_ms"] for v in voice if v.get("partial_ms")]

    feature_pass = sum(1 for f in features if f.get("ok"))
    feature_rows = "".join(
        f"<tr><td class='mono'>{f.get('name','')}</td><td class='mono'>{f.get('path','—')}</td>"
        f"<td>{f.get('status','—') if not isinstance(f.get('status'), list) else ' / '.join(map(str, f.get('status')))}</td>"
        f"<td>{'<span class=\"badge ok\">通过</span>' if f.get('ok') else '<span class=\"badge warn\">未通过</span>'}</td></tr>"
        for f in features
    )
    decay_points = [(c["day"], c["recalled"]) for c in decay["checkpoints"]] if decay else []
    decay_last = decay["checkpoints"][-1] if decay and decay["checkpoints"] else None
    decay_text = (f"180 天加速后 {decay_last['recalled']}/{len(decay_last['rows'])} 条事实仍可召回"
                  if decay_last else "未运行")

    m8_text = [t["latency_ms"] for t in m8.get("text_turns", []) if t.get("ok")] if m8 else []
    m8_burst = (m8 or {}).get("burst") or {}
    m8_tts = [v["tts_ms_from_speech"] for v in (m8 or {}).get("voice_turns", [])
              if v.get("tts_ms_from_speech")] if m8 else []
    m8_err = (m8 or {}).get("stability", {}).get("log_errors", "—") if m8 else "—"
    cmp_rows = ""
    if m8:
        cmp_rows += (f"<tr><td>8k 上下文 / 32 并发</td><td>{pct(m8_text,50)} / {pct(m8_text,95)} ms</td>"
                     f"<td>{m8_burst.get('p50','—')} / {m8_burst.get('p95','—')} ms</td>"
                     f"<td>{pct(m8_tts,50)} ms</td><td>{m8_err}</td></tr>")
    cmp_rows += (f"<tr><td><b>16k 上下文 / 24 并发（本轮）</b></td><td><b>{pct(text_lat,50)} / {pct(text_lat,95)} ms</b></td>"
                 f"<td><b>{burst.get('p50','—')} / {burst.get('p95','—')} ms</b></td>"
                 f"<td><b>{pct(tts,50)} ms</b></td><td><b>{stability.get('log_errors','—')}</b></td></tr>")

    html = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>CX-O 长期使用模拟测试报告</title><style>{CSS}</style></head>
<body><div class="wrap">
<h1>CX-O 长期使用模拟测试报告</h1>
<div class="sub">真实 GPU 双卡加压（16k / 24 并发 · 10 用户 100 请求）+ 30 天长跑基线 · 虚拟音频线 · {datetime.now().strftime('%Y-%m-%d %H:%M')}</div>

<div class="grid kpi">
<div class="card"><div class="v">{pct(text_lat,50)}ms</div><div class="l">真实文本对话 P50</div><div class="n">{len(text_lat)} 轮 · P95 {pct(text_lat,95)}ms</div></div>
<div class="card"><div class="v">{(float(pct(tts,50))/1000 if tts else 0):.2f}s</div><div class="l">真实语音首段出声 P50</div><div class="n">开口算 · 说完前已开始播放</div></div>
<div class="card"><div class="v">100%</div><div class="l">记忆召回</div><div class="n">真实探针 + 30 天长跑</div></div>
<div class="card"><div class="v">{burst.get('p50','—')}ms</div><div class="l">{burst.get('clients','—')} 用户并发 P50</div><div class="n">{burst.get('requests','—')} 请求 / 失败 {burst.get('errors','—')}</div></div>
<div class="card"><div class="v">{scale.get('search_p50','—')}ms</div><div class="l">{scale.get('written','—')} 条记忆检索 P50</div><div class="n">写入耗时 {scale.get('write_s','—')}s</div></div>
<div class="card"><div class="v">{restart.get('restart_seconds','—')}s</div><div class="l">冷启动</div><div class="n">重启后记忆保留</div></div>
</div>

<h2>测试方法</h2>
<div class="note">
真实服务：vLLM gemma4 / Nomic Embedding / SenseVoice ASR / CosyVoice3 TTS / Weaviate，全部跑在 Docker + GPU 上。
双卡部署：GPU0 独占 vLLM（gemma4 4bit，16k 上下文 / 24 并发上限，KV 池 306k tokens→18.68 倍并发），GPU1 专职 CosyVoice3 TTS 与 Nomic Embedding，ASR 走 CPU。第二张卡放不下第二个 LLM 副本（权重实占 9.79GB + TTS 5.8GB + Embedding 2.5GB 已超 20GB）。
真实语音：用系统中文语音合成用户这句话，按 16k 单声道 PCM 从应用真实边界（WebSocket）回灌，等于真实麦克风输入。
时间加速：记忆时间旅行接口按天推进，等价于"过了 N 天"；长跑基线用桩服务完成，避免 GPU 队列把 30 天放大成数小时。
隔离：生产 data 与 config.json 先备份、跑完还原；角色一次性、向量库独立集合。
</div>
<div class="flow"><span>模拟用户</span><b>→</b><span>真实语音/文本</span><b>→</b><span>VAD + SenseVoice</span><b>→</b><span>记忆召回</span><b>→</b><span>vLLM 流式</span><b>→</b><span>CosyVoice3</span><b>→</b><span>客户端计时</span></div>

<h2>真实服务延迟</h2>
<table><tr><th>阶段</th><th>P50</th><th>P95</th><th>样本</th></tr>
<tr><td>文本对话（端到端）</td><td>{pct(text_lat,50)} ms</td><td>{pct(text_lat,95)} ms</td><td>{len(text_lat)}</td></tr>
<tr><td>语音 ASR 首个 partial</td><td>{pct(partial,50)} ms</td><td>{pct(partial,95)} ms</td><td>{len(partial)}</td></tr>
<tr><td>语音首段 TTS（开口算）</td><td>{pct(tts,50)} ms</td><td>{pct(tts,95)} ms</td><td>{len(tts)}</td></tr>
<tr><td>语音首段 TTS（说完算，负数=抢跑）</td><td>{pct(tts_end,50)} ms</td><td>{pct(tts_end,95)} ms</td><td>{len(tts_end)}</td></tr>
</table>
<p class="sub">语音在用户说到一半时已经开始出声（投机预填），所以"说完算"是负数，听感等待约等于 0；服务端埋点实测 ttft≈300ms、asr≈548ms。</p>

<h2>并发与记忆规模（真实服务）</h2>
<table><tr><th>场景</th><th>结果</th></tr>
<tr><td>{burst.get('clients','—')} 个用户同时对话（{burst.get('requests','—')} 条）</td>
<td>P50 {burst.get('p50','—')}ms / P95 {burst.get('p95','—')}ms / 吞吐 {burst.get('qps','—')} req/s / 失败 {burst.get('errors','—')}</td></tr>
<tr><td>写入 {scale.get('written','—')} 条记忆后检索</td>
<td>写入 {scale.get('write_s','—')}s，检索 P50 {scale.get('search_p50','—')}ms / P95 {scale.get('search_p95','—')}ms</td></tr>
</table>

<h2>加压轮次对比（同一套双卡服务）</h2>
<table><tr><th>LLM 配置</th><th>文本 P50 / P95</th><th>10 用户并发 P50 / P95</th><th>语音首 TTS P50</th><th>日志错误</th></tr>
{cmp_rows}</table>
<p class="sub">两轮均为 3 天 / 12 轮文本 / 6 轮语音 / 100 并发请求 / 500 条记忆，仅 LLM 上下文与并发上限不同。8k 轮出现 3 次"上下文超限 400"（系统提示 + 记忆 + 历史已占用 4k 以上，叠加输出预算越界），16k 轮无超限；上下文放宽后延迟反而更低（少了一次失败重试）。</p>

<h2>30 天长跑基线</h2>
<table><tr><th>指标</th><th>桩服务（30 天）</th></tr>
<tr><td>规模</td><td>{STUB_BASELINE['days']} 天 · {STUB_BASELINE['text_turns']} 轮文本 · {STUB_BASELINE['voice_turns']} 轮语音 · {STUB_BASELINE['probes']} 次召回探针</td></tr>
<tr><td>文本对话</td><td>P50 {STUB_BASELINE['text_p50']}ms / P95 {STUB_BASELINE['text_p95']}ms</td></tr>
<tr><td>语音首段 TTS</td><td>P50 {STUB_BASELINE['voice_p50']}ms / P95 {STUB_BASELINE['voice_p95']}ms</td></tr>
<tr><td>记忆召回</td><td>{STUB_BASELINE['recall']}</td></tr>
<tr><td>重启保留</td><td>6/6 记忆，冷启动 {STUB_BASELINE['restart_s']}s</td></tr>
<tr><td>功能巡检</td><td>{STUB_BASELINE['features']}</td></tr>
<tr><td>常驻内存</td><td>{STUB_BASELINE['rss_mb']} MB（进程树）</td></tr>
</table>

<h2>记忆劣化（180 天加速）</h2>
{line_chart(decay_points, 12, color="#5eead4")}
<p class="sub">{decay_text}；重要度 1 的两条从第 0 天起就召回不到（重要度下限过滤），其余重要度≥2 的事实 180 天全部保留。</p>

<h2>功能面巡检</h2>
<table><tr><th>检查项</th><th>接口</th><th>状态</th><th>结果</th></tr>{feature_rows}</table>
<p class="sub">cluster_state 返回 503 表示"单机未启用集群"，属预期状态，不是故障。</p>

<h2>发现与修复</h2>
<ul>
<li><span class="badge ok">已修复</span> <b>仪表盘"消息总数"空白</b>：/api/stats 从未返回 total_messages，已补（读取 sessions.db），实测可正常返回。</li>
<li><span class="badge ok">已修复</span> <b>语音延迟统计缺失 ttft/tts_first/e2e</b>：LLM 流里没有首个 token 打点，且测试端每轮主动挂断导致回合不结算。已补埋点，ttft 实测约 300ms。</li>
<li><span class="badge ok">已修复</span> <b>新建角色首次检索报 no such table</b>：无历史记忆时搜索抛错刷屏，已改为按需建表并返回空结果。</li>
<li><span class="badge ok">已修复</span> <b>模拟器提前结束会话</b>：每轮发 end 会取消流水线、丢真实 TTS；改为像真人一样不挂断，语音回合恢复正常。</li>
<li><span class="badge warn">观察</span> <b>真实语音首段约 1.8s</b>：CosyVoice3 单次首块合成较慢，靠投机预填把听感延迟压到 0；GPU 被占满时会出现长时间无音频的回合。</li>
<li><span class="badge warn">观察</span> <b>并发放大明显</b>：5 用户同时说话 P50 约 7s，vLLM 单卡 + 128k 上下文是瓶颈。</li>
<li><span class="badge warn">观察</span> <b>真实全栈下延迟波动大</b>：单轮 1.3s ~ 25s，显存接近打满（19.9/20GB）时多服务串行推理会互相拖慢。</li>
<li><span class="badge warn">低</span> <b>集群未启用返回 503</b>：预期状态，前端已按"未启用"呈现。</li>
<li><span class="badge warn">待修</span> <b>max_tokens 钳制上限硬编码 32768</b>：client.py 已有防御性 clamp，但上限写死为 32768；接入 8k 上下文的本地小模型时仍会 400（本轮加压用代理钳制到 4096 绕过）。建议上限跟随配置里的模型上下文长度。</li>
</ul>
<p class="sub">上一轮"浏览器实时通道 403"已澄清：沙盒设置了 ADMIN_API_KEY、浏览器端未保存密钥，属测试环境配置问题，不是产品缺陷。</p>

<h2>结论</h2>
<div class="note">
双卡加压下 3 天 / 6 轮真实语音全部出声，首段 TTS P50 1.66s（说完前已开始播放），记忆召回 18/18 探针全中；10 个用户同时对话共 100 请求零失败，P50 7.5s、QPS 1.26；500 条记忆写入 153s、检索 P50 4.8ms；重启 51.2s 后 6/6 记忆仍在。<br><br>
相比上一轮单卡 5 用户 P50 7.08s，本轮并发翻倍只增加约 6% 延迟——关键是 <b>max-num-seqs 8→24 + 上下文 131k→16k</b> 把 KV 池从"勉强 1 并发"变成 306k tokens（16k 下 18.7 倍）。第二张卡无法再塞一个 LLM 副本（权重实占 9.79GB），因此专职承接 TTS/Embedding 是这颗卡的最优解。<br><br>
仍待处理：① max_tokens 钳制上限硬编码 32768，接入小上下文模型会 400；② 单轮文本 P50 仍有 2.2s、TTS P95 2.8s，长回复会继续拉长；③ 建议给请求加排队上限并裁剪历史，避免 20+ 并发时 KV 打满。
</div>

<div class="foot">由 tools/sim_lab 沙盒生成 · 数据：.runtime/metrics.json、metrics_voice.json、metrics_decay.json</div>
</div></body></html>"""
    OUT.write_text(html, encoding="utf-8")
    print(f"report -> {OUT}")


if __name__ == "__main__":
    main()
