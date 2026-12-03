/**
 * hideLinkUrls.js  (Docusaurus client module, registered in docusaurus.config.js)
 *
 * Goal: when these docs are shown inside the Liferay iframe, hovering/focusing a
 * link must NOT show its URL in the browser's bottom-left status bar, and links to
 * this docs site must navigate INSIDE the iframe (never in a new tab).
 *
 * How: every <a href> has its href moved to a data attribute (nothing for the
 * browser to display). Clicks are handled here and routed through Docusaurus'
 * router, so navigation stays instant (no full page reload).
 *
 * Side effects (intended): "Copy link address", dragging links and
 * Ctrl/Shift/middle-click "open in new tab" are disabled on docs links.
 */
import ExecutionEnvironment from '@docusaurus/ExecutionEnvironment';
 
const STORE = 'data-docs-href';
 
// Links to these origins are treated as THIS site: they open inside the iframe and
// are routed to the same path here. The ACTIVE portal's configured `url` (docs / client-docs /
// admin-docs .govcon360.com) is added automatically from the page's canonical tag; list any
// extra domains of the SAME portal here. Other portals' domains open in a new tab.
const INTERNAL_ORIGINS = [];
 
let started = false;
 
function internalOrigins() {
  const set = new Set([window.location.origin]);
  INTERNAL_ORIGINS.forEach((o) => {
    try {
      set.add(new URL(o).origin);
    } catch (e) {
      /* ignore */
    }
  });
  ["link[rel='canonical']", "meta[property='og:url']"].forEach((selector) => {
    const el = document.querySelector(selector);
    const value = el && (el.getAttribute('href') || el.getAttribute('content'));
    try {
      if (value) set.add(new URL(value).origin);
    } catch (e) {
      /* ignore */
    }
  });
  return set;
}
 
function strip(anchor) {
  const href = anchor.getAttribute('href');
  if (href === null) return;
  anchor.setAttribute(STORE, href);
  anchor.removeAttribute('href');
  // An <a> without href is not focusable / announced as a link by default.
  anchor.setAttribute('role', 'link');
  if (!anchor.hasAttribute('tabindex')) anchor.setAttribute('tabindex', '0');
  anchor.removeAttribute('title'); // a tooltip could repeat the URL
}
 
function stripAll(root) {
  if (!root || root.nodeType !== 1) return;
  if (root.matches('a[href]')) strip(root);
  root.querySelectorAll('a[href]').forEach(strip);
}
 
function navigate(anchor, event) {
  const raw = anchor.getAttribute(STORE);
  if (!raw) return;
 
  let url;
  try {
    url = new URL(raw, window.location.href);
  } catch (e) {
    return;
  }
 
  // Open-in-new-tab gestures would expose the URL: ignore them.
  if (event && (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)) {
    return;
  }
 
  // mailto:, tel:, ...
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    window.location.href = url.href;
    return;
  }
 
  const isInternalSite = internalOrigins().has(url.origin);
  // Only real downloads/assets leave the iframe (new tab). Every other same-site link,
  // including .md/.mdx/.html and BROKEN links, is routed INSIDE the iframe, so Docusaurus
  // shows its own "Page Not Found" there instead of opening a new tab.
  const looksLikeFile =
    /\.(pdf|zip|rar|7z|gz|tgz|tar|docx?|xlsx?|pptx?|csv|png|jpe?g|gif|svg|webp|ico|mp4|webm|mp3|wav|json|xml|txt)$/i.test(
      url.pathname,
    );
 
  // Other websites, downloads and files: new tab. Links to this docs site (even with
  // the hosted domain or target="_blank") stay inside the iframe.
  if (!isInternalSite || anchor.hasAttribute('download') || looksLikeFile) {
    window.open(url.href, '_blank', 'noopener,noreferrer');
    return;
  }
 
  const samePage =
    url.pathname === window.location.pathname && url.search === window.location.search;
 
  window.history.pushState(null, '', url.pathname + url.search + url.hash);
  // Docusaurus' router (react-router v5) listens to popstate -> re-renders the page.
  window.dispatchEvent(new PopStateEvent('popstate', {state: null}));
 
  if (url.hash) {
    const id = decodeURIComponent(url.hash.slice(1));
    requestAnimationFrame(() => {
      const el = document.getElementById(id);
      if (el) el.scrollIntoView();
    });
  } else if (!samePage) {
    window.scrollTo(0, 0);
  }
}
 
function start() {
  if (started) return;
  started = true;
 
  const style = document.createElement('style');
  style.textContent = 'a[' + STORE + ']{cursor:pointer}';
  document.head.appendChild(style);
 
  stripAll(document.body);
 
  // Capture phase: runs before React's handlers, so we fully control navigation.
  document.addEventListener(
    'click',
    (event) => {
      const a =
        event.target instanceof Element ? event.target.closest('a[' + STORE + ']') : null;
      if (!a) return;
      event.preventDefault();
      event.stopPropagation();
      navigate(a, event);
    },
    true,
  );
 
  document.addEventListener(
    'auxclick',
    (event) => {
      if (event.target instanceof Element && event.target.closest('a[' + STORE + ']')) {
        event.preventDefault();
      }
    },
    true,
  );
 
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter') return;
    const a =
      event.target instanceof Element ? event.target.closest('a[' + STORE + ']') : null;
    if (a) {
      event.preventDefault();
      navigate(a, event);
    }
  });
 
  // React renders new links on every page change (and may restore hrefs): strip again.
  new MutationObserver((mutations) => {
    for (const m of mutations) {
      if (m.type === 'attributes') {
        if (m.target.matches && m.target.matches('a[href]')) strip(m.target);
      } else {
        m.addedNodes.forEach(stripAll);
      }
    }
  }).observe(document.body, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['href'],
  });
}
 
// IMPORTANT: client modules are ALSO executed during server-side rendering
// (`npm run build`), where `window`/`document` do not exist. Guard everything.
if (ExecutionEnvironment.canUseDOM) {
  // Wait for load + hydration; changing the DOM earlier causes hydration warnings.
  const begin = () => setTimeout(start, 400);
  if (document.readyState === 'complete') begin();
  else window.addEventListener('load', begin, {once: true});
}
 
export function onRouteUpdate() {
  if (ExecutionEnvironment.canUseDOM && started) stripAll(document.body);
}