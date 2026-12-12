"""NEX Sandbox Controller — Security Policy Engine (Step 17).

Validates commands, resolves allowlisted immutable images, builds minimal
allowlisted environment variables (NEVER forwarding host secrets), and
constructs hardcoded Docker HostConfig security constraints.
"""

from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.engine.contracts import (
    CommandProfile,
    HostSecurityCapabilities,
    RuntimeProfile,
    SandboxExecutionRequest,
    SecurityProfileSummary,
)

SANDBOX_UID = 10001
SANDBOX_GID = 10001

_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9_./=:@,+\-]{1,128}$")
_FORBIDDEN_FLAG_ARGS = frozenset(
    {
        "-c",
        "-e",
        "--eval",
        "--import",
        "--require",
        "-r",
        "--exec",
        "-x",
    }
)
_BLOCKED_SECRET_ENV_SUBSTRINGS = (
    "SECRET",
    "TOKEN",
    "KEY",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "PRIVATE",
    "AUTH",
    "DATABASE_URL",
    "REDIS_URL",
    "FIREBASE",
    "GITHUB",
    "OPENAI",
    "ANTHROPIC",
    "GEMINI",
    "DJANGO",
    "AWS_",
    "GCP_",
    "AZURE_",
)

_COMMAND_PROFILE_MAP: dict[CommandProfile, tuple[RuntimeProfile, list[str]]] = {
    CommandProfile.PYTEST: (RuntimeProfile.PYTHON, ["python3", "-m", "pytest", "-q", "--tb=short"]),
    CommandProfile.PYTHON_UNITTEST: (
        RuntimeProfile.PYTHON,
        ["python3", "-m", "unittest", "discover", "-v"],
    ),
    CommandProfile.RUFF_CHECK: (RuntimeProfile.PYTHON, ["ruff", "check", "--no-cache", "."]),
    CommandProfile.NODE_TEST: (RuntimeProfile.NODE, ["node", "--test"]),
    CommandProfile.VITEST: (RuntimeProfile.NODE, ["vitest", "run"]),
}


class SandboxPolicyError(ValueError):
    """Raised when an execution request violates security or host policy."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


NAMESPACE_CLONE_MASK = 0x7E020000


def validate_seccomp_profile(raw: Any) -> dict[str, Any]:
    """Validate restrictive seccomp profile structure and clone/namespace invariants."""
    if not isinstance(raw, dict):
        raise SandboxPolicyError("SANDBOX_SECCOMP_INVALID", "Seccomp profile must be a JSON object.")
    if raw.get("defaultAction") != "SCMP_ACT_ERRNO":
        raise SandboxPolicyError(
            "SANDBOX_SECCOMP_INVALID",
            "Seccomp profile must fail closed with defaultAction SCMP_ACT_ERRNO.",
        )
    syscalls = raw.get("syscalls")
    if not isinstance(syscalls, list) or not syscalls:
        raise SandboxPolicyError(
            "SANDBOX_SECCOMP_INVALID",
            "Seccomp profile must define non-empty syscalls rules.",
        )

    for rule in syscalls:
        if not isinstance(rule, dict):
            raise SandboxPolicyError(
                "SANDBOX_SECCOMP_INVALID",
                "Seccomp syscall entry must be an object.",
            )
        action = rule.get("action")
        names = rule.get("names")
        if not isinstance(names, list):
            raise SandboxPolicyError(
                "SANDBOX_SECCOMP_INVALID",
                "Seccomp syscall entry must define a names list.",
            )
        if action == "SCMP_ACT_ALLOW":
            for forbidden in ("clone3", "unshare", "setns"):
                if forbidden in names:
                    raise SandboxPolicyError(
                        "SANDBOX_SECCOMP_INVALID",
                        f"Seccomp profile must not allow '{forbidden}' under SCMP_ACT_ALLOW.",
                    )
            if "clone" in names:
                args = rule.get("args")
                has_ns_mask = isinstance(args, list) and any(
                    isinstance(a, dict)
                    and a.get("index") == 0
                    and a.get("op") == "SCMP_CMP_MASKED_EQ"
                    and a.get("value") == NAMESPACE_CLONE_MASK
                    and a.get("valueTwo") == 0
                    for a in args
                )
                if not has_ns_mask:
                    raise SandboxPolicyError(
                        "SANDBOX_SECCOMP_INVALID",
                        "Seccomp profile must restrict 'clone' with namespace bitmask filter.",
                    )
    return raw


@lru_cache(maxsize=1)
def load_compact_seccomp_profile() -> str:
    """Load, validate, and compact-serialize the repository's restrictive seccomp JSON."""
    profile_path = Path(__file__).resolve().parent / "seccomp.json"
    try:
        raw = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SandboxPolicyError(
            "SANDBOX_SECCOMP_INVALID",
            f"Failed to load seccomp profile: {exc}",
        ) from exc
    validate_seccomp_profile(raw)
    return json.dumps(raw, separators=(",", ":"))


def _build_reporter_args(command_profile: CommandProfile, report_path: str | None) -> list[str]:
    if report_path is None:
        return []
    clean_path = report_path.strip()
    if not re.fullmatch(r"^/nex-report/[A-Za-z0-9_.-]+$", clean_path):
        raise SandboxPolicyError(
            "SANDBOX_INVALID_ARG_PATH",
            "Structured test report path is invalid.",
        )
    reporter_map: dict[CommandProfile, list[str]] = {
        CommandProfile.PYTEST: [f"--junitxml={clean_path}"],
        CommandProfile.VITEST: [
            "--reporter=default",
            "--reporter=junit",
            f"--outputFile.junit={clean_path}",
        ],
        CommandProfile.NODE_TEST: [
            "--test-reporter=spec",
            "--test-reporter-destination=stdout",
            "--test-reporter=junit",
            f"--test-reporter-destination={clean_path}",
        ],
    }
    return reporter_map.get(command_profile, [])


def build_command_argv(
    req: SandboxExecutionRequest,
    *,
    report_path: str | None = None,
) -> list[str]:
    """Resolve structured CommandProfile + bounded extra_args into a strict argv array."""
    expected_runtime, base_argv = _COMMAND_PROFILE_MAP[req.command_profile]
    if req.runtime_profile != expected_runtime:
        raise SandboxPolicyError(
            "SANDBOX_PROFILE_MISMATCH",
            f"Command profile '{req.command_profile.value}' requires runtime '{expected_runtime.value}', "
            f"not '{req.runtime_profile.value}'.",
        )

    validated_extra: list[str] = []
    for raw_arg in req.extra_args:
        arg = raw_arg.strip()
        if not arg or "\x00" in arg or "\n" in arg or "\r" in arg:
            raise SandboxPolicyError("SANDBOX_INVALID_ARG", "Argument contains forbidden control bytes.")
        if arg in _FORBIDDEN_FLAG_ARGS or any(arg.startswith(f"{flag}=") for flag in _FORBIDDEN_FLAG_ARGS):
            raise SandboxPolicyError(
                "SANDBOX_FORBIDDEN_FLAG",
                f"Inline code-evaluation flag '{arg}' is prohibited.",
            )
        if ".." in arg or arg.startswith("/"):
            raise SandboxPolicyError(
                "SANDBOX_INVALID_ARG_PATH",
                f"Absolute or parent-traversal path argument '{arg}' is prohibited.",
            )
        if not _SAFE_ARG_RE.fullmatch(arg):
            raise SandboxPolicyError(
                "SANDBOX_UNSAFE_ARG_CHARS",
                f"Argument '{arg}' contains disallowed shell or punctuation characters.",
            )
        validated_extra.append(arg)

    reporter_args = _build_reporter_args(req.command_profile, report_path)
    return [*base_argv, *reporter_args, *validated_extra]


def resolve_allowed_image(req: SandboxExecutionRequest, settings: Settings) -> str:
    """Resolve and verify allowlisted immutable image reference for runtime profile."""
    try:
        allowlist = settings.resolved_image_allowlist()
    except ValueError as exc:
        raise SandboxPolicyError("SANDBOX_IMAGE_POLICY_INVALID", str(exc)) from exc

    image_ref = allowlist.get(req.runtime_profile.value)
    if not image_ref:
        raise SandboxPolicyError(
            "SANDBOX_IMAGE_NOT_ALLOWED",
            f"No allowlisted sandbox image configured for runtime '{req.runtime_profile.value}'.",
        )
    return image_ref


def build_sanitized_env(settings: Settings) -> list[str]:
    """Construct clean sandbox container environment variables (never forwarding secrets)."""
    env_map: dict[str, str] = {
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "CI": "true",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "XDG_CACHE_HOME": "/tmp/.cache",
        "RUFF_CACHE_DIR": "/tmp/.ruff_cache",
    }
    for var_name in settings.sandbox_env_allowlist:
        upper = var_name.upper()
        if any(marker in upper for marker in _BLOCKED_SECRET_ENV_SUBSTRINGS):
            # Defense-in-depth: never forward credential-named variables even if misconfigured.
            continue
        if var_name in os.environ:
            env_map[var_name] = os.environ[var_name]
    return [f"{k}={v}" for k, v in sorted(env_map.items())]


def assess_host_capabilities(
    docker_info: dict[str, Any],
    settings: Settings,
    available_images: dict[str, bool],
) -> HostSecurityCapabilities:
    """Parse `/info` from Docker Engine and verify strict policy requirements cleanly."""
    sec_opts = [str(item) for item in (docker_info.get("SecurityOptions") or [])]
    sec_lower = [s.lower() for s in sec_opts]

    seccomp_supported = any("seccomp" in s for s in sec_lower)
    apparmor_supported = any("apparmor" in s for s in sec_lower)
    rootless_supported = any("rootless" in s for s in sec_lower)
    cgroupns_supported = any("cgroupns" in s for s in sec_lower)

    missing: list[str] = []
    warnings: list[str] = []

    if settings.sandbox_require_seccomp and not seccomp_supported:
        missing.append("seccomp")
    if settings.sandbox_require_apparmor and not apparmor_supported:
        missing.append("apparmor")
    elif not apparmor_supported:
        warnings.append("Host Docker Engine does not advertise AppArmor; running without AppArmor MAC profile.")
    if settings.sandbox_require_rootless and not rootless_supported:
        missing.append("rootless")
    elif not rootless_supported:
        warnings.append("Host Docker Engine is running rootful daemon; daemon isolation relies on sandbox-controller boundary.")

    return HostSecurityCapabilities(
        docker_reachable=True,
        daemon_version=str(docker_info.get("ServerVersion") or ""),
        os_type=str(docker_info.get("OSType") or ""),
        architecture=str(docker_info.get("Architecture") or ""),
        cgroup_driver=str(docker_info.get("CgroupDriver") or ""),
        cgroup_version=str(docker_info.get("CgroupVersion") or ""),
        seccomp_supported=seccomp_supported,
        apparmor_supported=apparmor_supported,
        rootless_supported=rootless_supported,
        cgroupns_supported=cgroupns_supported,
        security_options=sec_opts,
        policy_ready=len(missing) == 0,
        missing_required_controls=missing,
        warnings=warnings,
        available_images=available_images,
    )


def build_container_spec(
    *,
    req: SandboxExecutionRequest,
    execution_id: str,
    image_ref: str,
    argv: list[str],
    settings: Settings,
    capabilities: HostSecurityCapabilities,
    workspace_mount: dict[str, Any],
    report_mount: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], SecurityProfileSummary]:
    """Assemble hardened Docker Engine `/containers/create` payload and audit summary."""
    if not capabilities.policy_ready:
        raise SandboxPolicyError(
            "SANDBOX_HOST_SECURITY_CAPABILITY_MISSING",
            "Host Docker daemon lacks required security controls: "
            + ", ".join(capabilities.missing_required_controls),
        )

    eff_timeout = min(req.timeout_seconds, settings.sandbox_max_timeout_seconds)
    eff_memory_mb = min(req.memory_mb, settings.sandbox_max_memory_mb)
    eff_cpu_cores = min(req.cpu_cores, settings.sandbox_max_cpu_cores)
    eff_pids_limit = min(req.pids_limit, settings.sandbox_max_pids_limit)

    security_opts: list[str] = ["no-new-privileges:true"]
    seccomp_applied = False
    seccomp_mode = "disabled"
    if capabilities.seccomp_supported:
        security_opts.append(f"seccomp={load_compact_seccomp_profile()}")
        seccomp_applied = True
        seccomp_mode = "custom-allowlist"
    elif settings.sandbox_require_seccomp:
        raise SandboxPolicyError(
            "SANDBOX_SECCOMP_UNSUPPORTED",
            "Seccomp enforcement is required but not supported by host Docker Engine.",
        )

    apparmor_applied = False
    apparmor_profile: str | None = None
    if capabilities.apparmor_supported and settings.sandbox_apparmor_profile.strip():
        apparmor_profile = settings.sandbox_apparmor_profile.strip()
        security_opts.append(f"apparmor={apparmor_profile}")
        apparmor_applied = True

    if settings.sandbox_allow_network_egress and settings.sandbox_egress_network_name.strip():
        network_mode = settings.sandbox_egress_network_name.strip()
        network_disabled = False
    else:
        network_mode = "none"
        network_disabled = True

    tmpfs_opts = f"rw,noexec,nosuid,nodev,size={settings.sandbox_tmpfs_size_mb}m,uid={SANDBOX_UID},gid={SANDBOX_GID},mode=1777"
    run_tmpfs_opts = f"rw,noexec,nosuid,nodev,size=16m,uid={SANDBOX_UID},gid={SANDBOX_GID},mode=0755"

    memory_bytes = eff_memory_mb * 1024 * 1024
    nano_cpus = int(round(eff_cpu_cores * 1_000_000_000))

    labels = {
        "nex.managed": "true",
        "nex.execution_id": execution_id,
        "nex.run_id": req.run_id[:64],
        "nex.repository_id": req.repository_id[:64],
        "nex.user_id": req.user_id[:64],
        "nex.workspace_mode": req.workspace_mode.value,
        "nex.timeout_seconds": str(eff_timeout),
    }

    payload: dict[str, Any] = {
        "Image": image_ref,
        "Cmd": argv,
        "WorkingDir": "/workspace",
        "User": f"{SANDBOX_UID}:{SANDBOX_GID}",
        "Env": build_sanitized_env(settings),
        "NetworkDisabled": network_disabled,
        "AttachStdout": False,
        "AttachStderr": False,
        "AttachStdin": False,
        "Tty": False,
        "OpenStdin": False,
        "Labels": labels,
        "HostConfig": {
            "Privileged": False,
            "CapDrop": ["ALL"],
            "CapAdd": [],
            "SecurityOpt": security_opts,
            "ReadonlyRootfs": True,
            "NetworkMode": network_mode,
            "PidsLimit": eff_pids_limit,
            "Memory": memory_bytes,
            "MemorySwap": memory_bytes,
            "NanoCpus": nano_cpus,
            "OomKillDisable": False,
            "IpcMode": "private",
            "UTSMode": "",
            "PidMode": "",
            "AutoRemove": False,
            "Tmpfs": {
                "/tmp": tmpfs_opts,
                "/run": run_tmpfs_opts,
            },
            "Mounts": [workspace_mount, report_mount] if report_mount is not None else [workspace_mount],
            "Ulimits": [
                {"Name": "nofile", "Soft": 256, "Hard": 256},
                {"Name": "fsize", "Soft": 10 * 1024 * 1024, "Hard": 10 * 1024 * 1024},
                {"Name": "core", "Soft": 0, "Hard": 0},
            ],
            "MaskedPaths": [
                "/proc/acpi",
                "/proc/asound",
                "/proc/kcore",
                "/proc/keys",
                "/proc/latency_stats",
                "/proc/timer_list",
                "/proc/timer_stats",
                "/proc/sched_debug",
                "/proc/scsi",
                "/sys/firmware",
            ],
            "ReadonlyPaths": [
                "/proc/bus",
                "/proc/fs",
                "/proc/irq",
                "/proc/sys",
                "/proc/sysrq-trigger",
            ],
        },
    }

    summary = SecurityProfileSummary(
        non_root_uid=SANDBOX_UID,
        non_root_gid=SANDBOX_GID,
        cap_drop_all=True,
        no_new_privileges=True,
        read_only_rootfs=True,
        network_disabled=network_disabled,
        network_mode=network_mode,
        seccomp_applied=seccomp_applied,
        seccomp_mode=seccomp_mode,
        apparmor_applied=apparmor_applied,
        apparmor_profile=apparmor_profile,
        rootless_daemon=capabilities.rootless_supported,
        pids_limit=eff_pids_limit,
        memory_mb=eff_memory_mb,
        cpu_cores=eff_cpu_cores,
    )
    return payload, summary
