"""Tests for CLI repository context collector and safe inspection scanner."""

from pathlib import Path

import pytest
from nex.core.exceptions import NexPolicyViolationError
from nex.core.repository import (
    PRIORITY_MANIFESTS,
    collect_safe_context,
    is_binary_file,
    is_sensitive_path,
)


def test_is_binary_file(tmp_path: Path) -> None:
    """Ensure is_binary_file detects binary contents via null bytes."""
    text_file = tmp_path / "hello.py"
    text_file.write_text("print('hello world')\n", encoding="utf-8")
    assert not is_binary_file(text_file)

    binary_file = tmp_path / "data.bin"
    binary_file.write_bytes(b"some\x00data\x01with\x00nulls")
    assert is_binary_file(binary_file)


def test_is_sensitive_path() -> None:
    """Ensure is_sensitive_path identifies sensitive filenames."""
    assert is_sensitive_path(Path(".env"))
    assert is_sensitive_path(Path(".env.local"))
    assert is_sensitive_path(Path("id_rsa"))
    assert is_sensitive_path(Path("server.key"))
    assert is_sensitive_path(Path("cert.pem"))
    assert is_sensitive_path(Path("credentials.json"))
    assert not is_sensitive_path(Path("main.py"))
    assert not is_sensitive_path(Path("pyproject.toml"))
    assert not is_sensitive_path(Path("README.md"))


def test_collect_safe_context_basic(tmp_path: Path) -> None:
    """Test collect_safe_context gathers structure, manifests, and text samples."""
    # Create sample repo structure
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'test'\n")
    (tmp_path / "README.md").write_text("# Test Project\n")
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("def run():\n    return 42\n")

    # Create sensitive file (must be ignored)
    (tmp_path / ".env").write_text("SECRET_KEY=supersecret\n")

    # Create binary file (must be ignored)
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02\x03")

    ctx = collect_safe_context(tmp_path)

    assert ctx["target_path"] == ""
    assert ctx["total_files"] == 4  # 4 non-sensitive files in repo inventory
    assert len(ctx["file_samples"]) == 3  # blob.bin excluded from text sampling
    assert "pyproject.toml" in ctx["manifests"]
    assert "README.md" in ctx["manifests"]

    # Check inventory and samples
    paths_in_inventory = ctx["file_inventory"]
    assert "pyproject.toml" in paths_in_inventory
    assert "README.md" in paths_in_inventory
    assert "src/app.py" in paths_in_inventory
    assert "blob.bin" in paths_in_inventory
    assert ".env" not in paths_in_inventory

    sample_paths = [s["path"] for s in ctx["file_samples"]]
    assert "pyproject.toml" in sample_paths
    assert "src/app.py" in sample_paths
    assert "blob.bin" not in sample_paths

    # Stats verification
    assert "Python" in ctx["stats"].get("languages", [])


def test_collect_safe_context_target_scoped(tmp_path: Path) -> None:
    """Test collect_safe_context scoped to a subfolder prioritizes that subfolder."""
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "main.py").write_text("print('backend')\n")

    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "index.js").write_text("console.log('frontend');\n")

    ctx = collect_safe_context(tmp_path, target_path="backend")

    assert ctx["target_path"] == "backend"
    sample_paths = [s["path"] for s in ctx["file_samples"]]
    assert "backend/main.py" in sample_paths


def test_collect_safe_context_path_traversal(tmp_path: Path) -> None:
    """Test collect_safe_context rejects target_path attempting directory traversal."""
    with pytest.raises(NexPolicyViolationError) as exc_info:
        collect_safe_context(tmp_path, target_path="../../etc")
    assert "Path traversal detected" in str(exc_info.value)


def test_collect_safe_context_truncation(tmp_path: Path) -> None:
    """Test that individual files exceeding max_file_bytes are truncated."""
    large_file = tmp_path / "large.py"
    large_file.write_text("x = 1\n" * 1000)  # ~6000 bytes

    # Set tiny limit
    ctx = collect_safe_context(tmp_path, max_file_bytes=100)

    sample = next(s for s in ctx["file_samples"] if s["path"] == "large.py")
    assert sample["is_truncated"] is True
    assert len(sample["content"].encode("utf-8")) <= 100


def test_priority_manifests_inclusion() -> None:
    """Ensure PRIORITY_MANIFESTS contains expected project manifests."""
    assert "pyproject.toml" in PRIORITY_MANIFESTS
    assert "package.json" in PRIORITY_MANIFESTS
    assert "Dockerfile" in PRIORITY_MANIFESTS
    assert "README.md" in PRIORITY_MANIFESTS


def test_collect_safe_context_symlink_traversal_excluded(tmp_path: Path) -> None:
    """Ensure symlinks pointing outside the repository root are strictly excluded from inventory and samples."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text("print('safe')\n")

    # Create secret file outside repo
    outside_secret = tmp_path / "external_secret.txt"
    outside_secret.write_text("CONFIDENTIAL_TOKEN_DO_NOT_LEAK\n")

    # Create symlink inside repo pointing to outside file
    symlink_file = repo / "link_to_secret.txt"
    try:
        symlink_file.symlink_to(outside_secret)
    except OSError:
        pytest.skip("Symlink creation not supported on this platform")

    ctx = collect_safe_context(repo)

    assert "main.py" in ctx["file_inventory"]
    assert "link_to_secret.txt" not in ctx["file_inventory"]

    sample_paths = [s["path"] for s in ctx["file_samples"]]
    assert "main.py" in sample_paths
    assert "link_to_secret.txt" not in sample_paths

    for s in ctx["file_samples"]:
        assert "CONFIDENTIAL_TOKEN_DO_NOT_LEAK" not in s["content"]


def test_collect_safe_context_internal_symlink_included(tmp_path: Path) -> None:
    """Ensure valid symlinks pointing within the repository are included safely."""
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "original.py"
    target.write_text("def valid(): pass\n")

    symlink_file = repo / "alias.py"
    try:
        symlink_file.symlink_to(target)
    except OSError:
        pytest.skip("Symlink creation not supported on this platform")

    ctx = collect_safe_context(repo)

    assert "original.py" in ctx["file_inventory"]
    assert "alias.py" in ctx["file_inventory"]

