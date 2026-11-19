"""
Hardware and resource monitor.
Tracks RAM, CPU, threads, and determines safe memory limits for out-of-core execution.
"""

from __future__ import annotations

import contextlib
import os
from typing import Any

import psutil

_PROCESS = psutil.Process(os.getpid())
with contextlib.suppress(Exception):
    psutil.cpu_percent(interval=None)


class ResourceMonitor:
    """Monitors system hardware and process resource consumption."""

    @staticmethod
    def get_system_stats() -> dict[str, Any]:
        """Fetch real-time hardware metrics."""
        vm = psutil.virtual_memory()
        cpu_count = os.cpu_count() or 1
        cpu_percent = psutil.cpu_percent(interval=None)

        proc_mem = _PROCESS.memory_info().rss

        return {
            "total_ram_gb": round(vm.total / (1024 ** 3), 2),
            "available_ram_gb": round(vm.available / (1024 ** 3), 2),
            "used_ram_percent": vm.percent,
            "process_rss_mb": round(proc_mem / (1024 ** 2), 2),
            "process_rss_gb": round(proc_mem / (1024 ** 3), 3),
            "cpu_cores": cpu_count,
            "cpu_percent": cpu_percent,
        }

    @staticmethod
    def calculate_safe_memory_limit(reserve_ratio: float = 0.6) -> str:
        """Calculate a safe DuckDB memory limit string (e.g. '4GB', '8GB', or '512MB')."""
        vm = psutil.virtual_memory()
        available_mb = vm.available / (1024 ** 2)
        total_mb = vm.total / (1024 ** 2)

        cap_mb = min(available_mb * reserve_ratio, total_mb * 0.6, 8192.0)
        if total_mb < 16384.0:
            cap_mb = min(cap_mb, 4096.0)

        safe_mb = max(512.0, cap_mb)
        # Never exceed 80% of total physical RAM even on sub-1GB containers
        safe_mb = min(safe_mb, max(256.0, total_mb * 0.8))

        if safe_mb >= 2048.0:
            return f"{int(safe_mb // 1024)}GB"
        return f"{int(safe_mb)}MB"
