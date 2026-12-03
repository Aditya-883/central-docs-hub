from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .chunker import estimate_tokens
from .config import (
    TECH_GROUP_KEYS,
    TECH_FRAGMENT_PAGES,
    TECH_GROUP_PATH_KEYS,
    TECH_HIERARCHY_KEYS,
    TECH_ITEM_KEYS,
    TECH_ITEM_PATH_KEYS,
    TECH_MIN_PAGE_TOKENS,
    TECH_SINGLE_PAGE_TOKENS,
    logger,
)

# --- PII & Sensitive Patterns ---
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(
    r"(?<![\w/.\-])(?:\+\d{1,3}[\s.\-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.\-])\d{3}[\s.\-]\d{4}(?![\w\-])"
)
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")

# No trailing \b so concatenated strings like "Cage Code: 63FU2UEI: HYPCPMX1HCR9" are caught
CAGE_LABELED_RE = re.compile(r"(\bCAGE(?:\s+Code)?\s*[:#=\-]\s*)([A-Za-z0-9]{5})", re.IGNORECASE)
UEI_LABELED_RE = re.compile(
    r"(\b(?:UEI|SAM\s+UEI|Unique\s+Entity\s+(?:ID|Identifier))(?:\s+Code)?\s*[:#=\-]\s*)([A-Za-z0-9]{12})",
    re.IGNORECASE,
)
PRIMARY_NAICS_LABELED_RE = re.compile(
    r"(\bPrimary\s+NAICS(?:\s+Code)?\s*[:#=\-]\s*)(\d{6}(?:\s*[-–—]\s*[^,;\n|]+)?)",
    re.IGNORECASE,
)
CLIENT_NAME_LABELED_RE = re.compile(r"(\bClient\s+Name\s*[:=\-]\s*)([^,;\n|]+)", re.IGNORECASE)

SENSITIVE_KEY_TOKENS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("cagecode", "cage_code", "cage"), "[REDACTED_CAGE]"),
    (("ueicode", "uei_code", "samuei", "uniqueentityid", "uei"), "[REDACTED_UEI]"),
    (("primarynaics", "primary_naics", "primarynaicscode"), "[REDACTED_PRIMARY_NAICS]"),
    (("clientname", "client_name"), "[REDACTED_CLIENT_NAME]"),
)

# --- Liferay & Cookie Banner Noise ---
NOISE_TEXT_EXACT = frozenset({
    "skip to main content", "open accessibility menu", "open applications menu",
    "open product menu", "ctrl+alt+a", "edit", "configure page", "options",
    "simulation", "page audit", "toggle navigation", "close", "hidden",
    "customize", "reject all", "accept all", "export / import", "configuration",
    "configuration templates", "look and feel configuration", "permissions",
    "portal admin", "‹", "›",
})

NOISE_TEXT_SUBSTRINGS = (
    "we use cookies to deliver personalized content",
    "accept all cookies for the best possible experience",
    "g-recaptcha-response",
)

TITLE_SUFFIX_RE = re.compile(
    r"\s*[-–—|]\s*(?:GovCon\s*360\s*(?:Internal|Public\s*Site)?|Liferay|Asponte\s+Technology\s+Inc\.?).*$",
    re.IGNORECASE,
)

TITLE_NORMALIZATIONS: dict[str, str] = {
    "home": "Home",
}

IGNORED_TECHNICAL_KEYS = frozenset({
    "cssAnalysis",
    "scssAnalysis",
    "gradleAnalysis",
    "schemaVersion",
})

ARCHITECTURAL_JAVA_ANNOTATIONS = frozenset({
    "Component",
    "Path",
    "javax.ws.rs.Path",
    "Meta.OCD",
    "ExtendedObjectClassDefinition",
    "RestController",
    "Controller",
    "Service",
    "Configuration",
    "Provider",
    "OpenAPIDefinition",
})

EXTERNAL_IMPORT_PREFIXES = (
    "com.liferay.",
    "org.osgi.",
    "javax.ws.rs.",
    "jakarta.ws.rs.",
    "javax.portlet.",
    "org.keycloak.",
    "com.fasterxml.",
    "io.swagger.",
    "org.apache.",
    "com.amazonaws.",
    "software.amazon.",
)


def slugify(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-") or "index"


def split_section_dirs(file_path: str, section_root: str) -> list[str]:
    """Directory segments of `file_path` below `section_root`, without the file name.

    `fragments/common-fragment/cards/index.js` with root `fragments` -> ['common-fragment', 'cards'].
    `.` / `..` segments are dropped so a path can never climb out of the docs folder.
    """
    clean = re.sub(r"^file://", "", (file_path or "").strip()).replace("\\", "/")
    parts = [p for p in clean.split("/") if p and p not in (".", "..")]
    if section_root in parts:
        parts = parts[parts.index(section_root) + 1:]
    return parts[:-1]


def _title_words(name: str) -> str:
    """`client-extensions` -> `Client Extensions` (no platform names involved)."""
    words = re.sub(r"[-_]+", " ", str(name or "")).split()
    return " ".join(w[:1].upper() + w[1:] for w in words)


def source_section(raw: dict[str, Any], default_name: str) -> dict[str, Any]:
    """Describe a detail file from its own `detailedAnalysisGroup` (name, label, source folder, summary counts)."""
    grp = raw.get("detailedAnalysisGroup") if isinstance(raw.get("detailedAnalysisGroup"), dict) else {}
    name = str(grp.get("groupName") or default_name).strip() or default_name
    folders = [f for f in (grp.get("sourceFolders") or []) if isinstance(f, str) and f.strip()]
    root = folders[0].replace("\\", "/").strip("/").split("/")[-1] if folders else default_name
    summary = grp.get("analysisSummary") if isinstance(grp.get("analysisSummary"), dict) else {}
    return {
        "name": name,
        "label": _title_words(name),
        "root": root or default_name,
        "sourceFile": str(grp.get("outputFile") or ""),
        "summary": dict(summary),
    }


def _first_str(entry: dict[str, Any], keys: tuple[str, ...]) -> str:
    for k in keys:
        v = entry.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().replace("\\", "/").strip("/")
    return ""


def _is_ignored_source_file(file_path: str) -> bool:
    return file_path.endswith((".css", ".scss", "prettier.config.js", "eslint.config.js"))


def unique_slug(base: str, used: set[str]) -> str:
    """Return `base` (or `base-2`, `base-3`...) not yet in `used`, and record it."""
    slug, n = base, 2
    while slug in used:
        slug = f"{base}-{n}"
        n += 1
    used.add(slug)
    return slug


_TITLE_ACRONYM_FIXES = (
    (re.compile(r"\bb2b\b", re.IGNORECASE), "B2B"),
    (re.compile(r"\bb2c\b", re.IGNORECASE), "B2C"),
    (re.compile(r"\bb2g\b", re.IGNORECASE), "B2G"),
    (re.compile(r"\bnaics\b", re.IGNORECASE), "NAICs"),
    (re.compile(r"\bpscs\b", re.IGNORECASE), "PSCs"),
    (re.compile(r"\bsics\b", re.IGNORECASE), "SICs"),
    (re.compile(r"\bsins\b", re.IGNORECASE), "SINs"),
)


def clean_page_title(raw_title: str, fallback_stem: str = "") -> str:
    """Strip Liferay/tenant suffixes and normalize common page titles."""
    cleaned = TITLE_SUFFIX_RE.sub("", (raw_title or "").strip()).strip(" -–—|")
    if not cleaned:
        cleaned = fallback_stem.replace("-", " ").title() or "Overview"
    cleaned = TITLE_NORMALIZATIONS.get(cleaned.lower(), cleaned)
    for pat, repl in _TITLE_ACRONYM_FIXES:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def _redaction_token_for_key(key: str) -> str | None:
    norm = re.sub(r"[^a-z0-9]", "", key.lower())
    for aliases, token in SENSITIVE_KEY_TOKENS:
        if norm in aliases:
            return token
    return None


def mask_pii(text: str) -> str:
    if not text:
        return ""
    text = EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    text = SSN_RE.sub("[REDACTED_SSN]", text)
    text = PHONE_RE.sub("[REDACTED_PHONE]", text)
    text = CAGE_LABELED_RE.sub(r"\1[REDACTED_CAGE]", text)
    text = UEI_LABELED_RE.sub(r"\1[REDACTED_UEI]", text)
    text = PRIMARY_NAICS_LABELED_RE.sub(r"\1[REDACTED_PRIMARY_NAICS]", text)
    text = CLIENT_NAME_LABELED_RE.sub(r"\1[REDACTED_CLIENT_NAME]", text)
    return text


def sanitize_json_tree(obj: Any, parent_key: str = "") -> Any:
    if isinstance(obj, str):
        token = _redaction_token_for_key(parent_key)
        if token and obj.strip():
            return token
        return mask_pii(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", obj).strip())
    if isinstance(obj, list):
        return [sanitize_json_tree(item, parent_key=parent_key) for item in obj if item is not None]
    if isinstance(obj, dict):
        return {str(k): sanitize_json_tree(v, parent_key=str(k)) for k, v in obj.items() if v is not None}
    return obj


def load_and_check_json_file(file_path: Path) -> Any:
    if not file_path.exists():
        raise FileNotFoundError(f"Input JSON file does not exist: {file_path}")
    if not file_path.is_file():
        raise ValueError(f"Input path is not a file: {file_path}")
    raw_bytes = file_path.read_bytes()
    if not raw_bytes.strip():
        raise ValueError(f"Input JSON file is empty: {file_path}")
    try:
        raw_text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Input file is not valid UTF-8: {file_path} ({exc})") from exc
    if raw_text.strip() in ("{}", "[]", "null"):
        raise ValueError(f"Input JSON file has an empty payload: {file_path}")
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in {file_path} at line {exc.lineno}, col {exc.colno}: {exc.msg}") from exc
    if not isinstance(data, (dict, list)) or not data:
        raise ValueError(f"Root JSON in {file_path} must be a non-empty object or list.")
    return sanitize_json_tree(data)


def _is_noise_text(text: str) -> bool:
    low = " ".join((text or "").split()).lower()
    if not low or low in NOISE_TEXT_EXACT:
        return True
    if any(sub in low for sub in NOISE_TEXT_SUBSTRINGS):
        return True
    return False


def _as_text(val: Any) -> str:
    """Safely coerce a crawler value (str, list, dict, or scalar) to a stripped string."""
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        parts = [_as_text(v) for v in val]
        return " ".join(p for p in parts if p).strip()
    if isinstance(val, dict):
        for k in ("text", "label", "title", "value", "content"):
            if k in val:
                s = _as_text(val[k])
                if s:
                    return s
        return ""
    return str(val).strip()


def _extract_clean_strings(items: Any, limit: int = 120) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(items, list):
        return out
    for item in items:
        text = ""
        if isinstance(item, str):
            text = item.strip()
        elif isinstance(item, dict):
            text = _as_text(item)
        if not text or _is_noise_text(text):
            continue
        key = " ".join(text.lower().split())
        if key not in seen:
            seen.add(key)
            out.append(text)
            if len(out) >= limit:
                break
    return out


def extract_structured_frontend_fields(rec: dict[str, Any]) -> dict[str, Any]:
    """Extract all sanitized Playwright crawler content (headings, paragraphs, sections, lists, tables, breadcrumbs, buttons, forms)."""
    headings_out: list[str] = []
    raw_headings = rec.get("headings")
    if isinstance(raw_headings, dict):
        for level in ("h1", "h2", "h3", "h4", "h5", "h6"):
            for h in raw_headings.get(level) or []:
                if isinstance(h, str) and not _is_noise_text(h) and h.strip() not in headings_out:
                    headings_out.append(h.strip())
    elif isinstance(raw_headings, list):
        headings_out = _extract_clean_strings(raw_headings, limit=80)

    # Paragraphs & body copy from standard Playwright crawler keys
    paragraphs_out: list[str] = []
    seen_p: set[str] = set()
    for key in ("paragraphs", "bodyParagraphs", "textBlocks", "content"):
        val = rec.get(key)
        if isinstance(val, list):
            for p in _extract_clean_strings(val, limit=120):
                k = " ".join(p.lower().split())
                if k not in seen_p:
                    seen_p.add(k)
                    paragraphs_out.append(p)
        elif isinstance(val, str) and val.strip():
            for line in val.splitlines():
                line = line.strip()
                if line and not _is_noise_text(line):
                    k = " ".join(line.lower().split())
                    if k not in seen_p:
                        seen_p.add(k)
                        paragraphs_out.append(line)

    # Bullet/list items
    list_items_out: list[str] = []
    seen_li: set[str] = set()
    for key in ("lists", "listItems", "bullets"):
        val = rec.get(key)
        if not isinstance(val, list):
            continue
        for entry in val:
            candidates = entry.get("items") if isinstance(entry, dict) else [entry]
            for li in _extract_clean_strings(candidates if isinstance(candidates, list) else [], limit=100):
                k = " ".join(li.lower().split())
                if k not in seen_li:
                    seen_li.add(k)
                    list_items_out.append(li)

    # Structured sections (preserve crawler sections if provided, else synthesize from paragraphs + list items)
    sections_out: list[dict[str, Any]] = []
    for sec in rec.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        s_head = str(sec.get("heading") or sec.get("title") or "").strip()
        s_paras = _extract_clean_strings(sec.get("paragraphs") or sec.get("texts") or [], limit=60)
        s_lists = _extract_clean_strings(sec.get("listItems") or sec.get("items") or sec.get("list_items") or [], limit=60)
        if s_head and _is_noise_text(s_head):
            s_head = ""
        if s_paras or s_lists:
            sections_out.append({"heading": s_head, "paragraphs": s_paras, "list_items": s_lists})
    if not sections_out and (paragraphs_out or list_items_out):
        sections_out.append({
            "heading": headings_out[0] if headings_out else "",
            "paragraphs": paragraphs_out[:80],
            "list_items": list_items_out[:80],
        })

    # Table headers (column names only — avoids leaking row-level customer/tenant records)
    table_headers_out: list[str] = []
    seen_th: set[str] = set()
    for th in _extract_clean_strings(rec.get("tableHeaders") or [], limit=60):
        k = th.lower()
        if k not in seen_th:
            seen_th.add(k)
            table_headers_out.append(th)
    for tbl in rec.get("tables") or []:
        if isinstance(tbl, dict):
            hdrs = tbl.get("headers") or tbl.get("columns") or tbl.get("thead") or []
            if not hdrs and isinstance(tbl.get("rows"), list) and tbl["rows"] and isinstance(tbl["rows"][0], list):
                hdrs = tbl["rows"][0]
            for th in _extract_clean_strings(hdrs if isinstance(hdrs, list) else [], limit=40):
                k = th.lower()
                if k not in seen_th:
                    seen_th.add(k)
                    table_headers_out.append(th)

    # Breadcrumbs
    breadcrumbs_out = _extract_clean_strings(rec.get("breadcrumbs") or [], limit=12)

    # Buttons & clickable controls
    buttons_out: list[str] = []
    for src_key in ("clickableElements", "buttons"):
        for el in rec.get(src_key) or []:
            if isinstance(el, str):
                label = el.strip()
            elif isinstance(el, dict):
                label = _as_text(el.get("text")) or _as_text(el.get("ariaLabel")) or _as_text(el.get("title"))
            else:
                continue
            if label and not _is_noise_text(label) and not label.isdigit() and len(label) > 2:
                if label not in buttons_out:
                    buttons_out.append(label)

    # Form fields
    form_fields_out: list[dict[str, Any]] = []
    seen_fields: set[str] = set()
    raw_inputs = list(rec.get("inputs") or [])
    for form in rec.get("forms") or []:
        if isinstance(form, dict):
            raw_inputs.extend(form.get("fields") or [])
            raw_inputs.extend(form.get("inputs") or [])
            raw_inputs.extend(form.get("elements") or [])

    for field in raw_inputs:
        if not isinstance(field, dict):
            continue
        ftype = (_as_text(field.get("type")) or "text").lower()
        name = _as_text(field.get("name"))
        if ftype in ("hidden", "submit", "button") or "recaptcha" in name.lower():
            continue
        placeholder = _as_text(field.get("placeholder"))
        raw_lbl = _as_text(field.get("label")) or _as_text(field.get("ariaLabel"))
        if not raw_lbl and name:
            # Convert camelCase / snake_case / hyphenated name (e.g. phoneNumber, company_name) to readable label
            clean_n = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)
            clean_n = re.sub(r"[-_]+", " ", clean_n).strip()
            # Ignore ugly Liferay portlet-prefixed names if too technical
            if clean_n and len(clean_n) <= 45 and not clean_n.lower().startswith("_com_"):
                raw_lbl = " ".join(w.capitalize() if w.islower() else w for w in clean_n.split())
        if not raw_lbl:
            raw_lbl = placeholder or _as_text(field.get("id"))
        label = raw_lbl.strip()
        if not label or _is_noise_text(label):
            continue
        key = label.lower()
        if key in seen_fields:
            continue
        seen_fields.add(key)
        item_dict: dict[str, Any] = {
            "label": label,
            "field_type": ftype,
            "required": bool(field.get("required", False)),
            "placeholder": placeholder,
        }
        sec_hint = _as_text(field.get("section") or field.get("group") or field.get("fieldset") or field.get("legend"))
        if sec_hint:
            item_dict["section"] = sec_hint
        form_fields_out.append(item_dict)

    # Deduplicate summary_text against headings/sections so we never send the same copy twice (saves ~40-50% tokens)
    already_captured: set[str] = {
        " ".join(h.lower().split()) for h in headings_out
    }
    for sec in sections_out:
        for p in sec.get("paragraphs", []):
            already_captured.add(" ".join(p.lower().split()))
        for li in sec.get("list_items", []):
            already_captured.add(" ".join(li.lower().split()))

    desc_lines: list[str] = []
    for text_key in ("pageDescription", "textContent", "bodyText", "mainText", "fullText"):
        raw_txt = rec.get(text_key)
        if isinstance(raw_txt, str) and raw_txt.strip():
            for line in raw_txt.splitlines():
                line = line.strip()
                norm_line = " ".join(line.lower().split())
                if line and not _is_noise_text(line) and norm_line not in already_captured:
                    already_captured.add(norm_line)
                    desc_lines.append(line)

    # Tight cap when structured sections already carry the page body; wider cap only if sections is empty
    summary_cap = 2500 if sections_out else 6000
    summary_text = " | ".join(desc_lines)[:summary_cap]

    return {
        "headings": headings_out,
        "paragraphs": paragraphs_out,
        "sections": sections_out,
        "table_headers": table_headers_out,
        "breadcrumbs": breadcrumbs_out,
        "buttons": buttons_out,
        "form_fields": form_fields_out,
        "summary_text": summary_text,
    }


# --- Liferay OpenAPI v2.0 Detection & Normalization ---

def is_liferay_openapi_json(raw: Any) -> bool:
    if not isinstance(raw, dict):
        return False
    if any(k in raw for k in ("endpoints", "apis", "modules", "paths")):
        return False
    return isinstance(raw.get("api"), dict) and isinstance(raw.get("resources"), list)


def compact_schema_object(schema_obj: dict[str, Any], max_props: int = 30) -> dict[str, Any]:
    if not isinstance(schema_obj, dict):
        return {}
    out: dict[str, Any] = {}
    if schema_obj.get("type"):
        out["type"] = schema_obj["type"]
    if schema_obj.get("description"):
        out["description"] = str(schema_obj["description"])[:200]
    if schema_obj.get("required"):
        out["required"] = list(schema_obj["required"])[:max_props]

    props = schema_obj.get("properties")
    if isinstance(props, dict) and props:
        compact_props: dict[str, Any] = {}
        for idx, (pname, pval) in enumerate(props.items()):
            if idx >= max_props:
                compact_props["_truncated"] = f"+{len(props) - max_props} more properties"
                break
            if not isinstance(pval, dict):
                continue
            p_entry: dict[str, Any] = {}
            if "$ref" in pval:
                p_entry["ref"] = pval["$ref"]
            elif pval.get("type"):
                p_entry["type"] = pval["type"]
            if pval.get("format"):
                p_entry["format"] = pval["format"]
            if isinstance(pval.get("items"), dict):
                items = pval["items"]
                if "$ref" in items:
                    p_entry["itemsRef"] = items["$ref"]
                elif items.get("type"):
                    p_entry["itemsType"] = items["type"]
            if pval.get("readOnly"):
                p_entry["readOnly"] = True
            if pval.get("description"):
                p_entry["description"] = str(pval["description"])[:120]
            compact_props[pname] = p_entry
        out["properties"] = compact_props
    return out


def _compact_liferay_openapi_json(raw: dict[str, Any], category: str, stem: str) -> dict[str, Any]:
    api_meta = raw.get("api") or {}
    resources = raw.get("resources") or []

    method_counts: Counter[str] = Counter()
    group_stats: dict[tuple[str, str], dict[str, Any]] = {}

    for res in resources:
        if not isinstance(res, dict):
            continue
        api_name = (res.get("apiName") or "Unclassified").strip() or "Unclassified"
        api_ver = (res.get("apiVersion") or "Unknown").strip() or "Unknown"
        key = (api_name, api_ver)
        if key not in group_stats:
            group_stats[key] = {
                "apiName": api_name,
                "apiVersion": api_ver,
                "resourceCount": 0,
                "operationCount": 0,
                "resources": [],
                "samplePaths": [],
            }
        entry = group_stats[key]
        entry["resourceCount"] += 1
        res_name = (res.get("resourceName") or "").strip()
        if res_name and len(entry["resources"]) < 15:
            entry["resources"].append(res_name)

        for op in res.get("operations") or []:
            if not isinstance(op, dict):
                continue
            entry["operationCount"] += 1
            method = (op.get("method") or "GET").upper()
            method_counts[method] += 1
            path = op.get("path", "")
            if path and len(entry["samplePaths"]) < 5 and path not in entry["samplePaths"]:
                entry["samplePaths"].append(path)

    api_groups = sorted(
        group_stats.values(),
        key=lambda g: (-g["operationCount"], g["apiName"], g["apiVersion"]),
    )

    summary = {
        "format": "liferay-openapi-v2",
        "documentVersion": raw.get("documentVersion", ""),
        "generatedAt": raw.get("generatedAt", ""),
        "openApiVersion": api_meta.get("openApiVersion", ""),
        "servers": api_meta.get("servers", []),
        "apiGroupCount": len(api_groups),
        "resourceCount": raw.get("resourceCount", len(resources)),
        "operationCount": raw.get("operationCount", sum(method_counts.values())),
        "schemaCount": raw.get("schemaCount", len(raw.get("schemas") or {})),
        "relationshipCount": raw.get("relationshipCount", len(raw.get("relationships") or {})),
        "parameterCount": len(raw.get("parameters") or {}),
        "operationsByMethod": dict(method_counts.most_common()),
    }

    title = (api_meta.get("title") or "").strip() or stem.replace("-", " ").replace("_", " ").title()

    return {
        "category": category,
        "title": title,
        "summary": summary,
        "client_extensions": [],
        "java_classes": [],
        "raw_content": {
            "api": api_meta,
            "apiGroups": api_groups,
        },
    }


# --- Technical Source-Code AST Compaction Helpers ---

def _extract_repo_module(file_path: str) -> str:
    clean = re.sub(r"^file://", "", (file_path or "").strip()).replace("\\", "/")
    norm = "/" + clean.lstrip("/")
    for marker in ("/modules/", "/client-extensions/", "/packages/", "/configs/", "/scripts/", "/groovy/", "/tools/"):
        if marker in norm:
            rel = marker.lstrip("/") + norm.split(marker, 1)[1]
            parts = [p for p in rel.split("/") if p]
            if parts[0] in ("modules", "client-extensions") and len(parts) >= 3:
                return "/".join(parts[:3])
            return "/".join(parts[:2]) if len(parts) >= 2 else parts[0]
    parts = [p for p in clean.split("/") if p]
    return "/".join(parts[:2]) if len(parts) >= 2 else (parts[0] if parts else "root")


def _rank_method_role(m: dict[str, Any]) -> tuple[int, str]:
    """Rank methods by architectural importance: REST -> @Meta.AD -> OSGi lifecycle -> @Reference -> public -> other."""
    anns = set(str(a) for a in (m.get("annotations") or []))
    name = str(m.get("methodName") or "")
    if anns & {"Path", "javax.ws.rs.Path", "GET", "POST", "PUT", "PATCH", "DELETE"}:
        return (0, name)
    if "Meta.AD" in anns:
        return (1, name)
    if anns & {"Activate", "Modified", "Deactivate"}:
        return (2, name)
    if "Reference" in anns:
        return (3, name)
    if m.get("accessModifier") == "public":
        # Push simple bean getters/setters below substantive business methods
        if re.match(r"^(?:get|set|is)[A-Z]", name) and not (m.get("parameters") or []):
            return (5, name)
        return (4, name)
    return (6, name)


def _format_method_signature(m: dict[str, Any]) -> str:
    name = str(m.get("methodName") or "")
    params = [str(p).strip() for p in (m.get("parameters") or []) if p]
    param_str = ", ".join(params[:4]) + (", ..." if len(params) > 4 else "")
    ret = str(m.get("returnType") or "void").strip()
    anns = [str(a) for a in (m.get("annotations") or []) if a and a != "Override"]
    ann_prefix = f"@{anns[0]} " if anns else ""
    return f"{ann_prefix}{name}({param_str}) -> {ret}"


def _extract_module_external_imports(imports: list[Any], pkg_set: set[str]) -> None:
    for imp in imports:
        s = str(imp or "").strip()
        if not s:
            continue
        if any(s.startswith(pref) for pref in EXTERNAL_IMPORT_PREFIXES):
            parts = s.split(".")
            pkg_set.add(".".join(parts[:3]) if len(parts) >= 3 else s)


def _compact_java_analysis(
    java_analysis: dict[str, Any],
    max_per_module: int = 12,
    max_methods_per_class: int = 8,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """
    Compact javaAnalysis per Java/Liferay architect feedback:
    - Drop 65 MB line-level `dependencies`, retain class `relationships` & `@Reference` / `@Context` fields.
    - Deduplicate external framework `imports` at the module level.
    - Separate `@Generated` classes into per-module `apiContracts` (*Resource) and `dtoModels` vs boilerplate.
    - Use per-module quotas (`max_per_module`) so all 30 modules stay represented.
    - Rank methods by architectural role and preserve parameter + return types.
    """
    classes = java_analysis.get("classes") or []
    total_java_files = java_analysis.get("totalJavaFiles", len(classes))
    total_classes = java_analysis.get("totalClasses", len(classes))

    if not isinstance(classes, list) or not classes:
        return (
            {"totalJavaFiles": total_java_files, "totalClasses": total_classes},
            [],
        )

    class_type_counts: Counter[str] = Counter()
    annotation_counts: Counter[str] = Counter()
    module_stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "total": 0,
            "custom": 0,
            "generated": 0,
            "components": 0,
            "restResources": 0,
            "osgiConfigs": 0,
            "apiContracts": [],
            "dtoModels": [],
            "externalFrameworks": set(),
        }
    )

    by_module_ranked: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    generated_count = 0

    for cls in classes:
        if not isinstance(cls, dict):
            continue
        anns = [str(a) for a in (cls.get("annotations") or []) if a]
        ann_set = set(anns)
        is_generated = "Generated" in ann_set
        if is_generated:
            generated_count += 1

        ctype = str(cls.get("classType") or "CLASS")
        class_type_counts[ctype] += 1
        for a in anns:
            annotation_counts[a] += 1

        mod = _extract_repo_module(str(cls.get("filePath") or ""))
        mstat = module_stats[mod]
        mstat["total"] += 1
        mstat["generated" if is_generated else "custom"] += 1
        if "Component" in ann_set:
            mstat["components"] += 1
        if "Path" in ann_set or "javax.ws.rs.Path" in ann_set:
            mstat["restResources"] += 1
        if "Meta.OCD" in ann_set:
            mstat["osgiConfigs"] += 1

        _extract_module_external_imports(cls.get("imports") or [], mstat["externalFrameworks"])

        cname = str(cls.get("className") or "")
        if is_generated:
            if "Resource" in cname and ctype == "INTERFACE" and len(mstat["apiContracts"]) < 12:
                mstat["apiContracts"].append(cname)
            elif (ann_set & {"GraphQLName", "XmlRootElement"}) and len(mstat["dtoModels"]) < 15:
                mstat["dtoModels"].append(cname)
            continue

        # Tier ranking for custom classes
        if ann_set & {"Path", "javax.ws.rs.Path", "RestController"}:
            priority = 0
        elif ann_set & {"Meta.OCD", "ExtendedObjectClassDefinition"}:
            priority = 1
        elif ann_set & {"Component", "Service", "Configuration"}:
            priority = 2
        else:
            priority = 3

        # Extract @Reference / @Context service injections and non-trivial fields
        injected_services: list[str] = []
        key_fields: list[str] = []
        for fld in cls.get("fields") or []:
            if not isinstance(fld, dict):
                continue
            fname = str(fld.get("fieldName") or "").strip()
            ftype = str(fld.get("fieldType") or "").strip()
            fanns = set(str(a) for a in (fld.get("annotations") or []))
            if not fname or not ftype:
                continue
            if fanns & {"Reference", "Context"}:
                injected_services.append(f"{fname}: {ftype}")
            elif len(key_fields) < 6 and fld.get("accessModifier") in ("public", "protected"):
                key_fields.append(f"{fname}: {ftype}")

        # Extract class inheritance / implemented interfaces
        rels_raw = cls.get("relationships") if isinstance(cls.get("relationships"), dict) else {}
        rel_summary: dict[str, Any] = {}
        if rels_raw.get("extendedClass"):
            rel_summary["extends"] = rels_raw["extendedClass"]
        impls = [x for x in (rels_raw.get("implementedInterfaces") or []) if x and x != "Serializable"]
        if impls:
            rel_summary["implements"] = impls[:6]

        # Role-rank methods and keep full parameter + return type signatures
        raw_methods = [m for m in (cls.get("methods") or []) if isinstance(m, dict) and m.get("methodName")]
        raw_methods.sort(key=_rank_method_role)
        key_methods = [_format_method_signature(m) for m in raw_methods[:max_methods_per_class]]

        compact_cls: dict[str, Any] = {
            "className": cname,
            "classType": ctype,
            "module": mod,
            "packageName": cls.get("packageName", ""),
            "annotations": [a for a in anns if a in ARCHITECTURAL_JAVA_ANNOTATIONS][:8],
            "methodCount": len(raw_methods),
            "keyMethods": key_methods,
        }
        if injected_services:
            compact_cls["injectedServices"] = injected_services[:12]
        if key_fields:
            compact_cls["keyFields"] = key_fields
        if rel_summary:
            compact_cls["relationships"] = rel_summary

        by_module_ranked[mod].append((priority, compact_cls))

    # Per-module quota guarantees all 30 modules are represented fairly
    selected_classes: list[dict[str, Any]] = []
    for mod in sorted(by_module_ranked.keys()):
        ranked = sorted(by_module_ranked[mod], key=lambda item: (item[0], item[1]["className"]))
        selected_classes.extend(item[1] for item in ranked[:max_per_module])

    # Serialize sets -> sorted lists in module_stats
    clean_modules: dict[str, dict[str, Any]] = {}
    for mod, stats in sorted(module_stats.items(), key=lambda kv: (-kv[1]["total"], kv[0])):
        entry: dict[str, Any] = {
            "total": stats["total"],
            "custom": stats["custom"],
            "generated": stats["generated"],
            "components": stats["components"],
            "restResources": stats["restResources"],
            "osgiConfigs": stats["osgiConfigs"],
        }
        if stats["apiContracts"]:
            entry["apiContracts"] = sorted(stats["apiContracts"])
        if stats["dtoModels"]:
            entry["dtoModels"] = sorted(stats["dtoModels"])
        if stats["externalFrameworks"]:
            entry["externalFrameworks"] = sorted(stats["externalFrameworks"])[:10]
        clean_modules[mod] = entry

    java_summary = {
        "totalJavaFiles": total_java_files,
        "totalClasses": total_classes,
        "customClasses": len(classes) - generated_count,
        "generatedClasses": generated_count,
        "classTypes": dict(class_type_counts),
        "topAnnotations": dict(annotation_counts.most_common(15)),
        "modules": clean_modules,
        "includedCustomClassCount": len(selected_classes),
    }
    return java_summary, selected_classes


def _compact_python_analysis(items: list[Any], max_files: int = 80) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items[:max_files]:
        if not isinstance(item, dict):
            continue
        funcs_raw = item.get("functions") or []
        func_names: list[str] = []
        for fn in funcs_raw[:12]:
            if isinstance(fn, dict):
                name = fn.get("name") or fn.get("functionName") or ""
                if name:
                    func_names.append(str(name))
            elif isinstance(fn, str) and fn:
                func_names.append(fn)

        env_vars = item.get("environmentVariables") or []
        docs = item.get("docstrings") or []
        first_doc = ""
        if isinstance(docs, list) and docs:
            first_doc = str(docs[0])[:180]
        elif isinstance(docs, str):
            first_doc = docs[:180]

        entry: dict[str, Any] = {
            "module": _extract_repo_module(str(item.get("filePath") or "")),
            "moduleName": item.get("moduleName", ""),
            "lineCount": item.get("lineCount", 0),
            "functionCount": len(funcs_raw),
            "functions": func_names,
        }
        if env_vars:
            entry["environmentVariables"] = env_vars[:20]
        if first_doc:
            entry["summary"] = first_doc
        out.append(entry)
    return out


def _compact_configuration_analysis(items: list[Any], max_files: int = 80) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items[:max_files]:
        if not isinstance(item, dict):
            continue
        keys = item.get("keys") or []
        out.append({
            "environment": item.get("environment", ""),
            "filePath": _extract_repo_module(str(item.get("filePath") or "")) + "/" + Path(str(item.get("filePath") or "")).name,
            "fileType": item.get("fileType", ""),
            "status": item.get("status", ""),
            "keyCount": len(keys) if isinstance(keys, list) else 0,
            "keys": keys[:25] if isinstance(keys, list) else [],
        })
    return out


def _compact_env_var_references(items: list[Any]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for item in items:
        if not isinstance(item, dict):
            continue
        ref = str(item.get("reference") or "").strip()
        fp = str(item.get("filePath") or "").strip()
        if not ref:
            continue
        short_fp = _extract_repo_module(fp) + "/" + Path(fp).name if fp else ""
        if short_fp and short_fp not in grouped[ref] and len(grouped[ref]) < 10:
            grouped[ref].append(short_fp)
    return dict(sorted(grouped.items()))


def compact_technical_json(raw: dict[str, Any], category: str, stem: str) -> dict[str, Any]:
    """Summarize large repo-scan technical JSONs and Liferay OpenAPI JSONs without blowing token limits."""
    if is_liferay_openapi_json(raw):
        return _compact_liferay_openapi_json(raw, category, stem)

    summary: dict[str, Any] = {}
    if isinstance(raw.get("fileDiscovery"), dict):
        fd = raw["fileDiscovery"]
        cat_files = fd.get("categorizedFiles") or {}
        file_counts_by_type = fd.get("fileCountsByType") or {}

        if isinstance(file_counts_by_type, dict) and file_counts_by_type:
            lang_counts = {str(k): int(v) for k, v in file_counts_by_type.items() if v}
        else:
            lang_counts = {k: len(v) for k, v in cat_files.items() if isinstance(v, list) and v}

        module_counter: Counter[str] = Counter()
        for paths in cat_files.values():
            if not isinstance(paths, list):
                continue
            for p in paths:
                if not isinstance(p, str):
                    continue
                if "client-extensions/" in p:
                    rel = p.split("client-extensions/", 1)[1]
                    parts = rel.split("/")
                    mod = "client-extensions/" + ("/".join(parts[:2]) if len(parts) >= 2 else parts[0])
                    module_counter[mod] += 1
                elif "modules/" in p:
                    rel = p.split("modules/", 1)[1]
                    parts = rel.split("/")
                    mod = "modules/" + ("/".join(parts[:2]) if len(parts) >= 2 else parts[0])
                    module_counter[mod] += 1

        summary = {
            "totalFiles": fd.get("totalFiles", sum(lang_counts.values())),
            "filesByLanguage": lang_counts,
        }
        if module_counter:
            summary["modulesDiscovered"] = dict(module_counter.most_common(50))

    client_extensions: list[dict[str, Any]] = []
    for ext in raw.get("clientExtensionAnalysis") or []:
        if not isinstance(ext, dict):
            continue
        configs = []
        for cfg in ext.get("configurations") or []:
            if not isinstance(cfg, dict):
                continue
            props = cfg.get("properties") or {}
            configs.append({
                "key": cfg.get("configurationKey", ""),
                "name": cfg.get("name", ""),
                "type": cfg.get("type", ""),
                "friendlyURLMapping": props.get("friendlyURLMapping", ""),
                "scopes": props.get("scopes", []),
                "pid": props.get("pid", ""),
            })
        frontend_files = ext.get("frontendFiles") or []
        entry: dict[str, Any] = {
            "extensionName": ext.get("extensionName", ""),
            "configurations": configs,
            "assemble": ext.get("assemble", []),
        }
        if isinstance(frontend_files, list) and frontend_files:
            entry["frontendFileCount"] = len(frontend_files)
        client_extensions.append(entry)

    java_classes: list[dict[str, Any]] = []
    if isinstance(raw.get("javaAnalysis"), dict):
        java_summary, java_classes = _compact_java_analysis(raw["javaAnalysis"])
        summary["javaSummary"] = java_summary

    extra_raw: dict[str, Any] = {}
    if isinstance(raw.get("pythonAnalysis"), list) and raw["pythonAnalysis"]:
        extra_raw["pythonServices"] = _compact_python_analysis(raw["pythonAnalysis"])
    if isinstance(raw.get("configurationAnalysis"), list) and raw["configurationAnalysis"]:
        extra_raw["configurations"] = _compact_configuration_analysis(raw["configurationAnalysis"])
    if isinstance(raw.get("environmentVariableReferences"), list) and raw["environmentVariableReferences"]:
        extra_raw["environmentVariables"] = _compact_env_var_references(raw["environmentVariableReferences"])

    handled_keys = {
        "fileDiscovery",
        "javaAnalysis",
        "clientExtensionAnalysis",
        "pythonAnalysis",
        "configurationAnalysis",
        "environmentVariableReferences",
    } | IGNORED_TECHNICAL_KEYS

    for k, v in raw.items():
        if k not in handled_keys and v:
            extra_raw[k] = v

    title = stem.replace("-", " ").replace("_", " ").title()
    if re.fullmatch(r"(?:response|technical)(?:\s*\d+)?", stem.strip(), re.IGNORECASE):
        title = f"{category.title()} Overview"

    return {
        "category": category,
        "title": title,
        "summary": summary,
        "client_extensions": client_extensions,
        "java_classes": java_classes,
        "raw_content": extra_raw,
    }


# ===========================================================================
# Technical Analysis v2 (4-File Suite: repository, modules, client-extensions, fragments)
# ===========================================================================

def _format_js_param(p: Any) -> str:
    if isinstance(p, str):
        return p
    if not isinstance(p, dict):
        return str(p)
    if p.get("kind") in ("OBJECT_DESTRUCTURING", "ARRAY_DESTRUCTURING"):
        props = [str(x) for x in (p.get("properties") or [])[:10]]
        inner = ", ".join(props)
        if len(p.get("properties") or []) > 10:
            inner += ", ..."
        br = f"{{{inner}}}" if p.get("kind") == "OBJECT_DESTRUCTURING" else f"[{inner}]"
        if p.get("type"):
            br += f": {p['type']}"
        if p.get("defaultValue"):
            br += f" = {p['defaultValue']}"
        return br
    s = str(p.get("name") or "arg")
    if p.get("type"):
        s += f": {p['type']}"
    if p.get("defaultValue"):
        s += f" = {p['defaultValue']}"
    return s


def _summarize_flow_ops(flow: list[Any], max_steps: int = 10) -> list[str]:
    """Extract high-signal execution steps (calls, state updates, throws, returns) from flow AST."""
    out: list[str] = []
    def _walk(steps: list[Any]) -> None:
        for st in steps:
            if len(out) >= max_steps or not isinstance(st, dict):
                return
            op = st.get("op", "")
            expr = str(st.get("expr") or "")[:110]
            if op == "call" and expr:
                prefix = "await " if st.get("await") else ""
                into = f"{st['into']} = " if st.get("into") else ""
                out.append(f"{into}{prefix}{expr}")
            elif op == "state" and st.get("state"):
                out.append(f"setState({st['state']}) <- {expr[:60]}")
            elif op == "throw" and expr:
                out.append(f"throw {expr}")
            elif op == "return" and expr and expr != "( <JSX> )":
                out.append(f"return {expr[:80]}")
            for branch in ("body", "then", "else", "catch"):
                sub = st.get(branch)
                if isinstance(sub, list) and len(out) < max_steps:
                    _walk(sub)
    _walk(flow)
    return out


def compact_config_files_v2(cfg_list: list[Any], max_files: int = 80) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in cfg_list or []:
        if not isinstance(item, dict):
            continue
        status = item.get("status", "")
        if status in ("EMPTY", "NO_KEYS") and not item.get("references"):
            continue
        key_details = []
        for kd in (item.get("keyDetails") or [])[:25]:
            if not isinstance(kd, dict):
                continue
            entry: dict[str, Any] = {"name": kd.get("name", "")}
            if kd.get("description"):
                entry["description"] = str(kd["description"])[:300]
            if kd.get("sensitive"):
                entry["sensitive"] = True
            key_details.append(entry)
        rec: dict[str, Any] = {
            "filePath": item.get("filePath", ""),
            "fileType": item.get("fileType", ""),
            "environment": item.get("environment", ""),
            "keys": (item.get("keys") or [])[:25],
        }
        if key_details and any("description" in k or "sensitive" in k for k in key_details):
            rec["keyDetails"] = key_details
        if item.get("references"):
            rec["references"] = item["references"][:10]
        out.append(rec)
        if len(out) >= max_files:
            break
    return out


def compact_frontend_file_v2(entry: dict[str, Any], max_functions: int = 20) -> dict[str, Any] | None:
    """Compact a v2 frontendAnalysis / frontendFiles entry while keeping components, hooks, functions, APIs, and routing."""
    if not isinstance(entry, dict) or entry.get("failed"):
        return None
    fp = str(entry.get("filePath") or "")
    if _is_ignored_source_file(fp):
        return None

    ie = entry.get("importExportAnalysis") or {}
    ext_imports: list[str] = []
    rel_imports: list[str] = []
    for imp in ie.get("imports") or []:
        if not isinstance(imp, dict):
            continue
        src = str(imp.get("source") or "")
        if not src or src.endswith((".css", ".scss")):
            continue
        if src.startswith("."):
            rel_imports.append(src)
        else:
            ext_imports.append(src)
    exports: list[str] = []
    for exp in ie.get("exports") or []:
        if isinstance(exp, dict):
            exports.extend(str(n) for n in (exp.get("names") or []) if n != "*")

    # Functions: prioritize exported + named non-callback functions
    raw_fns = (entry.get("functionAnalysis") or {}).get("functions") or []
    funcs: list[dict[str, Any]] = []
    for fn in raw_fns:
        if not isinstance(fn, dict):
            continue
        name = fn.get("name") or ""
        fn_id = str(fn.get("id") or "")
        if not name or "<callback@" in fn_id or "<anonymous@" in fn_id:
            continue
        f_rec: dict[str, Any] = {
            "name": name,
            "parameters": [_format_js_param(p) for p in (fn.get("parameters") or [])],
        }
        if fn.get("returnType"):
            f_rec["returnType"] = fn["returnType"]
        if fn.get("async"):
            f_rec["async"] = True
        if fn.get("exported"):
            f_rec["exported"] = True
        if fn.get("component"):
            f_rec["component"] = fn["component"]
        if fn.get("calls"):
            f_rec["calls"] = [str(c)[:80] for c in fn["calls"][:10]]
        if fn.get("reads"):
            f_rec["reads"] = fn["reads"][:10]
        if fn.get("writes"):
            f_rec["writes"] = fn["writes"][:10]
        flow = _summarize_flow_ops(fn.get("flow") or [], max_steps=6)
        if flow:
            f_rec["flow"] = flow
        funcs.append(f_rec)
        if len(funcs) >= max_functions:
            break

    ra = entry.get("reactAnalysis") or {}
    components = []
    for comp in (ra.get("components") or [])[:12]:
        if not isinstance(comp, dict):
            continue
        c_rec: dict[str, Any] = {
            "name": comp.get("name", ""),
            "props": (comp.get("props") or [])[:15],
        }
        if comp.get("state"):
            c_rec["state"] = [
                {"name": s.get("name"), "hook": s.get("hook"), "initial": str(s.get("initialValue", ""))[:40]}
                for s in comp["state"][:10] if isinstance(s, dict)
            ]
        if comp.get("renders"):
            c_rec["renders"] = sorted({r.get("component", "") for r in comp["renders"] if isinstance(r, dict) and r.get("component")})[:15]
        if comp.get("derived"):
            c_rec["derived"] = [d.get("name") for d in comp["derived"][:10] if isinstance(d, dict) and d.get("name")]
        components.append(c_rec)

    custom_hooks = [
        {"name": h.get("name"), "hooksUsed": h.get("hooksUsed", [])}
        for h in (ra.get("customHooks") or [])[:10] if isinstance(h, dict)
    ]
    hooks_used = sorted({
        h.get("name", "") for h in (ra.get("hooks") or []) if isinstance(h, dict) and h.get("name")
    })
    api_calls = [
        {
            "owner": a.get("owner", ""),
            "method": a.get("method", "GET"),
            "endpoint": str(a.get("endpoint", ""))[:140],
            "client": a.get("client", ""),
            **({"errorHandling": a["errorHandling"]} if a.get("errorHandling") else {}),
            **({"body": str(a["body"])[:80]} if a.get("body") else {}),
        }
        for a in (ra.get("apiInteractions") or [])[:20] if isinstance(a, dict)
    ]
    routes = ra.get("routes") or ra.get("routing") or []

    if not (funcs or components or custom_hooks or api_calls or routes or exports):
        return None

    res: dict[str, Any] = {"filePath": fp}
    if exports:
        res["exports"] = sorted(set(exports))[:25]
    if ext_imports:
        res["externalImports"] = sorted(set(ext_imports))[:15]
    if rel_imports:
        res["internalImports"] = sorted(set(rel_imports))[:15]
    if components:
        res["reactComponents"] = components
    if custom_hooks:
        res["customHooks"] = custom_hooks
    if hooks_used:
        res["hooksUsed"] = hooks_used
    if api_calls:
        res["apiInteractions"] = api_calls
    if routes:
        res["routes"] = routes[:15]
    if funcs:
        res["functions"] = funcs
    return res


def compact_module_analysis_v2(mod: dict[str, Any]) -> dict[str, Any]:
    roles = mod.get("roles") or {}
    role_counts: Counter[str] = Counter()
    for rlist in roles.values():
        if isinstance(rlist, list):
            for r in rlist:
                role_counts[str(r)] += 1
    rels = []
    seen_rel: set[tuple[str, str, str]] = set()
    for r in mod.get("relationships") or []:
        if not isinstance(r, dict):
            continue
        key = (str(r.get("from", "")), str(r.get("to", "")), str(r.get("type", "")))
        if key in seen_rel:
            continue
        seen_rel.add(key)
        entry = {"from": key[0], "to": key[1], "type": key[2]}
        if r.get("module"):
            entry["targetModule"] = r["module"]
        rels.append(entry)
        if len(rels) >= 35:
            break
    out: dict[str, Any] = {
        "modulePath": mod.get("modulePath", ""),
        "rootEvidence": mod.get("rootEvidence", ""),
        "fileCount": len(mod.get("files") or []),
    }
    if mod.get("entryPoints"):
        out["entryPoints"] = mod["entryPoints"][:10]
    if role_counts:
        out["roleCounts"] = dict(role_counts)
    if mod.get("externalDependencies"):
        out["externalDependencies"] = mod["externalDependencies"][:30]
    if rels:
        out["relationships"] = rels
    if mod.get("apiEndpoints"):
        out["apiEndpoints"] = mod["apiEndpoints"][:25]
    return out


def compact_java_class_detailed_v2(c: dict[str, Any], max_methods: int = 12) -> dict[str, Any]:
    """Preserve full developer-oriented Java class metadata: inputs, return types, DI, relationships, internal deps."""
    fm = c.get("fileMetadata") or {}
    ann_list = [str(a) for a in (c.get("annotations") or [])]

    injected = []
    other_fields = []
    for f in c.get("fields") or []:
        if not isinstance(f, dict):
            continue
        f_anns = [str(a) for a in (f.get("annotations") or [])]
        if any(k in a for a in f_anns for k in ("Reference", "Context", "Inject", "Autowired")):
            injected.append(f"{f.get('fieldType', '?')} {f.get('fieldName', '?')}")
        elif len(other_fields) < 6 and "static" not in (f.get("modifiers") or []):
            other_fields.append(f"{f.get('fieldType', '?')} {f.get('fieldName', '?')}")

    constructors = []
    for ctor in (c.get("constructors") or [])[:4]:
        if isinstance(ctor, dict):
            constructors.append({
                "parameters": [str(p) for p in (ctor.get("parameters") or [])],
            })

    raw_methods = [m for m in (c.get("methods") or []) if isinstance(m, dict)]
    ranked = sorted(raw_methods, key=_rank_method_role)[:max_methods]
    methods = []
    for m in ranked:
        m_rec: dict[str, Any] = {
            "name": m.get("methodName", ""),
            "parameters": [str(p) for p in (m.get("parameters") or [])],
            "returnType": m.get("returnType", "void"),
        }
        m_anns = [str(a) for a in (m.get("annotations") or []) if str(a) != "Override"]
        if m_anns:
            m_rec["annotations"] = m_anns
        methods.append(m_rec)

    # Extract ONLY internal project dependencies (drops 40 MB of stdlib/@Override noise)
    internal_deps: set[str] = set()
    for dep in c.get("dependencies") or []:
        if isinstance(dep, dict) and dep.get("dependencyCategory") == "INTERNAL_PROJECT":
            dn = dep.get("dependencyName")
            if dn:
                internal_deps.add(str(dn))
    for imp in c.get("imports") or []:
        if isinstance(imp, dict) and imp.get("dependencyCategory") == "INTERNAL_PROJECT":
            inm = imp.get("importName")
            if inm:
                internal_deps.add(str(inm))

    rels = c.get("relationships") or {}
    rec: dict[str, Any] = {
        "className": c.get("className", ""),
        "packageName": c.get("packageName", ""),
        "classType": c.get("classType", "CLASS"),
        "filePath": fm.get("relativePath", ""),
    }
    if ann_list:
        rec["annotations"] = ann_list
    if rels.get("extendedClass"):
        rec["extends"] = rels["extendedClass"]
    if rels.get("implementedInterfaces"):
        rec["implements"] = rels["implementedInterfaces"]
    if injected:
        rec["injectedServices"] = injected[:15]
    if constructors:
        rec["constructors"] = constructors
    if methods:
        rec["methods"] = methods
    if internal_deps:
        rec["internalDependencies"] = sorted(internal_deps)[:15]
    return rec


def compact_repository_analysis_v2(repo_raw: dict[str, Any]) -> dict[str, Any]:
    """Compact repository-analysis.json for the top-level Architecture & Repository Overview MDX."""
    shared_frontend = []
    for fe in repo_raw.get("frontendAnalysis") or []:
        cf = compact_frontend_file_v2(fe, max_functions=12)
        if cf:
            shared_frontend.append(cf)

    workspace_modules = [
        compact_module_analysis_v2(m)
        for m in (repo_raw.get("moduleAnalysis") or [])
        if isinstance(m, dict) and m.get("modulePath") != "."
    ]

    tools_java = [
        compact_java_class_detailed_v2(c, max_methods=10)
        for c in ((repo_raw.get("javaAnalysis") or {}).get("classes") or [])
        if isinstance(c, dict)
    ]

    return {
        "title": "Architecture and Repository Overview",
        "category": "architecture",
        "repositoryInfo": repo_raw.get("repositoryInfo") or {},
        "fileDiscovery": {
            "totalFiles": (repo_raw.get("fileDiscovery") or {}).get("totalFiles", 0),
            "fileCountsByType": (repo_raw.get("fileDiscovery") or {}).get("fileCountsByType") or {},
        },
        "detailedAnalysisGroups": [
            {
                "groupName": g.get("groupName"),
                "sourceFolders": g.get("sourceFolders"),
                "analysisSummary": g.get("analysisSummary"),
            }
            for g in (repo_raw.get("detailedAnalysisReferences") or []) if isinstance(g, dict)
        ],
        "gradleAnalysis": repo_raw.get("gradleAnalysis") or {},
        "configurationFiles": compact_config_files_v2(repo_raw.get("configurationFiles") or [], max_files=40),
        "toolsJavaClasses": tools_java,
        "sharedPackages": workspace_modules,
        "sharedPackageFiles": shared_frontend[:25],
    }


def extract_modules_analysis_v2(modules_raw: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return (overview_payload, list_of_per_module_payloads) from modules-analysis.json (1 page per real OSGi module)."""
    classes = (modules_raw.get("javaAnalysis") or {}).get("classes") or []
    by_mod: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in classes:
        if not isinstance(c, dict):
            continue
        fp = (c.get("fileMetadata") or {}).get("relativePath", "")
        mod = _extract_repo_module(fp)
        by_mod[mod].append(c)

    cfg_by_mod: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for cfg in compact_config_files_v2(modules_raw.get("configurationFiles") or [], max_files=250):
        mod = _extract_repo_module(cfg.get("filePath", ""))
        cfg_by_mod[mod].append(cfg)

    fe_by_mod: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fe in modules_raw.get("frontendAnalysis") or []:
        cf = compact_frontend_file_v2(fe, max_functions=10)
        if cf:
            mod = _extract_repo_module(cf.get("filePath", ""))
            fe_by_mod[mod].append(cf)

    module_summaries: list[dict[str, Any]] = []
    module_items: list[dict[str, Any]] = []
    used_slugs: defaultdict[str, set[str]] = defaultdict(lambda: {"index"})  # one slug namespace per folder

    for mod in sorted(by_mod.keys()):
        clist = by_mod[mod]
        custom_classes = []
        generated_count = 0
        api_contracts: list[str] = []
        dto_models: list[str] = []
        ext_pkgs: set[str] = set()
        internal_mod_deps: set[str] = set()

        for c in clist:
            anns = [str(a) for a in (c.get("annotations") or [])]
            is_gen = any("Generated" in a for a in anns)
            cname = c.get("className", "")
            _extract_module_external_imports(c.get("imports") or [], ext_pkgs)
            if is_gen:
                generated_count += 1
                if cname.endswith("Resource") and not cname.startswith("Base"):
                    api_contracts.append(cname)
                elif ".dto." in c.get("packageName", ""):
                    dto_models.append(cname)
                continue
            detailed = compact_java_class_detailed_v2(c, max_methods=12)
            for dep in detailed.get("internalDependencies") or []:
                internal_mod_deps.add(dep.rsplit(".", 1)[0])
            custom_classes.append(detailed)

        def _cls_rank(cl: dict[str, Any]) -> tuple[int, str]:
            anns = " ".join(cl.get("annotations") or [])
            if "Path" in anns or "Resource" in cl.get("className", ""):
                return (0, cl.get("className", ""))
            if "Component" in anns or "Meta.OCD" in anns:
                return (1, cl.get("className", ""))
            if cl.get("injectedServices"):
                return (2, cl.get("className", ""))
            return (3, cl.get("className", ""))

        custom_classes.sort(key=_cls_rank)

        parts = mod.split("/")
        domain = parts[1] if len(parts) >= 3 else "general"
        leaf_name = parts[-1]
        rel_dir = [slugify(p) for p in parts[1:-1]]          # folders between the root and the module
        base_slug = unique_slug(slugify(leaf_name), used_slugs["/".join(rel_dir)])
        page_path = "/".join(rel_dir + [base_slug])

        cfg_names = [c["filePath"].rsplit("/", 1)[-1] for c in cfg_by_mod.get(mod, [])[:8]]
        module_summaries.append({
            "module": mod,
            "name": leaf_name,
            "domain": domain,
            "slug": base_slug,
            "path": page_path,
            "customClasses": len(custom_classes),
            "generatedClasses": generated_count,
            "apiContracts": sorted(set(api_contracts))[:12],
            "dtoCount": len(set(dto_models)),
            "configFiles": cfg_names,
            "externalFrameworks": sorted(ext_pkgs)[:10],
            "internalPackageDeps": sorted(internal_mod_deps)[:10],
        })
        module_items.append({
            "title": leaf_name,
            "slug": base_slug,
            "relDir": rel_dir,
            "path": page_path,
            "domain": domain,
            "module": mod,
            "category": "modules-detail",
            "customClassCount": len(custom_classes),
            "generatedClassCount": generated_count,
            "apiContracts": sorted(set(api_contracts))[:20],
            "dtoModels": sorted(set(dto_models))[:25],
            "configurations": cfg_by_mod.get(mod, [])[:15],
            "frontendFiles": fe_by_mod.get(mod, [])[:10],
            "classes": custom_classes[:35],
        })

    fd = modules_raw.get("fileDiscovery") or {}
    meta = source_section(modules_raw, "modules")
    overview = {
        "title": meta["label"],
        "groupName": meta["name"],
        "sourceFile": meta["sourceFile"],
        "sourceFolder": meta["root"],
        "analysisSummary": meta["summary"],
        "category": "modules-overview",
        "totalModules": len(module_summaries),
        "totalJavaClasses": len(classes),
        "fileCountsByType": fd.get("fileCountsByType") or {},
        "configFileCount": len(modules_raw.get("configurationFiles") or []),
        "frontendModules": [
            compact_module_analysis_v2(m) for m in (modules_raw.get("moduleAnalysis") or []) if isinstance(m, dict)
        ],
        "modules": module_summaries,
    }
    return overview, module_items


def extract_client_extensions_v2(
    cx_raw: dict[str, Any], section_root: str = "client-extensions"
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return (overview_payload, list_of_per_extension_payloads) from client-extensions-analysis.json (1 page per extension).

    Each page is nested in the folders of the extension's `extensionPath` (below `section_root`). If an
    extension has no `extensionPath`, the folders fall back to its module path, then to its name."""
    mod_by_path: dict[str, dict[str, Any]] = {}
    for m in cx_raw.get("moduleAnalysis") or []:
        if isinstance(m, dict) and m.get("modulePath"):
            mod_by_path[str(m["modulePath"]).strip("/")] = compact_module_analysis_v2(m)

    # `extensionName` is only the last folder name; the real folders (e.g. client-extensions/<group>/<name>)
    # are in each module's `modulePath`. Index them by leaf name so an extension can be placed in its folder.
    meta = source_section(cx_raw, section_root)
    section_root = meta["root"]
    dirs_by_leaf: dict[str, list[str]] = {}
    for mp in list(mod_by_path):
        segs = split_section_dirs(f"{mp}/_", section_root)      # folders below the root, leaf included
        if segs:
            dirs_by_leaf.setdefault(segs[-1], segs[:-1])

    overview_rows: list[dict[str, Any]] = []
    extension_items: list[dict[str, Any]] = []
    used_slugs: defaultdict[str, set[str]] = defaultdict(lambda: {"index"})

    for cx in sorted(
        (c for c in (cx_raw.get("clientExtensions") or []) if isinstance(c, dict)),
        key=lambda c: str(c.get("extensionName") or ""),
    ):
        ext_name = str(cx.get("extensionName") or "unnamed").strip("/")
        parts = ext_name.split("/")
        leaf_name = parts[-1]
        ext_path = str(cx.get("extensionPath") or "").strip().strip("/")
        path_dirs = split_section_dirs(f"{ext_path}/_", section_root)[:-1] if ext_path else []
        known_dirs = path_dirs or parts[:-1] or dirs_by_leaf.get(leaf_name, [])
        domain = known_dirs[0] if known_dirs else "general"
        rel_dir = [slugify(p) for p in known_dirs]
        base_slug = unique_slug(slugify(leaf_name), used_slugs["/".join(rel_dir)])
        page_path = "/".join(rel_dir + [base_slug])

        configs = []
        for cfg in cx.get("configurations") or []:
            if not isinstance(cfg, dict):
                continue
            props = cfg.get("properties") or {}
            configs.append({
                "key": cfg.get("configurationKey", ""),
                "name": cfg.get("name", ""),
                "type": cfg.get("type", ""),
                **({"friendlyURLMapping": props["friendlyURLMapping"]} if props.get("friendlyURLMapping") else {}),
                **({"htmlElementName": props["htmlElementName"]} if props.get("htmlElementName") else {}),
                **({"scopes": props["scopes"]} if props.get("scopes") else {}),
                **({"useESM": props["useESM"]} if props.get("useESM") else {}),
            })

        matched_mod = None
        for mp, mv in mod_by_path.items():
            if mp.split("/")[-1] == leaf_name:                  # exact folder-name match first
                matched_mod = mv
                break
        if matched_mod is None:
            for mp, mv in mod_by_path.items():
                if mp.endswith(ext_name) or ext_name in mp:
                    matched_mod = mv
                    break

        fe_files = []
        for fe in cx.get("frontendFiles") or []:
            cf = compact_frontend_file_v2(fe, max_functions=12)
            if cf:
                fe_files.append(cf)

        yaml_types = sorted({c.get("type", "") for c in configs if c.get("type")})
        api_count = len((matched_mod or {}).get("apiEndpoints", []))
        overview_rows.append({
            "extensionName": ext_name,
            "name": leaf_name,
            "domain": domain,
            "slug": base_slug,
            "path": page_path,
            "types": yaml_types,
            "assemble": cx.get("assemble") or [],
            "frontendFileCount": len(fe_files),
            "externalDependencies": (matched_mod or {}).get("externalDependencies", [])[:10],
            "apiEndpointCount": api_count,
        })
        extension_items.append({
            "title": leaf_name,
            "slug": base_slug,
            "relDir": rel_dir,
            "path": page_path,
            "domain": domain,
            "extensionPath": ext_path,
            "extensionName": ext_name,
            "category": "client-extensions-detail",
            "configurations": configs,
            "assemble": cx.get("assemble") or [],
            "moduleArchitecture": matched_mod or {},
            "frontendFiles": fe_files[:25],
        })

    overview = {
        "title": meta["label"],
        "groupName": meta["name"],
        "sourceFile": meta["sourceFile"],
        "sourceFolder": meta["root"],
        "analysisSummary": meta["summary"],
        "category": "client-extensions-overview",
        "totalClientExtensions": len(overview_rows),
        "frontendModuleCount": len(cx_raw.get("moduleAnalysis") or []),
        "configurationFiles": compact_config_files_v2(cx_raw.get("configurationFiles") or [], max_files=20),
        "clientExtensions": overview_rows,
    }
    return overview, extension_items


def _find_hierarchy(raw: dict[str, Any]) -> list[dict[str, Any]] | None:
    for key in TECH_HIERARCHY_KEYS:
        val = raw.get(key)
        if isinstance(val, list) and val and all(isinstance(x, dict) for x in val):
            return val
    return None


def _rel_parts(path: str, section_root: str) -> list[str]:
    """All folders of `path` below the section root (the last segment is kept)."""
    clean = str(path or "").replace("\\", "/")
    parts = [p for p in clean.split("/") if p and p not in (".", "..")]
    if section_root in parts:
        parts = parts[parts.index(section_root) + 1:]
    return parts


def _new_node(name: str, rel: tuple[str, ...], path: str = "", meta: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"name": name, "rel": rel, "path": path, "meta": meta or {}, "children": {}, "records": []}


def _extract_fragments_from_hierarchy(
    frag_raw: dict[str, Any], hierarchy: list[dict[str, Any]], meta: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Folder tree from the analyzer's own hierarchy; analysis records are attached to their node by path.

    Every non-leaf node becomes a folder with a generated directory page; every leaf becomes a page: an
    LLM-written one when analysis exists for it, otherwise a static one built from the hierarchy data.
    Analyzed files that the hierarchy does not list are added to the tree by their own path, so none are lost.
    """
    root_name = meta["root"]
    root = _new_node("", ())
    by_rel: dict[tuple[str, ...], dict[str, Any]] = {(): root}

    def add(n: dict[str, Any], parent: dict[str, Any]) -> None:
        name = str(n.get("name") or "").strip()
        if not name:
            return
        info = {k: n[k] for k in ("displayName", "type", "files", "hasLogic") if k in n}
        rel = parent["rel"] + (name,)
        node = parent["children"].get(name)
        if node is None:
            node = parent["children"][name] = _new_node(name, rel, str(n.get("path") or ""), info)
            by_rel[rel] = node
        else:
            node["meta"].update(info)
        for child in n.get("children") or []:
            if isinstance(child, dict):
                add(child, node)

    for top in hierarchy:
        add(top, root)

    def ensure(rel: tuple[str, ...], path: str) -> dict[str, Any]:
        cur = root
        for i, seg in enumerate(rel):
            nxt = cur["children"].get(seg)
            if nxt is None:
                nxt = cur["children"][seg] = _new_node(seg, rel[: i + 1], path if i == len(rel) - 1 else "")
                by_rel[rel[: i + 1]] = nxt
            cur = nxt
        return cur

    for fe in frag_raw.get("frontendAnalysis") or []:
        if not isinstance(fe, dict):
            continue
        fp = str(fe.get("filePath") or "")
        if not fp or _is_ignored_source_file(fp):
            continue
        cf = compact_frontend_file_v2(fe, max_functions=10)
        if cf is None:
            continue                                    # nothing extractable: the node stays a static page
        item_path = _first_str(fe, TECH_ITEM_PATH_KEYS)
        rel = tuple(_rel_parts(item_path, root_name)) if item_path else tuple(split_section_dirs(fp, root_name))
        if not rel:
            continue
        node = by_rel.get(rel) or ensure(rel, item_path)
        if node["children"]:                            # path points at a folder: keep its files in a child page
            node = ensure(rel + ("(root files)",), "")
        node["records"].append(cf)

    specs: list[dict[str, Any]] = []
    top_rows: list[dict[str, Any]] = []

    def stats_of(node: dict[str, Any]) -> dict[str, int]:
        if not node["children"]:
            return {"leaves": 1, "analyzed": 1 if node["records"] else 0,
                    "records": len(node["records"]), "api": sum(1 for r in node["records"] if r.get("apiInteractions"))}
        tot = {"leaves": 0, "analyzed": 0, "records": 0, "api": 0}
        for kid in node["children"].values():
            for k, v in stats_of(kid).items():
                tot[k] += v
        return tot

    def walk(node: dict[str, Any], dir_slugs: list[str], top: str, position: int) -> None:
        kids = sorted(node["children"].values(), key=lambda n: n["name"].lower())
        used: set[str] = {"index"}
        rows: list[dict[str, Any]] = []
        for i, kid in enumerate(kids):
            slug = unique_slug(slugify(kid["name"]), used)
            pos = i + 2                                         # index.mdx takes position 1
            st = stats_of(kid)
            kid_top = top or kid["name"]
            if kid["children"]:
                walk(kid, dir_slugs + [slug], kid_top, pos)
                rows.append({"name": kid["name"], "kind": "group", "slug": slug, "page": f"{slug}/index.mdx", **st})
                if not top:
                    top_rows.append({
                        "collection": kid["name"], "slug": slug, "path": f"{slug}/index", "layout": "hierarchy",
                        "analyzedJsFiles": st["records"], "apiCallingFiles": st["api"],
                        "fragments": [{}] * st["leaves"],
                    })
                continue
            info = kid["meta"]
            title = str(info.get("displayName") or kid["name"])
            folder_files = [str(f) for f in (info.get("files") or [])]
            rows.append({"name": title, "kind": str(info.get("type") or "fragment"), "slug": slug,
                         "page": f"{slug}.mdx", "files": len(folder_files), "analyzed": bool(kid["records"]), **st})
            if not top:
                top_rows.append({
                    "collection": kid["name"], "slug": slug, "path": slug, "layout": "hierarchy",
                    "analyzedJsFiles": st["records"], "apiCallingFiles": st["api"], "fragments": [{}],
                })
            base = {"relDir": dir_slugs, "slug": slug, "title": title, "position": pos}
            if kid["records"]:
                payload = {"title": title, "category": "fragments-detail", "collection": kid_top,
                           "fragment": kid["name"], "fragments": kid["records"]}
                if kid["path"]:
                    payload["fragmentPath"] = kid["path"]
                if info.get("type"):
                    payload["fragmentType"] = info["type"]
                if folder_files:
                    payload["folderFiles"] = folder_files
                specs.append({**base, "kind": "llm", "payload": payload})
            else:
                specs.append({**base, "kind": "static", "group": kid_top, "name": kid["name"],
                              "path": kid["path"], "type": str(info.get("type") or ""),
                              "files": folder_files, "hierarchyHasLogic": bool(info.get("hasLogic"))})
        if top:                                                 # the section root has its own generated index
            specs.append({"kind": "directory", "relDir": dir_slugs, "slug": "index", "title": node["name"],
                          "position": position, "rows": rows, "stats": stats_of(node)})

    walk(root, [], "", 0)
    overview = {
        "title": meta["label"],
        "groupName": meta["name"],
        "sourceFile": meta["sourceFile"],
        "sourceFolder": meta["root"],
        "analysisSummary": meta["summary"],
        "category": "fragments-overview",
        "layout": "hierarchy",
        "totalFragmentCollections": len(top_rows),
        "collections": top_rows,
    }
    return overview, specs


_NO_LOGIC_NOTE = "no functions, components, hooks, API calls or exports were detected in this file"


def extract_fragments_v2(
    frag_raw: dict[str, Any], section_root: str = "fragments"
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return (overview_payload, list_of_page_specs) from fragments-analysis.json.

    Group and item come from the analyzer's own fields when present (see TECH_GROUP_KEYS / TECH_ITEM_KEYS in
    config), otherwise from the folders of `filePath` below the section root. Every listed source file is kept:
    a file with nothing extractable becomes a small stub record, so its group and item still appear in the docs.
    Per group:
      * small group  -> ONE page, `<group>/index.mdx`
      * large group  -> a generated directory page plus one page per item big enough (TECH_MIN_PAGE_TOKENS);
        the small items share `other-fragments.mdx`.
    Each page spec has `relDir` (folders under the section), `slug`, `title` and `payload`.
    """
    meta = source_section(frag_raw, section_root)
    section_root = meta["root"]

    hierarchy = _find_hierarchy(frag_raw)
    if hierarchy and TECH_FRAGMENT_PAGES != "auto":
        return _extract_fragments_from_hierarchy(frag_raw, hierarchy, meta)

    tree: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    implicit: dict[str, list[tuple[list[str], dict[str, Any]]]] = defaultdict(list)

    for fe in frag_raw.get("frontendAnalysis") or []:
        if not isinstance(fe, dict):
            continue
        fp = str(fe.get("filePath") or "")
        if not fp or _is_ignored_source_file(fp):
            continue
        cf = compact_frontend_file_v2(fe, max_functions=10)
        if cf is None:
            cf = {"filePath": fp, "analysis": "analysis failed" if fe.get("failed") else _NO_LOGIC_NOTE}

        group = _first_str(fe, TECH_GROUP_KEYS)
        if group:                                                   # the analyzer states the structure
            unit = _first_str(fe, TECH_ITEM_KEYS)
            if not unit:
                gp, ip = _first_str(fe, TECH_GROUP_PATH_KEYS), _first_str(fe, TECH_ITEM_PATH_KEYS)
                if gp and ip.startswith(gp + "/"):
                    unit = ip[len(gp) + 1:].split("/")[-1]
            if unit:
                cf = {**cf, "fragment": unit}
            tree[group][unit].append(cf)
        else:                                                       # derive it from the file path
            dirs = split_section_dirs(fp, section_root)
            implicit[dirs[0] if dirs else "general"].append((dirs[1:], cf))

    # Path-derived files: skip "pass-through" folders that every file of a group shares, so the item level is
    # where the paths really diverge. A prefix is only skipped while EVERY file still has a folder below it.
    for col, rows in implicit.items():
        limit = min(len(sub) for sub, _ in rows) - 1
        skip = 0
        while skip < limit and len({tuple(sub[: skip + 1]) for sub, _ in rows}) == 1:
            skip += 1
        for sub, cf in rows:
            unit = sub[skip] if len(sub) > skip else ""
            tree[col][unit].append({**cf, "fragment": unit} if unit else cf)

    overview_rows: list[dict[str, Any]] = []
    page_specs: list[dict[str, Any]] = []
    used_cols: set[str] = set()

    for col in sorted(tree, key=str.lower):
        units = tree[col]
        unit_names = sorted(units, key=str.lower)
        col_slug = unique_slug(slugify(col), used_cols)
        all_files = [f for u in unit_names for f in units[u]]
        single = len(units) <= 1 or estimate_tokens(all_files) <= TECH_SINGLE_PAGE_TOKENS
        row: dict[str, Any] = {
            "collection": col,
            "slug": col_slug,
            "layout": "single" if single else "split",
            "analyzedJsFiles": len(all_files),
            "apiCallingFiles": sum(1 for f in all_files if f.get("apiInteractions")),
            "sampleFragments": [f["filePath"] for f in all_files[:8]],
            "fragments": [],
        }

        def _payload(title: str, fragment: str, files: list[dict[str, Any]]) -> dict[str, Any]:
            p: dict[str, Any] = {"title": title, "category": "fragments-detail", "collection": col, "fragments": files}
            if fragment:
                p["fragment"] = fragment
            return p

        if single:
            page_specs.append({"relDir": [col_slug], "slug": "index", "title": col, "payload": _payload(col, "", all_files)})
            for u in unit_names:
                row["fragments"].append({"name": u or "(group root)", "files": len(units[u]),
                                         "apiCallingFiles": sum(1 for f in units[u] if f.get("apiInteractions")),
                                         "page": "index"})
        else:
            used_units: set[str] = {"index", "other-fragments"}
            small: list[dict[str, Any]] = []
            for u in unit_names:
                files = units[u]
                info = {"name": u or "(group root)", "files": len(files),
                        "apiCallingFiles": sum(1 for f in files if f.get("apiInteractions"))}
                if u and estimate_tokens(files) >= TECH_MIN_PAGE_TOKENS:
                    slug = unique_slug(slugify(u), used_units)
                    page_specs.append({"relDir": [col_slug], "slug": slug, "title": u, "payload": _payload(u, u, files)})
                    info["page"] = slug
                else:
                    small.extend(files)
                    info["page"] = "other-fragments"
                row["fragments"].append(info)
            if small:
                title = f"{col} - other items"
                page_specs.append({"relDir": [col_slug], "slug": "other-fragments", "title": title,
                                   "payload": _payload(title, "", small)})
        overview_rows.append(row)

    overview = {
        "title": meta["label"],
        "groupName": meta["name"],
        "sourceFile": meta["sourceFile"],
        "sourceFolder": meta["root"],
        "analysisSummary": meta["summary"],
        "category": "fragments-overview",
        "totalFragmentCollections": len(overview_rows),
        "totalAnalyzedFiles": sum(r["analyzedJsFiles"] for r in overview_rows),
        "collections": overview_rows,
    }
    return overview, page_specs