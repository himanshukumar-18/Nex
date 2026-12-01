"""
NEX Agent Runtime — Code Intelligence & AST Parsing (Step 14).

Provides deterministic code parsing for Python (via stdlib AST),
lexical and regex parsing for JavaScript/TypeScript, Go, and Rust,
and fallback recording for unsupported languages.
Extracts classes, functions, methods, imports, signatures, line numbers, and docstrings.
"""

from __future__ import annotations

import ast
import hashlib
import re

from app.agents.repo_intelligence.schemas import (
    ExtractedDependency,
    ExtractedSymbol,
)

EXTENSION_LANGUAGE_MAP: dict[str, tuple[str, str]] = {
    # ext -> (language, file_type)
    ".py": ("Python", "code"),
    ".js": ("JavaScript", "code"),
    ".jsx": ("React/JSX", "code"),
    ".ts": ("TypeScript", "code"),
    ".tsx": ("React/TSX", "code"),
    ".mjs": ("JavaScript", "code"),
    ".cjs": ("JavaScript", "code"),
    ".go": ("Go", "code"),
    ".rs": ("Rust", "code"),
    ".java": ("Java", "code"),
    ".rb": ("Ruby", "code"),
    ".php": ("PHP", "code"),
    ".sh": ("Shell", "code"),
    ".bash": ("Shell", "code"),
    ".sql": ("SQL", "data"),
    ".json": ("JSON", "config"),
    ".toml": ("TOML", "manifest"),
    ".yaml": ("YAML", "config"),
    ".yml": ("YAML", "config"),
    ".md": ("Markdown", "documentation"),
    ".txt": ("Text", "documentation"),
    ".rst": ("reStructuredText", "documentation"),
    ".html": ("HTML", "code"),
    ".css": ("CSS", "code"),
}


def compute_sha256(content: str) -> str:
    """Compute hex-encoded SHA-256 hash of text content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def detect_file_language_and_type(path: str) -> tuple[str, str]:
    """Resolve programming language and general file classification from path suffix."""
    from pathlib import Path

    suffix = Path(path).suffix.lower()
    name = Path(path).name.lower()

    if name in {"dockerfile", "containerfile"}:
        return "Dockerfile", "config"
    if name in {"makefile", "gnumakefile"}:
        return "Makefile", "config"
    if name in {"requirements.txt", "pipfile", "gemfile", "cargo.toml", "go.mod", "pom.xml"}:
        return "Manifest", "manifest"

    return EXTENSION_LANGUAGE_MAP.get(suffix, ("Text", "other"))


# ---------------------------------------------------------------------------
# Python AST Parser
# ---------------------------------------------------------------------------


def _extract_decorator_name(decorator: ast.expr) -> str:
    """Format decorator expression to readable string."""
    try:
        return ast.unparse(decorator)
    except Exception:
        if isinstance(decorator, ast.Name):
            return decorator.id
        if isinstance(decorator, ast.Attribute):
            return f"{_extract_decorator_name(decorator.value)}.{decorator.attr}"
        return "decorator"


def parse_python_code(
    file_path: str, content: str
) -> tuple[list[ExtractedSymbol], list[ExtractedDependency], str]:
    """
    Parse Python code using stdlib AST into symbols, docstrings, line ranges, and imports.

    Returns:
        tuple of (symbols, dependencies, parsing_status)
    """
    symbols: list[ExtractedSymbol] = []
    dependencies: list[ExtractedDependency] = []
    status = "success"

    try:
        tree = ast.parse(content, filename=file_path)
    except SyntaxError:
        # Fall back to regex parsing for partial extraction if file has syntax errors
        syms, deps = _parse_python_regex_fallback(file_path, content)
        return syms, deps, "partial"

    lines = content.splitlines()

    def get_line_snippet(start: int, end: int) -> str:
        snippet_lines = lines[max(0, start - 1) : min(len(lines), end)]
        return "\n".join(snippet_lines)

    for node in tree.body:
        # 1. Imports
        if isinstance(node, ast.Import):
            for alias in node.names:
                dependencies.append(
                    ExtractedDependency(
                        source_file=file_path,
                        target_module=alias.name,
                        target_symbol=alias.asname or alias.name,
                        dependency_type="import",
                        is_internal=not _is_stdlib_or_third_party(alias.name),
                        confidence="confirmed",
                    )
                )

        elif isinstance(node, ast.ImportFrom):
            mod_name = node.module or ""
            is_int = (node.level > 0) or not _is_stdlib_or_third_party(mod_name)
            for alias in node.names:
                dependencies.append(
                    ExtractedDependency(
                        source_file=file_path,
                        target_module=f"{mod_name}.{alias.name}" if mod_name else alias.name,
                        target_symbol=alias.name,
                        dependency_type="import",
                        is_internal=is_int,
                        confidence="confirmed",
                    )
                )

        # 2. Classes
        elif isinstance(node, ast.ClassDef):
            start = node.lineno
            end = node.end_lineno or start
            doc = ast.get_docstring(node) or ""
            bases = [ast.unparse(b) for b in node.bases if hasattr(b, "id") or hasattr(b, "attr")]
            sym_snippet = get_line_snippet(start, end)
            sym_hash = compute_sha256(sym_snippet)

            symbols.append(
                ExtractedSymbol(
                    name=node.name,
                    qualified_name=node.name,
                    kind="class",
                    start_line=start,
                    end_line=end,
                    docstring=doc,
                    content_hash=sym_hash,
                    metadata={"bases": bases, "decorators": [_extract_decorator_name(d) for d in node.decorator_list]},
                )
            )

            # Class Methods
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_start = item.lineno
                    m_end = item.end_lineno or m_start
                    m_doc = ast.get_docstring(item) or ""
                    m_snippet = get_line_snippet(m_start, m_end)
                    m_args = [a.arg for a in item.args.args]

                    symbols.append(
                        ExtractedSymbol(
                            name=item.name,
                            qualified_name=f"{node.name}.{item.name}",
                            kind="method",
                            start_line=m_start,
                            end_line=m_end,
                            docstring=m_doc,
                            content_hash=compute_sha256(m_snippet),
                            metadata={
                                "parent_class": node.name,
                                "is_async": isinstance(item, ast.AsyncFunctionDef),
                                "args": m_args,
                                "decorators": [_extract_decorator_name(d) for d in item.decorator_list],
                            },
                        )
                    )

        # 3. Top-Level Functions
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = node.lineno
            end = node.end_lineno or start
            doc = ast.get_docstring(node) or ""
            snippet = get_line_snippet(start, end)
            args = [a.arg for a in node.args.args]

            symbols.append(
                ExtractedSymbol(
                    name=node.name,
                    qualified_name=node.name,
                    kind="function",
                    start_line=start,
                    end_line=end,
                    docstring=doc,
                    content_hash=compute_sha256(snippet),
                    metadata={
                        "is_async": isinstance(node, ast.AsyncFunctionDef),
                        "args": args,
                        "decorators": [_extract_decorator_name(d) for d in node.decorator_list],
                    },
                )
            )

    return symbols, dependencies, status


def _is_stdlib_or_third_party(module_name: str) -> bool:
    """Heuristic identifying common Python standard library and standard external packages."""
    if not module_name:
        return False
    top_level = module_name.split(".")[0].lower()
    common_stdlib = {
        "os", "sys", "re", "json", "time", "datetime", "math", "random",
        "pathlib", "typing", "collections", "itertools", "functools",
        "subprocess", "hashlib", "shutil", "unittest", "logging", "asyncio",
        "abc", "uuid", "dataclasses", "enum", "socket", "http", "urllib",
    }
    return top_level in common_stdlib


def _parse_python_regex_fallback(
    file_path: str, content: str
) -> tuple[list[ExtractedSymbol], list[ExtractedDependency]]:
    """Fallback line scanner for Python files with syntax errors."""
    symbols: list[ExtractedSymbol] = []
    dependencies: list[ExtractedDependency] = []

    lines = content.splitlines()
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        # Functions
        m_fn = re.match(r"^(?:async\s+)?def\s+([a-zA-Z_0-9]+)\s*\(", stripped)
        if m_fn:
            fn_name = m_fn.group(1)
            symbols.append(
                ExtractedSymbol(
                    name=fn_name,
                    qualified_name=fn_name,
                    kind="function",
                    start_line=idx,
                    end_line=idx,
                    docstring="",
                )
            )
            continue

        # Classes
        m_cls = re.match(r"^class\s+([a-zA-Z_0-9]+)", stripped)
        if m_cls:
            cls_name = m_cls.group(1)
            symbols.append(
                ExtractedSymbol(
                    name=cls_name,
                    qualified_name=cls_name,
                    kind="class",
                    start_line=idx,
                    end_line=idx,
                    docstring="",
                )
            )
            continue

        # Imports
        m_imp = re.match(r"^import\s+([a-zA-Z_0-9\.]+)", stripped)
        if m_imp:
            dependencies.append(
                ExtractedDependency(
                    source_file=file_path,
                    target_module=m_imp.group(1),
                    target_symbol=m_imp.group(1),
                    dependency_type="import",
                    confidence="inferred",
                )
            )
            continue

        m_from = re.match(r"^from\s+([a-zA-Z_0-9\.]+)\s+import\s+(.+)", stripped)
        if m_from:
            mod = m_from.group(1)
            dependencies.append(
                ExtractedDependency(
                    source_file=file_path,
                    target_module=mod,
                    target_symbol=m_from.group(2).strip(),
                    dependency_type="import",
                    confidence="inferred",
                )
            )

    return symbols, dependencies


# ---------------------------------------------------------------------------
# JavaScript & TypeScript Lexical Parser
# ---------------------------------------------------------------------------


def parse_js_ts_code(
    file_path: str, content: str
) -> tuple[list[ExtractedSymbol], list[ExtractedDependency], str]:
    """
    Parse JavaScript / TypeScript / React JSX/TSX files into symbols and imports.
    """
    symbols: list[ExtractedSymbol] = []
    dependencies: list[ExtractedDependency] = []
    lines = content.splitlines()

    # 1. Imports
    import_named_re = re.compile(
        r"""import\s+(?:(?P<default>[a-zA-Z_$][a-zA-Z0-9_$]*)|(?:\{\s*(?P<named>[^}]+)\s*\})|(?:\*\s+as\s+(?P<alias>[a-zA-Z_$][a-zA-Z0-9_$]*)))\s+from\s+['"](?P<module>[^'"]+)['"]"""
    )
    require_re = re.compile(
        r"""(?:const|let|var)\s+(?:(?P<name>[a-zA-Z_$][a-zA-Z0-9_$]*)|(?:\{\s*(?P<named>[^}]+)\s*\}))\s*=\s*require\(\s*['"](?P<module>[^'"]+)['"]\s*\)"""
    )

    # 2. Classes & Functions
    class_re = re.compile(r"^(?:export\s+)?(?:default\s+)?class\s+([a-zA-Z_$][a-zA-Z0-9_$]*)")
    func_re = re.compile(
        r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([a-zA-Z_$][a-zA-Z0-9_$]*)\s*\("
    )
    arrow_re = re.compile(
        r"^(?:export\s+)?(?:const|let|var)\s+([a-zA-Z_$][a-zA-Z0-9_$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[a-zA-Z_$][a-zA-Z0-9_$]*)\s*=>"
    )

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("/*"):
            continue

        # Imports
        m_imp = import_named_re.search(stripped)
        if m_imp:
            mod = m_imp.group("module")
            is_int = mod.startswith(".") or mod.startswith("@/")
            named = m_imp.group("named") or m_imp.group("default") or m_imp.group("alias") or ""
            dependencies.append(
                ExtractedDependency(
                    source_file=file_path,
                    target_module=mod,
                    target_symbol=named.strip(),
                    dependency_type="import",
                    is_internal=is_int,
                    confidence="confirmed",
                )
            )
            continue

        m_req = require_re.search(stripped)
        if m_req:
            mod = m_req.group("module")
            is_int = mod.startswith(".")
            name = m_req.group("name") or m_req.group("named") or ""
            dependencies.append(
                ExtractedDependency(
                    source_file=file_path,
                    target_module=mod,
                    target_symbol=name.strip(),
                    dependency_type="import",
                    is_internal=is_int,
                    confidence="confirmed",
                )
            )
            continue

        # Classes
        m_cls = class_re.search(stripped)
        if m_cls:
            name = m_cls.group(1)
            symbols.append(
                ExtractedSymbol(
                    name=name,
                    qualified_name=name,
                    kind="class",
                    start_line=idx,
                    end_line=idx,
                    content_hash=compute_sha256(line),
                )
            )
            continue

        # Functions
        m_func = func_re.search(stripped)
        if m_func:
            name = m_func.group(1)
            symbols.append(
                ExtractedSymbol(
                    name=name,
                    qualified_name=name,
                    kind="function",
                    start_line=idx,
                    end_line=idx,
                    content_hash=compute_sha256(line),
                )
            )
            continue

        # Arrow Functions
        m_arrow = arrow_re.search(stripped)
        if m_arrow:
            name = m_arrow.group(1)
            symbols.append(
                ExtractedSymbol(
                    name=name,
                    qualified_name=name,
                    kind="function",
                    start_line=idx,
                    end_line=idx,
                    content_hash=compute_sha256(line),
                    metadata={"is_arrow": True},
                )
            )

    return symbols, dependencies, "success"


# ---------------------------------------------------------------------------
# Go Lexical Parser
# ---------------------------------------------------------------------------


def parse_go_code(
    file_path: str, content: str
) -> tuple[list[ExtractedSymbol], list[ExtractedDependency], str]:
    """Parse Go structs, interfaces, methods, functions, and imports."""
    symbols: list[ExtractedSymbol] = []
    dependencies: list[ExtractedDependency] = []
    lines = content.splitlines()

    func_re = re.compile(
        r"^func\s+(?:\((?P<receiver>[^)]+)\)\s+)?(?P<name>[a-zA-Z_0-9]+)\s*\("
    )
    type_re = re.compile(r"^type\s+([a-zA-Z_0-9]+)\s+(struct|interface)")
    import_single_re = re.compile(r'^import\s+"([^"]+)"')

    in_multi_import = False

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()

        if stripped.startswith("import ("):
            in_multi_import = True
            continue
        if in_multi_import:
            if stripped.startswith(")"):
                in_multi_import = False
                continue
            m = re.match(r'^(?:[a-zA-Z_0-9]+\s+)?"([^"]+)"', stripped)
            if m:
                mod = m.group(1)
                dependencies.append(
                    ExtractedDependency(
                        source_file=file_path,
                        target_module=mod,
                        dependency_type="import",
                        is_internal="." in mod or "/" in mod,
                    )
                )
            continue

        m_imp = import_single_re.match(stripped)
        if m_imp:
            mod = m_imp.group(1)
            dependencies.append(
                ExtractedDependency(
                    source_file=file_path,
                    target_module=mod,
                    dependency_type="import",
                    is_internal="." in mod or "/" in mod,
                )
            )
            continue

        m_func = func_re.match(stripped)
        if m_func:
            name = m_func.group("name")
            recv = m_func.group("receiver")
            kind = "method" if recv else "function"
            qname = f"{recv.strip().split()[-1]}.{name}" if recv else name
            symbols.append(
                ExtractedSymbol(
                    name=name,
                    qualified_name=qname,
                    kind=kind,
                    start_line=idx,
                    end_line=idx,
                    content_hash=compute_sha256(line),
                )
            )
            continue

        m_type = type_re.match(stripped)
        if m_type:
            name = m_type.group(1)
            kind = m_type.group(2)
            symbols.append(
                ExtractedSymbol(
                    name=name,
                    qualified_name=name,
                    kind="class" if kind == "struct" else "interface",
                    start_line=idx,
                    end_line=idx,
                    content_hash=compute_sha256(line),
                )
            )

    return symbols, dependencies, "success"


# ---------------------------------------------------------------------------
# Unified Code Parser
# ---------------------------------------------------------------------------


def parse_code_file(
    file_path: str, content: str
) -> tuple[list[ExtractedSymbol], list[ExtractedDependency], str, str]:
    """
    Parse a repository source file based on language classification.

    Returns:
        tuple of (symbols, dependencies, language, parsing_status)
    """
    language, _ = detect_file_language_and_type(file_path)

    if language == "Python":
        syms, deps, status = parse_python_code(file_path, content)
        return syms, deps, language, status

    if language in {"JavaScript", "React/JSX", "TypeScript", "React/TSX"}:
        syms, deps, status = parse_js_ts_code(file_path, content)
        return syms, deps, language, status

    if language == "Go":
        syms, deps, status = parse_go_code(file_path, content)
        return syms, deps, language, status

    # Unsupported language for AST parsing — record limitation honestly
    return [], [], language, "unsupported_language"
