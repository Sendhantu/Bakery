// SweetCrumbs admin live-data manager.
// Pages register one fragment endpoint with data-live-refresh-source or
// window.AdminLive.register({ module, endpoint, interval }). Socket.IO handlers
// should call AdminLive.sync()/syncAll() after backend events; business totals,
// finance, stock, and audit figures stay server-calculated in JSON fragments.
(function () {
  'use strict';

  const registry = new Map();
  const DEFAULT_INTERVAL = 30000;
  const MAX_RETRY_DELAY = 60000;

  const moduleNameFrom = (element, endpoint) => {
    const explicit = element?.dataset?.liveModule;
    if (explicit) return explicit;
    const selectorId = element?.id ? element.id.replace(/[^a-z0-9_-]/gi, '-') : '';
    if (selectorId) return selectorId;
    try {
      const url = new URL(endpoint, window.location.origin);
      return url.pathname.replace(/^\/+|\/+$/g, '').replace(/[^a-z0-9_-]/gi, '-') || 'admin-live';
    } catch (error) {
      return 'admin-live';
    }
  };

  const activeEditorInside = (root) => {
    if (!root) return false;
    if (typeof window.SweetCrumbsHasActiveEditor === 'function') {
      return window.SweetCrumbsHasActiveEditor(root);
    }
    const active = document.activeElement;
    return !!(
      active
      && root.contains(active)
      && active.matches('input, textarea, select, [contenteditable="true"]')
    );
  };

  const reinitialize = (root) => {
    if (typeof window.SweetCrumbsInit === 'function') {
      window.SweetCrumbsInit(root || document);
      return;
    }
    document.dispatchEvent(new CustomEvent('sweetcrumbs:live-fragment-updated', {
      detail: { root },
    }));
  };

  const pulse = (element) => {
    if (!element) return;
    element.classList.add('live-fragment-updated');
    window.setTimeout(() => element.classList.remove('live-fragment-updated'), 900);
  };

  const patchFragments = (fragments) => {
    const updated = [];
    Object.entries(fragments || {}).forEach(([selector, html]) => {
      if (!selector || typeof html !== 'string') return;
      const element = document.querySelector(selector);
      if (!element || activeEditorInside(element)) return;
      if (element.outerHTML.trim() === html.trim()) return;

      const template = document.createElement('template');
      template.innerHTML = html.trim();
      const replacement = template.content.firstElementChild;
      if (!replacement) return;

      const scrollState = {};
      element.querySelectorAll('[data-preserve-scroll-key]').forEach((node) => {
        scrollState[node.dataset.preserveScrollKey] = {
          top: node.scrollTop,
          left: node.scrollLeft,
        };
      });
      element.replaceWith(replacement);
      replacement.querySelectorAll('[data-preserve-scroll-key]').forEach((node) => {
        const saved = scrollState[node.dataset.preserveScrollKey];
        if (!saved) return;
        node.scrollTop = saved.top;
        node.scrollLeft = saved.left;
      });
      updated.push(replacement);
      pulse(replacement);
    });

    updated.forEach((element) => reinitialize(element));
    return updated.length;
  };

  const clearRetry = (entry) => {
    if (entry.retryTimer) {
      window.clearTimeout(entry.retryTimer);
      entry.retryTimer = null;
    }
  };

  const stopEntry = (entry) => {
    if (!entry) return;
    if (entry.timer) window.clearInterval(entry.timer);
    clearRetry(entry);
    if (entry.controller) entry.controller.abort();
  };

  const scheduleRetry = (entry, reason) => {
    clearRetry(entry);
    const nextDelay = Math.min(
      entry.retryDelay ? entry.retryDelay * 2 : entry.interval,
      MAX_RETRY_DELAY
    );
    entry.retryDelay = nextDelay;
    entry.retryTimer = window.setTimeout(() => {
      entry.retryTimer = null;
      if (!document.hidden) sync(entry.module, reason || 'retry');
    }, nextDelay);
  };

  async function sync(module, reason) {
    const entry = registry.get(module);
    if (!entry || !entry.endpoint || document.hidden) return { updated: 0, skipped: true };
    if (entry.respectEditors && activeEditorInside(document.body)) {
      return { updated: 0, skipped: true };
    }

    if (entry.controller) entry.controller.abort();
    const controller = new AbortController();
    const sequence = entry.sequence + 1;
    entry.controller = controller;
    entry.sequence = sequence;

    try {
      const response = await fetch(entry.endpoint, {
        headers: {
          Accept: 'application/json',
          'X-Requested-With': 'XMLHttpRequest',
        },
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`Live sync failed (${response.status})`);
      const payload = await response.json();
      if (entry.sequence !== sequence) return { updated: 0, stale: true };
      entry.lastPayload = payload;
      entry.retryDelay = 0;
      clearRetry(entry);

      const updated = patchFragments(payload.fragments || {});
      document.dispatchEvent(new CustomEvent('sweetcrumbs:live-sync', {
        detail: { module, reason, payload, updated },
      }));
      return { updated };
    } catch (error) {
      if (error.name === 'AbortError') return { updated: 0, aborted: true };
      console.warn(`SweetCrumbs live sync failed for ${module}.`, error);
      scheduleRetry(entry, 'retry');
      return { updated: 0, error };
    } finally {
      if (entry.controller === controller) entry.controller = null;
    }
  }

  const register = (options) => {
    const endpoint = options?.endpoint || '';
    if (!endpoint) return null;

    const root = options.root || null;
    const module = options.module || moduleNameFrom(root, endpoint);
    const interval = Math.max(Number(options.interval || DEFAULT_INTERVAL), 5000);

    stopEntry(registry.get(module));
    const entry = {
      module,
      endpoint,
      interval,
      respectEditors: options.respectEditors !== false,
      sequence: 0,
      controller: null,
      timer: null,
      retryDelay: 0,
      retryTimer: null,
      lastPayload: null,
    };
    entry.timer = window.setInterval(() => {
      if (!document.hidden) sync(module, 'interval');
    }, interval);
    registry.set(module, entry);
    return module;
  };

  const syncAll = (reason) => Promise.all(
    Array.from(registry.keys()).map((module) => sync(module, reason || 'manual'))
  );

  const stop = (module) => {
    stopEntry(registry.get(module));
    registry.delete(module);
  };

  const stopAll = () => {
    Array.from(registry.keys()).forEach((module) => stop(module));
  };

  const notify = (eventName, payload) => {
    document.dispatchEvent(new CustomEvent('sweetcrumbs:live-event', {
      detail: { eventName, payload },
    }));
  };

  const autoRegister = (root) => {
    const scope = root || document;
    scope.querySelectorAll?.('[data-live-refresh][data-live-refresh-source]').forEach((element) => {
      const endpoint = element.dataset.liveRefreshSource;
      register({
        module: moduleNameFrom(element, endpoint),
        endpoint,
        interval: Number(element.dataset.liveRefresh || DEFAULT_INTERVAL),
        root: element,
        respectEditors: element.dataset.liveRespectEditors !== 'false',
      });
    });
  };

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) syncAll('visible');
  });
  document.addEventListener('DOMContentLoaded', () => autoRegister(document));

  window.AdminLive = {
    register,
    sync,
    syncAll,
    stop,
    stopAll,
    notify,
    autoRegister,
    patchFragments,
  };
})();
