from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import CATEGORY_ORDER, GENERIC_JSON_STEMS, POISON_PAGE_TITLES
from .preprocessor import clean_page_title, load_and_check_json_file, slugify

_LEADING_NUM_RE = re.compile(r"^\d+[-_\s]+")
_FOLDER_SUFFIX_RE = re.compile(
    r"[-_\s]+(?:govcon[-_\s]*360[-_\s]*(?:internal|public[-_\s]*site)?(?:[-_\s]*liferay)?|asponte[-_\s]*technology[-_\s]*inc|liferay)$",
    re.IGNORECASE,
)
_DATA_SIDEBAR_PREFIX_RE = re.compile(r"^data\s+sidebar\s+", re.IGNORECASE)
_POISON_SUBSTRINGS = ("404", "page not found", "access denied", "403 forbidden", "500 internal server error")


@dataclass
class PlannedDoc:
    json_path: Path
    route: str
    title: str
    category_slug: str          # May be 1-level ("market-intel") or 2-level ("market-intel/vehicle")
    category_label: str         # Leaf category label ("Vehicle")
    doc_slug: str
    rel_doc_path: str           # e.g. "market-intel/vehicle/classifications.mdx"
    parent_category_slug: str = ""
    parent_category_label: str = ""
    position: int = 0           # Explicit sidebar_position within its folder
    section_position: int = 50  # Explicit _category_.json position for top-level section
    category_trail: list[tuple[str, str, int]] = field(default_factory=list)  # [(rel_dir, label, pos), ...]
    is_dropdown_only: bool = False
    is_modal_overlay: bool = False


def normalize_route_path(raw_url: str) -> str:
    if not raw_url:
        return ""
    parsed = urlparse(raw_url.strip())
    path = parsed.path if parsed.scheme else raw_url.strip()
    path = path.split("?", 1)[0].split("#", 1)[0].strip()
    if not path:
        return "/"
    if not path.startswith("/"):
        path = "/" + path
    return path.rstrip("/") or "/"


_ACRONYM_TITLE_MAP: dict[str, str] = {
    "b2b": "B2B",
    "b2c": "B2C",
    "b2g": "B2G",
    "naics": "NAICs",
    "pscs": "PSCs",
    "sics": "SICs",
    "sins": "SINs",
    "api": "API",
    "apis": "APIs",
    "faq": "FAQ",
    "faqs": "FAQs",
    "sso": "SSO",
    "uei": "UEI",
    "cage": "CAGE",
    "pdf": "PDF",
    "csv": "CSV",
    "url": "URL",
    "urls": "URLs",
    "id": "ID",
    "ids": "IDs",
}


def _normalize_acronyms(text: str) -> str:
    """Preserve canonical casing for acronyms like B2B, NAICs, PSCs, SICs, SINs, API."""
    if not text:
        return text
    return re.sub(
        r"\b([A-Za-z0-9]+)\b",
        lambda m: _ACRONYM_TITLE_MAP.get(m.group(1).lower(), m.group(1)),
        text,
    )


def _title_from_slug_name(raw_name: str) -> str:
    """Turn '047-data-sidebar-classifications' or '001-b2b-clients' into clean Title Case."""
    name = _LEADING_NUM_RE.sub("", (raw_name or "").strip())
    prev = None
    while prev != name:
        prev = name
        name = _FOLDER_SUFFIX_RE.sub("", name).strip("-_ ")
    if not name or name.lower() in GENERIC_JSON_STEMS:
        return ""
    titled = " ".join(
        _ACRONYM_TITLE_MAP.get(w.lower(), w.capitalize() if w.islower() else w)
        for w in re.split(r"[-_\s]+", name)
        if w
    )
    return _normalize_acronyms(titled)


# Keep backward-compatible alias
_title_from_folder_name = _title_from_slug_name


def _strip_parent_prefix(label: str, group_title: str) -> str:
    """Strip a repeated parent folder prefix from a child label (e.g. 'Invoices And Payment Upload Invoice' -> 'Upload Invoice')."""
    if not label or not group_title:
        return label
    g_words = [w for w in re.split(r"[\s&/_-]+", group_title.lower()) if w and w != "and"]
    l_tokens = re.findall(r"[A-Za-z0-9]+", label)
    if not g_words or len(l_tokens) <= len(g_words):
        return label

    # Match leading tokens of label against group_title words (allowing singular/plural & optional 'and')
    li = 0
    gi = 0
    while gi < len(g_words) and li < len(l_tokens):
        lt = l_tokens[li].lower()
        if lt == "and":
            li += 1
            continue
        gw = g_words[gi]
        if lt == gw or lt.rstrip("s") == gw.rstrip("s"):
            li += 1
            gi += 1
        else:
            return label
    if gi < len(g_words):
        return label
    # Also drop a redundant connector word like "Modal" right after the repeated parent prefix
    if li < len(l_tokens) and l_tokens[li].lower() in ("modal", "tab", "page"):
        li += 1
    if li >= len(l_tokens):
        return label
    # Slice the original label from the start of the first remaining token
    m = re.search(
        r"^(?:.*?\b" + re.escape(l_tokens[li - 1]) + r"\b[\s\-–—:/]*)",
        label,
        flags=re.IGNORECASE,
    )
    remainder = label[m.end():].strip() if m else " ".join(l_tokens[li:])
    return _normalize_acronyms(remainder) if remainder else label


def _clean_subtab_title(raw_label: str, group_title: str) -> str:
    """Clean sub-tab labels inside a grouped folder (e.g. 'Invoices And Payment Upload Invoice' -> 'Upload Invoice')."""
    label = _DATA_SIDEBAR_PREFIX_RE.sub("", (raw_label or "").strip()).strip()
    if not label:
        return f"{group_title} Overview"
    if label.lower() == group_title.lower():
        return f"{group_title} Overview"
    if label.lower() == "on the same page":
        return "Section Navigation"
    return _strip_parent_prefix(label, group_title)


def _is_poison_page(title: str, route: str, raw_title: str) -> bool:
    for text in (title, route, raw_title):
        low = (text or "").strip().lower()
        if low in POISON_PAGE_TITLES or any(sub in low for sub in _POISON_SUBSTRINGS):
            return True
    return False


def _extract_first_h1(rec: dict[str, Any]) -> str:
    headings = rec.get("headings")
    if isinstance(headings, dict):
        for level in ("h1", "h2"):
            items = headings.get(level) or []
            for h in items:
                if isinstance(h, str) and h.strip():
                    return h.strip()
    elif isinstance(headings, list):
        for h in headings:
            if isinstance(h, str) and h.strip():
                return h.strip()
    return ""


def _extract_raw_url(jf: Path, rec: dict[str, Any]) -> str:
    """Read URL from top-level fields OR nested `pageInfo.url` / `seo.canonical`."""
    page_info = rec.get("pageInfo") if isinstance(rec.get("pageInfo"), dict) else {}
    seo = rec.get("seo") if isinstance(rec.get("seo"), dict) else {}
    return str(
        rec.get("pageUrl")
        or rec.get("url")
        or rec.get("route")
        or page_info.get("url")
        or seo.get("canonical")
        or f"/{jf.parent.name}"
    )


def _extract_raw_title(jf: Path, rec: dict[str, Any]) -> str:
    """Read title from top-level fields, `pageInfo.title`, `seo.openGraph.title`, `h1`, or filename/folder."""
    page_info = rec.get("pageInfo") if isinstance(rec.get("pageInfo"), dict) else {}
    seo = rec.get("seo") if isinstance(rec.get("seo"), dict) else {}
    og = seo.get("openGraph") if isinstance(seo.get("openGraph"), dict) else {}

    named_slug = _title_from_slug_name(jf.stem) or _title_from_slug_name(jf.parent.name) or "Overview"
    candidates = [
        rec.get("pageHeading"),
        rec.get("pageTitle"),
        rec.get("title"),
        page_info.get("title"),
        og.get("title"),
        _extract_first_h1(rec),
        named_slug,
    ]
    for cand in candidates:
        if not cand or not isinstance(cand, str):
            continue
        cleaned = clean_page_title(cand, named_slug)
        if cleaned and cleaned.lower() not in GENERIC_JSON_STEMS:
            return cleaned
    return named_slug


def infer_category(route: str, title: str, nav_route_to_cat: dict[str, str]) -> tuple[str, str]:
    """Assign a page to its module category using navigation tree first, then route/title heuristics."""
    norm = normalize_route_path(route)
    low_title = title.lower()

    if norm in (
        "/", "/home", "/login", "/sign-in", "/signin", "/sign-up", "/signup",
        "/register", "/auth", "/forgot-password", "/reset-password",
        "/dashboard", "/downloads",
    ) or any(k in norm for k in ("/sign-in", "/sign-up", "/signup", "/login", "/auth", "/forgot-password", "/reset-password")):
        return "getting-started", CATEGORY_ORDER["getting-started"][0]
    if low_title in ("signing in", "dashboard", "finding your way around", "homepage", "home") or any(
        k in low_title for k in ("sign in", "sign-in", "sign up", "sign-up", "log in", "login", "reset password", "forgot password")
    ):
        return "getting-started", CATEGORY_ORDER["getting-started"][0]

    if norm in nav_route_to_cat:
        cat_slug = nav_route_to_cat[norm]
        label = CATEGORY_ORDER.get(cat_slug, (cat_slug.replace("-", " ").title(), 50))[0]
        return cat_slug, label

    if norm.startswith("/solutions"):
        return "solutions-for", "Solutions"
    if norm.startswith("/features"):
        return "features", "Features"
    if norm.startswith("/data/") or any(k in norm for k in ("award", "solicitation", "vendor", "agenc", "people", "vehicle")):
        return "market-intel", CATEGORY_ORDER["market-intel"][0]
    if any(k in norm for k in ("lead", "recompete", "procurement-notice", "capture")):
        return "lead-prospector", CATEGORY_ORDER["lead-prospector"][0]
    if any(k in norm for k in ("opportunit", "account", "contact", "business-overview", "company-detail", "new-client")):
        return "business-development", CATEGORY_ORDER["business-development"][0]
    if any(k in norm for k in ("partner", "teaming", "deal")):
        return "teaming-partnerships", CATEGORY_ORDER["teaming-partnerships"][0]
    if any(k in norm for k in ("proposal", "rfp")):
        return "proposals", CATEGORY_ORDER["proposals"][0]
    if any(k in norm for k in ("contract", "clause", "wage")):
        return "contracts", CATEGORY_ORDER["contracts"][0]
    if any(k in norm for k in ("user", "admin", "notification", "company-information", "saved-filter", "analytics")):
        return "administration", CATEGORY_ORDER["administration"][0]
    if any(k in norm for k in ("glossary", "naics", "psc", "sin", "sic", "terminology")):
        return "reference", CATEGORY_ORDER["reference"][0]

    return "general", CATEGORY_ORDER["general"][0]


def _extract_nav_categories(raw: dict[str, Any]) -> dict[str, str]:
    """Read dropdown-toggle -> dropdown-item pairs from crawled navigation arrays."""
    mapping: dict[str, str] = {}
    for nav in raw.get("navigation") or []:
        if not isinstance(nav, dict):
            continue
        current_cat = ""
        for lnk in nav.get("links") or []:
            if not isinstance(lnk, dict):
                continue
            cls = (lnk.get("className") or "").lower()
            text = (lnk.get("text") or "").strip()
            href = normalize_route_path(lnk.get("href") or "")
            if "dropdown-toggle" in cls and text:
                current_cat = slugify(text)
            elif "dropdown-item" in cls and current_cat and href and href != "/":
                mapping[href] = current_cat
    return mapping


def build_site_graph(json_files: list[Path]) -> tuple[list[PlannedDoc], dict[str, str]]:
    """Pass 1: Resolve titles/routes, filter 404s, and group multi-tab/wizard pages into subfolders."""
    nav_route_to_cat: dict[str, str] = {}
    raw_records: list[tuple[Path, dict[str, Any]]] = []

    for jf in json_files:
        try:
            raw = load_and_check_json_file(jf)
        except Exception:
            continue
        if isinstance(raw, dict):
            nav_route_to_cat.update(_extract_nav_categories(raw))
            raw_records.append((jf, raw))

    # Pass A: Extract base title, route, category, and filename label
    prelim: list[dict[str, Any]] = []
    group_counts: Counter[tuple[str, str]] = Counter()
    seen_captures: set[tuple[str, str, str]] = set()
    for jf, rec in raw_records:
        page_info = rec.get("pageInfo") if isinstance(rec.get("pageInfo"), dict) else {}
        raw_title_str = str(rec.get("pageHeading") or rec.get("pageTitle") or rec.get("title") or page_info.get("title") or "")
        title = _extract_raw_title(jf, rec)
        route = normalize_route_path(_extract_raw_url(jf, rec))
        if _is_poison_page(title, route, raw_title_str):
            continue

        file_label = _title_from_slug_name(jf.stem) or _title_from_slug_name(jf.parent.name)
        cat_slug, cat_label = infer_category(route, title, nav_route_to_cat)
        # Skip exact duplicate crawl captures (e.g. 001-home-... and 002-home-... with same title & label)
        cap_key = (cat_slug, title.lower(), (file_label or "").lower())
        if cap_key in seen_captures:
            continue
        seen_captures.add(cap_key)
        group_counts[(cat_slug, title.lower())] += 1
        prelim.append({
            "jf": jf,
            "route": route,
            "base_title": title,
            "file_label": file_label,
            "cat_slug": cat_slug,
            "cat_label": cat_label,
        })

    planned: list[PlannedDoc] = []
    used_rel_paths: set[str] = set()
    used_titles_per_folder: dict[str, set[str]] = defaultdict(set)
    route_to_rel_path: dict[str, str] = {}

    for item in prelim:
        jf: Path = item["jf"]
        route: str = item["route"]
        base_title: str = item["base_title"]
        file_label: str = item["file_label"]
        parent_cat_slug: str = item["cat_slug"]
        parent_cat_label: str = item["cat_label"]

        # When 2+ screens share the same parent title in a category (e.g. 5 Vehicle sidebar tabs or
        # 6 Accounts wizard steps), group them into `<parent_cat_slug>/<entity-slug>/` with clean sub-titles.
        is_grouped = group_counts[(parent_cat_slug, base_title.lower())] > 1
        if is_grouped:
            sub_slug = slugify(base_title)
            effective_cat_slug = f"{parent_cat_slug}/{sub_slug}"
            effective_cat_label = base_title
            final_title = _clean_subtab_title(file_label, base_title) if file_label else f"{base_title} Overview"
            doc_slug = slugify(final_title)
        else:
            effective_cat_slug = parent_cat_slug
            effective_cat_label = parent_cat_label
            final_title = base_title
            doc_slug = slugify(final_title if route == "/" else route.split("/")[-1])

        # Normalize auth/homepage titles so they are clean and never duplicate the Welcome index
        low_ft = final_title.lower()
        if effective_cat_slug == "getting-started":
            if low_ft == "welcome" or (route in ("/", "/home") and low_ft in ("welcome", "home", "govcon360")):
                final_title = "Homepage"
                doc_slug = "homepage"
            elif low_ft.startswith("sign in to ") or low_ft in ("auth", "login", "sign in"):
                final_title = "Sign In"
                doc_slug = "sign-in"
            elif low_ft in ("sign up", "signup", "register"):
                final_title = "Sign Up"
                doc_slug = "sign-up"

        # Deduplicate repeated crawl captures of the exact same screen in the same folder
        # (eliminates duplicate "Vehicle Overview (2)", "Notifications Overview (2)", etc.)
        folder_titles = used_titles_per_folder[effective_cat_slug]
        if final_title.lower() in folder_titles:
            if is_grouped and (final_title.endswith("Overview") or route in route_to_rel_path):
                continue
            n = 2
            while f"{final_title} ({n})".lower() in folder_titles:
                n += 1
            final_title = f"{final_title} ({n})"
        folder_titles.add(final_title.lower())

        rel_path = f"{effective_cat_slug}/{doc_slug}.mdx"
        if rel_path in used_rel_paths:
            cand = doc_slug
            n = 2
            while f"{effective_cat_slug}/{cand}.mdx" in used_rel_paths:
                cand = f"{doc_slug}-{n}"
                n += 1
            doc_slug = cand
            rel_path = f"{effective_cat_slug}/{doc_slug}.mdx"

        used_rel_paths.add(rel_path)
        route_to_rel_path.setdefault(route, rel_path)
        planned.append(
            PlannedDoc(
                json_path=jf,
                route=route,
                title=final_title,
                category_slug=effective_cat_slug,
                category_label=effective_cat_label,
                doc_slug=doc_slug,
                rel_doc_path=rel_path,
                parent_category_slug=parent_cat_slug if is_grouped else "",
                parent_category_label=parent_cat_label if is_grouped else "",
            )
        )

    return planned, route_to_rel_path


def compute_relative_doc_link(from_rel_path: str, to_rel_path: str) -> str:
    """Compute a Docusaurus-valid relative link between two .mdx files in different category folders."""
    from_dir = os.path.dirname(from_rel_path) or "."
    rel = os.path.relpath(to_rel_path, start=from_dir).replace("\\", "/")
    if not rel.startswith("."):
        rel = "./" + rel
    return rel


def build_welcome_mdx(portal_label: str, planned_docs: list[PlannedDoc], root_slug: bool = False) -> str:
    """Auto-generate a clean Welcome landing page mirroring the sidebar's direct hierarchy."""
    by_top: dict[str, tuple[int, list[PlannedDoc]]] = {}
    # For Dashboard: mod_label -> (mod_pos, ordered dict of direct_child_label -> (child_pos, first_rel_path))
    dashboard_modules: dict[str, tuple[int, dict[str, tuple[int, str]]]] = {}

    for doc in planned_docs:
        if doc.category_trail:
            top_label, top_pos = doc.category_trail[0][1], doc.category_trail[0][2]
        else:
            top_label = doc.parent_category_label or doc.category_label
            top_pos = doc.section_position
        if top_label not in by_top:
            by_top[top_label] = (top_pos, [])
        by_top[top_label][1].append(doc)

        if top_label == "Dashboard" and len(doc.category_trail) >= 2:
            mod_label, mod_pos = doc.category_trail[1][1], doc.category_trail[1][2]
            if mod_label not in dashboard_modules:
                dashboard_modules[mod_label] = (mod_pos, {})
            children_map = dashboard_modules[mod_label][1]
            if len(doc.category_trail) >= 3:
                # Direct child is a subfolder (e.g., Customer Contract, Invoices & Payments, User Administration)
                child_label, child_pos = doc.category_trail[2][1], doc.category_trail[2][2]
            else:
                # Direct child is a page right inside the module (e.g., Accounts Home, General Information, Emails)
                child_label, child_pos = doc.title, doc.position
            children_map.setdefault(child_label, (child_pos, doc.rel_doc_path))

    lines = [
        "---",
        f'title: "Welcome to {portal_label}"',
        'sidebar_label: "Welcome"',
        "sidebar_position: 0",
    ]
    if root_slug:
        lines.append('slug: "/"')
    lines += [
        f'description: "Documentation home for {portal_label}."',
        "---",
        "",
        f"{portal_label} brings federal market data, capture workflows, and team collaboration into one portal.",
        "",
        "## Start here",
        "",
    ]

    # Keep "Start here" concise and non-redundant: link Home here (since Home is omitted from Sections below),
    # without repeating Getting Started links that already appear right underneath.
    start_docs: list[PlannedDoc] = list(by_top["Home"][1]) if "Home" in by_top else []
    if not start_docs and planned_docs:
        start_docs = planned_docs[:1]
    for doc in start_docs:
        lines.append(f"- [{doc.title}](./{doc.rel_doc_path})")

    lines += ["", "## Sections", ""]

    for top_label, (_top_pos, docs) in sorted(by_top.items(), key=lambda kv: (kv[1][0], kv[0].lower())):
        if top_label == "Home":
            continue
        lines.append(f"### {top_label}")
        lines.append("")
        if top_label == "Dashboard" and dashboard_modules:
            for mod_label, (_mpos, children_map) in sorted(dashboard_modules.items(), key=lambda kv: (kv[1][0], kv[0].lower())):
                ordered_children = sorted(children_map.items(), key=lambda kv: (kv[1][0], kv[0].lower()))
                links_str = ", ".join(f"[{c_lbl}](./{c_path})" for c_lbl, (_cpos, c_path) in ordered_children)
                lines.append(f"- **{mod_label}**: {links_str}")
        else:
            # Group by direct child folder if nested, otherwise list direct pages
            direct_map: dict[str, tuple[int, str]] = {}
            for d in docs:
                if len(d.category_trail) >= 2:
                    c_lbl, c_pos = d.category_trail[1][1], d.category_trail[1][2]
                else:
                    c_lbl, c_pos = d.title, d.position
                direct_map.setdefault(c_lbl, (c_pos, d.rel_doc_path))
            for c_lbl, (_cpos, c_path) in sorted(direct_map.items(), key=lambda kv: (kv[1][0], kv[0].lower())):
                lines.append(f"- [{c_lbl}](./{c_path})")
        lines.append("")

    return "\n".join(lines)


_EMOJI_PREFIX_RE = re.compile(r"^[\W_]+")
_AUTH_FLOW_ORDER = [
    ("homepage", 1),
    ("home", 1),
    ("sign up", 2),
    ("signup", 2),
    ("sign in", 3),
    ("login", 3),
    ("log in", 3),
    ("forgot password", 4),
    ("reset password", 5),
    ("change password", 5),
    ("dashboard", 6),
    ("download", 7),
]


def _auth_sort_rank(title: str, route: str, fallback: int) -> tuple[int, int]:
    low_t = (title or "").strip().lower()
    low_r = (route or "").strip().lower()
    for kw, rank in _AUTH_FLOW_ORDER:
        if kw in low_t or kw.replace(" ", "-") in low_r:
            return (rank, fallback)
    return (50, fallback)


_FILE_EXT_TAIL_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|json|html?)$", re.IGNORECASE)


def _clean_nav_label(raw: str, fallback: str = "Overview") -> str:
    base = _FILE_EXT_TAIL_RE.sub("", (raw or "").strip())
    cleaned = clean_page_title(base, fallback)
    cleaned = _EMOJI_PREFIX_RE.sub("", cleaned).strip()
    cleaned = _FILE_EXT_TAIL_RE.sub("", cleaned).strip()
    if cleaned and "-" in cleaned and cleaned == cleaned.lower():
        cleaned = " ".join(w.capitalize() for w in cleaned.split("-") if w)
    cleaned = _normalize_acronyms(cleaned)
    return cleaned or fallback


_IGNORED_NAV_MENU_LABELS = frozenset({
    "quick links", "control menu", "product menu", "pagination", "breadcrumb",
})
_HOME_SCREENSHOT_CANDIDATES = (
    "home-menu.png", "home-menu.jpg", "home-menu.jpeg", "home-menu.webp",
    "portal-home.png", "portal-home.jpg",
    "dashboard-home.png", "dashboard-home.jpg",
    "menu.png", "menu.jpg",
)


def _is_admin_or_edit_url(url: str) -> bool:
    low = (url or "").lower()
    return any(tok in low for tok in ("p_l_mode=edit", "/control_panel/", "p_p_auth=", "edit_layout"))


def find_portal_home_screenshot(input_dir: Path) -> Path | None:
    """Locate the portal's post-login home/dashboard screenshot for 1-shot Vision menu discovery."""
    for name in _HOME_SCREENSHOT_CANDIDATES:
        for base in (input_dir, input_dir / "navigation"):
            cand = base / name
            if cand.is_file():
                return cand

    # Check crawling-history.json for the first post-login page screenshot
    hist_path = input_dir / "navigation" / "crawling-history.json"
    if hist_path.is_file():
        try:
            hist = load_and_check_json_file(hist_path)
            for ev in (hist.get("events") or []) if isinstance(hist, dict) else []:
                if not isinstance(ev, dict):
                    continue
                url = normalize_route_path(str(ev.get("url") or ""))
                if url in ("/", "/login", "/sign-in", "/sign-up", "/signup", "/reset-password", "/forgot-password"):
                    continue
                shot_rel = str(ev.get("screenshotPath") or ev.get("screenshot") or "")
                if shot_rel:
                    cand = input_dir / Path(shot_rel)
                    if cand.is_file():
                        return cand
        except Exception:
            pass

    # Fallback: first image inside pages/001-* or login/004-*
    for pattern in ("pages/001-*/*.png", "pages/001-*/*.jpg", "login/004-*/*.png", "pages/*/*.png"):
        matches = sorted(input_dir.glob(pattern))
        if matches:
            return matches[0]
    return None


def collect_observed_dom_nav(input_dir: Path) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Read observed user-facing nav links from navigation/site-hierarchy.json and crawled DOM menus."""
    observed_links: list[dict[str, str]] = []
    seen_routes: set[str] = set()
    dom_route_to_parent: dict[str, str] = {}

    sh_path = input_dir / "navigation" / "site-hierarchy.json"
    if sh_path.is_file():
        try:
            sh = load_and_check_json_file(sh_path)
            for menu in (sh.get("menus") or []) if isinstance(sh, dict) else []:
                if not isinstance(menu, dict):
                    continue
                m_lbl = str(menu.get("label") or "").strip().lower()
                if m_lbl in _IGNORED_NAV_MENU_LABELS:
                    continue
                for lnk in menu.get("links") or []:
                    if not isinstance(lnk, dict):
                        continue
                    raw_url = str(lnk.get("url") or "")
                    if not raw_url or _is_admin_or_edit_url(raw_url):
                        continue
                    route = normalize_route_path(raw_url)
                    lbl = str(lnk.get("label") or "").strip()
                    if not lbl or lbl.startswith("http") or route in seen_routes:
                        continue
                    seen_routes.add(route)
                    observed_links.append({"label": lbl, "route": route})
        except Exception:
            pass

    # Also scan up to 15 crawled page JSONs for Bootstrap/Liferay dropdown-toggle -> dropdown-item pairs
    pages_dir = input_dir / "pages"
    if pages_dir.is_dir():
        for jf in sorted(pages_dir.rglob("*.json"))[:15]:
            try:
                raw = load_and_check_json_file(jf)
                if isinstance(raw, dict):
                    dom_route_to_parent.update(_extract_nav_categories(raw))
            except Exception:
                continue

    return observed_links, dom_route_to_parent


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_or_build_portal_structure(input_dir: Path, compiler: Any | None = None) -> dict[str, Any]:
    """Load cached `.portal-structure.json`, or run 1-shot Vision + DOM nav fusion and cache it."""
    cache_path = input_dir / ".portal-structure.json"
    home_shot = find_portal_home_screenshot(input_dir)
    shot_hash = _sha256_file(home_shot) if home_shot and home_shot.is_file() else "no-screenshot"
    observed_links, dom_route_to_parent = collect_observed_dom_nav(input_dir)

    # 1. Reuse cache when screenshot hash matches OR developer set manual_override=true
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("menus"), list):
                if cached.get("manual_override") or cached.get("screenshot_sha256") == shot_hash:
                    return cached
        except Exception:
            pass

    menus: list[dict[str, Any]] = []
    source = "dom-fallback"

    # 2. Try 1-shot Vision discovery on home screenshot (skipped in mock mode or if no screenshot)
    if home_shot and compiler is not None and not getattr(compiler, "mock_mode", True):
        extractor = getattr(compiler, "extract_portal_menu_structure_sync", None)
        if callable(extractor):
            vision_menus = extractor(home_shot, observed_links)
            if vision_menus:
                source = "vision+dom"
                for idx, item in enumerate(vision_menus, start=1):
                    lbl = _clean_nav_label(str(item.get("label") or ""), f"Section {idx}")
                    slug = slugify(lbl)
                    routes = [normalize_route_path(r) for r in (item.get("routes") or []) if r]
                    # Fuse any DOM dropdown child routes whose parent slug matches this Vision menu
                    for child_route, parent_slug in dom_route_to_parent.items():
                        if parent_slug == slug and child_route not in routes:
                            routes.append(child_route)
                    menus.append({"label": lbl, "slug": slug, "order": idx, "routes": list(dict.fromkeys(routes))})

    # 3. Deterministic DOM fallback (0 hardcoded portal names) if Vision didn't run
    if not menus and dom_route_to_parent:
        grouped: dict[str, list[str]] = {}
        for child_route, parent_slug in dom_route_to_parent.items():
            grouped.setdefault(parent_slug, []).append(child_route)
        for idx, (p_slug, routes) in enumerate(grouped.items(), start=1):
            menus.append({
                "label": _title_from_slug_name(p_slug) or p_slug.title(),
                "slug": p_slug,
                "order": idx,
                "routes": list(dict.fromkeys(routes)),
            })

    structure = {
        "source": source,
        "home_screenshot": str(home_shot.relative_to(input_dir)).replace("\\", "/") if home_shot else "",
        "screenshot_sha256": shot_hash,
        "manual_override": False,
        "menus": menus,
    }
    if menus:
        try:
            cache_path.write_text(json.dumps(structure, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception:
            pass
    return structure


def _match_menu_from_blueprint(
    *,
    route: str,
    label: str,
    path_str: str,
    menus: list[dict[str, Any]],
) -> tuple[str, str, int] | None:
    """Dynamically match a page or dropdown capture to a Vision/DOM-discovered menu item."""
    if not menus:
        return None
    norm_r = normalize_route_path(route)
    lbl_slug = slugify(label) if label else ""
    stem_slug = slugify(re.sub(r"^\d+[-_]+", "", Path(path_str).stem)) if path_str else ""

    # Pass 1: Exact route match
    for m in menus:
        if norm_r and norm_r in (m.get("routes") or []):
            return m["slug"], m["label"], int(m.get("order", 50))

    # Pass 2: Dropdown capture or slug/label prefix match (e.g. "data-management-dropdown" -> "data-management")
    for m in menus:
        ms = m["slug"]
        if not ms:
            continue
        if (
            lbl_slug == ms
            or lbl_slug.startswith(f"{ms}-")
            or stem_slug == ms
            or stem_slug.startswith(f"{ms}-")
            or norm_r.lstrip("/").startswith(ms)
        ):
            return ms, m["label"], int(m.get("order", 50))
    return None


def _is_dropdown_capture(label: str, path_str: str) -> bool:
    low_l = (label or "").strip().lower()
    low_p = Path(path_str).stem.lower() if path_str else ""
    return low_l.endswith("dropdown") or low_p.endswith("-dropdown") or low_p.endswith("_dropdown")


_MODAL_CAPTURE_TOKENS = (
    "modal",
    "dialog",
    "popup",
    "recipient-selected",
    "recipient selected",
    "edit-name",
    "edit name",
    "upload-invoice",
    "upload invoice",
)


def _is_modal_capture(label: str, path_str: str) -> bool:
    low_l = (label or "").strip().lower()
    low_p = Path(path_str).stem.lower() if path_str else ""
    return any(tok in low_l or tok in low_p for tok in _MODAL_CAPTURE_TOKENS)


def _natural_dir_key(p: Path) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok for tok in re.split(r"(\d+)", p.name.lower())]


def _discover_forgot_password_docs(
    input_dir: Path,
    already_seen_jsons: set[Path],
    used_rel_paths: set[str],
    route_to_rel_path: dict[str, str],
) -> list[PlannedDoc]:
    """Discover numbered step folders inside `<portal>/forgot-password/` (e.g. 001-forgot-password .. 004-reset-password)
    and place them as a clean ordered subfolder under `Getting Started > Forgot Password`."""
    fp_dir = input_dir / "forgot-password"
    if not fp_dir.is_dir():
        return []

    step_jsons: list[Path] = []
    for child in sorted(fp_dir.iterdir(), key=_natural_dir_key):
        if not child.is_dir():
            continue
        jsons = sorted(
            (p for p in child.glob("*.json") if p.is_file() and not p.name.lower().endswith("-flow.json")),
            key=_natural_dir_key,
        )
        if jsons:
            step_jsons.append(jsons[0])

    if not step_jsons:
        return []

    docs: list[PlannedDoc] = []
    folder_slug = "getting-started/forgot-password"
    trail = [
        ("getting-started", "Getting Started", 2),
        (folder_slug, "Forgot Password", 3),
    ]
    used_titles: set[str] = set()

    for idx, jp in enumerate(step_jsons, start=1):
        try:
            rp = jp.resolve()
        except OSError:
            rp = jp
        if rp in already_seen_jsons:
            continue
        already_seen_jsons.add(rp)

        # Prefer descriptive numbered folder name (001-forgot-password -> Forgot Password, 002-email-submitted -> Email Submitted)
        step_title = _title_from_slug_name(jp.parent.name) or _title_from_slug_name(jp.stem) or f"Step {idx}"
        if step_title.lower() in used_titles:
            step_title = f"{step_title} ({idx})"
        used_titles.add(step_title.lower())

        doc_slug = slugify(step_title)
        rel_path = f"{folder_slug}/{doc_slug}.mdx"
        if rel_path in used_rel_paths:
            doc_slug = f"{doc_slug}-{idx}"
            rel_path = f"{folder_slug}/{doc_slug}.mdx"
        used_rel_paths.add(rel_path)

        # Read route from JSON if available
        route = f"/forgot-password/{doc_slug}"
        try:
            raw = load_and_check_json_file(jp)
            if isinstance(raw, dict):
                extracted_r = normalize_route_path(_extract_raw_url(jp, raw))
                if extracted_r and extracted_r != "/":
                    route = extracted_r
        except Exception:
            pass
        route_to_rel_path.setdefault(route, rel_path)

        docs.append(
            PlannedDoc(
                json_path=jp,
                route=route,
                title=step_title,
                category_slug=folder_slug,
                category_label="Forgot Password",
                doc_slug=doc_slug,
                rel_doc_path=rel_path,
                parent_category_slug="getting-started",
                parent_category_label="Getting Started",
                position=idx,
                section_position=2,
                category_trail=list(trail),
            )
        )
    return docs


def build_site_graph_from_navigation(
    input_dir: Path,
    portal_structure: dict[str, Any] | None = None,
) -> tuple[list[PlannedDoc], dict[str, str]] | None:
    """Build a zero-hardcoding hybrid site graph:
      1. Fixed universal core: Home -> Authentication (natural auth flow order)
      2. Dynamic Dashboard: portal-specific menus discovered via Vision + Playwright DOM nav
      3. Trailing User Profile / Account Settings
    """
    nav_dir = input_dir / "navigation"
    doc_struct_path = nav_dir / "documentation-structure.json"
    if not doc_struct_path.is_file():
        return None

    doc_struct = load_and_check_json_file(doc_struct_path)
    if not isinstance(doc_struct, dict) or not isinstance(doc_struct.get("sections"), list):
        return None

    menus = list((portal_structure or {}).get("menus") or [])
    obs_links, _ = collect_observed_dom_nav(input_dir)
    dom_route_order: dict[str, int] = {
        normalize_route_path(item["route"]): idx
        for idx, item in enumerate(obs_links, start=1)
        if item.get("route")
    }

    # Optional crawling-history.json for true visit sequence
    visit_seq: dict[str, int] = {}
    history_path = nav_dir / "crawling-history.json"
    if history_path.is_file():
        try:
            hist = load_and_check_json_file(history_path)
            for ev in (hist.get("events") or []) if isinstance(hist, dict) else []:
                if isinstance(ev, dict) and ev.get("pageId") and ev.get("sequence") is not None:
                    visit_seq.setdefault(str(ev["pageId"]), int(ev["sequence"]))
        except Exception:
            pass

    planned: list[PlannedDoc] = []
    used_rel_paths: set[str] = set()
    used_titles_per_folder: dict[str, set[str]] = defaultdict(set)
    route_to_rel_path: dict[str, str] = {}
    pos_counter_per_folder: dict[str, int] = defaultdict(int)

    sections = sorted(
        (s for s in doc_struct["sections"] if isinstance(s, dict)),
        key=lambda s: int(s.get("guideOrder", 999)),
    )

    for sec_idx, sec in enumerate(sections, start=1):
        raw_sec_name = _clean_nav_label(str(sec.get("name") or f"Section {sec_idx}"), f"Section {sec_idx}")
        raw_sec_slug = slugify(raw_sec_name)

        # Normalize universal onboarding section names
        is_home_sec = raw_sec_slug in ("website-landing-page", "landing-page", "home")
        is_auth_sec = raw_sec_slug in ("authentication", "auth", "getting-started")
        is_profile_sec = any(k in raw_sec_slug for k in ("user-profile", "account-settings", "profile"))

        subsections = sorted(
            (ss for ss in (sec.get("subsections") or []) if isinstance(ss, dict)),
            key=lambda ss: int(ss.get("guideOrder", 999)),
        )

        for sub in subsections:
            raw_sub_name = sub.get("name")
            sub_label = _clean_nav_label(str(raw_sub_name), "") if raw_sub_name else ""
            sub_slug = slugify(sub_label) if sub_label else ""

            pages = list(p for p in (sub.get("pages") or []) if isinstance(p, dict))
            if is_home_sec or is_auth_sec:
                pages.sort(
                    key=lambda p: _auth_sort_rank(
                        _clean_nav_label(str(p.get("pageName") or "")),
                        normalize_route_path(str(p.get("url") or "")),
                        visit_seq.get(str(p.get("pageId") or ""), int(p.get("guideOrder", 999))),
                    )
                )
            else:
                pages.sort(key=lambda p: (int(p.get("guideOrder", 999)), visit_seq.get(str(p.get("pageId") or ""), 999)))

            page_title_counts: Counter[str] = Counter(
                _clean_nav_label(str(p.get("pageName") or "")).lower() for p in pages
            )

            for page in pages:
                route = normalize_route_path(str(page.get("url") or ""))
                raw_page_name = str(page.get("pageName") or "")
                base_title = _clean_nav_label(raw_page_name, "Overview")
                if _is_poison_page(base_title, route, raw_page_name):
                    continue
                if route in ("/", "/home") and (is_home_sec or is_auth_sec):
                    base_title = "Homepage"
                elif base_title.lower().startswith("sign in to "):
                    base_title = "Sign In"

                json_files = [str(j) for j in (page.get("jsonFiles") or []) if isinstance(j, str)]
                interactions = [it for it in (page.get("interactions") or []) if isinstance(it, dict)]
                interaction_paths = {str(it.get("jsonPath") or "").replace("\\", "/") for it in interactions}

                entries: list[tuple[Path, str, str]] = []
                primary_jsons = [j for j in json_files if j.replace("\\", "/") not in interaction_paths]

                if primary_jsons and interactions:
                    first_int_label = slugify(str(interactions[0].get("label") or ""))
                    if any(first_int_label and first_int_label in pj.lower() for pj in primary_jsons):
                        primary_jsons = []

                for pj in primary_jsons[:1]:
                    jp = input_dir / Path(pj)
                    if not jp.is_file():
                        continue
                    file_lbl = _title_from_slug_name(jp.stem) or _title_from_slug_name(jp.parent.name)
                    if page_title_counts[base_title.lower()] > 1 and file_lbl:
                        lbl = _clean_subtab_title(file_lbl, base_title)
                    elif interactions and file_lbl and file_lbl.lower() != base_title.lower():
                        # Preserve descriptive stem like "Accounts Home" instead of repeating folder name "Accounts"
                        lbl = file_lbl
                    else:
                        lbl = base_title
                    entries.append((jp, lbl, slugify(lbl)))

                rehomed_dropdowns: list[tuple[Path, str, str, str, str, int]] = []
                modal_json_paths: set[Path] = set()
                for it in interactions:
                    ij = str(it.get("jsonPath") or "")
                    raw_it_lbl = str(it.get("label") or "")
                    if not ij:
                        continue
                    jp = input_dir / Path(ij)
                    if not jp.is_file():
                        continue
                    folder_lbl = _title_from_slug_name(jp.parent.name)
                    it_lbl = _title_from_slug_name(raw_it_lbl or jp.stem) or folder_lbl or _title_from_slug_name(jp.stem) or "Step"
                    if _is_dropdown_capture(raw_it_lbl, ij):
                        matched_menu = _match_menu_from_blueprint(route="", label=it_lbl, path_str=ij, menus=menus)
                        if matched_menu is not None:
                            m_slug, m_lbl, m_pos = matched_menu
                            rehomed_dropdowns.append((jp, it_lbl, slugify(it_lbl), m_slug, m_lbl, m_pos))
                            continue
                        # Even without a Vision match, route dropdown capture to its own clean menu folder under Dashboard
                        clean_menu_lbl = re.sub(r"\s+dropdown$", "", it_lbl, flags=re.IGNORECASE).strip() or it_lbl
                        rehomed_dropdowns.append((jp, it_lbl, slugify(it_lbl), slugify(clean_menu_lbl), clean_menu_lbl, 80))
                        continue
                    # Prefer concise numbered folder name (e.g. 012-upload-invoice -> Upload Invoice) over verbose parent-prefixed label
                    concise_lbl = folder_lbl if folder_lbl and len(folder_lbl) < len(it_lbl) else it_lbl
                    concise_lbl = _clean_subtab_title(concise_lbl, base_title)
                    if sub_label:
                        concise_lbl = _strip_parent_prefix(concise_lbl, sub_label)
                    if _is_modal_capture(raw_it_lbl, ij) or _is_modal_capture(concise_lbl, str(jp)):
                        modal_json_paths.add(jp)
                    entries.append((jp, concise_lbl, slugify(concise_lbl)))

                if not entries and not rehomed_dropdowns:
                    continue

                # Determine folder hierarchy & category trail
                trail: list[tuple[str, str, int]] = []
                if is_home_sec:
                    # Flatten single homepage directly at user-guide root as `Home` (no `Home > Homepage` wrapper)
                    eff_cat_slug = ""
                    eff_cat_label = "Home"
                    parent_slug, parent_label, eff_sec_pos = "", "", 1
                    trail = []
                    entries = [(jp, "Home", "home") for jp, _t, _s in entries[:1]]
                elif is_auth_sec:
                    # Route authenticated Reset/Change Password under User Profile & Account Settings;
                    # keep Sign Up, Login, and Forgot Password under Getting Started
                    in_forgot_dir = any(
                        "forgot-password" in str(jp).replace("\\", "/").lower()
                        for jp, _, _ in entries
                    )
                    is_reset_pw = (not in_forgot_dir) and (
                        any(k in route.lower() for k in ("/reset-password", "/change-password"))
                        or any(k in base_title.lower() for k in ("reset password", "change password"))
                    )
                    if is_reset_pw:
                        eff_cat_slug = "user-profile-account-settings"
                        eff_cat_label = "User Profile & Account Settings"
                        parent_slug, parent_label, eff_sec_pos = "", "", 90
                        trail = [("user-profile-account-settings", "User Profile & Account Settings", 90)]
                        # Match the actual in-portal UI heading & user profile menu label ("Change Password")
                        entries = [
                            (jp, "Change Password", "change-password")
                            if lbl.strip().lower() == "reset password"
                            else (jp, lbl, sl)
                            for jp, lbl, sl in entries
                        ]
                    elif in_forgot_dir:
                        eff_cat_slug = "getting-started/forgot-password"
                        eff_cat_label = "Forgot Password"
                        parent_slug, parent_label, eff_sec_pos = "getting-started", "Getting Started", 2
                        trail = [
                            ("getting-started", "Getting Started", 2),
                            ("getting-started/forgot-password", "Forgot Password", 3),
                        ]
                        # Normalize title from numbered folder (e.g. 003-reset-email -> Reset Email, never Reset Email.png)
                        clean_entries: list[tuple[Path, str, str]] = []
                        for jp, lbl, _sl in entries:
                            nice = _title_from_slug_name(jp.parent.name) or _clean_nav_label(lbl, "Step")
                            clean_entries.append((jp, nice, slugify(nice)))
                        entries = clean_entries
                    else:
                        eff_cat_slug = "getting-started"
                        eff_cat_label = "Getting Started"
                        parent_slug, parent_label, eff_sec_pos = "", "", 2
                        trail = [("getting-started", "Getting Started", 2)]
                elif is_profile_sec:
                    # Match the actual in-portal UI heading & user profile menu label ("Change Password")
                    entries = [
                        (jp, "Change Password", "change-password")
                        if lbl.strip().lower() == "reset password"
                        else (jp, lbl, sl)
                        for jp, lbl, sl in entries
                    ]
                    if base_title.strip().lower() == "reset password":
                        base_title = "Change Password"
                    parent_slug, parent_label, eff_sec_pos = raw_sec_slug, raw_sec_name, 90
                    if len(entries) > 1:
                        ent_slug = slugify(base_title)
                        eff_cat_slug = f"{raw_sec_slug}/{ent_slug}"
                        eff_cat_label = base_title
                        trail = [(raw_sec_slug, raw_sec_name, 90), (eff_cat_slug, eff_cat_label, 1)]
                    else:
                        eff_cat_slug = raw_sec_slug
                        eff_cat_label = raw_sec_name
                        parent_slug, parent_label = "", ""
                        trail = [(raw_sec_slug, raw_sec_name, 90)]
                else:
                    # Dynamic Workspace: everything sits inside Dashboard -> <Portal Menu> [-> <Entity>]
                    eff_sec_pos = 3
                    trail = [("dashboard", "Dashboard", 3)]
                    matched = _match_menu_from_blueprint(
                        route=route,
                        label=sub_label or base_title,
                        path_str=str(entries[0][0]) if entries else "",
                        menus=menus,
                    )
                    if matched is not None:
                        m_slug, m_lbl, m_pos = matched
                    elif sub_slug:
                        m_slug, m_lbl, m_pos = sub_slug, sub_label, 50
                    else:
                        m_slug, m_lbl, m_pos = "general", "General", 85

                    if m_slug == "dashboard":
                        menu_dir = "dashboard"
                    else:
                        menu_dir = f"dashboard/{m_slug}"
                        trail.append((menu_dir, m_lbl, m_pos))

                    # Nest multi-step/multi-tab entities inside their own subfolder unless entity == menu name
                    ent_slug = slugify(sub_label or base_title)
                    ent_label = sub_label or base_title
                    if (len(entries) > 1 or page_title_counts[base_title.lower()] > 1) and ent_slug != m_slug:
                        eff_cat_slug = f"{menu_dir}/{ent_slug}"
                        eff_cat_label = ent_label
                        parent_slug, parent_label = menu_dir, m_lbl
                        ent_pos = dom_route_order.get(route, 50)
                        trail.append((eff_cat_slug, eff_cat_label, ent_pos))
                    else:
                        eff_cat_slug = menu_dir
                        eff_cat_label = m_lbl
                        parent_slug, parent_label = "dashboard", "Dashboard"

                for jp, final_title, doc_slug in entries:
                    folder_titles = used_titles_per_folder[eff_cat_slug]
                    if final_title.lower() in folder_titles:
                        if final_title.endswith("Overview"):
                            continue
                        n = 2
                        while f"{final_title} ({n})".lower() in folder_titles:
                            n += 1
                        final_title = f"{final_title} ({n})"
                    folder_titles.add(final_title.lower())

                    rel_path = f"{eff_cat_slug}/{doc_slug}.mdx" if eff_cat_slug else f"{doc_slug}.mdx"
                    if rel_path in used_rel_paths:
                        cand = doc_slug
                        n = 2
                        while (f"{eff_cat_slug}/{cand}.mdx" if eff_cat_slug else f"{cand}.mdx") in used_rel_paths:
                            cand = f"{doc_slug}-{n}"
                            n += 1
                        doc_slug = cand
                        rel_path = f"{eff_cat_slug}/{doc_slug}.mdx" if eff_cat_slug else f"{doc_slug}.mdx"

                    used_rel_paths.add(rel_path)
                    route_to_rel_path.setdefault(route, rel_path)
                    pos_counter_per_folder[eff_cat_slug] += 1
                    planned.append(
                        PlannedDoc(
                            json_path=jp,
                            route=route,
                            title=final_title,
                            category_slug=eff_cat_slug,
                            category_label=eff_cat_label,
                            doc_slug=doc_slug,
                            rel_doc_path=rel_path,
                            parent_category_slug=parent_slug,
                            parent_category_label=parent_label,
                            position=pos_counter_per_folder[eff_cat_slug],
                            section_position=eff_sec_pos,
                            category_trail=list(trail),
                            is_modal_overlay=(jp in modal_json_paths) or _is_modal_capture(final_title, str(jp)),
                        )
                    )

                for r_jp, r_title, r_slug, m_slug, m_lbl, m_pos in rehomed_dropdowns:
                    menu_dir = f"dashboard/{m_slug}"
                    r_trail = [("dashboard", "Dashboard", 3), (menu_dir, m_lbl, m_pos)]
                    r_folder_titles = used_titles_per_folder[menu_dir]
                    if r_title.lower() in r_folder_titles:
                        n = 2
                        while f"{r_title} ({n})".lower() in r_folder_titles:
                            n += 1
                        r_title = f"{r_title} ({n})"
                    r_folder_titles.add(r_title.lower())

                    r_rel = f"{menu_dir}/{r_slug}.mdx"
                    if r_rel in used_rel_paths:
                        cand = r_slug
                        n = 2
                        while f"{menu_dir}/{cand}.mdx" in used_rel_paths:
                            cand = f"{r_slug}-{n}"
                            n += 1
                        r_slug = cand
                        r_rel = f"{menu_dir}/{r_slug}.mdx"

                    used_rel_paths.add(r_rel)
                    pos_counter_per_folder[menu_dir] += 1
                    planned.append(
                        PlannedDoc(
                            json_path=r_jp,
                            route=f"/{m_slug}",
                            title=r_title,
                            category_slug=menu_dir,
                            category_label=m_lbl,
                            doc_slug=r_slug,
                            rel_doc_path=r_rel,
                            parent_category_slug="dashboard",
                            parent_category_label="Dashboard",
                            position=pos_counter_per_folder[menu_dir],
                            section_position=3,
                            category_trail=r_trail,
                            is_dropdown_only=True,
                        )
                    )

    # Smart post-pass:
    # 1. Detect nested sub-dropdowns (e.g. `administration-user-administration-dropdown` -> `User Administration` under `Administration`)
    #    and nest matching sibling request/email pages cleanly inside `dashboard/<menu>/<sub-menu>/` if present.
    sub_dropdown_map: dict[str, tuple[str, str]] = {}  # parent_menu_dir -> (sub_slug, sub_label)
    for d in planned:
        if not d.is_dropdown_only:
            continue
        menu_slug = d.category_slug.split("/")[-1]
        clean_title = re.sub(r"\s+dropdown$", "", d.title, flags=re.IGNORECASE).strip()
        prefix = d.category_label.strip()
        if clean_title.lower().startswith(prefix.lower()) and len(clean_title) > len(prefix) + 1:
            sub_lbl = clean_title[len(prefix):].strip(" -–—")
            if sub_lbl:
                sub_dropdown_map[d.category_slug] = (slugify(sub_lbl), sub_lbl)

    if sub_dropdown_map:
        for d in planned:
            if d.is_dropdown_only:
                continue
            for parent_dir, (sub_slug, sub_lbl) in sub_dropdown_map.items():
                if d.category_slug.startswith(f"{parent_dir}/"):
                    # Keep sub_slug right under parent_dir (e.g. dashboard/administration/user-administration/...)
                    rest = d.category_slug[len(parent_dir):].lstrip("/")
                    if rest.startswith(f"{sub_slug}/") or rest == sub_slug:
                        continue
                    new_sub_dir = f"{parent_dir}/{sub_slug}"
                    new_cat = f"{new_sub_dir}/{rest}" if rest else new_sub_dir
                    old_rel = d.rel_doc_path
                    d.category_slug = new_cat
                    d.rel_doc_path = f"{new_cat}/{d.doc_slug}.mdx"
                    # Rebuild trail with the nested sub-dropdown folder inserted right after parent_dir
                    new_trail: list[tuple[str, str, int]] = []
                    inserted = False
                    for t_dir, t_lbl, t_pos in d.category_trail:
                        if t_dir == parent_dir:
                            new_trail.append((t_dir, t_lbl, t_pos))
                            new_trail.append((new_sub_dir, sub_lbl, 1))
                            inserted = True
                        elif inserted:
                            t_rest = t_dir[len(parent_dir):].lstrip("/")
                            new_trail.append((f"{new_sub_dir}/{t_rest}", t_lbl, t_pos))
                        else:
                            new_trail.append((t_dir, t_lbl, t_pos))
                    d.category_trail = new_trail
                    if d.route in route_to_rel_path and route_to_rel_path[d.route] == old_rel:
                        route_to_rel_path[d.route] = d.rel_doc_path

    # 2. Smart Dropdown Pruning: keep `*-dropdown` pages ONLY in menu folders that have NO real child pages
    #    (e.g., keep Data Management Dropdown & Marketing Management Dropdown; prune Commerce & Administration dropdowns).
    menus_with_real_pages: set[str] = set()
    for d in planned:
        if not d.is_dropdown_only and d.category_slug.startswith("dashboard/"):
            parts = d.category_slug.split("/")
            if len(parts) >= 2:
                menus_with_real_pages.add(f"{parts[0]}/{parts[1]}")

    filtered: list[PlannedDoc] = []
    for d in planned:
        if d.is_dropdown_only:
            parts = d.category_slug.split("/")
            menu_key = f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else d.category_slug
            if menu_key in menus_with_real_pages:
                continue
        filtered.append(d)

    seen_jsons: set[Path] = set()
    for d in filtered:
        try:
            seen_jsons.add(d.json_path.resolve())
        except OSError:
            seen_jsons.add(d.json_path)

    fp_docs = _discover_forgot_password_docs(input_dir, seen_jsons, used_rel_paths, route_to_rel_path)
    if fp_docs:
        insert_at = 0
        for i, d in enumerate(filtered):
            if d.category_slug in ("", "getting-started"):
                insert_at = i + 1
        filtered[insert_at:insert_at] = fp_docs

    # Guarantee forgot-password steps are ALWAYS ordered by numbered capture folder (001 -> 002 -> 003 -> 004)
    fp_indices = [i for i, d in enumerate(filtered) if d.category_slug == "getting-started/forgot-password"]
    if fp_indices:
        fp_sorted = sorted(
            (filtered[i] for i in fp_indices),
            key=lambda d: _natural_dir_key(d.json_path.parent),
        )
        for pos, d in enumerate(fp_sorted, start=1):
            d.position = pos
        for idx_slot, d in zip(fp_indices, fp_sorted):
            filtered[idx_slot] = d

    return filtered, route_to_rel_path