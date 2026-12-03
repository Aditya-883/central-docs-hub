// @ts-check
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {themes as prismThemes} from 'prism-react-renderer';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

/**
 * Isolated single-portal build selector.
 * Matches DevOps Pipeline 4 (DOCS_PORTAL=user | client | admin) and local PORTAL=...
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

if (!PORTAL) {
  throw new Error(
    `Invalid DOCS_PORTAL/PORTAL="${RAW_PORTAL}". Expected one of: user, client, admin`
  );
}

/**
 * Resolve baseUrl for GitHub Pages subpath hosting (build-all/user, build-all/client, build-all/admin).
 * - Override explicitly anytime with DOCS_BASE_URL (e.g. "/user/" for custom domain, "/" for root).
 * - In GitHub Actions without DOCS_BASE_URL, defaults to "/<repo-name>/<portal>/".
 * - Locally without env vars, defaults to "/".
 */
const githubRepoName = process.env.GITHUB_REPOSITORY
  ? process.env.GITHUB_REPOSITORY.split('/')[1]
  : null;
const baseUrl =
  process.env.DOCS_BASE_URL ||
  (githubRepoName ? `/${githubRepoName}/${PORTAL}/` : '/');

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
 * Convert a folder slug (e.g. "market-intel") into a matching camelCase sidebar ID ("marketIntelSidebar").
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
 * Auto-discover top-level navbar items from a portal's docs folder using `_category_.json` labels & positions.
 * Keeps up to `maxDirect` items directly in the navbar and groups overflow under a clean "More" dropdown.
 * @param {string} docsPath
 * @param {number} [maxDirect]
 * @returns {import('@docusaurus/theme-common').NavbarItem[]}
 */
function discoverNavbarItems(docsPath, maxDirect = 6) {
  const absRoot = path.resolve(__dirname, docsPath);
  if (!fs.existsSync(absRoot)) return [];

  /** @type {Array<{sidebarId: string, label: string, position: number, dirName: string}>} */
  const discovered = [];
  for (const entry of fs.readdirSync(absRoot, {withFileTypes: true})) {
    if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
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
    discovered.push({
      sidebarId: toSidebarId(entry.name),
      label,
      position,
      dirName: entry.name,
    });
  }

  discovered.sort((a, b) => a.position - b.position || a.dirName.localeCompare(b.dirName));

  const direct = discovered.slice(0, maxDirect);
  const overflow = discovered.slice(maxDirect);

  /** @type {import('@docusaurus/theme-common').NavbarItem[]} */
  const navItems = direct.map(({sidebarId, label}) => ({
    type: /** @type {const} */ ('docSidebar'),
    sidebarId,
    position: /** @type {const} */ ('left'),
    label,
  }));

  if (overflow.length > 0) {
    navItems.push({
      type: /** @type {const} */ ('dropdown'),
      label: 'More',
      position: /** @type {const} */ ('left'),
      items: overflow.map(({sidebarId, label}) => ({
        type: /** @type {const} */ ('docSidebar'),
        sidebarId,
        label,
      })),
    });
  }
  return navItems;
}

/**
 * @typedef {{type: 'docSidebar', sidebarId: string, position: 'left', label: string}} SidebarNavItem
 * @param {string} docsPath
 * @param {string} relDir
 * @param {string} sidebarId
 * @param {string} label
 * @returns {SidebarNavItem | null}
 */
function docSidebarItem(docsPath, relDir, sidebarId, label) {
  if (!hasDocs(docsPath, relDir)) {
    return null;
  }
  return {
    type: 'docSidebar',
    sidebarId,
    position: 'left',
    label,
  };
}

/**
 * @template T
 * @param {Array<T | null>} items
 * @returns {T[]}
 */
function nonNull(items) {
  return /** @type {T[]} */ (items.filter((item) => item !== null));
}

const PUBLIC_DOCS_PATH = 'docs/govcon360-system-documentation/user-guide';
const CLIENT_DOCS_PATH = 'docs/client-documentation/user-guide';
const ADMIN_DOCS_PATH = 'docs/admin-documentation';

/**
 * @typedef {{
 *   title: string,
 *   tagline: string,
 *   url: string,
 *   docsPath: string,
 *   navbarTitle: string,
 *   navbarItems: import('@docusaurus/theme-common').NavbarItem[],
 *   footerLinks: import('@docusaurus/theme-common').FooterLinkItem[],
 * }} PortalConfig
 * @type {Record<'user' | 'client' | 'admin', PortalConfig>}
 */
const PORTAL_CONFIGS = {
  user: {
    title: 'GovCon360 Docs',
    tagline: 'GovCon360 Public Portal User Guides',
    url: 'https://docs.govcon360.com',
    docsPath: PUBLIC_DOCS_PATH,
    navbarTitle: 'GovCon360 Docs',
    navbarItems: discoverNavbarItems(PUBLIC_DOCS_PATH, 7),
    footerLinks: [
      {
        title: 'GovCon360 Documentation',
        items: [
          {label: 'Welcome', to: '/'},
        ],
      },
    ],
  },

  client: {
    title: 'GovCon360 Client Portal Docs',
    tagline: 'Client Portal User Guides and Workflows',
    url: 'https://client-docs.govcon360.com',
    docsPath: CLIENT_DOCS_PATH,
    navbarTitle: 'GovCon360 Client Docs',
    navbarItems: discoverNavbarItems(CLIENT_DOCS_PATH, 6),
    footerLinks: [
      {
        title: 'Client Portal',
        items: [
          {label: 'Welcome', to: '/'},
        ],
      },
    ],
  },

  admin: {
    title: 'GovCon360 Admin & Developer Docs',
    tagline: 'Internal Admin Guide, APIs, and System Architecture',
    url: 'https://admin-docs.govcon360.com',
    docsPath: ADMIN_DOCS_PATH,
    navbarTitle: 'GovCon360 Admin Docs',
    navbarItems: nonNull([
      docSidebarItem(ADMIN_DOCS_PATH, 'admin-user-guide', 'adminGuideSidebar', 'Admin Guide'),
      docSidebarItem(ADMIN_DOCS_PATH, 'developer-docs/apis', 'apisSidebar', 'APIs'),
      docSidebarItem(ADMIN_DOCS_PATH, 'developer-docs/technical', 'technicalSidebar', 'Technical'),
    ]),
    footerLinks: [
      {
        title: 'Admin Documentation',
        items: [
          {label: 'Admin User Guide', to: '/admin-user-guide/'},
        ],
      },
      {
        title: 'Developer Documentation',
        items: [
          {label: 'Admin Liferay API', to: '/developer-docs/apis/admin-api/liferay-api/'},
          {label: 'Admin Spring Boot API', to: '/developer-docs/apis/admin-api/springboot-api/'},
          {label: 'Client Liferay API', to: '/developer-docs/apis/client-api/liferay-api/'},
          {label: 'Architecture Overview', to: '/developer-docs/technical/architecture-overview'},
        ],
      },
    ],
  },
};

const active = PORTAL_CONFIGS[PORTAL];

/** @type {import('@docusaurus/types').Config} */
const config = {
  title: active.title,
  tagline: active.tagline,
  favicon: 'img/favicon.ico',

  future: {
    v4: true,
  },

  url: active.url,
  baseUrl,

  organizationName: 'nirvanalogic',
  projectName: `govcon360-docs-${PORTAL}`,

  onBrokenLinks: 'warn',

  // Render ```mermaid code blocks as diagrams
  markdown: {
    mermaid: true,
    hooks: {
      onBrokenMarkdownImages: 'warn',
    },
  },
  themes: ['@docusaurus/theme-mermaid'],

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
          path: active.docsPath,
          routeBasePath: '/',
          sidebarPath: './sidebars.js',
        },
        blog: false,
        pages: false,
        theme: {
          customCss: './src/css/custom.css',
        },
      }),
    ],
  ],

  themeConfig:
    /** @type {import('@docusaurus/preset-classic').ThemeConfig} */
    ({
      image: 'img/docusaurus-social-card.jpg',
      colorMode: {
        respectPrefersColorScheme: true,
      },
      navbar: {
        title: active.navbarTitle,
        logo: {
          alt: `${active.navbarTitle} Logo`,
          src: 'img/logo.svg',
        },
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