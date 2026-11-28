"""虚拟音频线（VB-Audio Virtual Cable）可用性探测。

本机验证项：
- CABLE Output（采集端）可被 DirectShow 打开并录到音频数据；
- CABLE Input（播放端）存在于系统渲染设备列表（注册表 MMDevices）。
说明：自动"播放到指定设备"需额外音频库（本机未安装），因此回环节拍只做采集侧验证；
对话链路的音频回环在 sim_user 中以应用真实边界（/ws 裸 PCM）注入，等价且可重复。
"""

from __future__ import annotations

import json
import re
import subprocess
import wave
from pathlib import Path

import imageio_ffmpeg

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
RUNTIME = Path(__file__).resolve().parent / ".runtime"


def list_dshow() -> str:
    proc = subprocess.run([FFMPEG, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    return (proc.stderr or "") + (proc.stdout or "")


def pick(lines: str, keyword: str) -> str | None:
    for line in lines.splitlines():
        if keyword.lower() in line.lower() and '"' in line:
            return re.findall(r'"([^"]+)"', line)[0]
    return None


def render_devices() -> list[str]:
    """通过 PowerShell 读取 Render 设备友好名（与人工排查同一路径）。"""
    script = (
        "Get-ChildItem 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\MMDevices\\Audio\\Render' "
        "-ErrorAction SilentlyContinue | ForEach-Object { "
        "$p=(Get-ItemProperty \"$($_.PSPath)\\Properties\" -ErrorAction SilentlyContinue); "
        "if($p.'{b3f8fa53-0004-438e-9003-51a46e139bfc},6'){ "
        "$p.'{b3f8fa53-0004-438e-9003-51a46e139bfc},6' } }"
    )
    proc = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]


def main() -> int:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    listing = list_dshow()
    rec_name = pick(listing, "CABLE Output")
    renders = render_devices()
    cable_render = [n for n in renders if "VB-Audio" in n or "CABLE" in n.upper()]
    out = {
        "capture_device": rec_name,
        "render_cable_present": bool(cable_render),
        "render_devices_matched": cable_render,
    }

    if rec_name:
        rec = RUNTIME / "cable_record.wav"
        proc = subprocess.run([FFMPEG, "-hide_banner", "-y", "-f", "dshow", "-i", f"audio={rec_name}",
                               "-t", "2", "-ac", "1", "-ar", "16000", str(rec)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        out["capture_exit"] = proc.returncode
        if rec.exists():
            with wave.open(str(rec), "rb") as wf:
                out["captured_seconds"] = round(wf.getnframes() / wf.getframerate(), 2)
                frames = wf.readframes(min(wf.getnframes(), 16000 * 2))
            samples = json.loads("[" + ",".join(str(int.from_bytes(frames[i:i + 2], "little", signed=True))
                                                for i in range(0, min(len(frames), 6400), 2)) + "]")
            out["peak_amplitude"] = max(abs(s) for s in samples) if samples else 0
            out["capture_ok"] = True
        else:
            out["capture_ok"] = False
            out["capture_error"] = (proc.stderr or "")[-600:]

    (RUNTIME / "cable_result.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("capture_ok") and out.get("render_cable_present") else 1


if __name__ == "__main__":
    raise SystemExit(main())
