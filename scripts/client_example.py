#!/usr/bin/env python3
"""调用 wavl 转制台的 Python 样例（仅标准库）。

在 Docker Compose 启动服务后运行：

    python3 scripts/client_example.py valid_long_silence.wav
    python3 scripts/client_example.py tail_truncated.wav   # 看带偏移的错误 JSON

可选参数：
    --base http://127.0.0.1:8000   服务地址
    --out  reports/out             下载目录

脚本会：
1. 发起 GET /convert/<filename>，记录响应头等待与 WAV 首字节等待；
2. 流式把响应体写到本地（不把 256 MiB 读进内存）；
3. 若是合法 WAV，用 wave 核对参数，并对照 samples/input/manifest.json
   校验大小与 SHA-256（manifest 存在时）。
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import sys
import time
import wave
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = REPO_ROOT / "samples" / "input" / "manifest.json"


def parse_base(base: str) -> tuple[str, int, str]:
    parts = urlsplit(base)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 8000)
    prefix = parts.path.rstrip("/")
    return host, port, prefix


def call_convert(base: str, filename: str, out_dir: Path) -> int:
    host, port, prefix = parse_base(base)
    out_dir.mkdir(parents=True, exist_ok=True)
    url_path = f"{prefix}/convert/{filename}"

    conn = http.client.HTTPConnection(host, port, timeout=600)
    t0 = time.perf_counter()
    conn.request("GET", url_path, headers={"Accept": "audio/wav, application/json"})
    resp = conn.getresponse()
    t_headers = time.perf_counter() - t0
    status = resp.status
    # http.client 的响应头是大小写不敏感的映射；线上头名经 uvicorn 归一为小写。
    headers = resp.headers

    if status != 200:
        body = resp.read()
        t_body = time.perf_counter() - t0
        conn.close()
        print(f"HTTP {status}（响应头等待 {t_headers*1000:.1f} ms，总耗时 {t_body*1000:.1f} ms）")
        try:
            payload = json.loads(body.decode("utf-8"))
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            print(f"\n→ 错误偏移 offset = {payload.get('offset')}（code={payload.get('code')}）")
        except (json.JSONDecodeError, UnicodeDecodeError):
            print(body[:2000].decode("utf-8", "replace"))
        return status

    # 成功：流式落盘，测量首字节等待。
    out_path = out_dir / (Path(filename).stem + ".wav")
    first = resp.read(65536)
    t_first_byte = time.perf_counter() - t0
    digest = hashlib.sha256()
    total = 0
    with open(out_path, "wb") as fh:
        fh.write(first)
        digest.update(first)
        total += len(first)
        while True:
            block = resp.read(1 << 20)
            if not block:
                break
            fh.write(block)
            digest.update(block)
            total += len(block)
    t_total = time.perf_counter() - t0
    conn.close()

    print(f"HTTP 200  Content-Type={headers.get('Content-Type')}")
    print(f"Content-Length={headers.get('Content-Length')}  实际落盘={total} 字节")
    print(f"响应头等待 TTFB(headers) = {t_headers*1000:.1f} ms")
    print(f"WAV 首字节等待 TTFB(body) = {t_first_byte*1000:.1f} ms")
    print(f"总下载耗时 = {t_total:.2f} s（有效吞吐约 {total / t_total / 1024 / 1024:.1f} MiB/s）")
    print(f"X-Wavl-Pcm-Bytes = {headers.get('X-Wavl-Pcm-Bytes')}")
    print(f"X-Wavl-Temp-Peak-Bytes = {headers.get('X-Wavl-Temp-Peak-Bytes')}")
    print(f"SHA-256 = {digest.hexdigest()}")
    print(f"输出文件: {out_path}")

    try:
        with wave.open(str(out_path), "rb") as w:
            print(
                f"WAV 参数: {w.getnchannels()} ch, {w.getsampwidth()*8} bit, "
                f"{w.getframerate()} Hz, {w.getnframes()} frames"
            )
    except wave.Error as exc:
        print(f"⚠️ wave 无法打开输出: {exc}")

    if MANIFEST.exists():
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        item = manifest.get("valid") if filename == manifest["valid"]["file"] else None
        if item:
            ok_size = total == item["output_wav_bytes"]
            ok_sha = digest.hexdigest() == item["expected_output_sha256"]
            print(f"对照 manifest: 大小 {'一致' if ok_size else '不一致'}；"
                  f"SHA-256 {'一致' if ok_sha else '不一致'}")
            return 0 if (ok_size and ok_sha) else 2
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="wavl 转制接口 Python 样例客户端")
    ap.add_argument("filename", help="只读卷中的文件名，如 valid_long_silence.wav")
    ap.add_argument("--base", default="http://127.0.0.1:8000", help="服务地址")
    ap.add_argument("--out", default=str(REPO_ROOT / "reports" / "out"), help="下载目录")
    args = ap.parse_args()
    try:
        return call_convert(args.base, args.filename, Path(args.out))
    except (OSError, http.client.HTTPException) as exc:
        print(f"无法连接 {args.base}: {exc}", file=sys.stderr)
        print("请先启动服务：docker compose up --build  或  scripts/run_local.sh", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
