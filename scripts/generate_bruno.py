#!/usr/bin/env python3
"""Generate a Bruno API collection from Mythic_Scripting's Python source.

Parses ``mythic/graphql_queries.py``, ``mythic/mythic.py``, and
``mythic/mythic_classes.py`` using Python's standard-library ``ast`` module
(no live Mythic server or third-party packages required) and writes a
deterministic, Git-friendly Bruno collection.

If ``graphql-core`` is installed (or ``--strict-graphql`` is passed), every
extracted GraphQL document is also syntax-validated with ``graphql.parse``.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SECTION_RE = re.compile(r"^#\s*#+\s*(.*?)\s*#+\s*$")
GQL_HEADER_RE = re.compile(
    r"\b(?P<op_type>query|mutation|subscription)\s+(?P<op_name>[A-Za-z_][A-Za-z0-9_]*)?\s*(?:\((?P<vars>[^)]*)\))?",
    re.DOTALL,
)
GQL_VAR_RE = re.compile(
    r"\$(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?P<type>\[[^\]]+\]!?|[A-Za-z_][A-Za-z0-9_]*!?)"
)

SECTION_FOLDER_MAP = {
    "callback functions": "Callbacks",
    "task functions": "Tasks",
    "file browser functions": "File Browser",
    "command functions": "Commands",
    "payload functions": "Payloads",
    "task output functions": "Task Output",
    "operator functions": "Operators",
    "file functions": "Files",
    "operations functions": "Operations",
    "process functions": "Processes",
    "credential functions": "Credentials",
    "analytic-based functions": "Analytics",
    "event feed functions": "Event Feed",
    "webhook": "Webhooks",
    "c2 functions": "C2",
    "tag functions": "Tags",
    "introspection queries": "Introspection",
    "agent message and crypto": "Agent Messages",
}


@dataclass
class GraphQLRequest:
    folder: str
    name: str
    function_name: str
    operation_name: str
    query: str
    variables: dict[str, Any] = field(default_factory=dict)
    docs: str = ""


@dataclass
class SubscriptionInfo:
    folder: str
    function_name: str
    docs: str = ""


def _clean_query(raw: str) -> str:
    dedented = textwrap.dedent(raw).strip()
    lines = [line.rstrip() for line in dedented.splitlines()]
    # Collapse runs of 2+ blank lines to a single blank line
    cleaned: list[str] = []
    blank = False
    for line in lines:
        if not line:
            if not blank:
                cleaned.append("")
            blank = True
        else:
            cleaned.append(line)
            blank = False
    return "\n".join(cleaned)


def _clean_docs(doc: str | None) -> str:
    if not doc:
        return ""
    return textwrap.dedent(doc).strip()


def _gql_placeholder(gql_type: str) -> Any:
    t = gql_type.strip().rstrip("!")
    if t.startswith("["):
        return []
    lower = t.lower()
    if lower in ("int", "bigint", "smallint"):
        return 0
    if lower in ("float", "numeric", "decimal"):
        return 0.0
    if lower == "boolean":
        return False
    if lower in ("string", "id", "uuid", "timestamptz", "timestamp", "bytea"):
        return ""
    if lower in ("json", "jsonb"):
        return {}
    return {}


def _extract_gql_meta(query: str) -> tuple[str, dict[str, Any]]:
    match = GQL_HEADER_RE.search(query)
    if not match:
        return "", {}
    op_name = match.group("op_name") or ""
    vars_block = match.group("vars") or ""
    variables: dict[str, Any] = {}
    for var_match in GQL_VAR_RE.finditer(vars_block):
        var_name = var_match.group("name")
        var_type = var_match.group("type")
        variables[var_name] = _gql_placeholder(var_type)
    return op_name, variables


def _eval_string_expr(
    node: ast.AST,
    gql_symbols: dict[str, str],
    local_vars: dict[str, list[str]],
    local_helpers: dict[str, tuple[list[str], ast.AST]],
    param_bindings: dict[str, str] | None = None,
) -> list[str]:
    """Statically evaluate an AST expression to one or more resolved strings."""
    param_bindings = param_bindings or {}

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]

    if isinstance(node, ast.Name):
        if node.id in param_bindings:
            return [param_bindings[node.id]]
        if node.id in local_vars:
            return local_vars[node.id]
        if node.id in gql_symbols:
            return [gql_symbols[node.id]]
        return []

    if isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.Name) and node.value.id == "graphql_queries":
            val = gql_symbols.get(node.attr)
            return [val] if val is not None else []
        return []

    if isinstance(node, ast.IfExp):
        test_src = ast.unparse(node.test)
        # Default custom_return_attributes is None -> expand default fragments
        if "custom_return_attributes" in test_src:
            if "is None" in test_src or "== None" in test_src:
                return _eval_string_expr(
                    node.body, gql_symbols, local_vars, local_helpers, param_bindings
                )
            return _eval_string_expr(
                node.orelse, gql_symbols, local_vars, local_helpers, param_bindings
            )
        # Fallback: prefer body, then orelse
        res = _eval_string_expr(
            node.body, gql_symbols, local_vars, local_helpers, param_bindings
        )
        return res or _eval_string_expr(
            node.orelse, gql_symbols, local_vars, local_helpers, param_bindings
        )

    if isinstance(node, ast.JoinedStr):
        results = [""]
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                part_vals = [part.value]
            elif isinstance(part, ast.FormattedValue):
                part_vals = _eval_string_expr(
                    part.value, gql_symbols, local_vars, local_helpers, param_bindings
                )
                if not part_vals:
                    return []
            else:
                return []
            results = [prefix + suffix for prefix in results for suffix in part_vals]
        return results

    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_string_expr(
            node.left, gql_symbols, local_vars, local_helpers, param_bindings
        )
        right = _eval_string_expr(
            node.right, gql_symbols, local_vars, local_helpers, param_bindings
        )
        if not left or not right:
            return []
        return [l_val + r_val for l_val in left for r_val in right]

    if isinstance(node, ast.Call):
        # gql("...") wrapper in graphql_queries.py
        if isinstance(node.func, ast.Name) and node.func.id == "gql" and node.args:
            return _eval_string_expr(
                node.args[0], gql_symbols, local_vars, local_helpers, param_bindings
            )
        # Local helper function like get_mutation("credential_id")
        if isinstance(node.func, ast.Name) and node.func.id in local_helpers:
            helper_params, helper_ret = local_helpers[node.func.id]
            new_bindings = dict(param_bindings)
            for idx, arg in enumerate(node.args):
                if idx < len(helper_params):
                    arg_vals = _eval_string_expr(
                        arg, gql_symbols, local_vars, local_helpers, param_bindings
                    )
                    if arg_vals:
                        new_bindings[helper_params[idx]] = arg_vals[0]
            for kw in node.keywords:
                if kw.arg:
                    arg_vals = _eval_string_expr(
                        kw.value, gql_symbols, local_vars, local_helpers, param_bindings
                    )
                    if arg_vals:
                        new_bindings[kw.arg] = arg_vals[0]
            return _eval_string_expr(
                helper_ret, gql_symbols, local_vars, local_helpers, new_bindings
            )

    return []


def parse_graphql_queries_module(path: Path) -> dict[str, str]:
    """Extract all GraphQL query and fragment strings from graphql_queries.py."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    symbols: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
            if isinstance(target, ast.Name):
                vals = _eval_string_expr(stmt.value, symbols, {}, {})
                if vals:
                    symbols[target.id] = _clean_query(vals[0])
    return symbols


def parse_scripting_version(path: Path) -> str:
    """Read self.scripting_version from mythic_classes.py."""
    src = path.read_text(encoding="utf-8")
    match = re.search(r'self\.scripting_version\s*=\s*"([^"]+)"', src)
    return match.group(1) if match else "0.2.8"


def _section_map(source: str) -> list[tuple[int, str]]:
    sections: list[tuple[int, str]] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        match = SECTION_RE.match(line.strip())
        if match:
            raw_title = match.group(1).strip()
            folder = SECTION_FOLDER_MAP.get(raw_title.lower(), raw_title.title())
            sections.append((lineno, folder))
    return sections


def _folder_for_line(sections: list[tuple[int, str]], lineno: int) -> str:
    folder = "Auth"
    for sec_line, sec_name in sections:
        if sec_line <= lineno:
            folder = sec_name
        else:
            break
    return folder


def _collect_local_helpers(fn: ast.AST) -> dict[str, tuple[list[str], ast.AST]]:
    helpers: dict[str, tuple[list[str], ast.AST]] = {}
    for node in ast.walk(fn):
        if node is fn:
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = [arg.arg for arg in node.args.args]
            for stmt in node.body:
                if isinstance(stmt, ast.Return) and stmt.value is not None:
                    helpers[node.name] = (params, stmt.value)
                    break
    return helpers


def _collect_local_string_vars(
    fn: ast.AST,
    gql_symbols: dict[str, str],
    local_helpers: dict[str, tuple[list[str], ast.AST]],
) -> dict[str, list[str]]:
    local_vars: dict[str, list[str]] = {}
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                vals = _eval_string_expr(node.value, gql_symbols, local_vars, local_helpers)
                cleaned = [_clean_query(v) for v in vals if v.strip()]
                if cleaned:
                    existing = local_vars.setdefault(target.id, [])
                    for item in cleaned:
                        if item not in existing:
                            existing.append(item)
    return local_vars


def _is_graphql_document(text: str) -> bool:
    stripped = text.lstrip()
    return bool(re.match(r"^(query|mutation|subscription)\b", stripped))


def extract_mythic_api(
    mythic_dir: Path,
) -> tuple[list[GraphQLRequest], list[SubscriptionInfo], str]:
    """Extract all GraphQL HTTP requests and subscription metadata from mythic/."""
    gql_symbols = parse_graphql_queries_module(mythic_dir / "graphql_queries.py")
    scripting_version = parse_scripting_version(mythic_dir / "mythic_classes.py")

    mythic_py = mythic_dir / "mythic.py"
    source = mythic_py.read_text(encoding="utf-8")
    sections = _section_map(source)
    tree = ast.parse(source, filename=str(mythic_py))

    requests: list[GraphQLRequest] = []
    subscriptions: list[SubscriptionInfo] = []

    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name == "execute_custom_query":
            continue

        folder = _folder_for_line(sections, fn.lineno)
        docs = _clean_docs(ast.get_docstring(fn))
        local_helpers = _collect_local_helpers(fn)
        local_vars = _collect_local_string_vars(fn, gql_symbols, local_helpers)

        fn_queries: list[tuple[str, str]] = []  # (hint, query_text)
        has_subscription = False

        for node in ast.walk(fn):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr == "graphql_subscription":
                has_subscription = True
                continue
            if node.func.attr != "graphql_post":
                continue

            kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg}
            q_node = kw_map.get("query") or kw_map.get("gql_query")
            if q_node is None:
                continue

            hint = ""
            if isinstance(q_node, ast.Call) and q_node.args:
                arg0 = q_node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    hint = arg0.value
            elif isinstance(q_node, ast.Attribute):
                hint = q_node.attr
            elif isinstance(q_node, ast.Name):
                hint = q_node.id

            resolved = _eval_string_expr(q_node, gql_symbols, local_vars, local_helpers)
            for raw_q in resolved:
                q_clean = _clean_query(raw_q)
                if _is_graphql_document(q_clean):
                    if not any(existing_q == q_clean for _, existing_q in fn_queries):
                        fn_queries.append((hint, q_clean))

        if has_subscription and not fn_queries:
            subscriptions.append(
                SubscriptionInfo(folder=folder, function_name=fn.name, docs=docs)
            )
            continue

        for idx, (hint, q_text) in enumerate(fn_queries):
            op_name, variables = _extract_gql_meta(q_text)
            if len(fn_queries) == 1:
                req_name = fn.name
            else:
                suffix = ""
                if hint and hint not in ("query", "mutation", "gql_query"):
                    suffix = hint
                elif op_name:
                    suffix = op_name
                else:
                    suffix = str(idx + 1)
                req_name = f"{fn.name}__{suffix}"

            # Ensure unique request name within the same folder
            existing_names = {r.name for r in requests if r.folder == folder}
            if req_name in existing_names:
                n = 2
                while f"{req_name}_{n}" in existing_names:
                    n += 1
                req_name = f"{req_name}_{n}"

            requests.append(
                GraphQLRequest(
                    folder=folder,
                    name=req_name,
                    function_name=fn.name,
                    operation_name=op_name,
                    query=q_text,
                    variables=variables,
                    docs=docs,
                )
            )

    return requests, subscriptions, scripting_version


def validate_graphql_queries(requests: list[GraphQLRequest], strict: bool) -> int:
    """Validate GraphQL syntax with graphql-core if available."""
    try:
        from graphql import parse as gql_parse  # type: ignore[import-not-found]
    except ImportError:
        if strict:
            raise SystemExit(
                "error: --strict-graphql requested but graphql-core is not installed"
            )
        return 0

    errors: list[str] = []
    for req in requests:
        try:
            gql_parse(req.query)
        except Exception as exc:  # pragma: no cover - surfaced in CLI error
            errors.append(f"{req.folder}/{req.name}: {exc}")

    if errors:
        raise SystemExit(
            "GraphQL validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
        )
    return len(requests)


def _indent_block(text: str, spaces: int = 2) -> str:
    pad = " " * spaces
    return "\n".join(f"{pad}{line}" if line else "" for line in text.splitlines())


def _render_graphql_bru(req: GraphQLRequest, seq: int) -> str:
    vars_json = json.dumps(req.variables, indent=2)
    parts = [
        "meta {",
        f"  name: {req.name}",
        "  type: graphql",
        f"  seq: {seq}",
        "}",
        "",
        "post {",
        "  url: {{base_url}}/graphql/",
        "  body: graphql",
        "  auth: inherit",
        "}",
        "",
        "body:graphql {",
        _indent_block(req.query, 2),
        "}",
        "",
        "body:graphql:vars {",
        _indent_block(vars_json, 2),
        "}",
    ]
    if req.docs:
        parts.extend(["", "docs {", _indent_block(req.docs, 2), "}"])
    return "\n".join(parts) + "\n"


def _render_login_bru(scripting_version: str, seq: int) -> str:
    body = json.dumps(
        {
            "username": "{{username}}",
            "password": "{{password}}",
            "scripting_version": scripting_version,
        },
        indent=2,
    )
    return (
        f"meta {{\n"
        f"  name: login\n"
        f"  type: http\n"
        f"  seq: {seq}\n"
        f"}}\n\n"
        f"post {{\n"
        f"  url: {{{{base_url}}}}/auth\n"
        f"  body: json\n"
        f"  auth: none\n"
        f"}}\n\n"
        f"body:json {{\n"
        f"{_indent_block(body, 2)}\n"
        f"}}\n\n"
        f"script:post-response {{\n"
        f"  if (res.body && res.body.access_token) {{\n"
        f'    bru.setVar("access_token", res.body.access_token);\n'
        f"  }}\n"
        f"}}\n\n"
        f"docs {{\n"
        f"  Authenticate with Mythic username/password to obtain a JWT access_token.\n"
        f"  After logging in, run Auth/login__get_apitokens or Auth/login__create_apitoken\n"
        f"  to obtain a long-lived API token and store it in your environment's `apitoken` secret.\n"
        f"}}\n"
    )


def _render_register_file_bru(seq: int) -> str:
    return (
        f"meta {{\n"
        f"  name: register_file\n"
        f"  type: http\n"
        f"  seq: {seq}\n"
        f"}}\n\n"
        f"post {{\n"
        f"  url: {{{{base_url}}}}/api/v1.4/task_upload_file_webhook\n"
        f"  body: multipartForm\n"
        f"  auth: inherit\n"
        f"}}\n\n"
        f"body:multipart-form {{\n"
        f"  file: @file()\n"
        f"}}\n\n"
        f"docs {{\n"
        f"  Upload a file to Mythic and receive its agent_file_id UUID.\n"
        f"}}\n"
    )


def _render_download_file_bru(seq: int) -> str:
    return (
        f"meta {{\n"
        f"  name: download_file\n"
        f"  type: http\n"
        f"  seq: {seq}\n"
        f"}}\n\n"
        f"get {{\n"
        f"  url: {{{{base_url}}}}/direct/download/{{{{file_uuid}}}}\n"
        f"  body: none\n"
        f"  auth: inherit\n"
        f"}}\n\n"
        f"docs {{\n"
        f"  Download a file from Mythic by its agent_file_id UUID.\n"
        f"}}\n"
    )


def _render_collection_bru() -> str:
    return (
        "headers {\n"
        "  apitoken: {{apitoken}}\n"
        "}\n\n"
        "docs {\n"
        "  Mythic C2 API collection auto-generated from Mythic_Scripting.\n"
        "  Set `base_url` and `apitoken` in the Mythic environment before running requests.\n"
        "  To authenticate with username/password first, run `Auth/login` and switch\n"
        "  the request header to `Authorization: Bearer {{access_token}}`.\n"
        "}\n"
    )


def _render_environment_bru() -> str:
    return (
        "vars {\n"
        "  base_url: https://127.0.0.1:7443\n"
        "  username: mythic_admin\n"
        "  file_uuid: \n"
        "}\n"
        "vars:secret [\n"
        "  password,\n"
        "  apitoken\n"
        "]\n"
    )


def _render_bruno_json() -> str:
    return (
        json.dumps(
            {
                "version": "1",
                "name": "Mythic API",
                "type": "collection",
                "ignore": ["node_modules", ".git"],
            },
            indent=2,
        )
        + "\n"
    )


def _render_readme(
    requests: list[GraphQLRequest],
    subscriptions: list[SubscriptionInfo],
    scripting_version: str,
) -> str:
    lines = [
        "# Mythic API Bruno Collection",
        "",
        f"Auto-generated from `Mythic_Scripting` (scripting version `{scripting_version}`).",
        "",
        "## Quick Start",
        "",
        "1. Open this `bruno/` folder in [Bruno](https://www.usebruno.com/).",
        "2. Select the **Mythic** environment and set `base_url` plus your `apitoken` (or `username`/`password`).",
        "3. Note: Mythic typically uses a self-signed TLS cert on port `7443`—disable SSL certificate verification in Bruno settings if needed.",
        "4. If you don't have an API token yet, run `Auth/login` first, then `Auth/login__create_apitoken`.",
        "",
        "## Regenerating",
        "",
        "```bash",
        "python3 scripts/generate_bruno.py --out bruno",
        "```",
        "",
        f"Total HTTP/GraphQL requests: **{len(requests) + 3}**",
        "",
    ]
    if subscriptions:
        lines.extend(
            [
                "## WebSocket Subscriptions (Not Included as `.bru` Requests)",
                "",
                "Bruno's `.bru` GraphQL format is HTTP-only. The following streaming functions in `mythic/mythic.py` use WebSocket subscriptions (`wss://.../graphql/`):",
                "",
            ]
        )
        for sub in sorted(subscriptions, key=lambda s: (s.folder, s.function_name)):
            lines.append(f"- `{sub.folder}` / `{sub.function_name}`")
        lines.append("")
    return "\n".join(lines)


def write_bruno_collection(
    out_dir: Path,
    requests: list[GraphQLRequest],
    subscriptions: list[SubscriptionInfo],
    scripting_version: str,
    clean: bool = True,
) -> int:
    """Write the complete Bruno collection to out_dir. Returns total request count."""
    if clean and out_dir.exists():
        shutil.rmtree(out_dir)

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "bruno.json").write_text(_render_bruno_json(), encoding="utf-8")
    (out_dir / "collection.bru").write_text(_render_collection_bru(), encoding="utf-8")

    env_dir = out_dir / "environments"
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "Mythic.bru").write_text(_render_environment_bru(), encoding="utf-8")

    # Group GraphQL requests by folder in deterministic order
    by_folder: dict[str, list[GraphQLRequest]] = {}
    for req in requests:
        by_folder.setdefault(req.folder, []).append(req)

    # Ensure Auth and Files folders exist for REST endpoints
    by_folder.setdefault("Auth", [])
    by_folder.setdefault("Files", [])

    total_written = 0
    for folder in sorted(by_folder.keys()):
        folder_dir = out_dir / folder
        folder_dir.mkdir(parents=True, exist_ok=True)
        (folder_dir / "folder.bru").write_text(
            f"meta {{\n  name: {folder}\n}}\n", encoding="utf-8"
        )

        seq = 1
        if folder == "Auth":
            (folder_dir / "login.bru").write_text(
                _render_login_bru(scripting_version, seq), encoding="utf-8"
            )
            seq += 1
            total_written += 1

        if folder == "Files":
            (folder_dir / "register_file.bru").write_text(
                _render_register_file_bru(seq), encoding="utf-8"
            )
            seq += 1
            (folder_dir / "download_file.bru").write_text(
                _render_download_file_bru(seq), encoding="utf-8"
            )
            seq += 1
            total_written += 2

        for req in sorted(by_folder[folder], key=lambda r: r.name):
            filename = f"{req.name}.bru"
            (folder_dir / filename).write_text(
                _render_graphql_bru(req, seq), encoding="utf-8"
            )
            seq += 1
            total_written += 1

    (out_dir / "README.md").write_text(
        _render_readme(requests, subscriptions, scripting_version), encoding="utf-8"
    )
    return total_written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate a Bruno collection from Mythic_Scripting."
    )
    parser.add_argument(
        "--mythic-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "mythic",
        help="Path to the mythic/ package directory.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "bruno",
        help="Output directory for the Bruno collection.",
    )
    parser.add_argument(
        "--no-clean",
        action="store_true",
        help="Do not delete existing files in the output directory before writing.",
    )
    parser.add_argument(
        "--strict-graphql",
        action="store_true",
        help="Fail if graphql-core is not installed or if any query fails to parse.",
    )
    args = parser.parse_args(argv)

    requests, subscriptions, scripting_version = extract_mythic_api(args.mythic_dir)
    validated = validate_graphql_queries(requests, strict=args.strict_graphql)
    total = write_bruno_collection(
        out_dir=args.out,
        requests=requests,
        subscriptions=subscriptions,
        scripting_version=scripting_version,
        clean=not args.no_clean,
    )
    msg = (
        f"Generated {total} Bruno requests ({len(requests)} GraphQL + 3 REST) "
        f"in {args.out} ({len(subscriptions)} WebSocket subscriptions documented)"
    )
    if validated:
        msg += f"; validated {validated} GraphQL queries with graphql-core"
    print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
