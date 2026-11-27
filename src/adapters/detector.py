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
        ".tsv": "tsv",
        ".xml": "xml",
        ".txt": "txt",
    }

    FORMAT_PRIORITY: ClassVar[tuple[str, ...]] = ("parquet", "csv", "tsv", "xml", "txt")
    _MAX_CACHE_ENTRIES: ClassVar[int] = 256

    _cache: ClassVar[OrderedDict[str, tuple[Any, dict[str, Any]]]] = OrderedDict()

    @classmethod
    def _compute_dir_signature(cls, root_path: Path) -> tuple[Any, ...]:
        """Compute signature covering dirs, symlinked subdirs, and file (size, mtime_ns)."""
        sig: list[tuple[str, int, int]] = []
        try:
            st0 = root_path.stat()
            sig.append((str(root_path), st0.st_size, st0.st_mtime_ns))
        except OSError:
            return ()

        if root_path.is_dir():
            visited_dirs: set[tuple[int, int]] = set()
            with contextlib.suppress(OSError):
                st_root = root_path.stat()
                visited_dirs.add((st_root.st_dev, st_root.st_ino))
            for cur_root, dirs, files in os.walk(root_path, followlinks=True):
                filtered_dirs: list[str] = []
                for d in sorted(dirs):
                    if d.startswith(".") or d == "__MACOSX":
                        continue
                    dp = os.path.join(cur_root, d)
                    with contextlib.suppress(OSError):
                        st = os.stat(dp)
                        ikey = (st.st_dev, st.st_ino)
                        if ikey not in visited_dirs:
                            visited_dirs.add(ikey)
                            filtered_dirs.append(d)
                            sig.append((dp, 0, st.st_mtime_ns))
                dirs[:] = filtered_dirs
                for fn in sorted(files):
                    if fn.startswith((".", "~$")):
                        continue
                    fp = os.path.join(cur_root, fn)
                    with contextlib.suppress(OSError):
                        fst = os.stat(fp)
                        sig.append((fp, fst.st_size, fst.st_mtime_ns))
                    if len(sig) >= 100_000:
                        break
                if len(sig) >= 100_000:
                    break
        return tuple(sig)

    @classmethod
    def _select_bucket(cls, buckets: dict[str, list[tuple[str, int]]]) -> tuple[str | None, list[str], int]:
        for f_type in cls.FORMAT_PRIORITY:
            if f_type in buckets and buckets[f_type]:
                items = sorted(buckets[f_type], key=lambda x: x[0])
                files = [x[0] for x in items]
                total_size = sum(x[1] for x in items)
                fmt = "csv" if f_type in ("txt", "tsv") else f_type
                return fmt, files, total_size
        return None, [], 0

    @classmethod
    def analyze_path(cls, path_str: str, bypass_cache: bool = False) -> dict[str, Any]:
        """Analyze path to return format, files list, total size, warnings, and directory status.

        Supports single files, directories, and glob patterns with mtime-validated caching.
        """
        path_str = os.path.expanduser(str(path_str or "").strip().strip("'\""))
        if not path_str:
            raise ValueError("Percorso dataset non specificato.")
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
                res_copy["warnings"] = list(cached_res.get("warnings", []))
                return res_copy

        files: list[str] = []
        fmt: str | None = None
        total_size = 0
        warnings: list[str] = []

        if is_glob:
            # Determine static parent prefix of the glob pattern so '..' or hidden ancestors in the
            # user's own prefix are never rejected, while hidden/temp entries inside matched trees are filtered.
            pattern_parts = Path(path_str).parts
            static_len = 0
            for part in pattern_parts:
                if glob.has_magic(part):
                    break
                static_len += 1
            matched = sorted(glob.glob(path_str, recursive=True))
            glob_buckets: dict[str, list[tuple[str, int]]] = {}
            for fp in matched:
                if not os.path.isfile(fp):
                    continue
                fp_obj = Path(fp)
                if fp_obj.name.startswith((".", "~$")):
                    continue
                rel_parts = fp_obj.parts[static_len:]
                if any(part.startswith((".", "~$")) or part == "__MACOSX" for part in rel_parts):
                    continue
                ext = fp_obj.suffix.lower()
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
            if len(glob_buckets) > 1:
                chosen_bucket = next((k for k in cls.FORMAT_PRIORITY if k in glob_buckets), fmt)
                other_types = [k for k in glob_buckets if k != chosen_bucket]
                if other_types:
                    warnings.append(
                        f"Il pattern contiene più formati ({', '.join(sorted(glob_buckets))}); caricati solo i file principali."
                    )
        elif path.is_file():
            ext = path.suffix.lower()
            mapped = cls.SUPPORTED_EXTENSIONS.get(ext)
            if not mapped:
                raise ValueError(f"Unsupported file format '{ext or '(none)'}' for path: {path_str}")
            sz = path.stat().st_size
            if sz == 0:
                raise ValueError(f"Il file selezionato è vuoto (0 byte): {path_str}")
            files = [str(path)]
            fmt = "csv" if mapped in ("txt", "tsv") else mapped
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
            active_buckets = format_buckets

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
                has_primary_recursive = any(k in recursive_buckets for k in ("parquet", "csv", "tsv", "xml"))
                if rec_files and (not files or has_primary_recursive):
                    fmt, files, total_size = rec_fmt, rec_files, rec_total_size
                    active_buckets = recursive_buckets
            elif files and not only_txt_at_root and has_subdirs:
                # Check quickly if subdirectories (including symlinked subdirs) contain ignored data files
                visited_warn_dirs: set[tuple[int, int]] = set()
                with contextlib.suppress(OSError):
                    rst = path.stat()
                    visited_warn_dirs.add((rst.st_dev, rst.st_ino))
                for root, dirs, dir_files in os.walk(path, followlinks=True):
                    safe_dirs: list[str] = []
                    for d in sorted(dirs):
                        if d.startswith(".") or d == "__MACOSX":
                            continue
                        dp = os.path.join(root, d)
                        with contextlib.suppress(OSError):
                            dst = os.stat(dp)
                            ikey = (dst.st_dev, dst.st_ino)
                            if ikey not in visited_warn_dirs:
                                visited_warn_dirs.add(ikey)
                                safe_dirs.append(d)
                    dirs[:] = safe_dirs
                    if root == str(path):
                        continue
                    if any(
                        not fn.startswith((".", "~$"))
                        and os.path.splitext(fn)[1].lower() in cls.SUPPORTED_EXTENSIONS
                        for fn in dir_files
                    ):
                        warnings.append(
                            "La cartella contiene file nella root e altre sottocartelle dati non incluse automaticamente."
                        )
                        break

            non_txt_buckets = [k for k in active_buckets if k != "txt"]
            if len(non_txt_buckets) > 1:
                chosen_bucket = next((k for k in cls.FORMAT_PRIORITY if k in active_buckets), fmt)
                ignored_types = sorted(k for k in non_txt_buckets if k != chosen_bucket)
                warnings.append(
                    f"Cartella con formati misti: caricati solo i file `.{chosen_bucket}` "
                    f"(ignorati: {', '.join('.' + t for t in ignored_types)})."
                )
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
            "warnings": warnings,
        }

        if sig:
            cls._cache[resolved_key] = (
                sig,
                {**result, "files": list(files), "warnings": list(warnings)},
            )
            cls._cache.move_to_end(resolved_key)
            while len(cls._cache) > cls._MAX_CACHE_ENTRIES:
                cls._cache.popitem(last=False)

        return result
