"""
GitHub Releases Updater Client.
Checks for new releases, parses semantic versioning, detects platform-matching assets,
and handles streaming downloads securely.
"""

from __future__ import annotations

import contextlib
import json
import os
import platform as _platform
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from packaging.version import parse as parse_version

from src.core.version import GITHUB_REPO, __version__

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset({
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
})
_CHECKSUM_SUFFIXES = (".sha256", ".sha512", ".sha1", ".md5", ".sig", ".asc", ".txt", ".md")
_ARCHIVE_SUFFIXES = (".zip", ".tar.gz", ".tgz", ".exe", ".msi", ".dmg", ".appimage")

_OS_PATTERNS = {
    "win32": re.compile(r"(?:^|[-_.])(windows|win|win32|win64)(?:[-_.]|$)|\.exe$|\.msi$", re.IGNORECASE),
    "darwin": re.compile(r"(?:^|[-_.])(macos|mac|osx|darwin)(?:[-_.]|$)|\.dmg$", re.IGNORECASE),
    "linux": re.compile(r"(?:^|[-_.])(linux|ubuntu|debian|appimage)(?:[-_.]|$)", re.IGNORECASE),
}


def sanitize_asset_filename(name: str | None, fallback: str) -> str:
    """Strip directory traversal and path separators from an untrusted remote asset/tag name."""
    raw_fb = PurePosixPath(str(fallback).replace("\\", "/")).name
    safe_fb = raw_fb if raw_fb and raw_fb not in (".", "..") else "Grabber-Update.zip"
    if not name:
        return safe_fb
    cleaned = PurePosixPath(str(name).replace("\\", "/")).name.strip()
    if not cleaned or cleaned in (".", "..") or cleaned.startswith("."):
        return safe_fb
    return cleaned


def _validate_github_download_url(url: str) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Schema URL non consentito per download aggiornamento: {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if not host or (
        host not in _ALLOWED_DOWNLOAD_HOSTS
        and not host.endswith(".githubusercontent.com")
        and not host.endswith(".github.com")
    ):
        raise ValueError(f"Host non attendibile per download aggiornamento: {host!r}")
    return parsed


class _SafeGitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP downgrades, file:// URLs, and redirects outside trusted GitHub hosts."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        _validate_github_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _ssl_context() -> ssl.SSLContext:
    """TLS context trusting the certifi CA bundle.

    A frozen build (PyInstaller) ships OpenSSL configured for the CA path of the
    machine that built it (e.g. /Library/Frameworks/Python.framework/... on CI),
    which does not exist on user machines: every HTTPS request would then fail
    with CERTIFICATE_VERIFY_FAILED.
    """
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


@dataclass
class ReleaseInfo:
    tag_name: str
    version_str: str
    name: str
    release_notes: str
    html_url: str
    published_at: str
    download_url: str | None = None
    asset_name: str | None = None
    asset_size_bytes: int | None = None

    @property
    def is_newer_than_current(self) -> bool:
        try:
            current_v = parse_version(__version__.lstrip("v"))
            remote_v = parse_version(self.version_str.lstrip("v"))
            if remote_v.is_prerelease and not current_v.is_prerelease:
                return False
            return remote_v > current_v
        except Exception:
            return False


class GitHubUpdater:
    """Manages update checking and downloading via GitHub Releases API."""

    def __init__(self, repo: str | None = None):
        candidate_repo = (repo or GITHUB_REPO).strip()
        if not _REPO_RE.match(candidate_repo):
            raise ValueError(f"Nome repository GitHub non valido: {candidate_repo!r}")
        self.repo = candidate_repo
        self.api_url = f"https://api.github.com/repos/{self.repo}/releases/latest"
        self.last_error: str | None = None

    def check_for_updates(self, timeout_sec: float = 5.0) -> ReleaseInfo | None:
        """
        Query GitHub API for the latest release.
        Returns ReleaseInfo if a valid release is found, None if no releases or on network failure.
        On network/TLS/API failure, records diagnostic details in ``self.last_error``.
        """
        self.last_error = None
        req = urllib.request.Request(
            self.api_url,
            headers={
                "User-Agent": f"Grabber-Updater/{__version__}",
                "Accept": "application/vnd.github.v3+json",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=timeout_sec, context=_ssl_context()) as response:
                if response.status != 200:
                    self.last_error = f"Risposta API GitHub inattesa: HTTP {response.status}"
                    return None
                data = json.loads(response.read().decode("utf-8"))

            if not isinstance(data, dict):
                self.last_error = "Risposta GitHub API non valida."
                return None

            tag_name = str(data.get("tag_name") or "")
            if not tag_name:
                return None
            version_str = tag_name.lstrip("v")
            name = str(data.get("name") or tag_name)
            body = str(data.get("body") or "Nessuna nota di rilascio fornita.")
            html_url = str(data.get("html_url") or f"https://github.com/{self.repo}/releases")
            published_at = str(data.get("published_at") or "")
            assets = data.get("assets") or []
            if not isinstance(assets, list):
                assets = []

            asset_info = self._find_platform_asset(assets)
            return ReleaseInfo(
                tag_name=tag_name,
                version_str=version_str,
                name=name,
                release_notes=body,
                html_url=html_url,
                published_at=published_at,
                download_url=asset_info.get("download_url"),
                asset_name=asset_info.get("name"),
                asset_size_bytes=asset_info.get("size"),
            )
        except urllib.error.HTTPError as e:
            if e.code != 404:
                self.last_error = f"Errore GitHub API (HTTP {e.code})"
            return None
        except (urllib.error.URLError, ssl.SSLError, TimeoutError, OSError) as e:
            self.last_error = f"Errore di connessione o TLS: {e}"
            return None
        except Exception as e:
            self.last_error = f"Errore controllo aggiornamenti: {e}"
            return None

    def _find_platform_asset(self, assets: list[dict[str, Any]]) -> dict[str, Any]:
        """Match release assets against the current operating system and architecture."""
        plat = sys.platform
        pattern = _OS_PATTERNS.get(plat, _OS_PATTERNS["linux"])
        machine = _platform.machine().lower()
        is_arm = "arm" in machine or "aarch64" in machine

        candidates: list[dict[str, Any]] = []
        valid_assets: list[dict[str, Any]] = []
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            aname = str(asset.get("name") or "")
            alow = aname.lower()
            if not aname or alow.endswith(_CHECKSUM_SUFFIXES):
                continue
            valid_assets.append(asset)
            if pattern.search(alow):
                candidates.append(asset)

        if candidates:
            # Prefer architecture-matching asset if multiple candidates exist for this OS
            arch_matches = [
                a for a in candidates
                if (("arm64" in str(a.get("name", "")).lower() or "aarch64" in str(a.get("name", "")).lower()) == is_arm)
            ]
            chosen = arch_matches[0] if arch_matches else candidates[0]
            return {
                "download_url": chosen.get("browser_download_url"),
                "name": chosen.get("name"),
                "size": chosen.get("size"),
            }

        # Fallback only if a single generic archive asset is published
        if len(valid_assets) == 1 and str(valid_assets[0].get("name") or "").lower().endswith(_ARCHIVE_SUFFIXES):
            only = valid_assets[0]
            return {
                "download_url": only.get("browser_download_url"),
                "name": only.get("name"),
                "size": only.get("size"),
            }

        return {}

    def download_asset(
        self,
        download_url: str,
        destination_path: str,
        progress_callback: Callable[[float, int, int], None] | None = None,
        chunk_size: int = 65536,
        timeout_sec: float = 30.0,
    ) -> str:
        """Download release asset securely with HTTPS/domain validation, timeout, and size verification."""
        _validate_github_download_url(download_url)

        req = urllib.request.Request(
            download_url,
            headers={"User-Agent": f"Grabber-Updater/{__version__}"},
        )

        dest = Path(destination_path).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.with_suffix(dest.suffix + f".tmp.{os.getpid()}")

        opener = urllib.request.build_opener(
            _SafeGitHubRedirectHandler(),
            urllib.request.HTTPSHandler(context=_ssl_context()),
        )

        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                final_url = getattr(resp, "geturl", lambda: download_url)()
                if final_url:
                    _validate_github_download_url(final_url)

                try:
                    total_size = int(resp.headers.get("Content-Length") or 0)
                except ValueError:
                    total_size = 0
                downloaded = 0

                with open(tmp_dest, "wb") as f:
                    while True:
                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break
                        f.write(chunk)
                        downloaded += len(chunk)
                        if progress_callback:
                            frac = downloaded / total_size if total_size > 0 else 0.0
                            progress_callback(min(1.0, frac), downloaded, total_size)

                if total_size > 0 and downloaded != total_size:
                    raise OSError(
                        f"Download incompleto: ricevuti {downloaded} byte su {total_size} attesi."
                    )

            tmp_dest.replace(dest)
        except Exception:
            if tmp_dest.exists():
                with contextlib.suppress(OSError):
                    tmp_dest.unlink()
            raise

        return str(dest)
