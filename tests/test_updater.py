"""
Unit tests for GitHub Releases updater, semantic version comparison, and download security.
"""

import io
import json
import sys
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.core.updater import GitHubUpdater, ReleaseInfo, sanitize_asset_filename
from src.core.version import __version__


def test_release_info_semver_comparison():
    newer = ReleaseInfo(
        tag_name="v99.0.0",
        version_str="99.0.0",
        name="Version 99.0.0",
        release_notes="Major update",
        html_url="https://github.com/test/repo/releases/v99.0.0",
        published_at="2026-10-01",
    )
    assert newer.is_newer_than_current is True

    prerelease = ReleaseInfo(
        tag_name="v99.0.0rc1",
        version_str="99.0.0rc1",
        name="RC",
        release_notes="Pre",
        html_url="https://github.com/test/repo/releases/v99.0.0rc1",
        published_at="2026-10-01",
    )
    assert prerelease.is_newer_than_current is False

    current = ReleaseInfo(
        tag_name=f"v{__version__}",
        version_str=__version__,
        name=f"Version {__version__}",
        release_notes="Current version",
        html_url="https://github.com/test/repo/releases",
        published_at="2026-10-01",
    )
    assert current.is_newer_than_current is False

    older = ReleaseInfo(
        tag_name="v0.5.0",
        version_str="0.5.0",
        name="Old version",
        release_notes="Old",
        html_url="https://github.com/test/repo/releases",
        published_at="2025-01-01",
    )
    assert older.is_newer_than_current is False


def test_platform_asset_matching_no_darwin_win_collision(monkeypatch):
    updater = GitHubUpdater(repo="test/repo")
    mock_assets = [
        {"name": "Grabber-darwin.zip", "browser_download_url": "https://github.com/test/repo/mac.zip", "size": 60000},
        {"name": "Grabber-Windows.zip", "browser_download_url": "https://github.com/test/repo/win.zip", "size": 50000},
        {"name": "Grabber-Linux.tar.gz", "browser_download_url": "https://github.com/test/repo/linux.tar.gz", "size": 55000},
        {"name": "Grabber-Windows.zip.sha256", "browser_download_url": "https://github.com/test/repo/win.sha256", "size": 64},
    ]

    monkeypatch.setattr(sys, "platform", "win32")
    matched_win = updater._find_platform_asset(mock_assets)
    assert matched_win["name"] == "Grabber-Windows.zip"

    monkeypatch.setattr(sys, "platform", "darwin")
    matched_mac = updater._find_platform_asset(mock_assets)
    assert matched_mac["name"] == "Grabber-darwin.zip"

    monkeypatch.setattr(sys, "platform", "linux")
    matched_linux = updater._find_platform_asset(mock_assets)
    assert matched_linux["name"] == "Grabber-Linux.tar.gz"


def test_check_for_updates_mocked_and_error_reporting():
    updater = GitHubUpdater(repo="test/repo")

    # 1. Valid release with null body/assets
    payload = json.dumps({
        "tag_name": "v99.0.0",
        "name": None,
        "body": None,
        "html_url": "https://github.com/test/repo/releases/tag/v99.0.0",
        "assets": None,
    }).encode("utf-8")
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = payload
    mock_resp.__enter__.return_value = mock_resp

    with patch("urllib.request.urlopen", return_value=mock_resp):
        rel = updater.check_for_updates(timeout_sec=1.0)
    assert rel is not None
    assert rel.is_newer_than_current is True
    assert rel.release_notes == "Nessuna nota di rilascio fornita."
    assert updater.last_error is None

    # 2. HTTP 404 (no published releases -> no error banner)
    err_404 = urllib.error.HTTPError("https://api.github.com", 404, "Not Found", {}, io.BytesIO())
    with patch("urllib.request.urlopen", side_effect=err_404):
        assert updater.check_for_updates(timeout_sec=1.0) is None
    assert updater.last_error is None

    # 3. Network/TLS failure -> last_error populated
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("TLS failed")):
        assert updater.check_for_updates(timeout_sec=1.0) is None
    assert updater.last_error is not None and "TLS" in updater.last_error


def test_sanitize_asset_filename_prevents_path_traversal():
    assert sanitize_asset_filename("../../.zshrc", "fallback.zip") == ".zshrc" or sanitize_asset_filename("../../.zshrc", "fallback.zip") == "fallback.zip"
    assert sanitize_asset_filename("/etc/passwd", "fallback.zip") == "passwd"
    assert sanitize_asset_filename("../../evil.exe", "fallback.zip") == "evil.exe"
    assert sanitize_asset_filename("..", "fallback.zip") == "fallback.zip"
    assert sanitize_asset_filename("", "fallback.zip") == "fallback.zip"
    assert sanitize_asset_filename("..\\..\\payload.zip", "fallback.zip") == "payload.zip"


def test_download_asset_security_and_truncation(tmp_path: Path):
    updater = GitHubUpdater(repo="test/repo")

    with pytest.raises(ValueError, match="Schema URL non consentito"):
        updater.download_asset("file:///etc/passwd", str(tmp_path / "out.zip"))

    with pytest.raises(ValueError, match="Schema URL non consentito"):
        updater.download_asset("http://github.com/a/b.zip", str(tmp_path / "out.zip"))

    with pytest.raises(ValueError, match="Host non attendibile"):
        updater.download_asset("https://evil.example.com/grabber.zip", str(tmp_path / "out.zip"))

    # Truncated download must raise OSError and leave no destination file
    mock_resp = MagicMock()
    mock_resp.headers = {"Content-Length": "100"}
    mock_resp.geturl.return_value = "https://github.com/test/repo/releases/download/v1/app.zip"
    mock_resp.read.side_effect = [b"partial", b""]
    mock_resp.__enter__.return_value = mock_resp

    mock_opener = MagicMock()
    mock_opener.open.return_value = mock_resp

    dest = tmp_path / "app.zip"
    with patch("urllib.request.build_opener", return_value=mock_opener), pytest.raises(OSError, match="incompleto"):
        updater.download_asset("https://github.com/test/repo/releases/download/v1/app.zip", str(dest))
    assert not dest.exists()


def test_ssl_context_trusts_certifi_bundle_independent_of_openssl_paths():
    """Frozen builds ship an OpenSSL whose default CA path does not exist on user machines."""
    from src.core.updater import _ssl_context

    with patch("ssl.create_default_context") as create:
        _ssl_context()
    assert create.call_args.kwargs["cafile"].endswith("cacert.pem")
