// @ts-check
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

/**
 * Isolated portal sidebars with dynamic folder auto-discovery.
 *
 * Reads DOCS_PORTAL (CI/CD) or PORTAL (local), default 'user':
 *   - user (alias: public, govcon360) -> docs/govcon360-system-documentation/user-guide
 *   - client                          -> docs/client-documentation/user-guide
 *   - admin                           -> docs/admin-documentation
 * Optional DOCS_PATH overrides the folder (must match docusaurus.config.js).
 */
const RAW_PORTAL = (process.env.DOCS_PORTAL || process.env.PORTAL || 'user').toLowerCase();

/** @type {Record<string, 'user' | 'client' | 'admin'>} */
const PORTAL_ALIASES = {
  user: 'user',
  public: 'user',
  govcon360: 'user',
  client: 'client',
  admin: 'admin',
};
const PORTAL = PORTAL_ALIASES[RAW_PORTAL];

const ENV_DOCS_PATH = process.env.DOCS_PATH;

/** @type {Record<'user' | 'client' | 'admin', string>} */
const DOCS_ROOT_BY_PORTAL = {
  user: path.resolve(__dirname, ENV_DOCS_PATH || 'docs/govcon360-system-documentation/user-guide'),
  client: path.resolve(__dirname, ENV_DOCS_PATH || 'docs/client-documentation/user-guide'),
  admin: path.resolve(__dirname, ENV_DOCS_PATH || 'docs/admin-documentation'),
};

if (!PORTAL || !DOCS_ROOT_BY_PORTAL[PORTAL]) {
  throw new Error(
    `Invalid DOCS_PORTAL/PORTAL="${RAW_PORTAL}" in sidebars.js. Expected one of: user, client, admin`
  );
}

const docsRoot = DOCS_ROOT_BY_PORTAL[PORTAL];

/**
 * Check whether a folder exists and contains at least one .md or .mdx file.
 * @param {string} relDir
 * @returns {boolean}
 */
function hasDocs(relDir) {
  const fullDir = path.join(docsRoot, relDir);
  if (!fs.existsSync(fullDir)) return false;
  /** @type {string[]} */
  const stack = [fullDir];
  while (stack.length > 0) {
    const current = stack.pop();
    if (!current) continue;
    for (const entry of fs.readdirSync(current, {withFileTypes: true})) {
      if (entry.isDirectory()) {
        stack.push(path.join(current, entry.name));
      } else if (/\.(md|mdx)$/i.test(entry.name)) {
        return true;
      }
    }
  }
  return false;
}

/**
 * "market-intel" -> "marketIntelSidebar"
 * @param {string} dirName
 * @returns {string}
 */
function toSidebarId(dirName) {
  const camel = dirName
    .split(/[^a-zA-Z0-9]+/)
    .filter(Boolean)
    .map((part, idx) =>
      idx === 0 ? part.toLowerCase() : part.charAt(0).toUpperCase() + part.slice(1).toLowerCase()
    )
    .join('');
  return `${camel || 'section'}Sidebar`;
}

/**
 * Guarantee unique sidebar IDs (must match the logic in docusaurus.config.js).
 * @template {{sidebarId: string}} T
 * @param {T[]} list
 * @returns {T[]}
 */
function assignUniqueIds(list) {
  const seen = new Set();
  return list.map((item) => {
    let id = item.sidebarId;
    let n = 2;
    while (seen.has(id)) id = `${item.sidebarId.replace(/Sidebar$/, '')}${n++}Sidebar`;
    seen.add(id);
    return {...item, sidebarId: id};
  });
}

/**
 * Auto-discover top-level section folders under docsRoot, sorted by `_category_.json` position.
 * @returns {Array<{sidebarId: string, dirName: string, position: number}>}
 */
function discoverPortalSections() {
  if (!fs.existsSync(docsRoot)) return [];
  /** @type {Array<{sidebarId: string, dirName: string, position: number}>} */
  let sections = [];
  for (const entry of fs.readdirSync(docsRoot, {withFileTypes: true})) {
    if (!entry.isDirectory() || entry.name.startsWith('.') || entry.name === 'node_modules') continue;
    if (!hasDocs(entry.name)) continue;
    let position = 50;
    const catJson = path.join(docsRoot, entry.name, '_category_.json');
    if (fs.existsSync(catJson)) {
      try {
        const meta = JSON.parse(fs.readFileSync(catJson, 'utf8'));
        if (typeof meta.position === 'number') position = meta.position;
      } catch {
        // ignore malformed _category_.json
      }
    }
    sections.push({sidebarId: toSidebarId(entry.name), dirName: entry.name, position});
  }
  sections.sort((a, b) => a.position - b.position || a.dirName.localeCompare(b.dirName));
  return assignUniqueIds(sections);
}

/**
 * Resolve the doc ID of the root index (index.mdx or index.md),
 * handling both `id: "welcome"` and the default `index`.
 * @returns {string | null}
 */
function getRootIndexDocId() {
  const file = ['index.mdx', 'index.md']
    .map((f) => path.join(docsRoot, f))
    .find((p) => fs.existsSync(p));
  if (!file) return null;
  const head = fs.readFileSync(file, 'utf8').slice(0, 2000);
  const match = head.match(/^id:\s*["']?([^"'\r\n]+)["']?/m);
  return match ? match[1].trim() : 'index';
}

/**
 * @param {Array<{sidebarId: string, dirName: string}>} sections
 * @param {boolean} includeRootIndexInFirst
 * @returns {import('@docusaurus/plugin-content-docs').SidebarsConfig}
 */
function buildSectionSidebars(sections, includeRootIndexInFirst = true) {
  /** @type {import('@docusaurus/plugin-content-docs').SidebarsConfig} */
  const result = {};
  let attachedRoot = false;

  for (const {sidebarId, dirName} of sections) {
    /** @type {Array<any>} */
    const items = [];
    if (includeRootIndexInFirst && !attachedRoot) {
      const rootId = getRootIndexDocId();
      if (rootId) {
        items.push(rootId);
        attachedRoot = true;
      }
    }
    if (hasDocs(dirName)) {
      items.push({type: 'autogenerated', dirName});
    }
    if (items.length > 0) {
      result[sidebarId] = items;
    }
  }

  // Safety net: never export an empty sidebar config (keeps startup alive
  // when the docs folder is empty, missing, or has only flat files).
  if (Object.keys(result).length === 0) {
    result.defaultSidebar = [{type: 'autogenerated', dirName: '.'}];
  }
  return result;
}

/** @type {Array<{sidebarId: string, dirName: string}>} */
const activeSections =
  PORTAL === 'admin'
    ? [
        {sidebarId: 'adminGuideSidebar', dirName: 'admin-user-guide'},
        {sidebarId: 'apisSidebar', dirName: 'developer-docs/apis'},
        {sidebarId: 'technicalSidebar', dirName: 'developer-docs/technical'},
      ]
    : discoverPortalSections();

/** @type {import('@docusaurus/plugin-content-docs').SidebarsConfig} */
const sidebars = buildSectionSidebars(activeSections, PORTAL !== 'admin');

export default sidebars;
