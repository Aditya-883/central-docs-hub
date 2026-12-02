from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import quote

from .chunker import split_payload
from .compiler import GeminiMdxCompiler
from .config import (
    ALLOWED_PORTALS,
    CATEGORY_ORDER,
    CHUNK_TOKEN_BUDGET,
    DEFAULT_API_PORTAL,
    DEFAULT_FRONTEND_PORTAL,
    FatalLLMError,
    GENERIC_IMAGE_STEMS,
    IGNORED_DIR_NAMES,
    IMAGE_EXTENSIONS,
    MAX_ENDPOINTS_PER_MDX,
    MAX_LIFERAY_API_FILES,
    OCR_CONCURRENCY,
    PORTAL_DISPLAY_NAMES,
    PORTAL_SIDEBAR_POSITIONS,
    PROMPT_VERSION,
    REDACT_PERSON_NAMES,
    REDACT_SCREENSHOTS,
    REDACT_TERMS,
    TECHNICAL_CATEGORIES,
    logger,
)
from .preprocessor import (
    compact_repository_analysis_v2,
    compact_technical_json,
    extract_client_extensions_v2,
    extract_fragments_v2,
    extract_modules_analysis_v2,
    extract_structured_frontend_fields,
    load_and_check_json_file,
    slugify,
)
from .redactor import collect_pii_terms, redact_image
from .schemas import BackendApiBundle, FrontendPageItem, TechnicalDocItem
from .site_graph import (
    build_site_graph,
    build_site_graph_from_navigation,
    build_welcome_mdx,
    compute_relative_doc_link,
    load_or_build_portal_structure,
    normalize_route_path,
)

# Output folder mapping under docusaurus/docs/
PORTAL_OUTPUT_DIRS: dict[str, tuple[str, str, str]] = {
    # portal_key -> (root_dir_name, user_guide_subdir, user_guide_label)
    "client": ("client-documentation", "user-guide", "User Guide"),
    "asponte": ("client-documentation", "user-guide", "User Guide"),
    "public": ("govcon360-system-documentation", "user-guide", "User Guide"),
    "govcon360": ("govcon360-system-documentation", "user-guide", "User Guide"),
    "admin": ("admin-documentation", "admin-user-guide", "Admin User Guide"),
}

HTTP_METHOD_ORDER = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD")

TECHNICAL_CATEGORY_META: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "architecture": (
        "Architecture",
        "OSGi modules, client extensions, and system architecture overview.",
        (),
    ),
    "database": (
        "Database",
        "Liferay custom objects, schemas, datalake, and data layer.",
        ("datalake", "object", "batch", "upgrade", "data-headless", "grid", "export", "schema", "database", "db"),
    ),
    "authentication": (
        "Authentication",
        "Keycloak, SSO, login, session, and user management flows.",
        ("keycloak", "login", "sso", "auth", "oauth", "account-creation", "user-management", "user-invite", "turnstile", "security"),
    ),
    "integrations": (
        "Integrations",
        "SAM.gov, business development, billing/commerce, and external services.",
        ("sam", "business-development", "lead", "recompete", "procurement", "commerce", "billing", "notification", "james", "virtual-assistant", "marketing-accelerator", "teaming", "partner", "email"),
    ),
    "infrastructure": (
        "Infrastructure",
        "Docker, Groovy operational scripts, environment configs, and deployment.",
        ("config", "docker", "groovy", "deploy", "log-management", "analytics", "provisioning", "cookie-banner", "override", "layout-provider", "theme", "site-initializer"),
    ),
}


def atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=str(target_path.parent),
        delete=False, prefix=".tmp_", suffix=".tmp",
    ) as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, target_path)


def write_docusaurus_category_json(
    folder_path: Path,
    label: str,
    position: int,
    description: str,
    *,
    use_index_doc: bool = False,
) -> None:
    """Write _category_.json. When `use_index_doc=True`, omit generated-index so Docusaurus binds index.mdx."""
    payload: dict[str, Any] = {"label": label, "position": position}
    if not use_index_doc:
        payload["link"] = {"type": "generated-index", "title": label, "description": description}
    atomic_write_text(folder_path / "_category_.json", json.dumps(payload, indent=2) + "\n")


def compute_sha256(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _natural_sort_key(path: Path) -> list[Any]:
    parts = re.split(r"(\d+)", str(path).lower())
    return [int(p) if p.isdigit() else p for p in parts]


def _is_ignored_json(path: Path) -> bool:
    name = path.name.lower()
    if name.startswith(".") or name in ("_category_.json", "crawl-summary.json") or name.endswith("manifest.json"):
        return True
    return any(part.lower() in IGNORED_DIR_NAMES or part.lower() == "navigation" for part in path.parts[:-1])


def find_json_files(input_dir: Path) -> list[Path]:
    if not input_dir.is_dir():
        raise FileNotFoundError(f"Directory not found: {input_dir}")
    files = sorted(
        (p for p in input_dir.rglob("*.json") if p.is_file() and not _is_ignored_json(p)),
        key=_natural_sort_key,
    )
    if not files:
        raise FileNotFoundError(f"No *.json files found in {input_dir}")
    return files


def _safe_endpoint_slug(method: str, path: str, seen: set[str], max_len: int = 56) -> str:
    """Create a unique, Windows-path-safe slug for a single REST endpoint."""
    raw = slugify(f"{method.lower()}-{path}")
    if len(raw) > max_len:
        short_hash = hashlib.sha1(f"{method}:{path}".encode("utf-8")).hexdigest()[:6]
        raw = f"{raw[:max_len - 7].rstrip('-')}-{short_hash}"
    cand = raw
    n = 2
    while cand in seen:
        cand = f"{raw}-{n}"
        n += 1
    seen.add(cand)
    return cand


def _mdx_cell(text: str) -> str:
    """Escape pipes, braces, and angle brackets for Markdown table cells in MDX v3."""
    s = " ".join(str(text or "").split())
    s = s.replace("|", "\\|").replace("{", "\\{").replace("}", "\\}").replace("<", "&lt;").replace(">", "&gt;")
    return s


def _build_api_source_index_mdx(
    api_source_label: str,
    service_name: str,
    base_path: str,
    total_groups_in_spec: int,
    total_endpoints_in_spec: int,
    spec_method_counts: Counter[str],
    generated_groups: list[dict[str, Any]],
) -> str:
    """Deterministic (0 LLM calls) landing page for Liferay API or Spring Boot API."""
    method_summary = ", ".join(
        f"`{m}`: {spec_method_counts[m]}" for m in HTTP_METHOD_ORDER if spec_method_counts.get(m)
    ) or "—"
    lines = [
        "---",
        f'title: "{api_source_label}"',
        f'sidebar_label: "{api_source_label}"',
        f'description: "Overview and directory of {api_source_label} modules and endpoints."',
        "---",
        "",
        f"This section documents the **{api_source_label}** (`{service_name}`), organized by API module and HTTP method (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`).",
        "",
        "## Summary",
        "",
        "| Property | Value |",
        "| :--- | :--- |",
        f"| Service | {_mdx_cell(service_name)} |",
        f"| Base Path | `{base_path}` |",
        f"| Total API Modules in Specification | {total_groups_in_spec:,} |",
        f"| Documented API Modules | {len(generated_groups):,} |",
        f"| Total Endpoints in Specification | {total_endpoints_in_spec:,} |",
        f"| Endpoints by HTTP Method | {method_summary} |",
        "",
        "## API Modules",
        "",
        "| API Module | Endpoints Documented | HTTP Methods | Overview |",
        "| :--- | ---: | :--- | :--- |",
    ]
    for grp in generated_groups:
        m_counts = ", ".join(
            f"`{m}` ({grp['methods'][m]})" for m in HTTP_METHOD_ORDER if grp["methods"].get(m)
        )
        lines.append(
            f"| {_mdx_cell(grp['tag'])} | {grp['documented_endpoints']} / {grp['total_endpoints']} | {m_counts or '—'} | "
            f"[{_mdx_cell(grp['tag'])} Overview](./{grp['slug']}/{grp['overview_slug']}.mdx) |"
        )
    lines.append("")
    return "\n".join(lines)


def _build_method_overview_mdx(
    api_tag: str,
    api_slug: str,
    overview_slug: str,
    method: str,
    total_method_endpoints: int,
    endpoint_entries: list[dict[str, str]],
) -> str:
    """Deterministic (0 LLM calls) overview page inside endpoints/<method>/<method>-overview.mdx."""
    method_upper = method.upper()
    method_lower = method.lower()
    lines = [
        "---",
        f'id: "{method_lower}-overview"',
        f'title: "{api_tag} — {method_upper} Endpoints"',
        f'sidebar_label: "{method_upper} Overview"',
        "sidebar_position: 1",
        f'description: "Index of {method_upper} endpoints for {api_tag}."',
        "---",
        "",
        f"Back to [{_mdx_cell(api_tag)} Overview](../../{overview_slug}.mdx).",
        "",
        f"- **HTTP Method:** `{method_upper}`",
        f"- **Total `{method_upper}` Endpoints in `{api_tag}`:** {total_method_endpoints}",
        f"- **Documented Below:** {len(endpoint_entries)}",
        "",
        f"## `{method_upper}` Endpoints",
        "",
        "| Endpoint Path | Summary | Documentation |",
        "| :--- | :--- | :--- |",
    ]
    for ep in endpoint_entries:
        safe_path = ep["path"].replace("|", "\\|")
        path_code = f"`{safe_path}`"
        summary = _mdx_cell(ep["summary"][:140] or "Endpoint reference")
        lines.append(f"| {path_code} | {summary} | [View docs](./{ep['slug']}.mdx) |")
    lines.append("")
    return "\n".join(lines)


def _merge_compacted_technical_parts(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge already-compacted (~15-55 KB) technical summaries without holding multiple raw JSONs in RAM."""
    merged_summary: dict[str, Any] = {}
    merged_files_by_lang: dict[str, int] = {}
    merged_modules: dict[str, int] = {}
    merged_extensions: dict[str, dict[str, Any]] = {}
    merged_java_classes: dict[tuple[str, str], dict[str, Any]] = {}
    merged_raw: dict[str, Any] = {}

    for part in parts:
        summary = part.get("summary") or {}
        if summary.get("totalFiles"):
            merged_summary["totalFiles"] = max(merged_summary.get("totalFiles", 0), int(summary["totalFiles"]))
        for lang, cnt in (summary.get("filesByLanguage") or {}).items():
            merged_files_by_lang[lang] = max(merged_files_by_lang.get(lang, 0), int(cnt))
        for mod, cnt in (summary.get("modulesDiscovered") or {}).items():
            merged_modules[mod] = max(merged_modules.get(mod, 0), int(cnt))

        js = summary.get("javaSummary")
        if isinstance(js, dict):
            prev_js = merged_summary.get("javaSummary")
            if not isinstance(prev_js, dict) or (js.get("modules") and not prev_js.get("modules")):
                merged_summary["javaSummary"] = js

        for ext in part.get("client_extensions") or []:
            if isinstance(ext, dict) and ext.get("extensionName"):
                merged_extensions[ext["extensionName"]] = ext

        for cls in part.get("java_classes") or []:
            if isinstance(cls, dict) and cls.get("className"):
                key = (cls.get("module", ""), cls["className"])
                merged_java_classes[key] = cls

        for rk, rv in (part.get("raw_content") or {}).items():
            if not rv:
                continue
            if rk not in merged_raw:
                merged_raw[rk] = rv
            elif isinstance(rv, list) and isinstance(merged_raw[rk], list):
                merged_raw[rk] = merged_raw[rk] + rv
            elif isinstance(rv, dict) and isinstance(merged_raw[rk], dict):
                merged_raw[rk] = {**merged_raw[rk], **rv}

    if merged_files_by_lang:
        merged_summary["filesByLanguage"] = merged_files_by_lang
    if merged_modules:
        merged_summary["modulesDiscovered"] = merged_modules

    return {
        "summary": merged_summary,
        "client_extensions": list(merged_extensions.values()),
        "java_classes": list(merged_java_classes.values()),
        "raw_content": merged_raw,
    }


def _matches_keywords(text: str, keywords: tuple[str, ...]) -> bool:
    low = (text or "").lower()
    return any(kw in low for kw in keywords)


def _slice_technical_for_category(merged: dict[str, Any], cat: str) -> dict[str, Any] | None:
    """Build a focused TechnicalDocItem payload for one output category from the merged compact summary."""
    label, _, keywords = TECHNICAL_CATEGORY_META.get(cat, (cat.title(), f"{cat.title()} documentation.", ()))
    summary = merged.get("summary") or {}
    all_exts = merged.get("client_extensions") or []
    all_classes = merged.get("java_classes") or []
    raw_content = merged.get("raw_content") or {}

    if cat == "architecture":
        return {
            "category": cat,
            "title": f"{label} Overview",
            "summary": summary,
            "client_extensions": all_exts,
            "java_classes": all_classes,
            "raw_content": {
                k: v for k, v in raw_content.items()
                if k in ("pythonServices",)
            },
        }

    java_summary = summary.get("javaSummary") or {}
    filtered_modules = {
        m: stats for m, stats in (java_summary.get("modules") or {}).items()
        if _matches_keywords(m, keywords)
    }
    filtered_classes = [
        c for c in all_classes
        if _matches_keywords(f"{c.get('module', '')} {c.get('packageName', '')} {c.get('className', '')}", keywords)
    ]
    filtered_exts = [
        e for e in all_exts
        if _matches_keywords(e.get("extensionName", ""), keywords)
    ]

    cat_raw: dict[str, Any] = {}
    if cat == "infrastructure":
        if raw_content.get("configurations"):
            cat_raw["configurations"] = raw_content["configurations"]
        if raw_content.get("environmentVariables"):
            cat_raw["environmentVariables"] = raw_content["environmentVariables"]
    elif cat == "authentication":
        if raw_content.get("configurations"):
            auth_cfgs = [c for c in raw_content["configurations"] if _matches_keywords(str(c), keywords)]
            if auth_cfgs:
                cat_raw["configurations"] = auth_cfgs
        if raw_content.get("environmentVariables"):
            auth_envs = {k: v for k, v in raw_content["environmentVariables"].items() if _matches_keywords(k, keywords)}
            if auth_envs:
                cat_raw["environmentVariables"] = auth_envs
    elif cat == "integrations":
        if raw_content.get("pythonServices"):
            cat_raw["pythonServices"] = raw_content["pythonServices"]
    elif cat == "database":
        if raw_content.get("configurations"):
            db_cfgs = [c for c in raw_content["configurations"] if _matches_keywords(str(c), ("jdbc", "db", "sql", "mongo", "redis", "elastic", "data"))]
            if db_cfgs:
                cat_raw["configurations"] = db_cfgs

    if not (filtered_modules or filtered_classes or filtered_exts or cat_raw):
        return None

    cat_summary: dict[str, Any] = {
        "matchedJavaModules": filtered_modules,
        "matchedClientExtensionCount": len(filtered_exts),
    }

    return {
        "category": cat,
        "title": f"{label} Overview",
        "summary": cat_summary,
        "client_extensions": filtered_exts,
        "java_classes": filtered_classes,
        "raw_content": cat_raw,
    }


def _build_api_overview_payload(
    bundle: BackendApiBundle,
    tag: str,
    endpoints: list[Any],
    available_methods: list[str],
) -> dict[str, Any]:
    """Build a compact overview-only payload (Architecture, Configuration, Data) for an API module."""
    method_counts = Counter(ep.method for ep in endpoints)
    schemas: list[str] = []
    sample_paths: list[str] = []
    auth_values = set()
    for ep in endpoints:
        auth_values.add(bool(ep.auth_required))
        if ep.path and len(sample_paths) < 10 and ep.path not in sample_paths:
            sample_paths.append(ep.path)
        for s in (ep.request_body_schema, ep.response_schema):
            if isinstance(s, str) and s.strip() and s not in schemas and len(schemas) < 25:
                schemas.append(s.strip())

    method_links = [
        f"[{m} Overview](./endpoints/{m.lower()}/{m.lower()}-overview.mdx)"
        for m in available_methods
    ]

    return {
        "api_group": tag,
        "service_name": bundle.service_name,
        "version": bundle.version,
        "base_path": bundle.base_path,
        "deployed_as": bundle.deployed_as,
        "structure": bundle.structure,
        "total_endpoints": len(endpoints),
        "methods_breakdown": dict(method_counts.most_common()),
        "method_links": method_links,
        "auth_required": True in auth_values,
        "schemas_referenced": schemas,
        "sample_paths": sample_paths,
    }


class ScreenshotPublisher:
    """Finds a page's screenshot. Copying/blurring it is done later, inside the page's own job."""

    def __init__(self, static_root: Path, portal: str, search_roots: list[Path]) -> None:
        self.static_root = static_root
        self.portal = portal
        self.search_roots = [r for r in search_roots if r]

    def resolve(self, ref: str | None, source_dir: Path | None = None) -> tuple[str | None, Path | None, Path | None]:
        """Return (web_path, source_file, destination_file) without copying anything."""
        candidates: list[Path] = []
        if ref:
            name = PureWindowsPath(ref).name
            candidates.append(Path(ref))
            for root in self.search_roots:
                candidates += [root / ref, root / "screenshots" / name, root / name]
        if source_dir and source_dir.is_dir():
            candidates += sorted(
                (p for p in source_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS),
                key=_natural_sort_key,
            )
        for cand in candidates:
            try:
                if cand.is_file():
                    raw_name = cand.name
                    if cand.stem.lower() in GENERIC_IMAGE_STEMS and cand.parent.name:
                        raw_name = f"{slugify(cand.parent.name)}-{raw_name}"
                    dest = self.static_root / "img" / self.portal / raw_name
                    return f"/img/{self.portal}/{quote(raw_name)}", cand, dest
            except OSError:
                continue
        return None, None, None


@dataclass
class ImageSpec:
    src: Path
    dest: Path
    terms: list[str]

    def signature(self) -> str:
        """What the published image depends on: the source bytes and the blur settings."""
        h = hashlib.sha256(self.src.read_bytes())
        h.update(("|".join(self.terms) if REDACT_SCREENSHOTS else "no-redaction").encode("utf-8"))
        return h.hexdigest()


def _materialize_image(spec: ImageSpec) -> None:
    """Save the screenshot to static/img (blurred). If blurring fails nothing unblurred is left behind."""
    try:
        if REDACT_SCREENSHOTS:
            redact_image(spec.src, spec.dest, spec.terms)
        else:
            spec.dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(spec.src, spec.dest)
    except Exception:
        spec.dest.unlink(missing_ok=True)
        raise


@dataclass
class DocJob:
    """One MDX file to generate (a whole page, or one part of a split page)."""
    label: str
    key: str
    target: Path
    payload: dict[str, Any]
    compile_args: dict[str, Any]
    digest: str
    part: tuple[int, int] | None = None
    image: ImageSpec | None = None


@dataclass
class DocGroup:
    """All parts of one source document (used to clean up parts that no longer exist)."""
    base_key: str
    target_dir: Path
    slug: str
    total: int
    keys: list[str] = field(default_factory=list)



def _build_technical_summary_mdx(
    repo_raw: dict[str, Any],
    section_links: list[tuple[str, str, str]],
) -> str:
    """Deterministic 0-LLM Technical Documentation Summary MDX with exact repository metrics."""
    repo_info = repo_raw.get("repositoryInfo") or {}
    fd = repo_raw.get("fileDiscovery") or {}
    counts = fd.get("fileCountsByType") or {}
    total_files = fd.get("totalFiles", sum(int(v) for v in counts.values() if isinstance(v, (int, float))))
    refs = repo_raw.get("detailedAnalysisReferences") or []

    ref_by_name = {r.get("groupName"): r for r in refs if isinstance(r, dict)}
    mod_sum = (ref_by_name.get("modules") or {}).get("analysisSummary") or {}
    cx_sum = (ref_by_name.get("client-extensions") or {}).get("analysisSummary") or {}
    frag_sum = (ref_by_name.get("fragments") or {}).get("analysisSummary") or {}

    lines = [
        "---",
        'title: "Technical Documentation Summary"',
        'sidebar_label: "Summary"',
        "sidebar_position: 1",
        'description: "Repository-wide technical inventory, architecture metrics, and drill-down index for GovCon360."',
        "---",
        "",
        ":::warning[INTERNAL]",
        "This documentation is for engineering and operations. It documents internal services, modules, client extensions, fragments, and configurations without exposing credentials.",
        ":::",
        "",
        "## Repository Inventory Summary",
        "",
        f"Workspace **`{repo_info.get('repositoryName', 'nl-govcon-ws')}`** (Liferay Workspace: `{repo_info.get('liferayWorkspace', True)}`) contains **{total_files:,}** total files across backend OSGi modules, client extensions, Liferay fragments, shared workspace packages, and environment configurations.",
        "",
        "| Component / Metric | Count | Source Folder(s) | Analysis Source |",
        "| :--- | ---: | :--- | :--- |",
        f"| **Total Repository Files** | {total_files:,} | `./` | `repository-analysis.json` |",
        f"| **Java Classes (OSGi Modules)** | {mod_sum.get('javaClasses', counts.get('JAVA', 0)):,} | `modules/` | `modules-analysis.json` |",
        f"| **Java Classes (Tools)** | {(repo_raw.get('javaAnalysis') or {}).get('totalClasses', 0):,} | `tools/` | `repository-analysis.json` |",
        f"| **Liferay Client Extensions** | {cx_sum.get('clientExtensions', 0):,} | `client-extensions/` | `client-extensions-analysis.json` |",
        f"| **Frontend Modules (Client Extensions + Modules)** | {cx_sum.get('frontendModules', 0) + mod_sum.get('frontendModules', 0):,} | `client-extensions/`, `modules/` | `client-extensions-analysis.json`, `modules-analysis.json` |",
        f"| **Liferay Fragments (JS Analyzed)** | {frag_sum.get('frontendFiles', 0):,} | `fragments/` | `fragments-analysis.json` |",
        f"| **Gradle Build Files** | {counts.get('GRADLE', 0):,} | Workspace & Modules | All analysis files |",
        f"| **OSGi BND Descriptors** | {counts.get('BND', 0):,} | `modules/` | `modules-analysis.json` |",
        f"| **Module & Root Config Files** | {mod_sum.get('configurationFiles', 0) + len(repo_raw.get('configurationFiles') or []):,} | `modules/`, `configs/` | `modules-analysis.json`, `repository-analysis.json` |",
        "",
        "## File Classification by Type",
        "",
        "| File Type | Total Files |",
        "| :--- | ---: |",
    ]
    for ftype, cnt in sorted(counts.items(), key=lambda kv: (-int(kv[1]), str(kv[0]))):
        lines.append(f"| `{ftype}` | {int(cnt):,} |")

    lines += [
        "",
        "## Technical Documentation Sections",
        "",
        "| Section | Coverage | Link |",
        "| :--- | :--- | :--- |",
    ]
    for title, desc, rel_link in section_links:
        lines.append(f"| **{title}** | {desc} | [Open {title}]({rel_link}) |")

    lines.append("")
    return "\n".join(lines)




_V2_SUBSYSTEM_SPECS: list[tuple[str, str, str, tuple[str, ...]]] = [
    (
        "database",
        "Database Overview",
        "Data models, Liferay Objects, datalake services, persistence, and search/indexing configurations.",
        ("datalake", "database", "db", "sql", "schema", "object", "entity", "persistence", "query", "elastic", "search", "index", "storage", "table"),
    ),
    (
        "authentication",
        "Authentication Overview",
        "Keycloak OIDC/SSO, login filters, role sync listener, OAuth2 client extensions, and security configurations.",
        ("keycloak", "login", "auth", "oauth", "sso", "saml", "jwt", "token", "security", "permission", "role", "captcha", "password", "user-management"),
    ),
    (
        "integrations",
        "Integrations Overview",
        "External APIs, SAM.gov enrichment, headless REST services, commerce/billing cron, email/James, and notifications.",
        ("enrichment", "sam", "integration", "webhook", "headless", "rest", "api", "commerce", "billing", "invoice", "notification", "james", "email", "mail", "aws", "s3", "assistant"),
    ),
    (
        "infrastructure",
        "Infrastructure Overview",
        "Liferay Workspace Gradle/BND build, environment configs (DEV/UAT/PROD), Docker, OSGi overrides, logging, and provisioning.",
        ("config", "docker", "gradle", "bnd", "log-management", "override", "blacklist", "provisioning", "analytics", "deploy", "env", "elasticsearch", "theme"),
    ),
]


def _build_v2_subsystem_slice(
    cat: str,
    title: str,
    keywords: tuple[str, ...],
    repo_compact: dict[str, Any],
    mod_overview: dict[str, Any] | None,
    cx_overview: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build a focused cross-cutting subsystem payload from the 4-file v2 suite."""
    def _matches(obj: Any) -> bool:
        blob = str(obj).lower()
        return any(kw in blob for kw in keywords)

    matched_mods = [m for m in ((mod_overview or {}).get("modules") or []) if _matches(m)][:25]
    matched_cxs = [c for c in ((cx_overview or {}).get("clientExtensions") or []) if _matches(c)][:25]
    matched_cfgs = [c for c in (repo_compact.get("configurationFiles") or []) if _matches(c)][:25]
    matched_tools = [t for t in (repo_compact.get("toolsJavaClasses") or []) if _matches(t)]
    matched_pkgs = [p for p in (repo_compact.get("sharedPackages") or []) if _matches(p)]

    payload: dict[str, Any] = {
        "title": title,
        "category": cat,
        "repositoryName": (repo_compact.get("repositoryInfo") or {}).get("repositoryName", "nl-govcon-ws"),
    }
    if matched_mods:
        payload["matchedOsgiModules"] = matched_mods
    if matched_cxs:
        payload["matchedClientExtensions"] = matched_cxs
    if matched_cfgs:
        payload["configurationFiles"] = matched_cfgs
    if matched_tools:
        payload["toolsJavaClasses"] = matched_tools
    if matched_pkgs:
        payload["sharedPackages"] = matched_pkgs
    if cat == "infrastructure" and repo_compact.get("gradleAnalysis"):
        payload["gradleAnalysis"] = repo_compact["gradleAnalysis"]
    return payload


def _build_modules_index_mdx(mod_overview: dict[str, Any]) -> str:
    """Deterministic 0-LLM Liferay OSGi Modules clickable directory (API-style)."""
    modules = mod_overview.get("modules") or []
    counts = mod_overview.get("fileCountsByType") or {}
    lines = [
        "---",
        'title: "Liferay OSGi Modules"',
        'sidebar_label: "Liferay OSGi Modules"',
        "sidebar_position: 1",
        'description: "Directory of all Liferay OSGi backend modules with class counts, configs, and clickable links."',
        "---",
        "",
        "This section documents all **Liferay OSGi Modules** in `modules/`, organized by real OSGi module root with Java class references, `@Reference` DI, method inputs/outputs, and Gradle/BND configurations.",
        "",
        "## Summary",
        "",
        "| Property | Value |",
        "| :--- | :--- |",
        "| Source Analysis File | `modules-analysis.json` |",
        f"| Total OSGi Modules | {mod_overview.get('totalModules', len(modules))} |",
        f"| Total Java Classes | {mod_overview.get('totalJavaClasses', 0):,} |",
        f"| Gradle / BND / Config Files | `GRADLE`: {counts.get('GRADLE', 0)}, `BND`: {counts.get('BND', 0)}, `CONFIGS`: {mod_overview.get('configFileCount', 0)} |",
        "",
        "## OSGi Modules",
        "",
        "| OSGi Module | Domain | Classes (Custom / @Generated) | Configs / BND | Overview |",
        "| :--- | :--- | ---: | :--- | :--- |",
    ]
    for m in modules:
        cfgs = ", ".join(f"`{c}`" for c in (m.get("configFiles") or [])[:4]) or "—"
        lines.append(
            f"| `{m['name']}` | `{m['domain']}` | {m['customClasses']} / {m['generatedClasses']} | {cfgs} | [{m['name']} Overview](./{m['slug']}.mdx) |"
        )
    lines.append("")
    return "\n".join(lines)


def _build_client_extensions_index_mdx(cx_overview: dict[str, Any]) -> str:
    """Deterministic 0-LLM Client Extensions clickable directory (API-style)."""
    exts = cx_overview.get("clientExtensions") or []
    lines = [
        "---",
        'title: "Client Extensions"',
        'sidebar_label: "Client Extensions"',
        "sidebar_position: 1",
        'description: "Directory of all Liferay Client Extensions with YAML types, frontend counts, and clickable links."',
        "---",
        "",
        "This section documents all **Liferay Client Extensions** in `client-extensions/`, with clickable links to each extension's `client-extension.yaml` config, React component architecture, hooks, and API integrations.",
        "",
        "## Summary",
        "",
        "| Property | Value |",
        "| :--- | :--- |",
        "| Source Analysis File | `client-extensions-analysis.json` |",
        f"| Total Client Extensions | {cx_overview.get('totalClientExtensions', len(exts))} |",
        f"| Frontend Modules Analyzed | {cx_overview.get('frontendModuleCount', 0)} |",
        "",
        "## Client Extensions",
        "",
        "| Client Extension | Domain | YAML Type(s) | Frontend Files / APIs | Overview |",
        "| :--- | :--- | :--- | ---: | :--- |",
    ]
    for e in exts:
        types = ", ".join(f"`{t}`" for t in (e.get("types") or [])) or "—"
        lines.append(
            f"| `{e['name']}` | `{e['domain']}` | {types} | {e['frontendFileCount']} files / {e['apiEndpointCount']} APIs | [{e['name']} Overview](./{e['slug']}.mdx) |"
        )
    lines.append("")
    return "\n".join(lines)


def _build_fragments_index_mdx(frag_overview: dict[str, Any]) -> str:
    """Deterministic 0-LLM Liferay Fragments clickable directory (API-style)."""
    cols = frag_overview.get("collections") or []
    lines = [
        "---",
        'title: "Liferay Fragments"',
        'sidebar_label: "Liferay Fragments"',
        "sidebar_position: 1",
        'description: "Directory of all Liferay Fragment Collections with JS file counts, API integrations, and clickable links."',
        "---",
        "",
        "This section documents all **Liferay Fragment Collections** in `fragments/`, with clickable links to each collection's JavaScript workflows and backend API integrations.",
        "",
        "## Summary",
        "",
        "| Property | Value |",
        "| :--- | :--- |",
        "| Source Analysis File | `fragments-analysis.json` |",
        f"| Total Fragment Collections | {frag_overview.get('totalFragmentCollections', len(cols))} |",
        f"| Total Analyzed JS Files | {frag_overview.get('totalAnalyzedFiles', 0)} |",
        "",
        "## Fragment Collections",
        "",
        "| Fragment Collection | Analyzed JS Files | API-Calling Fragments | Overview |",
        "| :--- | ---: | ---: | :--- |",
    ]
    for c in cols:
        lines.append(
            f"| `{c['collection']}` | {c['analyzedJsFiles']} | {c['apiCallingFiles']} | [{c['collection']} Overview](./{c['slug']}.mdx) |"
        )
    lines.append("")
    return "\n".join(lines)


class DocumentationPipeline:
    def __init__(
        self,
        docs_root: Path,
        static_root: Path,
        manifest_path: Path,
        compiler: GeminiMdxCompiler,
        force_rebuild: bool = False,
        with_frontmatter: bool = True,
        limit: int = 0,
        only_missing: bool = False,
    ) -> None:
        self.docs_root = docs_root
        self.static_root = static_root
        self.manifest_path = manifest_path
        self.compiler = compiler
        self.force_rebuild = force_rebuild
        self.with_frontmatter = with_frontmatter
        self.limit = limit
        self.only_missing = only_missing
        self.manifest: dict[str, str] = self._load_manifest()
        self.generated_files: list[str] = []
        self.skipped_files: list[str] = []
        self.failures: list[str] = []
        self.failure_details: list[dict[str, str]] = []
        self.failed_keys: set[str] = set()
        self._jobs: list[DocJob] = []
        self._groups: list[DocGroup] = []
        self._fatal: FatalLLMError | None = None
        self._ocr_sem = asyncio.Semaphore(OCR_CONCURRENCY)
        self._liferay_api_planned = 0

    # ------------------------------------------------------------------ manifest
    def _load_manifest(self) -> dict[str, str]:
        if self.manifest_path.exists():
            try:
                return json.loads(self.manifest_path.read_text(encoding="utf-8-sig"))
            except Exception:
                pass
        return {}

    def save_manifest(self) -> None:
        atomic_write_text(self.manifest_path, json.dumps(self.manifest, indent=2, sort_keys=True) + "\n")

    def _limit_reached(self) -> bool:
        return bool(self.limit) and len(self._jobs) >= self.limit

    def _record_failure(self, label: str, exc: BaseException, key: str | None = None) -> None:
        self.failures.append(f"{label}: {exc}")
        self.failure_details.append({"file": label, "reason": str(exc)[:500]})
        if key:
            self.failed_keys.add(key)
        logger.error("FAILED %s: %s", label, str(exc)[:300])

    def _portal_dirs(self, portal: str) -> tuple[Path, Path, str]:
        """Return (portal_root_dir, user_guide_dir, user_guide_label) matching the target docs layout."""
        root_name, guide_sub, guide_label = PORTAL_OUTPUT_DIRS.get(
            portal, (f"{portal}-documentation", "user-guide", "User Guide")
        )
        root_dir = self.docs_root / root_name
        return root_dir, root_dir / guide_sub, guide_label

    def _ensure_admin_developer_docs_dir(self) -> Path:
        """Ensure admin-documentation/ and admin-documentation/developer-docs/ exist."""
        admin_docs_dir, _, _ = self._portal_dirs("admin")
        write_docusaurus_category_json(
            admin_docs_dir,
            PORTAL_DISPLAY_NAMES["admin"],
            PORTAL_SIDEBAR_POSITIONS["admin"],
            "Admin portal guides and internal developer documentation.",
        )
        dev_docs_dir = admin_docs_dir / "developer-docs"
        write_docusaurus_category_json(
            dev_docs_dir,
            "Developer Documentation",
            2,
            "Internal system architecture, APIs, and technical documentation.",
        )
        return dev_docs_dir

    # ------------------------------------------------------------------ planning (ordered, no LLM calls)
    def _queue_single_job(
        self,
        *,
        key: str,
        target: Path,
        doc_id: str,
        title: str,
        position: int,
        payload: dict[str, Any],
        doc_kind: str,
        label: str,
        section_mode: str = "full",
        part: tuple[int, int] | None = None,
        image: ImageSpec | None = None,
    ) -> None:
        image_sig = image.signature() if image else ""
        digest = compute_sha256({
            "payload": payload,
            "part": list(part) if part else [1, 1],
            "section_mode": section_mode,
            "image": image_sig if image else "",
            "mode": self.compiler.mode_label,
            "prompt": PROMPT_VERSION,
            "frontmatter": self.with_frontmatter,
        })
        if self.only_missing and not self.force_rebuild and target.exists():
            self.manifest[key] = digest
            self.skipped_files.append(str(target))
            return
        up_to_date = (
            not self.force_rebuild
            and self.manifest.get(key) == digest
            and target.exists()
            and (image is None or image.dest.exists())
        )
        if up_to_date:
            self.skipped_files.append(str(target))
            return
        if self._limit_reached():
            return
        self._jobs.append(DocJob(
            label=label,
            key=key,
            target=target,
            payload=payload,
            compile_args={
                "doc_kind": doc_kind,
                "doc_id": doc_id,
                "title": title,
                "position": position,
                "section_mode": section_mode,
            },
            digest=digest,
            part=part,
            image=image,
        ))

    def _plan_document(
        self,
        *,
        key: str,
        target_dir: Path,
        slug: str,
        title: str,
        position: int,
        payload: dict[str, Any],
        doc_kind: str,
        label: str,
        image: ImageSpec | None = None,
        max_list_items: dict[str, int] | None = None,
        max_parts: int | None = None,
        section_mode: str = "full",
        token_budget: int | None = None,
    ) -> int:
        """Split the payload if it is too big for the model, and queue one job per part."""
        chunks = split_payload(payload, token_budget or CHUNK_TOKEN_BUDGET, max_list_items=max_list_items)
        if max_parts is not None and max_parts >= 0 and len(chunks) > max_parts:
            chunks = chunks[:max_parts]
        total = len(chunks)
        if total == 0:
            return 0
        group = DocGroup(base_key=key, target_dir=target_dir, slug=slug, total=total)
        self._groups.append(group)

        for i, chunk in enumerate(chunks, start=1):
            part_slug = slug if i == 1 else f"{slug}-part-{i}"
            part_key = key if i == 1 else f"{key}::part-{i}"
            part_label = label if total == 1 else f"{label} [part {i}/{total}]"
            part_title = title if total == 1 else f"{title} (Part {i} of {total})"
            target = target_dir / f"{part_slug}.mdx"
            part_image = image if i == 1 else None
            group.keys.append(part_key)
            self._queue_single_job(
                key=part_key,
                target=target,
                doc_id=part_slug,
                title=part_title,
                position=position + i - 1,
                payload=chunk,
                doc_kind=doc_kind,
                label=part_label,
                section_mode=section_mode,
                part=(i, total) if total > 1 else None,
                image=part_image,
            )
        return total

    # ------------------------------------------------------------------ running (concurrent)
    async def _run_job(self, job: DocJob) -> None:
        try:
            if job.image:
                async with self._ocr_sem:
                    await asyncio.to_thread(_materialize_image, job.image)
            mdx = await self.compiler.compile_to_validated_mdx(
                payload=job.payload,
                with_frontmatter=self.with_frontmatter,
                image_path=job.image.dest if job.image else None,
                part=job.part,
                **job.compile_args,
            )
            atomic_write_text(job.target, mdx)
            self.manifest[job.key] = job.digest        # recorded ONLY after a successful write
            self.save_manifest()
            self.generated_files.append(str(job.target))
            logger.info("Generated: %s", job.target)
        except (FatalLLMError, asyncio.CancelledError):
            raise
        except Exception as exc:
            self._record_failure(job.label, exc, job.key)

    async def run_jobs(self) -> None:
        jobs, self._jobs = self._jobs, []
        if not jobs:
            return
        logger.info("Generating %d file(s) with up to %d Gemini call(s) at a time.", len(jobs), self.compiler.concurrency)
        tasks: list[asyncio.Task[None]] = []

        async def guarded(job: DocJob) -> None:
            try:
                await self._run_job(job)
            except FatalLLMError as exc:
                self._fatal = self._fatal or exc
                for t in tasks:
                    if t is not asyncio.current_task():
                        t.cancel()

        tasks.extend(asyncio.create_task(guarded(j)) for j in jobs)
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._fatal:
            self.save_manifest()
            raise self._fatal

    # ------------------------------------------------------------------ after the run
    def _cleanup_stale_parts(self) -> None:
        """Delete `<slug>-part-N.mdx` files left over from an earlier, longer split of the same document."""
        for g in self._groups:
            if any(k in self.failed_keys for k in g.keys):
                continue
            for path in g.target_dir.glob(f"{g.slug}-part-*.mdx"):
                m = re.search(r"-part-(\d+)\.mdx$", path.name)
                part_key = f"{g.base_key}::part-{m.group(1)}" if m else ""
                if m and int(m.group(1)) > g.total and part_key in self.manifest:
                    path.unlink(missing_ok=True)
                    self.manifest.pop(part_key, None)
                    logger.info("Removed stale part: %s", path)
        self.save_manifest()

    def _write_failure_report(self) -> None:
        report = self.manifest_path.with_name("compile_failures.json")
        if self.failure_details:
            atomic_write_text(report, json.dumps(self.failure_details, indent=2, ensure_ascii=False) + "\n")
            logger.error("%d file(s) FAILED (details in %s). Run again to retry only these:", len(self.failure_details), report)
            for item in self.failure_details:
                logger.error("  - %s: %s", item["file"], item["reason"][:160])
        else:
            report.unlink(missing_ok=True)

    async def run(self, project_dir: Path, portal_filter: str | None = None) -> None:
        """Plan everything in order, generate concurrently, then clean up and report."""
        self.process_project_dir(project_dir, portal_filter)
        try:
            await self.run_jobs()
        finally:
            self._cleanup_stale_parts()
            self._write_failure_report()

    # ---------------------------------------------------------------- Frontend
    def process_frontend_folder(self, input_dir: Path, portal: str | None = None) -> None:
        portal = portal or DEFAULT_FRONTEND_PORTAL
        portal_structure = load_or_build_portal_structure(input_dir, compiler=self.compiler)
        nav_graph = build_site_graph_from_navigation(input_dir, portal_structure=portal_structure)
        if nav_graph is not None:
            planned_docs, route_map = nav_graph
            logger.info(
                "Portal '%s': %d page(s) planned via hybrid structure (%s, %d menu groups).",
                portal, len(planned_docs), portal_structure.get("source", "dom"), len(portal_structure.get("menus") or []),
            )
        else:
            files = find_json_files(input_dir)
            planned_docs, route_map = build_site_graph(files)
            logger.info("Portal '%s': %d unique page(s) after deduplication.", portal, len(planned_docs))

        portal_title = PORTAL_DISPLAY_NAMES.get(portal, f"{portal.title()} Documentation")
        portal_pos = PORTAL_SIDEBAR_POSITIONS.get(portal, 10)
        portal_root_dir, user_guide_dir, user_guide_label = self._portal_dirs(portal)

        write_docusaurus_category_json(portal_root_dir, portal_title, portal_pos, f"{portal_title} guides and workflows.")
        write_docusaurus_category_json(user_guide_dir, user_guide_label, 1, f"{portal_title} user guides.")

        if planned_docs:
            welcome_mdx = build_welcome_mdx(portal_title, planned_docs, root_slug=(portal == "admin"))
            atomic_write_text(user_guide_dir / "index.mdx", welcome_mdx)

        pii_terms = (
            collect_pii_terms([d.json_path for d in planned_docs], REDACT_TERMS, REDACT_PERSON_NAMES)
            if REDACT_SCREENSHOTS else []
        )

        cat_positions: dict[str, int] = {}
        sibling_counters: dict[str, int] = {}
        written_cats: set[str] = set()

        for doc in planned_docs:
            if self._limit_reached():
                break
            label = f"{portal}/{doc.rel_doc_path} ({doc.json_path.parent.name})"
            try:
                raw = load_and_check_json_file(doc.json_path)
                extracted = extract_structured_frontend_fields(raw)
                publisher = ScreenshotPublisher(self.static_root, portal, [doc.json_path.parent, input_dir])
                web_path, shot_src, shot_dest = publisher.resolve(raw.get("screenshot"), doc.json_path.parent)

                links = []
                seen_targets: set[str] = set()
                for lnk in raw.get("links") or []:
                    if not isinstance(lnk, dict):
                        continue
                    href_route = normalize_route_path(lnk.get("href") or "")
                    if href_route in route_map and href_route != doc.route:
                        rel_target = compute_relative_doc_link(doc.rel_doc_path, route_map[href_route])
                        if rel_target not in seen_targets:
                            seen_targets.add(rel_target)
                            lbl = (lnk.get("text") or lnk.get("title") or href_route).strip()
                            if lbl:
                                links.append({"label": lbl[:80], "target": rel_target})

                if doc.is_dropdown_only:
                    # Isolate dropdown-only captures from the unrelated background page behind the menu
                    page = FrontendPageItem(
                        route=doc.route,
                        title=doc.title,
                        category_slug=doc.category_slug or "general",
                        category_label=doc.category_label or "General",
                        headings=[doc.title],
                        summary_text="",
                        sections=[],
                        form_fields=[],
                        buttons=extracted["buttons"][:25],
                        table_headers=[],
                        screenshots=[web_path] if web_path else [],
                        links=links,
                        raw_content={"dropdown_menu_only": True},
                    )
                else:
                    page = FrontendPageItem(
                        route=doc.route,
                        title=doc.title,
                        category_slug=doc.category_slug or "home",
                        category_label=doc.category_label or "Home",
                        breadcrumbs=extracted.get("breadcrumbs", []),
                        headings=extracted["headings"],
                        summary_text=extracted["summary_text"],
                        sections=extracted.get("sections", []),
                        form_fields=extracted["form_fields"],
                        buttons=extracted["buttons"],
                        table_headers=extracted.get("table_headers", []),
                        screenshots=[web_path] if web_path else [],
                        links=links,
                    )

                if doc.category_trail:
                    for rel_dir, lbl, explicit_pos in doc.category_trail:
                        if rel_dir in written_cats:
                            continue
                        parent_key = Path(rel_dir).parent.as_posix()
                        if parent_key == ".":
                            order = explicit_pos
                        elif explicit_pos < 50:
                            order = explicit_pos
                            sibling_counters[parent_key] = max(sibling_counters.get(parent_key, 0), explicit_pos)
                        else:
                            sibling_counters[parent_key] = sibling_counters.get(parent_key, 0) + 1
                            order = sibling_counters[parent_key]
                        write_docusaurus_category_json(user_guide_dir / rel_dir, lbl, order, f"{lbl} guides.")
                        written_cats.add(rel_dir)
                else:
                    if doc.parent_category_slug and doc.parent_category_slug not in written_cats:
                        p_dir = user_guide_dir / doc.parent_category_slug
                        p_order = (
                            doc.section_position
                            if doc.section_position != 50
                            else CATEGORY_ORDER.get(doc.parent_category_slug, (doc.parent_category_label, 50))[1]
                        )
                        write_docusaurus_category_json(p_dir, doc.parent_category_label, p_order, f"{doc.parent_category_label} guides.")
                        written_cats.add(doc.parent_category_slug)

                    if doc.category_slug and doc.category_slug not in written_cats:
                        if doc.parent_category_slug:
                            sibling_counters[doc.parent_category_slug] = sibling_counters.get(doc.parent_category_slug, 0) + 1
                            order = sibling_counters[doc.parent_category_slug]
                        elif doc.section_position != 50:
                            order = doc.section_position
                        else:
                            order = CATEGORY_ORDER.get(doc.category_slug, (doc.category_label, 50))[1]
                        write_docusaurus_category_json(user_guide_dir / doc.category_slug, doc.category_label, order, f"{doc.category_label} guides.")
                        written_cats.add(doc.category_slug)

                cat_dir = (user_guide_dir / doc.category_slug) if doc.category_slug else user_guide_dir

                # Keep standalone files and subfolders in the same directory on one non-overlapping position scale
                sibling_counters[doc.category_slug] = max(
                    sibling_counters.get(doc.category_slug, 0) + 1,
                    doc.position if doc.position > 0 else 0,
                )
                start = sibling_counters[doc.category_slug]
                used = self._plan_document(
                    key=f"frontend::{portal}::{doc.rel_doc_path}",
                    target_dir=cat_dir,
                    slug=doc.doc_slug,
                    title=doc.title,
                    position=start,
                    payload=page.model_dump(),
                    doc_kind="frontend",
                    label=label,
                    image=ImageSpec(shot_src, shot_dest, pii_terms) if shot_src and shot_dest else None,
                )
                sibling_counters[doc.category_slug] = start + used - 1
                cat_positions[doc.category_slug] = start + used - 1
            except FatalLLMError:
                raise
            except Exception as exc:
                self._record_failure(label, exc)

    # ---------------------------------------------------------------- Backend Technical (Subset of Admin)
    def _process_technical_v2_suite(self, technical_root: Path, tech_out_root: Path, repo_json_path: Path) -> None:
        """Process the 4-file v2 technical analysis suite + cross-cutting subsystem overviews."""
        repo_raw = load_and_check_json_file(repo_json_path)
        if not isinstance(repo_raw, dict):
            raise ValueError(f"{repo_json_path} must contain a JSON object.")

        modules_path = technical_root / "modules-analysis.json"
        cx_path = technical_root / "client-extensions-analysis.json"
        frag_path = technical_root / "fragments-analysis.json"

        section_links: list[tuple[str, str, str]] = [
            ("Architecture & Repository Overview", "Folder classification, shared SDK/UI packages, Gradle build, and environment configs.", "./architecture-overview.mdx"),
        ]
        for cat, title, desc, _ in _V2_SUBSYSTEM_SPECS:
            section_links.append((title, desc, f"./{slugify(title)}.mdx"))
        if modules_path.is_file():
            section_links.append(("Liferay OSGi Modules", "Java package architecture, @Reference DI, class relationships, method input/output tables, Gradle/BND configs.", "./modules/index.mdx"))
        if cx_path.is_file():
            section_links.append(("Client Extensions", "42 client extensions: client-extension.yaml, React component hierarchy, hooks, API integration, and workflows.", "./client-extensions/index.mdx"))
        if frag_path.is_file():
            section_links.append(("Liferay Fragments", "Fragment JS/TS collections, portal workflows, and API calls.", "./fragments/index.mdx"))

        # 1. Deterministic 0-LLM Summary Page (technical/index.mdx)
        summary_mdx = _build_technical_summary_mdx(repo_raw, section_links)
        atomic_write_text(tech_out_root / "index.mdx", summary_mdx)
        logger.info("Generated deterministic technical summary: %s", tech_out_root / "index.mdx")

        # 2. Architecture & Repository Overview (from repository-analysis.json)
        repo_compact = compact_repository_analysis_v2(repo_raw)
        del repo_raw
        self._plan_document(
            key="technical::v2::architecture-overview",
            target_dir=tech_out_root,
            slug="architecture-overview",
            title="Architecture and Repository Overview",
            position=2,
            payload=repo_compact,
            doc_kind="technical",
            label="technical/repository-analysis.json",
            token_budget=90_000,
        )

        # Load & compact modules + client-extensions once so subsystem overviews can reference them
        mod_overview: dict[str, Any] | None = None
        mod_items: list[dict[str, Any]] = []
        if modules_path.is_file():
            mod_raw = load_and_check_json_file(modules_path)
            if isinstance(mod_raw, dict):
                mod_overview, mod_items = extract_modules_analysis_v2(mod_raw)
            del mod_raw

        cx_overview: dict[str, Any] | None = None
        cx_items: list[dict[str, Any]] = []
        if cx_path.is_file():
            cx_raw = load_and_check_json_file(cx_path)
            if isinstance(cx_raw, dict):
                cx_overview, cx_items = extract_client_extensions_v2(cx_raw)
            del cx_raw

        # 3. Cross-Cutting Subsystem Overviews (Database, Authentication, Integrations, Infrastructure)
        for pos, (cat, title, _desc, keywords) in enumerate(_V2_SUBSYSTEM_SPECS, start=3):
            if self._limit_reached():
                return
            sub_payload = _build_v2_subsystem_slice(cat, title, keywords, repo_compact, mod_overview, cx_overview)
            slug = slugify(title)
            self._plan_document(
                key=f"technical::v2::subsystem::{cat}",
                target_dir=tech_out_root,
                slug=slug,
                title=title,
                position=pos,
                payload=sub_payload,
                doc_kind="technical",
                label=f"technical/v2/{cat}",
                token_budget=90_000,
            )

        # 4. Liferay OSGi Modules (deterministic directory + 1 unified page per real OSGi module)
        if mod_overview and not self._limit_reached():
            mod_dir = tech_out_root / "modules"
            write_docusaurus_category_json(
                mod_dir, "Liferay OSGi Modules", 7,
                "Java architecture, OSGi services, DI relationships, method contracts, and Gradle/BND configs.",
                use_index_doc=True,
            )
            atomic_write_text(mod_dir / "index.mdx", _build_modules_index_mdx(mod_overview))
            logger.info("Generated deterministic OSGi modules directory: %s (%d modules)", mod_dir / "index.mdx", len(mod_items))
            for idx, item in enumerate(mod_items, start=2):
                if self._limit_reached():
                    return
                self._plan_document(
                    key=f"technical::v2::modules::{item['slug']}",
                    target_dir=mod_dir,
                    slug=item["slug"],
                    title=item["title"],
                    position=idx,
                    payload=item,
                    doc_kind="technical",
                    label=f"technical/modules-analysis.json ({item['title']})",
                    token_budget=90_000,
                )

        # 5. Client Extensions (deterministic directory + 1 unified page per extension)
        if cx_overview and not self._limit_reached():
            cx_dir = tech_out_root / "client-extensions"
            write_docusaurus_category_json(
                cx_dir, "Client Extensions", 8,
                "Client extension YAML configs, React component architecture, hooks, workflows, and API integration.",
                use_index_doc=True,
            )
            atomic_write_text(cx_dir / "index.mdx", _build_client_extensions_index_mdx(cx_overview))
            logger.info("Generated deterministic Client Extensions directory: %s (%d extensions)", cx_dir / "index.mdx", len(cx_items))
            for idx, item in enumerate(cx_items, start=2):
                if self._limit_reached():
                    return
                self._plan_document(
                    key=f"technical::v2::client-extensions::{item['slug']}",
                    target_dir=cx_dir,
                    slug=item["slug"],
                    title=item["title"],
                    position=idx,
                    payload=item,
                    doc_kind="technical",
                    label=f"technical/client-extensions-analysis.json ({item['title']})",
                    token_budget=90_000,
                )

        # 6. Liferay Fragments (deterministic directory + 1 unified page per collection)
        if frag_path.is_file() and not self._limit_reached():
            frag_dir = tech_out_root / "fragments"
            write_docusaurus_category_json(
                frag_dir, "Liferay Fragments", 9,
                "Liferay fragment JS/TS workflows, portal integration, and API calls.",
                use_index_doc=True,
            )
            frag_raw = load_and_check_json_file(frag_path)
            if isinstance(frag_raw, dict):
                frag_overview, frag_items = extract_fragments_v2(frag_raw)
                del frag_raw
                atomic_write_text(frag_dir / "index.mdx", _build_fragments_index_mdx(frag_overview))
                logger.info("Generated deterministic Fragments directory: %s (%d collections)", frag_dir / "index.mdx", len(frag_items))
                for idx, item in enumerate(frag_items, start=2):
                    if self._limit_reached():
                        return
                    self._plan_document(
                        key=f"technical::v2::fragments::{item['slug']}",
                        target_dir=frag_dir,
                        slug=item["slug"],
                        title=item["title"],
                        position=idx,
                        payload=item,
                        doc_kind="technical",
                        label=f"technical/fragments-analysis.json ({item['title']})",
                        token_budget=90_000,
                    )

    def process_technical_dir(self, technical_root: Path) -> None:
        dev_docs_dir = self._ensure_admin_developer_docs_dir()
        tech_out_root = dev_docs_dir / "technical"
        write_docusaurus_category_json(
            tech_out_root,
            "Technical Documentation",
            2,
            "Repository summary, architecture, OSGi modules, client extensions, and fragments documentation.",
            use_index_doc=True,
        )

        repo_v2 = technical_root / "repository-analysis.json"
        if repo_v2.is_file():
            logger.info("Detected v2 4-file technical analysis suite (%s).", repo_v2.name)
            self._process_technical_v2_suite(technical_root, tech_out_root, repo_v2)
            return

        items_by_cat: dict[str, list[tuple[TechnicalDocItem, str]]] = {cat: [] for cat in TECHNICAL_CATEGORIES}

        top_level_jsons = sorted(
            (p for p in technical_root.glob("*.json") if p.is_file() and not _is_ignored_json(p)),
            key=_natural_sort_key,
        )
        if top_level_jsons:
            compacted_parts: list[dict[str, Any]] = []
            for jf in top_level_jsons:
                try:
                    raw = load_and_check_json_file(jf)
                    if isinstance(raw, dict):
                        compacted_parts.append(compact_technical_json(raw, "architecture", jf.stem))
                    del raw
                except FatalLLMError:
                    raise
                except Exception as exc:
                    self._record_failure(f"technical/{jf.name}", exc)

            if compacted_parts:
                merged_compact = _merge_compacted_technical_parts(compacted_parts)
                src_names = ", ".join(p.name for p in top_level_jsons)
                for cat in TECHNICAL_CATEGORIES:
                    sliced = _slice_technical_for_category(merged_compact, cat)
                    if not sliced:
                        continue
                    label = f"technical/{cat}/combined ({src_names})"
                    try:
                        items_by_cat[cat].append((TechnicalDocItem.model_validate(sliced), label))
                    except Exception as exc:
                        self._record_failure(label, exc)

        for cat in TECHNICAL_CATEGORIES:
            cat_src = technical_root / cat
            if not cat_src.is_dir():
                continue
            try:
                files = find_json_files(cat_src)
            except FileNotFoundError:
                continue
            for jf in files:
                label = f"technical/{cat}/{jf.name}"
                try:
                    raw = load_and_check_json_file(jf)
                    compacted = compact_technical_json(raw, cat, jf.stem)
                    del raw
                    items_by_cat[cat].append((TechnicalDocItem.model_validate(compacted), label))
                except FatalLLMError:
                    raise
                except Exception as exc:
                    self._record_failure(label, exc)

        # Flat file directly under technical/ if 1 total MDX; subfolder ONLY if 2+ MDX files
        for idx, cat in enumerate(TECHNICAL_CATEGORIES, start=1):
            entries = items_by_cat.get(cat) or []
            if not entries:
                continue

            total_files = sum(
                len(split_payload(item.model_dump(), CHUNK_TOKEN_BUDGET))
                for item, _ in entries
            )
            cat_label, cat_desc, _ = TECHNICAL_CATEGORY_META.get(
                cat, (cat.title(), f"{cat.title()} documentation.", ())
            )

            if total_files == 1:
                target_dir = tech_out_root
                start_pos = idx
            else:
                target_dir = tech_out_root / cat
                write_docusaurus_category_json(target_dir, cat_label, idx, cat_desc)
                start_pos = 1

            pos = start_pos
            for item, label in entries:
                if self._limit_reached():
                    return
                slug = slugify(item.title)
                pos += self._plan_document(
                    key=f"technical::{cat}::{slug}",
                    target_dir=target_dir,
                    slug=slug,
                    title=item.title,
                    position=pos,
                    payload=item.model_dump(),
                    doc_kind="technical",
                    label=label,
                )

    # ---------------------------------------------------------------- Backend API (Subset of Admin)
    def process_backend_api_json(self, json_path: Path, api_source: str, portal: str | None = None) -> None:
        if api_source == "liferay-api" and MAX_LIFERAY_API_FILES and self._liferay_api_planned >= MAX_LIFERAY_API_FILES:
            logger.info(
                "Skipping %s: already reached MAX_LIFERAY_API_FILES (%d).",
                json_path.name, MAX_LIFERAY_API_FILES,
            )
            return

        raw = load_and_check_json_file(json_path)
        if not isinstance(raw, dict):
            raise ValueError(f"{json_path} must contain a JSON object.")
        raw.setdefault("portal", portal or DEFAULT_API_PORTAL)
        raw.setdefault("api_source", api_source)
        bundle = BackendApiBundle.model_validate(raw)

        dev_docs_dir = self._ensure_admin_developer_docs_dir()
        apis_dir = dev_docs_dir / "apis"
        write_docusaurus_category_json(apis_dir, "APIs and Services", 1, "Liferay and Spring Boot REST API specifications.")

        api_source_label = "Liferay API" if bundle.api_source == "liferay-api" else "Spring Boot API"
        sub_dir = apis_dir / bundle.api_source
        write_docusaurus_category_json(
            sub_dir,
            api_source_label,
            1 if bundle.api_source == "liferay-api" else 2,
            f"{api_source_label} reference.",
            use_index_doc=True,  # binds index.mdx directly to the category click
        )

        grouped: dict[str, list[Any]] = {}
        spec_method_counts: Counter[str] = Counter()
        for ep in bundle.endpoints:
            grouped.setdefault(ep.controller_or_tag.strip() or "General", []).append(ep)
            spec_method_counts[ep.method.upper()] += 1

        doc_kind = "liferay_api" if bundle.api_source == "liferay-api" else "springboot_api"
        generated_groups: list[dict[str, Any]] = []
        group_position = 1

        for tag, endpoints in grouped.items():
            if self._limit_reached():
                break

            is_liferay = bundle.api_source == "liferay-api"
            if is_liferay and MAX_LIFERAY_API_FILES and self._liferay_api_planned >= MAX_LIFERAY_API_FILES:
                logger.info(
                    "Reached MAX_LIFERAY_API_FILES (%d) in %s; stopping Liferay API generation and continuing with the rest of the pipeline.",
                    MAX_LIFERAY_API_FILES, json_path.name,
                )
                break

            slug = slugify(tag)
            overview_slug = f"{slug}-overview"
            api_group_dir = sub_dir / slug
            write_docusaurus_category_json(api_group_dir, tag, group_position, f"{tag} overview and endpoints.")
            group_position += 1

            # Group endpoints by HTTP method in canonical order (GET, POST, PUT, PATCH, DELETE, ...)
            by_method: dict[str, list[Any]] = {}
            for ep in endpoints:
                by_method.setdefault(ep.method.upper(), []).append(ep)
            ordered_methods = [m for m in HTTP_METHOD_ORDER if m in by_method] + [
                m for m in sorted(by_method) if m not in HTTP_METHOD_ORDER
            ]

            # Reserve 1 slot for `<api-slug>-overview.mdx` (LLM), then allocate remaining slots to individual endpoints
            if is_liferay and MAX_LIFERAY_API_FILES:
                self._liferay_api_planned += 1

            endpoints_dir = api_group_dir / "endpoints"
            documented_methods: list[str] = []
            documented_method_counts: Counter[str] = Counter()
            documented_total = 0

            method_pos = 1
            for method in ordered_methods:
                if self._limit_reached():
                    break
                if is_liferay and MAX_LIFERAY_API_FILES and self._liferay_api_planned >= MAX_LIFERAY_API_FILES:
                    break

                method_eps = by_method[method]
                # Cap endpoints queued for this method if MAX_LIFERAY_API_FILES is active
                if is_liferay and MAX_LIFERAY_API_FILES:
                    budget_left = MAX_LIFERAY_API_FILES - self._liferay_api_planned
                    if budget_left <= 0:
                        break
                    planned_eps = method_eps[:budget_left]
                else:
                    planned_eps = method_eps

                if not planned_eps:
                    continue

                if not documented_methods:
                    write_docusaurus_category_json(endpoints_dir, "Endpoints", 2, f"{tag} REST endpoints by HTTP method.")

                method_lower = method.lower()
                method_dir = endpoints_dir / method_lower
                write_docusaurus_category_json(method_dir, method, method_pos, f"{tag} {method} endpoints.")
                method_pos += 1
                documented_methods.append(method)

                seen_slugs: set[str] = {f"{method_lower}-overview"}
                method_overview_entries: list[dict[str, str]] = []

                for ep_idx, ep in enumerate(planned_eps, start=2):
                    ep_slug = _safe_endpoint_slug(method, ep.path, seen_slugs)
                    ep_title = f"{method} {ep.path}"
                    ep_payload = {
                        "service_name": bundle.service_name,
                        "base_path": bundle.base_path,
                        "api_group": tag,
                        "method_overview_link": f"./{method_lower}-overview.mdx",
                        "api_overview_link": f"../../{overview_slug}.mdx",
                        "endpoints": [ep.model_dump()],
                    }
                    self._queue_single_job(
                        key=f"api::{bundle.api_source}::{slug}::{method_lower}::{ep_slug}",
                        target=method_dir / f"{ep_slug}.mdx",
                        doc_id=ep_slug,
                        title=ep_title,
                        position=ep_idx,
                        payload=ep_payload,
                        doc_kind=doc_kind,
                        label=f"api/{bundle.api_source}/{tag}/{method}/{ep_slug} ({json_path.name})",
                        section_mode="endpoints",
                    )
                    method_overview_entries.append({
                        "path": ep.path,
                        "summary": ep.summary or ep.description or "",
                        "slug": ep_slug,
                    })
                    documented_method_counts[method] += 1
                    documented_total += 1
                    if is_liferay:
                        self._liferay_api_planned += 1

                # Deterministic (0 LLM calls) `<method>-overview.mdx` with exact counts + clickable links
                method_overview_mdx = _build_method_overview_mdx(
                    api_tag=tag,
                    api_slug=slug,
                    overview_slug=overview_slug,
                    method=method,
                    total_method_endpoints=len(method_eps),
                    endpoint_entries=method_overview_entries,
                )
                atomic_write_text(method_dir / f"{method_lower}-overview.mdx", method_overview_mdx)

            # Queue `<api-slug>-overview.mdx` linking ONLY to methods actually generated (zero broken links)
            overview_payload = _build_api_overview_payload(bundle, tag, endpoints, documented_methods)
            self._queue_single_job(
                key=f"api::{bundle.api_source}::{slug}::overview",
                target=api_group_dir / f"{overview_slug}.mdx",
                doc_id=overview_slug,
                title=f"{tag} Overview",
                position=1,
                payload=overview_payload,
                doc_kind=doc_kind,
                label=f"api/{bundle.api_source}/{tag} Overview ({json_path.name})",
                section_mode="overview",
            )

            generated_groups.append({
                "tag": tag,
                "slug": slug,
                "overview_slug": overview_slug,
                "total_endpoints": len(endpoints),
                "documented_endpoints": documented_total,
                "methods": documented_method_counts,
            })

        # Deterministic (0 LLM calls) landing page: `liferay-api/index.mdx` or `springboot-api/index.mdx`
        source_index_mdx = _build_api_source_index_mdx(
            api_source_label=api_source_label,
            service_name=bundle.service_name,
            base_path=bundle.base_path,
            total_groups_in_spec=len(grouped),
            total_endpoints_in_spec=len(bundle.endpoints),
            spec_method_counts=spec_method_counts,
            generated_groups=generated_groups,
        )
        atomic_write_text(sub_dir / "index.mdx", source_index_mdx)

    # ---------------------------------------------------------------- Full Project
    def process_project_dir(self, project_dir: Path, portal_filter: str | None = None) -> None:
        frontend_root = project_dir / "frontend"
        if frontend_root.is_dir():
            for pdir in sorted((p for p in frontend_root.iterdir() if p.is_dir()), key=_natural_sort_key):
                pname = pdir.name.lower()
                if portal_filter and pname != portal_filter:
                    continue
                if pname in ALLOWED_PORTALS:
                    try:
                        self.process_frontend_folder(pdir, portal=pname)
                    except FileNotFoundError:
                        logger.warning("No JSONs in %s", pdir)

        # Backend APIs & Technical docs belong under admin-documentation/developer-docs/
        if not portal_filter or portal_filter == "admin":
            for api_source, rel in (("liferay-api", Path("backend/api/liferay")), ("springboot-api", Path("backend/api/springboot"))):
                api_dir = project_dir / rel
                if api_dir.is_dir():
                    for jf in sorted((p for p in api_dir.rglob("*.json") if not _is_ignored_json(p)), key=_natural_sort_key):
                        if self._limit_reached():
                            return
                        try:
                            self.process_backend_api_json(jf, api_source, "admin")
                        except FatalLLMError:
                            raise
                        except Exception as exc:
                            self._record_failure(f"api/{api_source}/{jf.name}", exc)

            tech_root = project_dir / "backend" / "technical"
            if tech_root.is_dir():
                self.process_technical_dir(tech_root)