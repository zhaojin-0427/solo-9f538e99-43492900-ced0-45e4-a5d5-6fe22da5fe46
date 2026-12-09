#!/usr/bin/env python3
"""可重复的同名换稿并发演练（仅标准库）。

被测修复：``GET /convert/{filename}`` 对同名原子替换必须不串版——成品的
采样率、样点与 slnt 延续值来自同一份已校验原稿。

前置：
  * 样稿由 ``scripts/make_swap_samples.py`` 生成（缺失时本脚本自动生成）：
    rev_a / rev_b 两份 wavl 容器等长（98 B）、块布局与样点不同，各含
    256 MiB 原始 PCM 展开量；另有 rev_b 的同名截断稿；
  * 服务以 Docker Compose（``docker-compose.drill.yml``）或本地子进程方式
    运行，且设置了演练闸门环境变量（本脚本在本地模式自动设置；Compose
    文件已内置），闸门文件由本脚本在共享卷上放置/删除。

演练序列（同名文件统一叫 ``recording.wavl.wav``）：

  S0 基线：rev_a、rev_b 各自单独转制，落盘两份参考 WAV，与
     ``swap_manifest.json`` 的独立转制 SHA-256 核对；
  S1 旧请求暂停（校验后闸门）→ 换稿 → 放行：旧请求返回 409
     FILE_REPLACED；随后重试必须拿到完整新版（rev_b）；
  S2 旧请求暂停（渲染前闸门）→ 换稿 → 放行：旧 fd 仍指旧 inode，
     旧请求交付**完整旧版**（rev_a 的 SHA/采样率），这是任务允许的
     两种行为之一；换稿后新发起的请求拿到**完整新版**（rev_b）；
  S3 并发下载：一个旧请求慢速下载（每块之间睡眠，制造下载期换稿窗口），
     期间原子换入 rev_b；旧连接的完整下载必须仍是 rev_a 摘要，同时
     新请求得到完整 rev_b；
  S4 同名换入截断稿：新请求返回 4xx，code=TRUNCATED，offset 与
     manifest 中的文件偏移一致。

全程采样服务进程 VmRSS 峰值，断言 ≤ 128 MiB。下载结果用每版单独转制的
WAV 摘要核对（见 S0）。

用法：
  python3 -I scripts/run_swap_drill.py                # 本地子进程模式（默认）
  python3 -I scripts/run_swap_drill.py --mode docker  # 连接已启动的 Compose
  WAVL_BASE_URL=http://127.0.0.1:8000 python3 -I scripts/run_swap_drill.py --mode attach
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import make_swap_samples as mss  # noqa: E402

SHARED_NAME = "recording.wavl.wav"
RSS_LIMIT_KIB = 128 * 1024
REPORT_JSON = REPO_ROOT / "reports" / "swap_drill.json"
REPORT_MD = REPO_ROOT / "reports" / "swap_drill.md"
OUT_DIR = REPO_ROOT / "reports" / "out" / "swap"

results: dict = {"started_at": time.time(), "checks": [], "scenarios": []}
checks_lock = threading.Lock()


def record_check(name: str, ok: bool, detail: str = "") -> bool:
    with checks_lock:
        results["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return ok


# --- 服务进程 RSS 采样 ----------------------------------------------------------


class RssWatcher(threading.Thread):
    """周期采样目标 uvicorn 进程（本地子进程或 /proc 中匹配的服务）VmRSS。"""

    def __init__(self, pid: int | None = None, interval: float = 0.02) -> None:
        super().__init__(daemon=True)
        self.interval = interval
        self.pid = pid
        self.stop_event = threading.Event()
        self.peak_kb = 0
        self.final_hwm_kb = 0

    @staticmethod
    def _field(pid: int, field: str) -> int | None:
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith(field + ":"):
                    return int(line.split()[1])
        except OSError:
            return None
        return None

    def _find_pid(self) -> int | None:
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                cmd = (proc / "cmdline").read_bytes().replace(b"\x00", b" ")
                comm = (proc / "comm").read_text().strip()
            except OSError:
                continue
            if comm.startswith("python") and b"app.main:app" in cmd and b"run_swap_drill" not in cmd:
                return int(proc.name)
        return None

    def run(self) -> None:
        while not self.stop_event.is_set():
            if self.pid is None:
                self.pid = self._find_pid()
            if self.pid is not None:
                rss = self._field(self.pid, "VmRSS")
                if rss:
                    self.peak_kb = max(self.peak_kb, rss)
                hwm = self._field(self.pid, "VmHWM")
                if hwm:
                    self.final_hwm_kb = hwm
            self.stop_event.wait(self.interval)

    def stop(self) -> None:
        self.stop_event.set()
        self.join(timeout=2)


# --- HTTP 客户端 ----------------------------------------------------------------


def http_connect(base: str) -> http.client.HTTPConnection:
    parts = urlsplit(base)
    return http.client.HTTPConnection(
        parts.hostname or "127.0.0.1", parts.port or 8000, timeout=900
    )


def wait_health(base: str, timeout_s: float = 90) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            conn = http_connect(base)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            resp.read()
            conn.close()
            if resp.status == 200:
                return True
        except OSError:
            pass
        time.sleep(0.5)
    return False


def convert_streaming(
    base: str, dest: Path, slow: bool = False, read_delay: float = 0.05
) -> dict:
    """调用转换接口，流式落盘并计算 SHA-256；slow=True 时每块睡眠制造窗口。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    conn = http_connect(base)
    conn.request("GET", f"/convert/{SHARED_NAME}",
                 headers={"Accept": "audio/wav, application/json"})
    resp = conn.getresponse()
    status = resp.status
    headers = {k.lower(): v for k, v in resp.getheaders()}

    if status != 200:
        raw = resp.read()
        conn.close()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            payload = {"_raw": raw.decode("utf-8", "replace")}
        return {"status": status, "headers": headers, "error": payload}

    digest = hashlib.sha256()
    total = 0
    with open(dest, "wb") as fh:
        while True:
            block = resp.read(1 << 20)
            if not block:
                break
            fh.write(block)
            digest.update(block)
            total += len(block)
            if slow:
                time.sleep(read_delay)
    conn.close()
    rate = int(headers["x-wavl-sample-rate"]) if "x-wavl-sample-rate" in headers else None
    revision = headers.get("x-wavl-revision")
    return {
        "status": status, "headers": headers, "bytes": total,
        "sha256": digest.hexdigest(), "sample_rate": rate, "revision": revision,
        "saved_to": str(dest.relative_to(REPO_ROOT)) if dest.is_relative_to(REPO_ROOT) else str(dest),
    }


def convert_headers_only(base: str) -> dict:
    """只取响应头与错误体（用于 409/4xx 场景，不下载大文件）。"""
    conn = http_connect(base)
    conn.request("GET", f"/convert/{SHARED_NAME}")
    resp = conn.getresponse()
    raw = resp.read()
    headers = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    ctype = headers.get("content-type", "")
    if "application/json" in ctype or resp.status != 200:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = {"_raw_hex": raw[:64].hex(), "_raw_len": len(raw)}
    else:  # 意外收到 200 WAV：记录前若干字节供排查，不解析 JSON。
        payload = {"_unexpected_wav": True, "_raw_hex": raw[:64].hex(),
                   "_raw_len": len(raw)}
    return {"status": resp.status, "headers": headers, "error": payload}


# --- 本地服务子进程 -------------------------------------------------------------


def start_local_server(input_dir: Path, work_dir: Path, reports_dir: Path,
                       gate_dir: Path) -> tuple[subprocess.Popen, str]:
    venv_python = REPO_ROOT / "work" / "venv" / "bin" / "python"
    python = str(venv_python if venv_python.exists() else Path(sys.executable))
    env = os.environ.copy()
    env.update({
        "PYTHONPATH": str(REPO_ROOT),
        "PYTHONUNBUFFERED": "1",
        "WAVL_INPUT_DIR": str(input_dir),
        "WAVL_WORK_DIR": str(work_dir),
        "WAVL_METRICS_FILE": str(reports_dir / "metrics.swap.jsonl"),
        "WAVL_DRILL_GATE": str(gate_dir / "gate1"),
        "WAVL_DRILL_RENDER_GATE": str(gate_dir / "gate2"),
        "WAVL_DRILL_POSTRENDER_GATE": str(gate_dir / "gate3"),
        "WAVL_DRILL_GATE_TIMEOUT": "120",
    })
    log_path = reports_dir / "swap_server.log"
    log_fh = open(log_path, "wb")
    proc = subprocess.Popen(
        [python, "-I", "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", "8011"],
        cwd=str(REPO_ROOT), env=env, stdout=log_fh, stderr=subprocess.STDOUT,
    )
    return proc, "http://127.0.0.1:8011"


def stop_local_server(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.send_signal(signal.SIGINT)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


# --- 原子换稿辅助 ---------------------------------------------------------------


def atomic_install(src: Path, input_dir: Path) -> None:
    """先复制到输入卷内的临时名，再 rename 原子替换同名稿。"""
    target = input_dir / SHARED_NAME
    tmp = input_dir / (".swap-tmp-" + uuid_hex())
    shutil.copyfile(src, tmp)
    os.replace(tmp, target)


def uuid_hex() -> str:
    import uuid
    return uuid.uuid4().hex[:8]


def wait_gate_token(prefix: Path, timeout: float = 30) -> Path | None:
    """等待服务为当前请求创建的唯一令牌 ``<prefix>.*.ready`` 并返回其路径。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        tokens = sorted(prefix.parent.glob(prefix.name + ".*.ready"))
        if tokens:
            return tokens[0]
        time.sleep(0.05)
    return None


def arm_gate(prefix: Path) -> None:
    """arm 某个阶段的闸门：清掉该前缀的旧标记并写入 ``<prefix>.armed``。"""
    for stale in prefix.parent.glob(prefix.name + ".*"):
        stale.unlink(missing_ok=True)
    Path(str(prefix) + ".armed").write_text("armed")


def disarm_gate(prefix: Path) -> None:
    """拆除闸门：删除 armed 标记与任何残留 ready 令牌。"""
    for stale in prefix.parent.glob(prefix.name + ".*"):
        stale.unlink(missing_ok=True)


# --- 主流程 ---------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description="同名换稿并发演练")
    ap.add_argument("--mode", choices=("local", "docker", "attach"), default="local")
    ap.add_argument("--base-url",
                    default=os.environ.get("WAVL_BASE_URL", "http://127.0.0.1:8011"))
    args = ap.parse_args()

    drill_root = REPO_ROOT / "work" / "swap-drill"
    input_dir = drill_root / "input"
    work_dir = drill_root / "work"
    gate_dir = drill_root / "gates"
    reports_dir = REPO_ROOT / "reports"
    for d in (input_dir, work_dir, gate_dir, reports_dir, OUT_DIR):
        d.mkdir(parents=True, exist_ok=True)
    # 清掉上轮可能残留的闸门令牌，避免请求一上来就被挡住或误判已到达。
    for stale in gate_dir.glob("*.ready"):
        stale.unlink(missing_ok=True)
    # 1) 生成两版稿（独立目录，避免与交付样例混放）。
    sample_dir = drill_root / "samples"
    manifest = mss.generate(sample_dir)
    rev_a = sample_dir / manifest["rev_a"]["file"]
    rev_b = sample_dir / manifest["rev_b"]["file"]
    rev_b_trunc = sample_dir / manifest["rev_b_truncated"]["file"]
    sha_a = manifest["rev_a"]["expected_output_sha256"]
    sha_b = manifest["rev_b"]["expected_output_sha256"]
    rate_a = manifest["rev_a"]["sample_rate"]
    rate_b = manifest["rev_b"]["sample_rate"]
    exp_trunc = manifest["rev_b_truncated"]["expected_error"]

    # 2) 启动/连接服务。
    proc = None
    if args.mode == "local":
        proc, base = start_local_server(input_dir, work_dir, reports_dir, gate_dir)
        print(f"[drill] 本地服务子进程 pid={proc.pid} → {base}")
    else:
        base = args.base_url
        print(f"[drill] 连接外部服务 {base}（docker/attach 模式，闸门路径需与服务端约定一致）")
    try:
        if not wait_health(base):
            print("[drill] 服务未就绪", file=sys.stderr)
            return 3
        print("[drill] 服务就绪")

        rss_watch = RssWatcher(pid=proc.pid if proc else None)
        rss_watch.start()
        failures = 0
        try:
            # --- S0 基线：每版单独转制，建立参考 WAV 摘要 --------------------
            print("\n== S0 基线：两版各自单独转制 ==")
            atomic_install(rev_a, input_dir)
            r0a = convert_streaming(base, OUT_DIR / "ref_rev_a.wav")
            results["scenarios"].append({"name": "S0_rev_a", **r0a})
            ok = (r0a["status"] == 200 and r0a["sha256"] == sha_a
                  and r0a["sample_rate"] == rate_a
                  and r0a["bytes"] == manifest["output_wav_bytes"])
            record_check("S0 rev_a 单独转制与独立摘要一致（8000 Hz/256MiB/SHA）", ok,
                         f"sha={r0a.get('sha256', '')[:16]}… rate={r0a.get('sample_rate')}")

            atomic_install(rev_b, input_dir)
            r0b = convert_streaming(base, OUT_DIR / "ref_rev_b.wav")
            results["scenarios"].append({"name": "S0_rev_b", **r0b})
            ok = (r0b["status"] == 200 and r0b["sha256"] == sha_b
                  and r0b["sample_rate"] == rate_b
                  and r0b["bytes"] == manifest["output_wav_bytes"])
            record_check("S0 rev_b 单独转制与独立摘要一致（16000 Hz/256MiB/SHA）", ok,
                         f"sha={r0b.get('sha256', '')[:16]}… rate={r0b.get('sample_rate')}")
            record_check("S0 两版参考摘要不同（任何串版都会被发现）",
                         r0a.get("sha256") != r0b.get("sha256"))

            # --- S1 校验后换稿 → 409；重试拿完整新版 --------------------------
            print("\n== S1 校验完成、下载前换稿：409 FILE_REPLACED + 重试 ==")
            atomic_install(rev_a, input_dir)
            gate1 = gate_dir / "gate1"
            arm_gate(gate1)
            s1_box: dict = {}

            def s1_old() -> None:
                try:
                    s1_box["r"] = convert_headers_only(base)
                except Exception as exc:  # noqa: BLE001 - 线程内异常要落盘可见
                    s1_box["r"] = {"status": None, "headers": {},
                                   "error": {"_thread_exc": repr(exc)}}

            t = threading.Thread(target=s1_old, daemon=True)
            t.start()
            token1 = wait_gate_token(gate1)
            record_check("S1 旧请求停在校验后闸门", token1 is not None,
                         f"token={token1.name if token1 else '缺失'}")
            atomic_install(rev_b, input_dir)   # 换稿
            if token1 is not None:
                token1.unlink()                 # 仅放行当前请求
            t.join(timeout=120)
            record_check("S1 旧请求线程正常结束", not t.is_alive())
            disarm_gate(gate1)                  # 后续请求不再被该闸门拦截
            s1 = s1_box.get("r", {})
            results["scenarios"].append({"name": "S1_old_request", **s1})
            ok = bool(s1 and s1.get("status") == 409
                      and s1.get("error", {}).get("code") == "FILE_REPLACED"
                      and isinstance(s1.get("error", {}).get("offset"), int))
            record_check("S1 旧请求返回 409 FILE_REPLACED（带 offset，提示重试）", ok,
                         f"status={s1.get('status')} "
                         f"code={s1.get('error', {}).get('code')} "
                         f"offset={s1.get('error', {}).get('offset')}")

            r1_retry = convert_streaming(base, OUT_DIR / "s1_retry_new.wav")
            results["scenarios"].append({"name": "S1_retry", **r1_retry})
            ok = (r1_retry["status"] == 200 and r1_retry["sha256"] == sha_b
                  and r1_retry["sample_rate"] == rate_b)
            record_check("S1 换稿后重试拿到完整新版 rev_b", ok,
                         f"sha={'ok' if r1_retry.get('sha256') == sha_b else 'MISMATCH'} "
                         f"rate={r1_retry.get('sample_rate')}")

            # --- S2 渲染前闸门换稿 → 旧请求完整旧版；新请求完整新版 ----------
            print("\n== S2 旧请求暂停期间换稿：旧请求完整旧版 / 新请求完整新版 ==")
            atomic_install(rev_a, input_dir)
            gate2 = gate_dir / "gate2"
            arm_gate(gate2)
            s2_box: dict = {}

            def s2_old() -> None:
                try:
                    s2_box["r"] = convert_streaming(base, OUT_DIR / "s2_old_full.wav")
                except Exception as exc:  # noqa: BLE001
                    s2_box["r"] = {"status": None, "error": {"_thread_exc": repr(exc)}}

            t2 = threading.Thread(target=s2_old, daemon=True)
            t2.start()
            token2 = wait_gate_token(gate2)
            record_check("S2 旧请求停在渲染前闸门", token2 is not None,
                         f"token={token2.name if token2 else '缺失'}")
            atomic_install(rev_b, input_dir)   # 旧请求仍持有旧 fd 时换稿
            if token2 is not None:
                token2.unlink()                 # 仅放行当前请求
            t2.join(timeout=300)
            record_check("S2 旧请求线程正常结束", not t2.is_alive())
            disarm_gate(gate2)                  # 后续请求不再被该闸门拦截
            r2_old = s2_box.get("r", {})
            results["scenarios"].append({"name": "S2_old_request", **r2_old})
            ok = (r2_old.get("status") == 200 and r2_old.get("sha256") == sha_a
                  and r2_old.get("sample_rate") == rate_a
                  and r2_old.get("bytes") == manifest["output_wav_bytes"])
            record_check("S2 旧请求交付完整旧版 rev_a（fd 钉住旧 inode，未串版）", ok,
                         f"sha={'ok' if r2_old.get('sha256') == sha_a else 'MISMATCH'} "
                         f"rate={r2_old.get('sample_rate')} revision={r2_old.get('revision')}")

            r2_new = convert_streaming(base, OUT_DIR / "s2_new_full.wav")
            results["scenarios"].append({"name": "S2_new_request", **r2_new})
            ok = (r2_new["status"] == 200 and r2_new["sha256"] == sha_b
                  and r2_new["sample_rate"] == rate_b)
            record_check("S2 换稿后新发起的请求拿到完整新版 rev_b", ok,
                         f"sha={'ok' if r2_new.get('sha256') == sha_b else 'MISMATCH'} "
                         f"rate={r2_new.get('sample_rate')} revision={r2_new.get('revision')}")
            record_check("S2 新旧两个完整 WAV 摘要互不相同且各对各版",
                         r2_old.get("sha256") == sha_a and r2_new.get("sha256") == sha_b)

            # --- S3 慢速下载期间换稿：并发下载结果核对 ------------------------
            print("\n== S3 并发：旧请求慢速下载期间原子换稿 ==")
            atomic_install(rev_a, input_dir)
            # 清掉前序场景的临时 WAV，并用“渲染完成后”闸门确定性地把换稿点
            # 放到 FileResponse 开始发送之前（即下载阶段，而非渲染/打开阶段）。
            for stale_tmp in work_dir.glob("wavl-*.wav"):
                stale_tmp.unlink(missing_ok=True)
            gate3 = gate_dir / "gate3"
            arm_gate(gate3)
            holder3: dict = {}

            def s3_slow() -> None:
                try:
                    holder3["r"] = convert_streaming(
                        base, OUT_DIR / "s3_slow_old.wav", slow=True, read_delay=0.02)
                except Exception as exc:  # noqa: BLE001
                    holder3["r"] = {"status": None, "error": {"_thread_exc": repr(exc)}}

            t3 = threading.Thread(target=s3_slow, daemon=True)
            t3.start()
            token3 = wait_gate_token(gate3)
            record_check("S3 旧请求已渲染完成、停在下载前闸门", token3 is not None,
                         f"token={token3.name if token3 else '缺失'}")
            # 此时完整旧版临时 WAV 已落盘；换稿只改输入卷路径，不影响它。
            if token3 is not None:
                tmp_now = list(work_dir.glob("wavl-*.wav"))
                record_check(
                    "S3 换稿前旧版临时 WAV 已完整落盘（256 MiB + 44 B 头）",
                    bool(tmp_now) and all(
                        p.stat().st_size == manifest["output_wav_bytes"] for p in tmp_now),
                    f"temps={[p.stat().st_size for p in tmp_now]}",
                )
            atomic_install(rev_b, input_dir)
            if token3 is not None:
                token3.unlink()
            t3.join(timeout=600)
            record_check("S3 慢速下载线程正常结束", not t3.is_alive())
            disarm_gate(gate3)
            r3_old = holder3.get("r", {})
            results["scenarios"].append({"name": "S3_slow_old", **r3_old})
            ok = (r3_old.get("status") == 200 and r3_old.get("sha256") == sha_a
                  and r3_old.get("sample_rate") == rate_a
                  and r3_old.get("bytes") == manifest["output_wav_bytes"])
            record_check("S3 旧连接完整下载仍是 rev_a 摘要（下载期换稿不串版）", ok,
                         f"sha={'ok' if r3_old.get('sha256') == sha_a else 'MISMATCH'} "
                         f"bytes={r3_old.get('bytes')}")

            r3_new = convert_streaming(base, OUT_DIR / "s3_concurrent_new.wav")
            results["scenarios"].append({"name": "S3_new_request", **r3_new})
            ok = (r3_new["status"] == 200 and r3_new["sha256"] == sha_b
                  and r3_new["sample_rate"] == rate_b)
            record_check("S3 并发新请求拿到完整新版 rev_b", ok,
                         f"sha={'ok' if r3_new.get('sha256') == sha_b else 'MISMATCH'} "
                         f"rate={r3_new.get('sample_rate')}")

            # 用 wave 再核对两份并发下载的物理 WAV 参数。
            for tag, r, rate in (("old", r3_old, rate_a), ("new", r3_new, rate_b)):
                p = OUT_DIR / ("s3_slow_old.wav" if tag == "old" else "s3_concurrent_new.wav")
                try:
                    with wave.open(str(p), "rb") as w:
                        wok = (w.getframerate() == rate and w.getnchannels() == 1
                               and w.getsampwidth() == 2
                               and w.getnframes() == mss.TOTAL_SAMPLES)
                except wave.Error as exc:
                    wok = False
                    print(f"           wave 打开失败: {exc}")
                record_check(f"S3 {tag} 下载件 WAV 参数正确（{rate} Hz/16bit/mono/134217728 帧）",
                             bool(wok))

            # --- S4 同名截断稿 → 4xx + 文件偏移 -------------------------------
            print("\n== S4 同名换入截断稿：新请求报错并带文件偏移 ==")
            atomic_install(rev_b_trunc, input_dir)
            r4 = convert_headers_only(base)
            results["scenarios"].append({"name": "S4_truncated", **r4})
            err4 = r4.get("error", {})
            ok = (r4["status"] in (400, 409)
                  and err4.get("code") == exp_trunc["code"]
                  and err4.get("offset") == exp_trunc["offset"])
            record_check(
                "S4 截断稿返回错误且 code/offset 与 manifest 一致", ok,
                f"status={r4['status']} code={err4.get('code')} "
                f"offset={err4.get('offset')} 期望 {exp_trunc['code']}@{exp_trunc['offset']}",
            )
            # 换回合法稿，证明错误不影响后续服务。
            atomic_install(rev_b, input_dir)
            r4b = convert_streaming(base, OUT_DIR / "s4_recover.wav")
            record_check("S4 错误后同名校验通过的新稿可正常转制",
                         r4b["status"] == 200 and r4b.get("sha256") == sha_b,
                         f"status={r4b['status']}")

        finally:
            rss_watch.stop()

        # 3) RSS 上限断言（含服务端 metrics 自报 VmHWM 交叉验证）。
        server_hwm = 0
        metrics_file = reports_dir / "metrics.swap.jsonl"
        if metrics_file.exists():
            for line in metrics_file.read_text().splitlines():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                server_hwm = max(server_hwm, rec.get("vm_hwm_kb") or 0)
        peak = max(rss_watch.peak_kb, server_hwm)
        results["rss"] = {
            "watch_pid": rss_watch.pid,
            "host_peak_vmRSS_mib": round(rss_watch.peak_kb / 1024, 2),
            "server_vmHWM_mib": round(server_hwm / 1024, 2),
            "peak_mib": round(peak / 1024, 2),
            "limit_mib": 128,
        }
        rss_ok = peak <= RSS_LIMIT_KIB
        record_check("演练期间服务进程峰值 RSS ≤ 128 MiB", rss_ok,
                     f"peak={peak / 1024:.1f} MiB（宿主采样 {rss_watch.peak_kb / 1024:.1f}，"
                     f"服务 VmHWM {server_hwm / 1024:.1f}）")
        if not rss_ok:
            failures += 1

        failed = [c for c in results["checks"] if not c["ok"]]
        results["all_checks_passed"] = not failed
        results["failed_checks"] = failed
        results["finished_at"] = time.time()
        results["duration_s"] = round(results["finished_at"] - results["started_at"], 2)
        REPORT_JSON.write_text(json.dumps(results, ensure_ascii=False, indent=2),
                               encoding="utf-8")
        write_markdown(results)
        print(f"\n报告：{REPORT_JSON}\n      {REPORT_MD}")
        print(f"检查 {len(results['checks']) - len(failed)}/{len(results['checks'])} 通过；"
              f"峰值 RSS {peak / 1024:.1f} MiB（上限 128 MiB）")
        return 0 if not failed else 1
    finally:
        if proc is not None:
            stop_local_server(proc)
            print("[drill] 本地服务子进程已停止")


def write_markdown(r: dict) -> None:
    lines = [
        "# 同名换稿并发演练记录（run_swap_drill 自动生成）",
        "",
        f"- 演练时长：{r.get('duration_s')} s",
        f"- 检查结果：{len(r['checks']) - len(r['failed_checks'])}/{len(r['checks'])} 通过",
        f"- 服务进程峰值 RSS：{r['rss']['peak_mib']} MiB（上限 128 MiB）",
        "",
        "## 场景结果",
        "",
        "| 场景 | 结果 |",
        "| --- | --- |",
    ]
    for c in r["checks"]:
        lines.append(f"| {'✅' if c['ok'] else '❌'} {c['name']} | {c.get('detail', '')} |")
    lines += ["", "## 服务进程内存", "",
              "| 指标 | 数值 |", "| --- | --- |",
              f"| 宿主 /proc 采样 VmRSS 峰值 | {r['rss']['host_peak_vmRSS_mib']} MiB |",
              f"| 服务自报 VmHWM 峰值 | {r['rss']['server_vmHWM_mib']} MiB |",
              f"| 采用峰值（两者取大） | {r['rss']['peak_mib']} MiB |",
              "| 上限 | 128 MiB |",
              "",
              "## 场景原始记录（status / 摘要 / 采样率 / 修订号）",
              ""]
    for s in r["scenarios"]:
        lines.append(
            f"- `{s.get('name')}`: HTTP {s.get('status')} "
            f"rate={s.get('sample_rate')} rev={s.get('revision')} "
            f"sha256={s.get('sha256', (s.get('error') or {}).get('code', ''))}"
        )
    REPORT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
