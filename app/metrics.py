"""轻量运行指标：JSONL 追加记录 + 服务进程 RSS 采样。

只使用标准库。RSS 从 Linux ``/proc/self/status`` 读取（容器内即服务进程），
不依赖 ``psutil``，避免给镜像增加依赖与内存。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any


def read_proc_status() -> dict[str, int]:
    """返回 VmRSS/VmHWM/VmPeak（单位 KiB）；非 Linux 或不可读时返回空 dict。"""
    info: dict[str, int] = {}
    try:
        with open("/proc/self/status", "r", encoding="ascii") as fh:
            for line in fh:
                if line.startswith(("VmRSS:", "VmHWM:", "VmPeak:")):
                    key, _, value = line.partition(":")
                    parts = value.split()
                    if parts:
                        info[key] = int(parts[0])  # 单位 KiB
    except (FileNotFoundError, PermissionError, OSError):
        return {}
    return info


class RssSampler:
    """后台线程周期采样当前常驻内存，记录请求期间的峰值 VmRSS。"""

    def __init__(self, interval_s: float = 0.02) -> None:
        self.interval_s = interval_s
        self.peak_rss_kb = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="rss-sampler", daemon=True
        )

    def _run(self) -> None:
        while not self._stop.is_set():
            rss = read_proc_status().get("VmRSS")
            if rss is not None and rss > self.peak_rss_kb:
                self.peak_rss_kb = rss
            self._stop.wait(self.interval_s)

    def start(self) -> "RssSampler":
        self._thread.start()
        return self

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        self._thread.join(timeout=1.0)
        status = read_proc_status()
        return {
            "rss_peak_sampled_kb": self.peak_rss_kb,
            "vm_rss_now_kb": status.get("VmRSS"),
            "vm_hwm_kb": status.get("VmHWM"),
            "vm_peak_kb": status.get("VmPeak"),
        }


class MetricsLog:
    """线程安全的 JSONL 指标日志（每行一条 JSON）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record(self, **fields: Any) -> dict[str, Any]:
        fields.setdefault("ts", time.time())
        line = json.dumps(fields, ensure_ascii=False, sort_keys=True)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return fields

    def read_all(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            records.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        except FileNotFoundError:
            return records
        return records
