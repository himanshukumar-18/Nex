"""NEX Sandbox Controller — Structured Test Report Parser (Step 17.4).

Parses isolated JUnit XML files (pytest, vitest, node --test) and unittest
text fallback output into bounded, secret-scrubbed StructuredTestReport objects.

Security invariants:
- Never trust symlinks or special files inside `/nex-report`.
- Enforce strict byte limits BEFORE full reads.
- Reject DTD/entity declarations (`<!DOCTYPE`, `<!ENTITY`) to prevent XXE/billion-laughs.
- Scrub all secrets and bound failure list + traceback sizes before persisting.
- Never fabricate test counts when report data is missing, malformed, or unavailable.
"""

from __future__ import annotations

import os
import re
import stat
import xml.etree.ElementTree as ET
from pathlib import Path

from app.core.config import Settings
from app.core.logging import scrub_secrets
from app.engine.contracts import (
    CommandProfile,
    SandboxStatus,
    StructuredTestFailure,
    StructuredTestReport,
    TestReportStatus,
)

REPORT_CONTAINER_DIR = "/nex-report"
REPORT_FILENAME = "junit.xml"
REPORT_CONTAINER_PATH = f"{REPORT_CONTAINER_DIR}/{REPORT_FILENAME}"

_UNSAFE_XML_DTD_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_WORKSPACE_PREFIX_RE = re.compile(r"^/?workspace/+")
_TB_LOCATION_RE = re.compile(
    r"(?:File\s+\"|(?<=^)|(?<=\s))(?:/workspace/)?([A-Za-z0-9_./-]+\.(?:py|js|jsx|mjs|cjs|ts|tsx))(?:\"?,\s*line\s+|:)(\d+)",
    re.MULTILINE,
)
_NODE_EMPTY_TESTS_COMMENT_RE = re.compile(r"<!--\s*tests\s+0\s*-->")

_UNITTEST_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+([0-9.]+)s")
_UNITTEST_STATUS_RE = re.compile(r"^(OK|FAILED)(?:\s*\(([^)]+)\))?\s*$", re.MULTILINE)
_UNITTEST_BLOCK_RE = re.compile(
    r"={20,}\n(FAIL|ERROR):\s+(.+?)\n-{20,}\n([\s\S]*?)(?=\n={20,}|\n-{20,}\nRan\s+\d+\s+test|\Z)"
)

_JUNIT_PROFILES: frozenset[CommandProfile] = frozenset(
    {
        CommandProfile.PYTEST,
        CommandProfile.VITEST,
        CommandProfile.NODE_TEST,
    }
)


def supports_junit_report(command_profile: CommandProfile) -> bool:
    """Return True if the command profile supports emitting JUnit XML natively."""
    return command_profile in _JUNIT_PROFILES


def _scrub_and_bound(text: str, *, max_chars: int) -> tuple[str, bool]:
    """Scrub secrets and enforce strict character bounds."""
    if not text:
        return ("", False)
    cleaned = scrub_secrets(text).strip()
    if len(cleaned) <= max_chars:
        return (cleaned, False)
    suffix = "\n...[truncated]"
    keep = max(0, max_chars - len(suffix))
    return (cleaned[:keep].rstrip() + suffix, True)


def _strip_workspace_prefix(value: str) -> str:
    return _WORKSPACE_PREFIX_RE.sub("", value.strip())


def _extract_test_file(
    *,
    attrs: dict[str, str],
    classname: str,
    raw_traceback: str,
) -> str:
    """Best-effort derive workspace-relative test file without guessing."""
    explicit_file = _strip_workspace_prefix(attrs.get("file") or "")
    if explicit_file:
        return scrub_secrets(explicit_file)[:256]

    if raw_traceback:
        match = _TB_LOCATION_RE.search(raw_traceback)
        if match:
            candidate = _strip_workspace_prefix(match.group(1))
            line_no = match.group(2)
            return scrub_secrets(f"{candidate}:{line_no}")[:256]

    clean_cls = _strip_workspace_prefix(classname)
    if clean_cls:
        return scrub_secrets(clean_cls)[:256]
    return ""


def _parse_nonneg_int(raw: str | None) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        val = int(raw)
        return val if val >= 0 else None
    except ValueError:
        return None


def _parse_nonneg_float(raw: str | None) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
        return round(val, 4) if val >= 0.0 else None
    except ValueError:
        return None


def read_report_file_safely(
    report_path: Path,
    *,
    max_bytes: int,
) -> tuple[str | None, TestReportStatus, str]:
    """Read report XML securely without following symlinks or exceeding memory bounds."""
    parent = report_path.parent
    try:
        parent_st = os.lstat(parent)
    except FileNotFoundError:
        return (None, TestReportStatus.MISSING, "")
    except OSError as exc:
        return (
            None,
            TestReportStatus.MALFORMED,
            scrub_secrets(f"Failed inspecting report directory: {exc}")[:512],
        )

    if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
        return (None, TestReportStatus.MALFORMED, "Report staging directory is not a plain directory.")

    try:
        st = os.lstat(report_path)
    except FileNotFoundError:
        return (None, TestReportStatus.MISSING, "")
    except OSError as exc:
        return (
            None,
            TestReportStatus.MALFORMED,
            scrub_secrets(f"Failed inspecting test report: {exc}")[:512],
        )

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return (None, TestReportStatus.MALFORMED, "Structured test report path is not a regular file.")

    if st.st_size > max_bytes:
        return (
            None,
            TestReportStatus.OVERSIZED,
            f"Test report exceeds maximum allowed size ({max_bytes} bytes).",
        )

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(report_path, flags)
    except OSError as exc:
        return (
            None,
            TestReportStatus.MALFORMED,
            scrub_secrets(f"Refused unsafe open on test report: {exc}")[:512],
        )

    try:
        with os.fdopen(fd, "rb") as handle:
            raw_bytes = handle.read(max_bytes + 1)
    except OSError as exc:
        return (
            None,
            TestReportStatus.MALFORMED,
            scrub_secrets(f"Failed reading test report bytes: {exc}")[:512],
        )

    if len(raw_bytes) > max_bytes:
        return (
            None,
            TestReportStatus.OVERSIZED,
            f"Test report exceeds maximum allowed size ({max_bytes} bytes).",
        )

    text = raw_bytes.decode("utf-8", errors="replace")
    if not text.strip():
        return (None, TestReportStatus.MALFORMED, "Structured test report file is empty.")

    if _UNSAFE_XML_DTD_RE.search(text):
        return (
            None,
            TestReportStatus.MALFORMED,
            "Rejected structured XML report containing forbidden DTD or ENTITY declaration.",
        )

    return (text, TestReportStatus.PARSED, "")


def parse_junit_xml(
    xml_text: str,
    *,
    framework: str,
    max_failures: int,
    max_traceback_chars: int,
) -> StructuredTestReport:
    """Parse JUnit XML from pytest, vitest, or node --test into StructuredTestReport."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        return StructuredTestReport(
            report_status=TestReportStatus.MALFORMED,
            report_format="junit_xml",
            framework=framework,
            parse_error=scrub_secrets(f"Malformed JUnit XML: {exc}")[:512],
        )

    root_tag = root.tag.split("}")[-1].lower()
    if root_tag not in {"testsuites", "testsuite"}:
        return StructuredTestReport(
            report_status=TestReportStatus.MALFORMED,
            report_format="junit_xml",
            framework=framework,
            parse_error=f"Unexpected JUnit XML root element '<{root_tag}>'.",
        )

    testsuites: list[ET.Element] = (
        [root]
        if root_tag == "testsuite"
        else [el for el in root.iter() if el.tag.split("}")[-1].lower() == "testsuite"]
    )
    testcases: list[ET.Element] = [
        el for el in root.iter() if el.tag.split("}")[-1].lower() == "testcase"
    ]

    failures_list: list[StructuredTestFailure] = []
    truncated = False

    if testcases:
        total_tests = 0
        passed_tests = 0
        failed_tests = 0
        skipped_tests = 0
        error_count = 0

        for tc in testcases:
            total_tests += 1
            error_el = None
            failure_el = None
            skipped_el = None
            for child in tc:
                ctag = child.tag.split("}")[-1].lower()
                if ctag == "error" and error_el is None:
                    error_el = child
                elif ctag == "failure" and failure_el is None:
                    failure_el = child
                elif ctag == "skipped" and skipped_el is None:
                    skipped_el = child

            if error_el is not None:
                error_count += 1
                detail_el = error_el
                default_kind = "error"
            elif failure_el is not None:
                failed_tests += 1
                detail_el = failure_el
                default_kind = "failure"
            elif skipped_el is not None:
                skipped_tests += 1
                detail_el = None
                default_kind = ""
            else:
                passed_tests += 1
                detail_el = None
                default_kind = ""

            if detail_el is not None:
                if len(failures_list) >= max_failures:
                    truncated = True
                    continue

                raw_tb = (detail_el.text or "").strip()
                tb_text, tb_truncated = _scrub_and_bound(raw_tb, max_chars=max_traceback_chars)
                if tb_truncated:
                    truncated = True

                raw_msg = (detail_el.attrib.get("message") or "").strip()
                if not raw_msg and raw_tb:
                    for line in raw_tb.splitlines():
                        if line.strip():
                            raw_msg = line.strip()
                            break
                msg_text, msg_truncated = _scrub_and_bound(raw_msg, max_chars=512)
                if msg_truncated:
                    truncated = True

                raw_name = tc.attrib.get("name") or "(unnamed test)"
                test_name, _ = _scrub_and_bound(raw_name, max_chars=256)
                err_type, _ = _scrub_and_bound(
                    detail_el.attrib.get("type") or default_kind,
                    max_chars=128,
                )
                test_file = _extract_test_file(
                    attrs=tc.attrib,
                    classname=tc.attrib.get("classname") or "",
                    raw_traceback=raw_tb,
                )

                failures_list.append(
                    StructuredTestFailure(
                        test_name=test_name,
                        test_file=test_file,
                        error_type=err_type,
                        message=msg_text,
                        traceback=tb_text,
                    )
                )

        duration_seconds = _extract_junit_duration(root=root, testsuites=testsuites, testcases=testcases)
        return StructuredTestReport(
            report_status=TestReportStatus.PARSED,
            report_format="junit_xml",
            framework=framework,
            total_tests=total_tests,
            passed_tests=passed_tests,
            failed_tests=failed_tests,
            skipped_tests=skipped_tests,
            error_count=error_count,
            duration_seconds=duration_seconds,
            failures=failures_list,
            truncated=truncated,
        )

    # Zero <testcase> elements: check for valid empty-suite markers or summary attributes.
    root_tests_attr = _parse_nonneg_int(root.attrib.get("tests"))
    suite_tests_sum = 0
    suite_failures_sum = 0
    suite_errors_sum = 0
    suite_skipped_sum = 0
    has_explicit_suite_counts = False

    for suite in testsuites:
        st_tests = _parse_nonneg_int(suite.attrib.get("tests"))
        if st_tests is not None:
            has_explicit_suite_counts = True
            suite_tests_sum += st_tests
            suite_failures_sum += _parse_nonneg_int(suite.attrib.get("failures")) or 0
            suite_errors_sum += _parse_nonneg_int(suite.attrib.get("errors")) or 0
            suite_skipped_sum += _parse_nonneg_int(suite.attrib.get("skipped")) or 0

    if not has_explicit_suite_counts and root_tests_attr is not None:
        has_explicit_suite_counts = True
        suite_tests_sum = root_tests_attr
        suite_failures_sum = _parse_nonneg_int(root.attrib.get("failures")) or 0
        suite_errors_sum = _parse_nonneg_int(root.attrib.get("errors")) or 0
        suite_skipped_sum = _parse_nonneg_int(root.attrib.get("skipped")) or 0

    if not has_explicit_suite_counts and _NODE_EMPTY_TESTS_COMMENT_RE.search(xml_text):
        has_explicit_suite_counts = True
        suite_tests_sum = 0

    if not has_explicit_suite_counts:
        return StructuredTestReport(
            report_status=TestReportStatus.MALFORMED,
            report_format="junit_xml",
            framework=framework,
            parse_error="JUnit XML contained neither testcase elements nor explicit suite counts.",
        )

    passed = max(0, suite_tests_sum - suite_failures_sum - suite_errors_sum - suite_skipped_sum)
    duration_seconds = _extract_junit_duration(root=root, testsuites=testsuites, testcases=[])
    return StructuredTestReport(
        report_status=TestReportStatus.PARSED,
        report_format="junit_xml",
        framework=framework,
        total_tests=suite_tests_sum,
        passed_tests=passed,
        failed_tests=suite_failures_sum,
        skipped_tests=suite_skipped_sum,
        error_count=suite_errors_sum,
        duration_seconds=duration_seconds,
        failures=[],
        truncated=False,
    )


def _extract_junit_duration(
    *,
    root: ET.Element,
    testsuites: list[ET.Element],
    testcases: list[ET.Element],
) -> float | None:
    root_time = _parse_nonneg_float(root.attrib.get("time"))
    if root_time is not None and len(testsuites) <= 1:
        return root_time

    suite_times = [_parse_nonneg_float(s.attrib.get("time")) for s in testsuites]
    valid_suite_times = [t for t in suite_times if t is not None]
    if valid_suite_times:
        return round(sum(valid_suite_times), 4)

    if root_time is not None:
        return root_time

    tc_times = [_parse_nonneg_float(tc.attrib.get("time")) for tc in testcases]
    valid_tc_times = [t for t in tc_times if t is not None]
    if valid_tc_times:
        return round(sum(valid_tc_times), 4)
    return None


def parse_unittest_output(
    *,
    stdout: str,
    stderr: str,
    max_failures: int,
    max_traceback_chars: int,
) -> StructuredTestReport:
    """Parse structured summary & failures from `python3 -m unittest` output when present."""
    combined = "\n".join(part for part in (stderr, stdout) if part)
    ran_match = _UNITTEST_RAN_RE.search(combined)
    status_match = _UNITTEST_STATUS_RE.search(combined)
    if not ran_match or not status_match:
        return StructuredTestReport(
            report_status=TestReportStatus.UNAVAILABLE,
            report_format="unittest_text",
            framework=CommandProfile.PYTHON_UNITTEST.value,
        )

    total_tests = int(ran_match.group(1))
    duration_seconds = _parse_nonneg_float(ran_match.group(2))
    detail_blob = status_match.group(2) or ""

    failed_tests = 0
    error_count = 0
    skipped_tests = 0
    if detail_blob:
        for pair in detail_blob.split(","):
            key, _, val = pair.strip().partition("=")
            key_l = key.strip().lower()
            count_val = _parse_nonneg_int(val.strip()) or 0
            if key_l == "failures":
                failed_tests = count_val
            elif key_l == "errors":
                error_count = count_val
            elif key_l == "skipped":
                skipped_tests = count_val

    passed_tests = max(0, total_tests - failed_tests - error_count - skipped_tests)

    failures: list[StructuredTestFailure] = []
    truncated = False
    for match in _UNITTEST_BLOCK_RE.finditer(combined):
        if len(failures) >= max_failures:
            truncated = True
            break
        kind = match.group(1).strip().lower()
        header = match.group(2).strip()
        raw_tb = match.group(3).strip()

        test_name, _ = _scrub_and_bound(header, max_chars=256)
        tb_text, tb_truncated = _scrub_and_bound(raw_tb, max_chars=max_traceback_chars)
        if tb_truncated:
            truncated = True

        last_line = ""
        for line in reversed(raw_tb.splitlines()):
            if line.strip():
                last_line = line.strip()
                break
        err_type = kind
        msg_raw = last_line
        if ":" in last_line and not last_line.startswith("File "):
            candidate_type, _, rest = last_line.partition(":")
            if candidate_type.isidentifier() or candidate_type.endswith(("Error", "Exception")):
                err_type = candidate_type.strip()
                msg_raw = rest.strip() or last_line

        msg_text, msg_truncated = _scrub_and_bound(msg_raw, max_chars=512)
        if msg_truncated:
            truncated = True

        test_file = _extract_test_file(attrs={}, classname="", raw_traceback=raw_tb)
        failures.append(
            StructuredTestFailure(
                test_name=test_name,
                test_file=test_file,
                error_type=scrub_secrets(err_type)[:128],
                message=msg_text,
                traceback=tb_text,
            )
        )

    return StructuredTestReport(
        report_status=TestReportStatus.PARSED,
        report_format="unittest_text",
        framework=CommandProfile.PYTHON_UNITTEST.value,
        total_tests=total_tests,
        passed_tests=passed_tests,
        failed_tests=failed_tests,
        skipped_tests=skipped_tests,
        error_count=error_count,
        duration_seconds=duration_seconds,
        failures=failures,
        truncated=truncated,
    )


def collect_structured_test_report(
    *,
    command_profile: CommandProfile,
    status: SandboxStatus,
    report_dir: Path | None,
    stdout: str,
    stderr: str,
    settings: Settings,
) -> StructuredTestReport:
    """Collect and sanitize structured test intelligence without fabricating missing counts."""
    framework = command_profile.value
    max_failures = max(1, int(settings.sandbox_max_report_failures))
    max_tb_chars = max(256, int(settings.sandbox_max_failure_traceback_chars))
    max_bytes = max(4096, int(settings.sandbox_max_report_bytes))

    if supports_junit_report(command_profile):
        if report_dir is None:
            return StructuredTestReport(
                report_status=TestReportStatus.UNAVAILABLE,
                report_format="junit_xml",
                framework=framework,
            )

        xml_text, read_status, read_error = read_report_file_safely(
            report_dir / REPORT_FILENAME,
            max_bytes=max_bytes,
        )
        if read_status == TestReportStatus.PARSED and xml_text is not None:
            return parse_junit_xml(
                xml_text,
                framework=framework,
                max_failures=max_failures,
                max_traceback_chars=max_tb_chars,
            )

        # Preserve unavailable status on timeout/cancel when no file was produced yet.
        if read_status == TestReportStatus.MISSING and status in {
            SandboxStatus.TIMED_OUT,
            SandboxStatus.CANCELLED,
        }:
            return StructuredTestReport(
                report_status=TestReportStatus.UNAVAILABLE,
                report_format="junit_xml",
                framework=framework,
            )

        return StructuredTestReport(
            report_status=read_status,
            report_format="junit_xml",
            framework=framework,
            parse_error=read_error,
        )

    if command_profile == CommandProfile.PYTHON_UNITTEST:
        if status in {SandboxStatus.TIMED_OUT, SandboxStatus.CANCELLED} and not (stdout or stderr):
            return StructuredTestReport(
                report_status=TestReportStatus.UNAVAILABLE,
                report_format="unittest_text",
                framework=framework,
            )
        return parse_unittest_output(
            stdout=stdout,
            stderr=stderr,
            max_failures=max_failures,
            max_traceback_chars=max_tb_chars,
        )

    # Lint or non-test profiles (e.g. ruff_check): never fabricate test suite numbers.
    return StructuredTestReport(
        report_status=TestReportStatus.UNAVAILABLE,
        report_format="none",
        framework=framework,
    )
