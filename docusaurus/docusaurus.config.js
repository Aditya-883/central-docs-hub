// @ts-check
import fs from 'node:fs';
import path from 'node:path';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import {themes as prismThemes} from 'prism-react-renderer';

const require = createRequire(import.meta.url);
const __dirname = path.dirname(fileURLToPath(import.meta.url));

/**
 * Isolated single-portal build selector (or 'all' for local combined preview).
 * CI uses DOCS_PORTAL=user | client | admin; local dev can use PORTAL=...
 */
const RAW_PORTAL = (process.env.DOCS_PORTAL || process.env.PORTAL || 'user').toLowerCase();

/** @type {Record<string, 'user' | 'client' | 'admin' | 'all'>} */
const PORTAL_ALIASES = {
  user: 'user',
  public: 'user',
  govcon360: 'user',
  client: 'client',
  admin: 'admin',
  all: 'all',
};
const PORTAL = PORTAL_ALIASES[RAW_PORTAL];

if (!PORTAL) {
  throw new Error(
    `Invalid DOCS_PORTAL/PORTAL="${RAW_PORTAL}". Expected one of: user, client, admin, all`
  );
}

const IN_ACTIONS = process.env.GITHUB_ACTIONS === 'true';

/**
 * GitHub Pages hosting:
 *   https://<owner>.github.io/<repo>/<portal>/
 * Overrides: DOCS_SITE_URL, DOCS_BASE_URL (e.g. "/" for local root preview).
 */
const GH_OWNER = process.env.GITHUB_REPOSITORY_OWNER || 'harshh122';
const GH_REPO = process.env.GITHUB_REPOSITORY
  ? process.env.GITHUB_REPOSITORY.split('/')[1]
  : 'central-docs-hub';

const baseUrl =
  process.env.DOCS_BASE_URL ||
  (IN_ACTIONS ? `/${GH_REPO}/${PORTAL}/` : '/');
const siteUrl = process.env.DOCS_SITE_URL || `https://${GH_OWNER}.github.io`;

/** Safe optional-package check */
function canResolve(id) {
  try {
    require.resolve(id);
    return true;
  } catch {
    return false;
  }
}
const HAS_MERMAID = canResolve('@docusaurus/theme-mermaid');
if (!HAS_MERMAID) {
  console.warn('[docs] @docusaurus/theme-mermaid not installed - mermaid diagrams disabled.');
}

/**
 * @param {string} docsPath
 * @param {string} relDir
 * @returns {boolean}
 */
function hasDocs(docsPath, relDir) {
  const fullDir = path.resolve(__dirname, docsPath, relDir);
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
 * "market-intel" -> "marketIntelSidebar" (MUST match sidebars.js)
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
 * Guarantee unique sidebar IDs (MUST match sidebars.js).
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
 * Auto-discover top-level navbar items from a portal's docs folder.
 * @param {string} docsPath
 * @param {number} [maxDirect]
 * @param {string[]} [excludeDirs]
 * @returns {any[]}
 */
function discoverNavbarItems(docsPath, maxDirect = 6, excludeDirs = []) {
  const absRoot = path.resolve(__dirname, docsPath);
  if (!fs.existsSync(absRoot)) return [];

  /** @type {Array<{sidebarId: string, label: string, position: number, dirName: string}>} */
  let discovered = [];
  for (const entry of fs.readdirSync(absRoot, {withFileTypes: true})) {
    if (!entry.isDirectory() || entry.name.startsWith('.') || entry.name === 'node_modules') continue;
    if (excludeDirs.includes(entry.name)) continue;
    if (!hasDocs(docsPath, entry.name)) continue;

    let label = entry.name
      .split('-')
      .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
      .join(' ');
    let position = 50;
    const catJson = path.join(absRoot, entry.name, '_category_.json');
    if (fs.existsSync(catJson)) {
      try {
        const meta = JSON.parse(fs.readFileSync(catJson, 'utf8'));
        if (typeof meta.label === 'string' && meta.label.trim()) label = meta.label.trim();
        if (typeof meta.position === 'number') position = meta.position;
      } catch {
        // ignore malformed _category_.json
      }
    }
    discovered.push({sidebarId: toSidebarId(entry.name), label, position, dirName: entry.name});
  }

  discovered.sort((a, b) => a.position - b.position || a.dirName.localeCompare(b.dirName));
  discovered = assignUniqueIds(discovered);

  const direct = discovered.slice(0, maxDirect);
  const overflow = discovered.slice(maxDirect);

  /** @type {any[]} */
  const navItems = direct.map(({sidebarId, label}) => ({
    type: 'docSidebar',
    sidebarId,
    position: 'left',
    label,
  }));

  if (overflow.length > 0) {
    navItems.push({
      type: 'dropdown',
      label: 'More',
      position: 'left',
      items: overflow.map(({sidebarId, label}) => ({
        type: 'docSidebar',
        sidebarId,
        label,
      })),
    });
  }
  return navItems;
}

/**
 * @param {string} docsPath
 * @param {string} relDir
 * @param {string} sidebarId
 * @param {string} label
 */
function docSidebarItem(docsPath, relDir, sidebarId, label) {
  if (!hasDocs(docsPath, relDir)) return null;
  return {type: 'docSidebar', sidebarId, position: 'left', label};
}

/**
 * @template T
 * @param {Array<T | null>} items
 * @returns {T[]}
 */
function nonNull(items) {
  return /** @type {T[]} */ (items.filter((item) => item !== null));
}

const ENV_DOCS_PATH = process.env.DOCS_PATH;

const PUBLIC_DOCS_PATH = ENV_DOCS_PATH || 'docs/govcon360-system-documentation/user-guide';
const CLIENT_DOCS_PATH = ENV_DOCS_PATH || 'docs/client-documentation/user-guide';
const ADMIN_DOCS_PATH = ENV_DOCS_PATH || 'docs/admin-documentation';

const PORTAL_CONFIGS = {
  user: {
    title: 'GovCon360 Docs',
    tagline: 'GovCon360 Public Portal User Guides',
    docsPath: PUBLIC_DOCS_PATH,
    navbarTitle: 'GovCon360 Docs',
    navbarItems: discoverNavbarItems(PUBLIC_DOCS_PATH, 7),
    footerLinks: [
      {
        title: 'GovCon360 Documentation',
        items: [{label: 'Welcome', to: '/'}],
      },
    ],
  },

  client: {
    title: 'GovCon360 Client Portal Docs',
    tagline: 'Client Portal User Guides and Workflows',
    docsPath: CLIENT_DOCS_PATH,
    navbarTitle: 'GovCon360 Client Docs',
    navbarItems: discoverNavbarItems(CLIENT_DOCS_PATH, 6),
    footerLinks: [
      {
        title: 'Client Portal',
        items: [{label: 'Welcome', to: '/'}],
      },
    ],
  },

  admin: {
    title: 'GovCon360 Admin & Developer Docs',
    tagline: 'Internal Admin Guide, APIs, and System Architecture',
    docsPath: ADMIN_DOCS_PATH,
    navbarTitle: 'GovCon360 Admin Docs',
    navbarItems: [
      ...nonNull([
        docSidebarItem(ADMIN_DOCS_PATH, 'admin-user-guide', 'adminGuideSidebar', 'Admin Guide'),
        docSidebarItem(ADMIN_DOCS_PATH, 'developer-docs/apis', 'apisSidebar', 'APIs'),
        docSidebarItem(ADMIN_DOCS_PATH, 'developer-docs/technical', 'technicalSidebar', 'Technical'),
      ]),
      // Auto-discover any extra folders inside admin-documentation so nothing is silently hidden
      ...discoverNavbarItems(ADMIN_DOCS_PATH, 5, ['admin-user-guide', 'developer-docs']),
    ],
    footerLinks: [
      {
        title: 'Admin Documentation',
        items: [{label: 'Admin User Guide', to: '/admin-user-guide/'}],
      },
      {
        title: 'Developer Documentation',
        items: [
          {label: 'Liferay API', to: '/developer-docs/apis/liferay-api/'},
          {label: 'Spring Boot API', to: '/developer-docs/apis/springboot-api/'},
          {label: 'Architecture Overview', to: '/developer-docs/technical/architecture-overview'},
        ],
      },
    ],
  },

  all: {
    title: 'GovCon360 Documentation',
    tagline: 'User, client, admin, and developer documentation',
    docsPath: ENV_DOCS_PATH || 'docs',
    navbarTitle: 'GovCon360 Documentation',
    navbarItems: [
      {
        type: 'docSidebar',
        sidebarId: 'allDocsSidebar',
        position: 'left',
        label: 'All Documentation',
      },
    ],
    footerLinks: [
      {
        title: 'Documentation',
        items: [{label: 'All Documentation', to: '/'}],
      },
    ],
  },
};

const active = PORTAL_CONFIGS[PORTAL];

function resolveDocsPathSafely(docsPath) {
  const abs = path.resolve(__dirname, docsPath);
  if (fs.existsSync(abs) && fs.statSync(abs).isDirectory()) return docsPath;

  if (process.env.DOCS_STRICT === 'true') {
    throw new Error(
      `[docs] Docs folder "${docsPath}" not found for portal "${PORTAL}" (DOCS_STRICT=true).`
    );
  }

  const fallbackRel = path.join('.fallback-docs', PORTAL);
  const fallbackAbs = path.resolve(__dirname, fallbackRel);
  fs.mkdirSync(fallbackAbs, {recursive: true});
  const indexFile = path.join(fallbackAbs, 'index.md');
  if (!fs.existsSync(indexFile)) {
    fs.writeFileSync(
      indexFile,
      `---\nslug: /\ntitle: Docs not found\n---\n\nNo documents were found at \`${docsPath}\`.\n`
    );
  }
  const msg = `Docs folder "${docsPath}" not found for portal "${PORTAL}" - using placeholder docs.`;
  console.warn(IN_ACTIONS ? `::warning::${msg}` : `[docs] ${msg}`);
  return fallbackRel;
}

const hasCustomCss = fs.existsSync(path.resolve(__dirname, 'src/css/custom.css'));
const hasLogo = fs.existsSync(path.resolve(__dirname, 'static/img/logo.svg'));
const hideLinksModule = path.resolve(__dirname, 'src/clientModules/hideLinkUrls.js');
const hasHideLinks = fs.existsSync(hideLinksModule);

/** @type {import('@docusaurus/types').Config} */
const config = {
  title: active.title,
  tagline: active.tagline,
  favicon: 'img/favicon.ico',

  future: {
    v4: true,
  },

  url: siteUrl,
  baseUrl,

  organizationName: GH_OWNER,
  projectName: GH_REPO,

  onBrokenLinks: 'warn',
  onBrokenAnchors: 'warn',

  markdown: {
    mermaid: HAS_MERMAID,
    hooks: {
      onBrokenMarkdownImages: 'warn',
    },
  },
  themes: HAS_MERMAID ? ['@docusaurus/theme-mermaid'] : [],
  ...(hasHideLinks ? {clientModules: [hideLinksModule]} : {}),

  i18n: {
    defaultLocale: 'en',
    locales: ['en'],
  },

  presets: [
    [
      'classic',
      /** @type {import('@docusaurus/preset-classic').Options} */
      ({
        docs: {
          path: resolveDocsPathSafely(active.docsPath),
          routeBasePath: '/',
          sidebarPath: './sidebars.js',
        },
        blog: false,
        pages: false,
        theme: hasCustomCss ? {customCss: './src/css/custom.css'} : {},
      }),
    ],
  ],

  themeConfig:
    /** @type {import('@docusaurus/preset-classic').ThemeConfig} */
    ({
      image: 'img/docusaurus-social-card.jpg',
      colorMode: {
        defaultMode: 'dark',
        respectPrefersColorScheme: true,
      },
      navbar: {
        title: active.navbarTitle,
        ...(hasLogo
          ? {
              logo: {
                alt: `${active.navbarTitle} Logo`,
                src: 'img/logo.svg',
                href: PORTAL === 'admin' ? '/admin-user-guide/' : '/',
              },
            }
          : {}),
        items: active.navbarItems,
      },
      footer: {
        style: 'dark',
        links: active.footerLinks,
        copyright: `Copyright © ${new Date().getFullYear()} GovCon 360 / Nirvana Logic. Built with Docusaurus.`,
      },
      prism: {
        theme: prismThemes.github,
        darkTheme: prismThemes.dracula,
      },
    }),
};

export default config;
