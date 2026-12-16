"""NEX Repositories — Controlled GitHub Git Data Delivery Service (Step 18.7).

Executes allowlisted, idempotent Git delivery primitives (`create_branch`,
`stage_changes`, `create_commit`, `push_branch`, `create_pull_request`) via the
GitHub REST API using short-lived GitHub App installation tokens.

Security invariants:
- Installation tokens NEVER leave Django backend.
- Zero local `git` CLI subprocesses or host `.git` mutations.
- Protected branches and force pushes (`force=true`) are strictly forbidden.
- Every operation verifies repository ownership, AgentRun ownership, base SHA,
  and file content hashes before calling GitHub.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
from typing import Any

import httpx
from django.core.cache import cache

from apps.agent_runs.models import AgentRun
from apps.audit_logs.models import SecurityAuditEvent
from apps.repositories.models import GitHubInstallation, Repository
from apps.repositories.services.github_app import (
    GITHUB_API_BASE_URL,
    GitHubAppError,
    GitHubAppService,
)
from apps.repositories.services.pull_request import PullRequestService

logger = logging.getLogger(__name__)

_BRANCH_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{1,118}[a-zA-Z0-9]$")
_PROTECTED_BRANCHES: frozenset[str] = frozenset(
    {"main", "master", "develop", "dev", "prod", "production", "staging"}
)
_SENSITIVE_PATH_RE = re.compile(
    r"(^|/)(\.git|\.env($|\.)|\.ssh|\.aws|\.gnupg|\.nex|\.nex-meta|\.meta|\.locks|secrets|id_rsa|id_ed25519|credentials\.json)(/|$)|"
    r"\.(pem|key|p12|pfx|jks|keystore|kdbx)$",
    re.IGNORECASE,
)
_IDEMPOTENCY_TTL_SECONDS = 3600


class GitDeliveryError(Exception):
    """Structured error raised by GitHubDeliveryService."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        conflict: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        self.conflict = conflict
        super().__init__(message)


def validate_branch_name(branch_name: str, *, default_branch: str = "") -> str:
    """Validate branch name format and reject protected branches."""
    clean = (branch_name or "").strip()
    if (
        not clean
        or not _BRANCH_NAME_RE.fullmatch(clean)
        or ".." in clean
        or "//" in clean
        or "@{" in clean
        or clean.endswith(".lock")
    ):
        raise GitDeliveryError("INVALID_BRANCH_NAME", f"Invalid delivery branch name '{clean}'.")
    lower = clean.lower()
    if lower in _PROTECTED_BRANCHES or (default_branch and lower == default_branch.strip().lower()):
        raise GitDeliveryError(
            "PROTECTED_BRANCH_FORBIDDEN",
            f"Delivery operations are forbidden on protected branch '{clean}'.",
            status_code=403,
        )
    if lower.startswith(("release/", "hotfix/prod")):
        raise GitDeliveryError(
            "PROTECTED_BRANCH_FORBIDDEN",
            f"Delivery operations are forbidden on protected branch prefix '{clean}'.",
            status_code=403,
        )
    return clean


def validate_delivery_rel_path(raw_path: str) -> str:
    """Validate repository-relative POSIX path and block sensitive locations."""
    val = (raw_path or "").strip()
    if not val or val.startswith("/") or "\\" in val or "\x00" in val:
        raise GitDeliveryError("INVALID_FILE_PATH", "File path must be a safe repository-relative path.")
    parts = [p for p in val.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise GitDeliveryError("INVALID_FILE_PATH", "File path must not contain traversal segments.")
    norm = "/".join(parts)
    if _SENSITIVE_PATH_RE.search(norm):
        raise GitDeliveryError("SENSITIVE_PATH_FORBIDDEN", f"Path '{norm}' targets a protected location.", status_code=403)
    return norm


def _sha_matches(expected: str, actual: str) -> bool:
    exp = (expected or "").strip().lower()
    act = (actual or "").strip().lower()
    if not exp:
        return True
    if not act:
        return False
    if exp == act:
        return True
    return len(exp) >= 7 and len(act) >= 7 and (act.startswith(exp) or exp.startswith(act))


class GitHubDeliveryService:
    """Stateless, token-isolated Git delivery executor backed by GitHub REST API."""

    @classmethod
    def execute_action(
        cls,
        *,
        user: Any,
        repository: Repository,
        agent_run: AgentRun,
        action: str,
        payload: dict[str, Any],
        correlation_id: str = "no-correlation-id",
    ) -> dict[str, Any]:
        """Authorize, enforce idempotency, and execute one allowlisted Git delivery action."""
        if not repository.is_active or repository.owner_id != user.id:
            raise GitDeliveryError("REPO_OWNERSHIP_DENIED", "Repository is inactive or not owned by user.", status_code=403)
        if agent_run.user_id != user.id or agent_run.repository_id != repository.id:
            raise GitDeliveryError("RUN_OWNERSHIP_DENIED", "AgentRun does not belong to user/repository.", status_code=403)
        if agent_run.command != AgentRun.Command.CODING:
            raise GitDeliveryError("INVALID_RUN_COMMAND", "Git delivery is permitted only for coding AgentRuns.", status_code=403)

        installation = repository.installation
        if not installation or installation.status != GitHubInstallation.Status.ACTIVE:
            raise GitDeliveryError("GITHUB_INSTALLATION_INACTIVE", "GitHub App installation is not active.", status_code=400)

        idem_key = str(payload.get("idempotency_key") or "").strip()
        if idem_key:
            cached = cache.get(f"git_delivery_idem:{agent_run.id}:{idem_key}")
            if isinstance(cached, dict):
                return {**cached, "idempotent_replay": True}

        try:
            token = GitHubAppService.get_installation_access_token(installation.installation_id)
        except GitHubAppError as exc:
            raise GitDeliveryError("GITHUB_AUTH_FAILED", f"GitHub App authentication failed: {exc}", status_code=502) from exc

        headers = GitHubAppService.get_headers(token=token)
        owner, repo_name = repository.owner_login, repository.name
        base_branch = str(payload.get("base_branch") or repository.default_branch or "main").strip()

        try:
            if action == "create_branch":
                result = cls._action_create_branch(
                    owner=owner,
                    repo_name=repo_name,
                    headers=headers,
                    repository=repository,
                    base_branch=base_branch,
                    branch_name=str(payload.get("branch_name") or ""),
                    expected_base_sha=str(payload.get("expected_base_sha") or ""),
                )
            elif action == "stage_changes":
                result = cls._action_stage_changes(
                    owner=owner,
                    repo_name=repo_name,
                    headers=headers,
                    base_tree_sha=str(payload.get("base_tree_sha") or ""),
                    files=payload.get("files") or [],
                )
            elif action == "create_commit":
                result = cls._action_create_commit(
                    owner=owner,
                    repo_name=repo_name,
                    headers=headers,
                    tree_sha=str(payload.get("tree_sha") or ""),
                    parent_sha=str(payload.get("base_sha") or ""),
                    commit_message=str(payload.get("commit_message") or ""),
                )
            elif action == "push_branch":
                result = cls._action_push_branch(
                    owner=owner,
                    repo_name=repo_name,
                    headers=headers,
                    repository=repository,
                    branch_name=str(payload.get("branch_name") or ""),
                    base_sha=str(payload.get("base_sha") or ""),
                    commit_sha=str(payload.get("commit_sha") or ""),
                )
            elif action == "create_pull_request":
                pr = PullRequestService.create_pull_request(
                    user=user,
                    repository=repository,
                    title=str(payload.get("pr_title") or ""),
                    head_branch=validate_branch_name(str(payload.get("branch_name") or ""), default_branch=repository.default_branch),
                    base_branch=base_branch,
                    body=str(payload.get("pr_body") or ""),
                    approved=True,
                    correlation_id=correlation_id,
                )
                result = {
                    "status": "succeeded",
                    "action": action,
                    "pr_number": pr.number,
                    "pr_url": pr.html_url,
                }
            else:
                raise GitDeliveryError("UNSUPPORTED_GIT_ACTION", f"Unsupported Git delivery action '{action}'.")
        except GitDeliveryError as exc:
            SecurityAuditEvent.record(
                SecurityAuditEvent.EventType.CODING_GIT_OPERATION_FAILED,
                user=user,
                correlation_id=correlation_id,
                metadata={
                    "agent_run_id": str(agent_run.id),
                    "repository_id": str(repository.id),
                    "action": action,
                    "error_code": exc.code,
                },
            )
            raise

        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.CODING_GIT_OPERATION_EXECUTED,
            user=user,
            correlation_id=correlation_id,
            metadata={
                "agent_run_id": str(agent_run.id),
                "repository_id": str(repository.id),
                "action": action,
                "branch_name": result.get("branch_name", ""),
                "commit_sha": result.get("commit_sha", ""),
                "pr_number": result.get("pr_number"),
            },
        )
        if idem_key:
            cache.set(f"git_delivery_idem:{agent_run.id}:{idem_key}", result, timeout=_IDEMPOTENCY_TTL_SECONDS)
        return result

    @classmethod
    def _gh_request(
        cls,
        client: httpx.Client,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = f"{GITHUB_API_BASE_URL}{path}"
        try:
            resp = client.request(method, url, headers=headers, json=json_body)
        except httpx.RequestError as exc:
            raise GitDeliveryError("GITHUB_NETWORK_ERROR", f"Network error communicating with GitHub: {exc}", status_code=503) from exc

        if resp.status_code == 401:
            raise GitDeliveryError("GITHUB_AUTH_EXPIRED", "GitHub installation token was rejected or expired.", status_code=502)
        if resp.status_code == 403 and "rate limit" in resp.text.lower():
            raise GitDeliveryError("GITHUB_RATE_LIMITED", "GitHub API rate limit exceeded.", status_code=429)
        if resp.status_code == 429:
            raise GitDeliveryError("GITHUB_RATE_LIMITED", "GitHub API rate limit exceeded.", status_code=429)
        return resp

    @classmethod
    def _action_create_branch(
        cls,
        *,
        owner: str,
        repo_name: str,
        headers: dict[str, str],
        repository: Repository,
        base_branch: str,
        branch_name: str,
        expected_base_sha: str,
    ) -> dict[str, Any]:
        clean_branch = validate_branch_name(branch_name, default_branch=repository.default_branch)
        with httpx.Client(timeout=15.0) as client:
            base_ref = cls._gh_request(client, "GET", f"/repos/{owner}/{repo_name}/git/ref/heads/{base_branch}", headers=headers)
            if base_ref.status_code != 200:
                raise GitDeliveryError("BASE_BRANCH_NOT_FOUND", f"Base branch '{base_branch}' not found on GitHub.", status_code=404)
            actual_base_sha = str((base_ref.json().get("object") or {}).get("sha") or "")
            if not _sha_matches(expected_base_sha, actual_base_sha):
                raise GitDeliveryError(
                    "BASE_BRANCH_ADVANCED",
                    f"Base branch '{base_branch}' advanced from {expected_base_sha[:12]} to {actual_base_sha[:12]}.",
                    status_code=409,
                    conflict={
                        "conflict_type": "base_branch_advanced",
                        "message": f"Base branch '{base_branch}' moved on remote; re-verify before delivery.",
                        "branch_name": clean_branch,
                        "expected_base_sha": expected_base_sha,
                        "actual_remote_sha": actual_base_sha,
                    },
                )

            base_commit = cls._gh_request(client, "GET", f"/repos/{owner}/{repo_name}/git/commits/{actual_base_sha}", headers=headers)
            if base_commit.status_code != 200:
                raise GitDeliveryError("BASE_COMMIT_NOT_FOUND", f"Base commit '{actual_base_sha}' not found.", status_code=404)
            base_tree_sha = str((base_commit.json().get("tree") or {}).get("sha") or "")

            existing_ref = cls._gh_request(client, "GET", f"/repos/{owner}/{repo_name}/git/ref/heads/{clean_branch}", headers=headers)
            if existing_ref.status_code == 200:
                remote_sha = str((existing_ref.json().get("object") or {}).get("sha") or "")
                raise GitDeliveryError(
                    "BRANCH_ALREADY_EXISTS",
                    f"Target branch '{clean_branch}' already exists on remote.",
                    status_code=409,
                    conflict={
                        "conflict_type": "branch_already_exists",
                        "message": f"Branch '{clean_branch}' already exists on GitHub.",
                        "branch_name": clean_branch,
                        "expected_base_sha": actual_base_sha,
                        "actual_remote_sha": remote_sha,
                    },
                )

        return {
            "status": "succeeded",
            "action": "create_branch",
            "branch_name": clean_branch,
            "base_sha": actual_base_sha,
            "base_tree_sha": base_tree_sha,
        }

    @classmethod
    def _action_stage_changes(
        cls,
        *,
        owner: str,
        repo_name: str,
        headers: dict[str, str],
        base_tree_sha: str,
        files: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not base_tree_sha:
            raise GitDeliveryError("MISSING_BASE_TREE", "base_tree_sha is required to stage changes.")
        if not isinstance(files, list) or not files:
            raise GitDeliveryError("NO_FILES_TO_STAGE", "At least one approved file is required to stage changes.")

        tree_entries: list[dict[str, Any]] = []
        with httpx.Client(timeout=20.0) as client:
            for item in files:
                if not isinstance(item, dict):
                    raise GitDeliveryError("INVALID_STAGE_ENTRY", "Invalid staged file entry.")
                rel_path = validate_delivery_rel_path(str(item.get("file_path") or ""))
                op = str(item.get("operation") or "modify").lower()
                if op == "delete":
                    tree_entries.append({"path": rel_path, "mode": "100644", "type": "blob", "sha": None})
                    continue

                is_binary = bool(item.get("is_binary", False))
                content_b64 = str(item.get("content_b64") or "")
                expected_hash = str(item.get("expected_hash") or "").strip().lower()
                try:
                    raw_bytes = base64.b64decode(content_b64.encode("ascii"), validate=True)
                except Exception as exc:
                    raise GitDeliveryError("INVALID_FILE_ENCODING", f"Invalid base64 payload for '{rel_path}'.") from exc

                actual_hash = hashlib.sha256(raw_bytes).hexdigest().lower()
                if expected_hash and actual_hash != expected_hash:
                    raise GitDeliveryError(
                        "STAGED_HASH_MISMATCH",
                        f"File '{rel_path}' hash changed after review approval.",
                        status_code=409,
                        conflict={
                            "conflict_type": "file_changed_after_review",
                            "message": f"File '{rel_path}' does not match approved review hash.",
                            "conflicting_files": [rel_path],
                        },
                    )

                blob_body = (
                    {"content": content_b64, "encoding": "base64"}
                    if is_binary
                    else {"content": raw_bytes.decode("utf-8"), "encoding": "utf-8"}
                )
                blob_resp = cls._gh_request(client, "POST", f"/repos/{owner}/{repo_name}/git/blobs", headers=headers, json_body=blob_body)
                if blob_resp.status_code not in (200, 201):
                    raise GitDeliveryError("GITHUB_BLOB_FAILED", f"Failed creating Git blob for '{rel_path}' (HTTP {blob_resp.status_code}).", status_code=502)
                tree_entries.append(
                    {"path": rel_path, "mode": "100644", "type": "blob", "sha": blob_resp.json()["sha"]}
                )

            tree_resp = cls._gh_request(
                client,
                "POST",
                f"/repos/{owner}/{repo_name}/git/trees",
                headers=headers,
                json_body={"base_tree": base_tree_sha, "tree": tree_entries},
            )
            if tree_resp.status_code not in (200, 201):
                raise GitDeliveryError("GITHUB_TREE_FAILED", f"Failed creating Git tree (HTTP {tree_resp.status_code}).", status_code=502)

        return {
            "status": "succeeded",
            "action": "stage_changes",
            "tree_sha": str(tree_resp.json()["sha"]),
            "staged_files": len(tree_entries),
        }

    @classmethod
    def _action_create_commit(
        cls,
        *,
        owner: str,
        repo_name: str,
        headers: dict[str, str],
        tree_sha: str,
        parent_sha: str,
        commit_message: str,
    ) -> dict[str, Any]:
        msg = (commit_message or "").strip()
        if not msg or len(msg) > 2000 or "\x00" in msg:
            raise GitDeliveryError("INVALID_COMMIT_MESSAGE", "Commit message must be non-empty and <= 2000 chars.")
        if not tree_sha or not parent_sha:
            raise GitDeliveryError("MISSING_COMMIT_PARENTS", "tree_sha and base_sha are required to create a commit.")

        with httpx.Client(timeout=15.0) as client:
            resp = cls._gh_request(
                client,
                "POST",
                f"/repos/{owner}/{repo_name}/git/commits",
                headers=headers,
                json_body={"message": msg, "tree": tree_sha, "parents": [parent_sha]},
            )
            if resp.status_code not in (200, 201):
                raise GitDeliveryError("GITHUB_COMMIT_FAILED", f"Failed creating Git commit (HTTP {resp.status_code}).", status_code=502)

        return {
            "status": "succeeded",
            "action": "create_commit",
            "commit_sha": str(resp.json()["sha"]),
            "parent_sha": parent_sha,
        }

    @classmethod
    def _action_push_branch(
        cls,
        *,
        owner: str,
        repo_name: str,
        headers: dict[str, str],
        repository: Repository,
        branch_name: str,
        base_sha: str,
        commit_sha: str,
    ) -> dict[str, Any]:
        clean_branch = validate_branch_name(branch_name, default_branch=repository.default_branch)
        if not commit_sha:
            raise GitDeliveryError("MISSING_COMMIT_SHA", "commit_sha is required to push branch.")

        with httpx.Client(timeout=15.0) as client:
            branch_meta = cls._gh_request(client, "GET", f"/repos/{owner}/{repo_name}/branches/{clean_branch}", headers=headers)
            if branch_meta.status_code == 200 and branch_meta.json().get("protected"):
                raise GitDeliveryError("PROTECTED_BRANCH_FORBIDDEN", f"Remote branch '{clean_branch}' is protected.", status_code=403)

            existing = cls._gh_request(client, "GET", f"/repos/{owner}/{repo_name}/git/ref/heads/{clean_branch}", headers=headers)
            if existing.status_code == 404:
                create_resp = cls._gh_request(
                    client,
                    "POST",
                    f"/repos/{owner}/{repo_name}/git/refs",
                    headers=headers,
                    json_body={"ref": f"refs/heads/{clean_branch}", "sha": commit_sha},
                )
                if create_resp.status_code not in (200, 201):
                    raise GitDeliveryError("PUSH_FAILED", f"Failed creating remote branch '{clean_branch}' (HTTP {create_resp.status_code}).", status_code=502)
            elif existing.status_code == 200:
                remote_sha = str((existing.json().get("object") or {}).get("sha") or "")
                if remote_sha == commit_sha:
                    return {
                        "status": "succeeded",
                        "action": "push_branch",
                        "branch_name": clean_branch,
                        "commit_sha": commit_sha,
                        "push_status": "pushed",
                    }
                if remote_sha != base_sha:
                    raise GitDeliveryError(
                        "NON_FAST_FORWARD_CONFLICT",
                        f"Remote branch '{clean_branch}' updated externally ({remote_sha[:12]} != {base_sha[:12]}).",
                        status_code=409,
                        conflict={
                            "conflict_type": "non_fast_forward",
                            "message": f"Remote branch '{clean_branch}' has diverged; force push is forbidden.",
                            "branch_name": clean_branch,
                            "expected_base_sha": base_sha,
                            "actual_remote_sha": remote_sha,
                        },
                    )
                patch_resp = cls._gh_request(
                    client,
                    "PATCH",
                    f"/repos/{owner}/{repo_name}/git/refs/heads/{clean_branch}",
                    headers=headers,
                    json_body={"sha": commit_sha, "force": False},
                )
                if patch_resp.status_code not in (200, 201):
                    raise GitDeliveryError("PUSH_REJECTED", f"Remote rejected non-forced branch update (HTTP {patch_resp.status_code}).", status_code=409)
            else:
                raise GitDeliveryError("PUSH_FAILED", f"Failed checking remote branch '{clean_branch}' (HTTP {existing.status_code}).", status_code=502)

        return {
            "status": "succeeded",
            "action": "push_branch",
            "branch_name": clean_branch,
            "commit_sha": commit_sha,
            "push_status": "pushed",
        }
