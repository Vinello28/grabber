"""
Dataset format and structure detector.
Identifies whether a path points to CSV, Parquet, XML, or a directory of files.
"""

from __future__ import annotations

import contextlib
import glob
import os
from collections import OrderedDict
from pathlib import Path
from typing import Any, ClassVar


class DatasetDetector:
    """Detects format, file lists, and sizes of datasets with single-pass scanning and mtime caching."""

    SUPPORTED_EXTENSIONS: ClassVar[dict[str, str]] = {
        ".parquet": "parquet",
        ".pq": "parquet",
        ".csv": "csv",
        ".tsv": "csv",
        ".xml": "xml",
        ".txt": "txt",
    }

    FORMAT_PRIORITY: ClassVar[tuple[str, ...]] = ("parquet", "csv", "xml", "txt")
    _MAX_CACHE_ENTRIES: ClassVar[int] = 256

    _cache: ClassVar[OrderedDict[str, tuple[Any, dict[str, Any]]]] = OrderedDict()

    @classmethod
    def _compute_dir_signature(cls, root_path: Path) -> tuple[Any, ...]:
        """Compute mtime signature covering top-level directory and visible subdirectories."""
        sig: list[tuple[str, int]] = []
        try:
            sig.append((str(root_path), root_path.stat().st_mtime_ns))
        except OSError:
            return ()

        if root_path.is_dir():
            for cur_root, dirs, _ in os.walk(root_path):
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__MACOSX")
                for d in dirs:
                    dp = os.path.join(cur_root, d)
                    with contextlib.suppress(OSError):
                        sig.append((dp, os.stat(dp).st_mtime_ns))
                if len(sig) > 512:
                    break
        return tuple(sig)

    @classmethod
    def _select_bucket(cls, buckets: dict[str, list[tuple[str, int]]]) -> tuple[str | None, list[str], int]:
        for f_type in cls.FORMAT_PRIORITY:
            if f_type in buckets and buckets[f_type]:
                items = sorted(buckets[f_type], key=lambda x: x[0])
                files = [x[0] for x in items]
                total_size = sum(x[1] for x in items)
                fmt = "csv" if f_type == "txt" else f_type
                return fmt, files, total_size
        return None, [], 0

    @classmethod
    def analyze_path(cls, path_str: str, bypass_cache: bool = False) -> dict[str, Any]:
        """Analyze path to return format, files list, total size, and directory status.

        Supports single files, directories, and glob patterns with mtime-validated caching.
        """
        path_str = os.path.expanduser(path_str.strip().strip("'\""))
        path = Path(path_str)
        path_exists = path.exists()
        is_glob = not path_exists and glob.has_magic(path_str)

        sig: Any = ()
        if path_exists:
            sig = cls._compute_dir_signature(path)

        resolved_key = str(path.resolve()) if path_exists else path_str
        if not bypass_cache and resolved_key in cls._cache and sig:
            cached_sig, cached_res = cls._cache[resolved_key]
            if cached_sig == sig:
                cls._cache.move_to_end(resolved_key)
                res_copy = dict(cached_res)
                res_copy["source_path"] = path_str
                res_copy["files"] = list(cached_res["files"])
                return res_copy

        files: list[str] = []
        fmt: str | None = None
        total_size = 0

        if is_glob:
            matched = sorted(glob.glob(path_str, recursive=True))
            glob_buckets: dict[str, list[tuple[str, int]]] = {}
            for fp in matched:
                if not os.path.isfile(fp):
                    continue
                if os.path.basename(fp).startswith((".", "~$")):
                    continue
                ext = Path(fp).suffix.lower()
                f_type = cls.SUPPORTED_EXTENSIONS.get(ext)
                if not f_type:
                    continue
                try:
                    sz = os.path.getsize(fp)
                except OSError:
                    continue
                if sz > 0:
                    glob_buckets.setdefault(f_type, []).append((fp, sz))
            fmt, files, total_size = cls._select_bucket(glob_buckets)
        elif path.is_file():
            ext = path.suffix.lower()
            mapped = cls.SUPPORTED_EXTENSIONS.get(ext)
            if not mapped:
                raise ValueError(f"Unsupported file format '{ext or '(none)'}' for path: {path_str}")
            sz = path.stat().st_size
            if sz == 0:
                raise ValueError(f"Il file selezionato è vuoto (0 byte): {path_str}")
            files = [str(path)]
            fmt = "csv" if mapped == "txt" else mapped
            total_size = sz
        elif path.is_dir():
            # 1. Single-pass over direct children first
            format_buckets: dict[str, list[tuple[str, int]]] = {}
            has_subdirs = False

            try:
                with os.scandir(path) as it:
                    for entry in it:
                        name = entry.name
                        if name.startswith((".", "~$")) or name == "__MACOSX":
                            continue
                        try:
                            if entry.is_file():
                                ext = os.path.splitext(name)[1].lower()
                                f_type = cls.SUPPORTED_EXTENSIONS.get(ext)
                                if f_type:
                                    sz = entry.stat().st_size
                                    if sz > 0:
                                        format_buckets.setdefault(f_type, []).append((entry.path, sz))
                            elif entry.is_dir():
                                has_subdirs = True
                        except OSError:
                            continue
            except OSError as err:
                raise FileNotFoundError(f"Errore lettura cartella {path_str}: {err}") from err

            fmt, files, total_size = cls._select_bucket(format_buckets)

            # 2. If no primary data files directly at root (or only .txt like README.txt) and subdirs exist,
            # walk recursively (following symlinks with cycle guard) so root README.txt cannot shadow subdir datasets
            only_txt_at_root = set(format_buckets.keys()) <= {"txt"}
            if (not files or only_txt_at_root) and has_subdirs:
                recursive_buckets: dict[str, list[tuple[str, int]]] = {}
                visited_dirs: set[tuple[int, int]] = set()
                try:
                    root_st = path.stat()
                    visited_dirs.add((root_st.st_dev, root_st.st_ino))
                except OSError:
                    pass

                for root, dirs, dir_files in os.walk(path, followlinks=True):
                    filtered_dirs: list[str] = []
                    for d in sorted(dirs):
                        if d.startswith(".") or d == "__MACOSX":
                            continue
                        dp = os.path.join(root, d)
                        try:
                            st = os.stat(dp)
                            inode_key = (st.st_dev, st.st_ino)
                            if inode_key not in visited_dirs:
                                visited_dirs.add(inode_key)
                                filtered_dirs.append(d)
                        except OSError:
                            continue
                    dirs[:] = filtered_dirs

                    for fn in dir_files:
                        if fn.startswith((".", "~$")):
                            continue
                        ext = os.path.splitext(fn)[1].lower()
                        f_type = cls.SUPPORTED_EXTENSIONS.get(ext)
                        if not f_type:
                            continue
                        fp = os.path.join(root, fn)
                        if not os.path.isfile(fp):
                            continue
                        try:
                            sz = os.path.getsize(fp)
                        except OSError:
                            continue
                        if sz > 0:
                            recursive_buckets.setdefault(f_type, []).append((fp, sz))

                rec_fmt, rec_files, rec_total_size = cls._select_bucket(recursive_buckets)
                has_primary_recursive = any(k in recursive_buckets for k in ("parquet", "csv", "xml"))
                if rec_files and (not files or has_primary_recursive):
                    fmt, files, total_size = rec_fmt, rec_files, rec_total_size
        else:
            raise FileNotFoundError(f"Path does not exist: {path_str}")

        if not files or not fmt:
            raise ValueError(f"No supported data files (.csv, .parquet, .xml) found in: {path_str}")

        result = {
            "source_path": path_str,
            "format": fmt,
            "file_count": len(files),
            "files": list(files),
            "total_size_bytes": total_size,
            "is_directory": path.is_dir(),
        }

        if sig:
            cls._cache[resolved_key] = (
                sig,
                {**result, "files": list(files)},
            )
            cls._cache.move_to_end(resolved_key)
            while len(cls._cache) > cls._MAX_CACHE_ENTRIES:
                cls._cache.popitem(last=False)

        return result
