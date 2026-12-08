#!/usr/bin/env python3
"""端到端试跑与性能记录（仅标准库）。

前提：服务已启动（`scripts/run_local.sh` 或 `docker compose up`），
样例已由 `scripts/make_samples.py` 生成（缺失时本脚本会自动生成）。

执行序列：
  1. /health、/docs、/openapi.json、/files；
  2. 合法版 valid_long_silence.wav：测 WAV 首字节等待，流式下载 256 MiB，
     对照 manifest 校验大小/SHA-256/WAV 参数；
  3. 同源尾部截断版 tail_truncated.wav：断言 400 与 manifest 中的 code/offset；
  4. 再转一次合法版（证明失败后下一份仍可转、且重复转制 RSS 受控）；
  5. 三个边界错误夹具逐个核对 code/offset；
  6. 不存在文件 → 404。

全程并行采样：
  * 宿主侧扫描 /proc 中服务进程（cmdline 含 app.main:app）的 VmRSS 峰值；
  * 轮询 work 目录 wavl-*.wav 的总大小，得临时文件峰值；
  * 汇总服务自身写入 reports/metrics.jsonl 的每请求 RSS/VmHWM/temp_peak。

产出：
  reports/measurements.json   机器可读全部数字与断言
  reports/MEASUREMENTS.md     人读记录表
退出码非 0 表示功能或 RSS 上限断言失败。
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import make_samples as ms  # noqa: E402

BASE = os.environ.get("WAVL_BASE_URL", "http://127.0.0.1:8000")
WORK_DIR = Path(os.environ.get("WAVL_WORK_DIR", str(REPO_ROOT / "work")))
METRICS_FILE = Path(os.environ.get("WAVL_METRICS_FILE", str(REPO_ROOT / "reports" / "metrics.jsonl")))
OUT_DIR = REPO_ROOT / "reports" / "out"
REPORT_JSON = REPO_ROOT / "reports" / "measurements.json"
REPORT_MD = REPO_ROOT / "reports" / "MEASUREMENTS.md"
RSS_LIMIT_KIB = 128 * 1024  # 128 MiB

results: dict = {"base": BASE, "started_at": time.time(), "scenarios": [], "checks": []}
checks_lock = threading.Lock()


def record_check(name: str, ok: bool, detail: str = "") -> bool:
    with checks_lock:
        results["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return ok


# --- 后台采样器 ----------------------------------------------------------------


class HostRssWatcher(threading.Thread):
    """在宿主 /proc 中找到 uvicorn(app.main:app) 进程并周期采样 VmRSS。"""

    def __init__(self, interval: float = 0.02) -> None:
        super().__init__(daemon=True)
        self.interval = interval
        self.stop_event = threading.Event()
        self.peak_kb = 0
        self.pid: int | None = None
        self.final_hwm_kb: int | None = None

    def _find_pid(self) -> int | None:
        candidates = []
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                cmd = (proc / "cmdline").read_bytes().replace(b"\x00", b" ")
                comm = (proc / "comm").read_text().strip()
            except OSError:
                continue
            # 必须是真正的 Python 服务进程（uvicorn app.main:app），
            # 排除命令行文本里含有该字符串的 bash 包装进程与试跑脚本自身。
            if (
                comm.startswith("python")
                and b"app.main:app" in cmd
                and b"run_trial" not in cmd
            ):
                candidates.append(int(proc.name))
        return candidates[0] if candidates else None

    @staticmethod
    def _vm_field(pid: int, field: str) -> int | None:
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith(field + ":"):
                    return int(line.split()[1])
        except OSError:
            return None
        return None

    def run(self) -> None:
        while not self.stop_event.is_set():
            if self.pid is None:
                self.pid = self._find_pid()
            if self.pid is not None:
                rss = self._vm_field(self.pid, "VmRSS")
                if rss is not None:
                    self.peak_kb = max(self.peak_kb, rss)
                hwm = self._vm_field(self.pid, "VmHWM")
                if hwm is not None:
                    self.final_hwm_kb = hwm
            self.stop_event.wait(self.interval)

    def stop(self) -> None:
        self.stop_event.set()
        self.join(timeout=2)


class TempPeakWatcher(threading.Thread):
    """轮询 work 目录内 wavl 临时文件总占用峰值。"""

    def __init__(self, work_dir: Path, interval: float = 0.01) -> None:
        super().__init__(daemon=True)
        self.work_dir = work_dir
        self.interval = interval
        self.stop_event = threading.Event()
        self.peak_bytes = 0
        self.peak_files: list[str] = []

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                total = 0
                names = []
                for p in self.work_dir.glob("wavl-*.wav"):
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    total += st.st_size
                    names.append(f"{p.name}={st.st_size}")
                if total > self.peak_bytes:
                    self.peak_bytes = total
                    self.peak_files = names
            except OSError:
                pass
            self.stop_event.wait(self.interval)

    def stop(self) -> None:
        self.stop_event.set()
        self.join(timeout=2)


# --- HTTP 辅助 -----------------------------------------------------------------


def connect() -> http.client.HTTPConnection:
    parts = urlsplit(BASE)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 8000
    return http.client.HTTPConnection(host, port, timeout=600)


def wait_health(timeout_s: float = 60) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            conn = connect()
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
            if resp.status == 200 and b'"ok"' in body:
                print(f"[health] 服务就绪: {body.decode()[:200]}")
                return True
        except OSError:
            pass
        time.sleep(0.5)
    return False


def get_json(path: str) -> tuple[int, dict, float]:
    t0 = time.perf_counter()
    conn = connect()
    conn.request("GET", path)
    resp = conn.getresponse()
    raw = resp.read()
    dt = (time.perf_counter() - t0) * 1000
    conn.close()
    try:
        return resp.status, json.loads(raw.decode("utf-8")), dt
    except json.JSONDecodeError:
        return resp.status, {"_raw": raw.decode("utf-8", "replace")[:500]}, dt


def convert_download(filename: str, dest: Path) -> dict:
    """调用转换接口并流式落盘，返回计时/校验信息。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    conn = connect()
    conn.request("GET", f"/convert/{filename}", headers={"Accept": "audio/wav, application/json"})
    resp = conn.getresponse()
    t_headers = (time.perf_counter() - t0) * 1000
    status = resp.status
    headers = {k.lower(): v for k, v in resp.getheaders()}

    if status != 200:
        raw = resp.read()
        conn.close()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            payload = {"_raw": raw.decode("utf-8", "replace")}
        return {
            "filename": filename, "status": status,
            "ttfb_headers_ms": round(t_headers, 2),
            "total_ms": round((time.perf_counter() - t0) * 1000, 2),
            "error": payload,
        }

    first = resp.read(65536)
    t_first_body = (time.perf_counter() - t0) * 1000
    digest = hashlib.sha256()
    total = 0
    with open(dest, "wb") as fh:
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
    t_total = (time.perf_counter() - t0) * 1000
    conn.close()

    wave_info = {}
    try:
        with wave.open(str(dest), "rb") as w:
            wave_info = {
                "channels": w.getnchannels(), "sampwidth": w.getsampwidth(),
                "framerate": w.getframerate(), "nframes": w.getnframes(),
            }
    except wave.Error as exc:
        wave_info = {"error": str(exc)}

    return {
        "filename": filename, "status": status,
        "ttfb_headers_ms": round(t_headers, 2),
        "ttfb_first_body_ms": round(t_first_body, 2),
        "total_ms": round(t_total, 2),
        "throughput_mib_s": round(total / (t_total / 1000) / 1024 / 1024, 2) if t_total else None,
        "content_type": headers.get("content-type"),
        "content_length_header": int(headers["content-length"]) if "content-length" in headers else None,
        "x_pcm_bytes": int(headers["x-wavl-pcm-bytes"]) if "x-wavl-pcm-bytes" in headers else None,
        "x_temp_peak_bytes": int(headers["x-wavl-temp-peak-bytes"]) if "x-wavl-temp-peak-bytes" in headers else None,
        "bytes_on_disk": total,
        "sha256": digest.hexdigest(),
        "wave": wave_info,
        "saved_to": str(dest.relative_to(REPO_ROOT)) if dest.is_relative_to(REPO_ROOT) else str(dest),
    }


# --- 主流程 --------------------------------------------------------------------


def main() -> int:
    print(f"== wavl 端到端试跑，目标 {BASE} ==")
    manifest = ms.generate(REPO_ROOT / "samples" / "input")
    if not wait_health():
        print("服务未就绪，请先运行 scripts/run_local.sh 或 docker compose up")
        return 3

    rss_watch = HostRssWatcher()
    rss_watch.start()
    temp_watch = TempPeakWatcher(WORK_DIR)
    temp_watch.start()
    run_start = time.time()
    ttfb_valid: float | None = None

    failures = 0
    try:
        # 1) 文档与元数据
        status, docs, dt = get_json("/openapi.json")
        paths = sorted(docs.get("paths", {}).keys()) if isinstance(docs, dict) else []
        record_check("/openapi.json 200 且含 /convert/{filename}",
                     status == 200 and "/convert/{filename}" in paths, f"status={status} paths={paths}")
        results["scenarios"].append({"name": "openapi", "status": status, "ms": round(dt, 1), "paths": paths})

        conn = connect()
        conn.request("GET", "/docs")
        resp = conn.getresponse()
        docs_html = resp.read().decode("utf-8", "replace")
        docs_status = resp.status
        conn.close()
        record_check("/docs 返回 Swagger UI", docs_status == 200 and "swagger" in docs_html.lower(),
                     f"status={docs_status} bytes={len(docs_html)}")

        status, files_json, dt = get_json("/files")
        names = [f["name"] for f in files_json.get("files", [])]
        record_check("/files 列出全部 5 个样例",
                     status == 200 and all(n in names for n in
                     ["valid_long_silence.wav", "tail_truncated.wav", "error_oob.wav",
                      "error_padding.wav", "error_trunc.wav"]),
                     f"names={names}")
        results["scenarios"].append({"name": "files", "status": status, "files": names})

        # 2) 合法版第一次转制（核心性能记录）
        valid_meta = manifest["valid"]
        v1 = convert_download("valid_long_silence.wav", OUT_DIR / "valid_long_silence.wav")
        results["scenarios"].append({"name": "valid_run1", **v1})
        print(f"[valid#1] TTFB首字节={v1.get('ttfb_first_body_ms')} ms "
              f"总耗时={v1.get('total_ms')} ms 落盘={v1.get('bytes_on_disk')} B")
        ok = (
            v1["status"] == 200
            and v1["bytes_on_disk"] == valid_meta["output_wav_bytes"]
            and v1["content_length_header"] == valid_meta["output_wav_bytes"]
            and v1["sha256"] == valid_meta["expected_output_sha256"]
            and v1["wave"].get("nframes") == valid_meta["expanded_total_samples"]
            and v1["wave"].get("framerate") == 8000
            and v1["wave"].get("channels") == 1 and v1["wave"].get("sampwidth") == 2
            and v1.get("content_type") == "audio/wav"
        )
        record_check("合法版转制：200/大小/SHA-256/WAV 参数/Content-Type 全部正确", ok,
                     f"size={v1.get('bytes_on_disk')} sha={'ok' if v1.get('sha256')==valid_meta['expected_output_sha256'] else 'MISMATCH'}")
        ttfb_valid = v1["ttfb_first_body_ms"]

        # 3) 同源尾部截断版 → 结构化错误 + 偏移
        trunc_meta = manifest["tail_truncated"]
        t1 = convert_download("tail_truncated.wav", OUT_DIR / "tail_truncated.json")
        results["scenarios"].append({"name": "tail_truncated", **t1})
        err = t1.get("error", {})
        exp = trunc_meta["expected_error"]
        record_check(
            "尾部截断版返回 400 且 code/offset 正确",
            t1["status"] == 400 and err.get("code") == exp["code"] and err.get("offset") == exp["offset"],
            f"status={t1['status']} code={err.get('code')} offset={err.get('offset')} "
            f"期望 {exp['code']}@{exp['offset']} msg={err.get('message')}",
        )

        # 4) 失败后再转一次合法版（下一份仍可转 + 第二次重转 RSS）
        v2 = convert_download("valid_long_silence.wav", OUT_DIR / "valid_long_silence.run2.wav")
        results["scenarios"].append({"name": "valid_run2", **v2})
        record_check(
            "截断错误后再次转制合法版成功（接口无状态、可连续服务）",
            v2["status"] == 200 and v2["bytes_on_disk"] == valid_meta["output_wav_bytes"]
            and v2["sha256"] == valid_meta["expected_output_sha256"],
            f"status={v2['status']} ttfb={v2.get('ttfb_first_body_ms')} ms",
        )
        # 第二次输出与第一次逐字节一致（同输入确定性展开）。
        same_sha = v1.get("sha256") == v2.get("sha256")
        record_check("两次合法转制输出 SHA-256 相同（确定性）", same_sha)

        # 5) 三个边界错误夹具
        for key in ("error_oob", "error_padding", "error_trunc"):
            item = manifest[key]
            r = convert_download(item["file"], OUT_DIR / f"{key}.json")
            results["scenarios"].append({"name": key, **r})
            e = r.get("error", {})
            want = item["expected_error"]
            record_check(
                f"{item['file']} → {want['code']} @ {want['offset']}",
                r["status"] == 400 and e.get("code") == want["code"] and e.get("offset") == want["offset"],
                f"status={r['status']} code={e.get('code')} offset={e.get('offset')} msg={e.get('message')}",
            )

        # 6) 不存在的文件 → 404
        nf = convert_download("does_not_exist.wav", OUT_DIR / "notfound.json")
        results["scenarios"].append({"name": "not_found", **nf})
        record_check("不存在文件返回 404 FILE_NOT_FOUND",
                     nf["status"] == 404 and nf.get("error", {}).get("code") == "FILE_NOT_FOUND",
                     f"status={nf['status']} code={nf.get('error', {}).get('code')}")

    finally:
        rss_watch.stop()
        temp_watch.stop()
        results["finished_at"] = time.time()
        results["duration_s"] = round(results["finished_at"] - run_start, 2)
        results["host_rss"] = {
            "server_pid": rss_watch.pid,
            "peak_vmRSS_kb": rss_watch.peak_kb,
            "peak_vmRSS_mib": round(rss_watch.peak_kb / 1024, 2),
            "final_vmHWM_kb": rss_watch.final_hwm_kb,
            "final_vmHWM_mib": round((rss_watch.final_hwm_kb or 0) / 1024, 2),
            "limit_mib": 128,
        }
        results["temp_file"] = {
            "work_dir": str(WORK_DIR),
            "peak_bytes": temp_watch.peak_bytes,
            "peak_mib": round(temp_watch.peak_bytes / 1024 / 1024, 3),
            "peak_files_sample": temp_watch.peak_files[:3],
        }

        # 汇总服务端 metrics（本次运行时间窗内）。
        metric_records = []
        if METRICS_FILE.exists():
            for rec in MetricsReader(METRICS_FILE).read_all():
                if rec.get("ts", 0) >= run_start - 5:
                    metric_records.append(rec)
        results["metric_records"] = metric_records
        ok_records = [r for r in metric_records if r.get("ok")]
        results["server_rss"] = {
            "max_request_sampled_rss_kb": max(
                (r.get("rss_peak_sampled_kb") or 0 for r in metric_records), default=0),
            "max_vm_hwm_kb": max((r.get("vm_hwm_kb") or 0 for r in metric_records), default=0),
            "max_temp_peak_bytes": max((r.get("temp_peak_bytes") or 0 for r in ok_records), default=0),
            "valid_ttfb_server_processing_ms": [
                {"filename": r.get("filename"), "duration_ms": r.get("duration_ms"),
                 "rss_peak_sampled_kb": r.get("rss_peak_sampled_kb"),
                 "vm_hwm_kb": r.get("vm_hwm_kb"), "temp_peak_bytes": r.get("temp_peak_bytes")}
                for r in ok_records
            ],
        }
        results["valid_ttfb_first_body_ms"] = ttfb_valid

        # RSS 上限断言：宿主独立采样峰值与服务自报 VmHWM 都必须 <= 128 MiB。
        host_peak_kb = rss_watch.peak_kb or 0
        hwm_kb = results["server_rss"]["max_vm_hwm_kb"] or rss_watch.final_hwm_kb or 0
        rss_ok = max(host_peak_kb, hwm_kb) <= RSS_LIMIT_KIB
        record_check("服务进程峰值 RSS ≤ 128 MiB（宿主采样 + /proc VmHWM 交叉验证）",
                     rss_ok,
                     f"host_peak={host_peak_kb/1024:.1f} MiB, vmHWM={hwm_kb/1024:.1f} MiB")
        if not rss_ok:
            failures += 1

        failed_checks = [c for c in results["checks"] if not c["ok"]]
        results["all_checks_passed"] = not failed_checks
        results["failed_checks"] = failed_checks

        REPORT_JSON.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        write_markdown_report(results)
        print(f"\n报告已写入 {REPORT_JSON} 与 {REPORT_MD}")
        print(f"检查 {len(results['checks'])-len(failed_checks)}/{len(results['checks'])} 通过；"
              f"宿主 RSS 峰值 {host_peak_kb/1024:.1f} MiB；"
              f"临时文件峰值 {temp_watch.peak_bytes/1024/1024:.2f} MiB；"
              f"合法版 WAV 首字节等待 {results.get('valid_ttfb_first_body_ms')} ms")
        return 0 if not failed_checks else 1


class MetricsReader:
    def __init__(self, path: Path) -> None:
        self.path = path

    def read_all(self) -> list[dict]:
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return out


def write_markdown_report(r: dict) -> None:
    lines = [
        "# wavl 转制试跑记录（run_trial 自动生成）",
        "",
        f"- 目标服务：`{r['base']}`",
        f"- 试跑时长：{r.get('duration_s')} s",
        f"- 检查结果：{len(r['checks']) - len(r['failed_checks'])}/{len(r['checks'])} 通过",
        "",
        "## 合法版（256 MiB 展开 PCM）关键指标",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
    ]
    v1 = next((s for s in r["scenarios"] if s.get("name") == "valid_run1"), {})
    lines += [
        f"| WAV 首字节等待（客户端收到首个 body 字节） | {v1.get('ttfb_first_body_ms')} ms |",
        f"| 响应头等待 TTFB(headers) | {v1.get('ttfb_headers_ms')} ms |",
        f"| 服务端处理+落临时文件耗时（metrics duration_ms） | "
        f"{(r['server_rss']['valid_ttfb_server_processing_ms'] or [{}])[0].get('duration_ms')} ms |",
        f"| 客户端总下载耗时 | {v1.get('total_ms')} ms |",
        f"| 下载吞吐 | {v1.get('throughput_mib_s')} MiB/s |",
        f"| 输出 WAV 字节数 | {v1.get('bytes_on_disk')}（44 + 256 MiB = 268,435,500） |",
        f"| 输出 SHA-256 | `{v1.get('sha256')}` |",
        f"| 临时文件峰值占用（宿主轮询） | {r['temp_file']['peak_bytes']} 字节 "
        f"（{r['temp_file']['peak_mib']} MiB） |",
        f"| 服务自报临时文件峰值 | {r['server_rss']['max_temp_peak_bytes']} 字节 |",
        f"| 服务进程 RSS 峰值（宿主 /proc 采样） | {r['host_rss']['peak_vmRSS_mib']} MiB |",
        f"| 服务进程 VmHWM（累计峰值） | {r['host_rss']['final_vmHWM_mib']} MiB |",
        f"| 每请求采样 RSS 峰值最大 | {r['server_rss']['max_request_sampled_rss_kb']/1024:.2f} MiB |",
        f"| RSS 上限 | 128 MiB |",
        "",
        "## 错误样例返回偏移",
        "",
        "| 文件 | HTTP | code | offset | 期望 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for name, expected_code, expected_off in [
        ("tail_truncated", "TRUNCATED", 96),
        ("error_oob", "OUT_OF_BOUNDS", None),
        ("error_padding", "MISSING_PADDING", None),
        ("error_trunc", "CHUNK_HEADER_TRUNCATED", None),
        ("not_found", "FILE_NOT_FOUND", 0),
    ]:
        s = next((x for x in r["scenarios"] if x.get("name") == name), {})
        e = s.get("error", {}) if isinstance(s, dict) else {}
        lines.append(
            f"| {s.get('filename', name)} | {s.get('status')} | {e.get('code')} | "
            f"{e.get('offset')} | {expected_code}@{expected_off if expected_off is not None else 'manifest'} |"
        )
    lines += ["", "## 全部检查", ""]
    for c in r["checks"]:
        lines.append(f"- {'✅' if c['ok'] else '❌'} {c['name']}" + (f" — {c['detail']}" if c.get("detail") else ""))
    REPORT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
