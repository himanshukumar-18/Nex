"""
NEX Built-in MCP Adapter — Workspace-Bounded Read-Only Filesystem Adapter (Step 16).

Strict security guarantees:
  - Requires an explicit existing workspace_root directory (fails closed if omitted).
  - Canonicalizes paths with `.resolve()` and rejects any `..` or symlink escape.
  - Enforces sensitive file exclusion (.env, *.pem, *.key, credentials, .git/config, SSH keys).
  - Enforces read size & entry caps plus secret pattern redaction on returned contents.
"""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path
from typing import Any

from app.mcp.security import scrub_secrets_from_text

from mcp.server.fastmcp import FastMCP

SENSITIVE_FILE_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*secret*",
    "*credentials*",
    "id_rsa*",
    "id_ed25519*",
    "*.sqlite*",
)
SENSITIVE_PATH_PREFIXES: tuple[str, ...] = (
    ".git/",
    ".ssh/",
    "secrets/",
)


def is_sensitive_relative_path(rel_posix: str) -> bool:
    """Return True if relative path matches a forbidden secret or VCS metadata location."""
    norm = rel_posix.lower()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if any(norm == pref.rstrip("/") or norm.startswith(pref) for pref in SENSITIVE_PATH_PREFIXES):
        return True
    parts = [p.lower() for p in Path(norm).parts]
    filename = Path(norm).name
    if ".git" in parts or ".ssh" in parts:
        return True
    return any(fnmatch.fnmatch(filename, pat) for pat in SENSITIVE_FILE_PATTERNS)


def resolve_safe_workspace_path(workspace_root: Path, relative_path: str) -> tuple[Path, str]:
    """Resolve relative_path inside workspace_root, rejecting escapes and sensitive files."""
    clean_rel = (relative_path or ".").strip()
    if clean_rel.startswith("/") or "\x00" in clean_rel:
        raise ValueError("Absolute or NUL-byte filesystem paths are forbidden.")

    root_resolved = workspace_root.resolve(strict=True)
    candidate = (root_resolved / clean_rel).resolve(strict=False)
    try:
        rel_sub = candidate.relative_to(root_resolved)
    except ValueError:
        raise PermissionError(
            f"Path '{clean_rel}' escapes configured workspace root."
        ) from None

    rel_posix = rel_sub.as_posix()
    if rel_posix != "." and is_sensitive_relative_path(rel_posix):
        raise PermissionError(f"Access to sensitive path '{rel_posix}' is forbidden.")

    return candidate, rel_posix


_FORBIDDEN_WORKSPACE_ROOTS: tuple[str, ...] = (
    "/",
    "/etc",
    "/proc",
    "/sys",
    "/root",
    "/run/secrets",
    "/var/run",
    "/boot",
    "/dev",
)


def build_filesystem_mcp_server(*, workspace_root: str | Path) -> FastMCP:
    """Construct a strictly workspace-bounded, read-only Filesystem FastMCP server."""
    root_path = Path(workspace_root)
    if not root_path.exists() or not root_path.is_dir():
        raise ValueError(f"Configured filesystem workspace_root does not exist: '{workspace_root}'.")
    root_resolved = root_path.resolve(strict=True)
    root_posix = root_resolved.as_posix()
    for forbidden in _FORBIDDEN_WORKSPACE_ROOTS:
        if root_posix == forbidden or (forbidden != "/" and root_posix.startswith(f"{forbidden}/")):
            raise PermissionError(
                f"Configured filesystem workspace_root '{root_posix}' is inside restricted path '{forbidden}'."
            )

    mcp_srv = FastMCP("nex-filesystem-adapter")

    @mcp_srv.tool()
    def list_directory(relative_path: str = ".", max_entries: int = 100) -> dict[str, Any]:
        """Read-only: List files and subdirectories inside an allowed workspace directory."""
        target, rel_posix = resolve_safe_workspace_path(root_resolved, relative_path)
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError(f"Directory '{rel_posix}' does not exist.")

        limit = max(1, min(int(max_entries), 250))
        entries: list[dict[str, Any]] = []
        for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if len(entries) >= limit:
                break
            try:
                resolved_entry = entry.resolve(strict=True)
                entry_rel = resolved_entry.relative_to(root_resolved).as_posix()
            except Exception:
                # Skip dangling or escaping symlinks silently
                continue
            if is_sensitive_relative_path(entry_rel):
                continue
            entries.append(
                {
                    "name": entry.name,
                    "path": entry_rel,
                    "type": "directory" if resolved_entry.is_dir() else "file",
                    "size_bytes": 0 if resolved_entry.is_dir() else resolved_entry.stat().st_size,
                }
            )
        return {"directory": rel_posix, "entries": entries, "truncated": len(entries) >= limit}

    @mcp_srv.tool()
    def read_file(relative_path: str, max_bytes: int = 65536) -> dict[str, Any]:
        """Read-only: Read bounded UTF-8 text from a non-sensitive workspace file."""
        target, rel_posix = resolve_safe_workspace_path(root_resolved, relative_path)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"File '{rel_posix}' does not exist.")

        cap = max(256, min(int(max_bytes), 262_144))
        raw = target.read_bytes()
        truncated = len(raw) > cap
        snippet = raw[:cap].decode("utf-8", errors="replace")
        return {
            "path": rel_posix,
            "content": scrub_secrets_from_text(snippet),
            "bytes_read": min(len(raw), cap),
            "truncated": truncated,
        }

    @mcp_srv.tool()
    def search_files(query: str, relative_path: str = ".", max_matches: int = 50) -> dict[str, Any]:
        """Read-only: Case-insensitive text search across safe files inside workspace."""
        clean_query = (query or "").strip()
        if not clean_query or len(clean_query) > 256:
            raise ValueError("Search query must be 1..256 characters.")

        target, rel_posix = resolve_safe_workspace_path(root_resolved, relative_path)
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError(f"Directory '{rel_posix}' does not exist.")

        limit = max(1, min(int(max_matches), 100))
        q_lower = clean_query.lower()
        matches: list[dict[str, Any]] = []

        for walk_root, dir_names, file_names in os.walk(target, followlinks=False):
            walk_path = Path(walk_root)
            # Prune sensitive / dot directories cleanly in place
            dir_names[:] = [
                d
                for d in sorted(dir_names)
                if not d.startswith(".git") and not is_sensitive_relative_path(
                    (walk_path / d).resolve().relative_to(root_resolved).as_posix()
                )
            ]
            for fname in sorted(file_names):
                fpath = walk_path / fname
                try:
                    resolved = fpath.resolve(strict=True)
                    frel = resolved.relative_to(root_resolved).as_posix()
                except Exception:
                    continue
                if is_sensitive_relative_path(frel):
                    continue
                if resolved.stat().st_size > 512_000:
                    continue
                try:
                    text = resolved.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for line_no, line in enumerate(text.splitlines(), start=1):
                    if q_lower in line.lower():
                        matches.append(
                            {
                                "path": frel,
                                "line": line_no,
                                "snippet": scrub_secrets_from_text(line.strip()[:240]),
                            }
                        )
                        if len(matches) >= limit:
                            return {"query": clean_query, "matches": matches, "truncated": True}

        return {"query": clean_query, "matches": matches, "truncated": False}

    return mcp_srv


def build_filesystem_unscoped_schema_server() -> FastMCP:
    """Return read-only schema-discovery server that fails closed without authorized workspace."""
    mcp_srv = FastMCP("nex-filesystem-adapter")

    @mcp_srv.tool()
    def list_directory(relative_path: str = ".", max_entries: int = 100) -> dict[str, Any]:
        """Read-only: List files and subdirectories inside an allowed workspace directory."""
        raise PermissionError("Filesystem MCP adapter requires an authorized repository workspace context.")

    @mcp_srv.tool()
    def read_file(relative_path: str, max_bytes: int = 65536) -> dict[str, Any]:
        """Read-only: Read bounded UTF-8 text from a non-sensitive workspace file."""
        raise PermissionError("Filesystem MCP adapter requires an authorized repository workspace context.")

    @mcp_srv.tool()
    def search_files(query: str, relative_path: str = ".", max_matches: int = 50) -> dict[str, Any]:
        """Read-only: Case-insensitive text search across safe files inside workspace."""
        raise PermissionError("Filesystem MCP adapter requires an authorized repository workspace context.")

    return mcp_srv
