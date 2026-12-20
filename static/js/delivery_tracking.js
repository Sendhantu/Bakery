(function () {
  'use strict';

  const POLL_INTERVAL_MS = 15000;
  const DATA_ENDPOINT = '/admin/delivery/tracking/data';

  function escapeHtml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function relativeTime(value) {
    if (!value) return null;
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return null;
    const seconds = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
    if (seconds < 45) return 'just now';
    const minutes = Math.round(seconds / 60);
    if (minutes < 60) return `${minutes} minute${minutes === 1 ? '' : 's'} ago`;
    const hours = Math.round(minutes / 60);
    if (hours < 24) return `${hours} hour${hours === 1 ? '' : 's'} ago`;
    const days = Math.round(hours / 24);
    return `${days} day${days === 1 ? '' : 's'} ago`;
  }

  function fact(label, value) {
    return `<div><dt>${escapeHtml(label)}</dt><dd>${value}</dd></div>`;
  }

  function distanceText(item) {
    if (item.distance_remaining_km === null || item.distance_remaining_km === undefined) {
      return '<span class="text-muted">Location unavailable</span>';
    }
    return `${Number(item.distance_remaining_km).toFixed(1)} KM`;
  }

  function etaText(item) {
    if (!item.eta_minutes) return '<span class="text-muted">Unavailable</span>';
    return `${item.eta_minutes} minutes`;
  }

  function locationText(item) {
    const relative = relativeTime(item.last_location_at);
    if (!item.has_live_location || !relative) {
      return '<span class="text-muted">Location unavailable</span>';
    }
    return escapeHtml(relative);
  }

  function renderCard(item) {
    const statusLabel = (item.status_label || item.status || '').replace(/_/g, ' ');
    return `
      <article class="card delivery-tracking-card" data-order-id="${item.order_id}">
        <div class="delivery-tracking-card-head">
          <div>
            <div class="delivery-tracking-order">#${escapeHtml(item.order_number)}</div>
            <div class="text-sm text-muted">Customer: ${escapeHtml(item.customer)}</div>
          </div>
          <span class="admin-status-badge" data-status="${escapeHtml(String(item.status || 'unknown').toLowerCase())}">${escapeHtml(statusLabel)}</span>
        </div>
        <dl class="delivery-tracking-facts">
          ${fact('Delivery Person', escapeHtml(item.agent_name || 'Unassigned'))}
          ${fact('Status', escapeHtml(statusLabel))}
          ${fact('Distance Remaining', distanceText(item))}
          ${fact('ETA', etaText(item))}
          ${fact('Last Location Update', locationText(item))}
        </dl>
        <div class="delivery-tracking-card-foot">
          <a href="/admin/orders/${item.order_id}" class="btn btn-outline btn-sm">View order</a>
        </div>
      </article>`;
  }

  function render(items) {
    const grid = document.getElementById('delivery-tracking-grid');
    if (!grid) return;
    if (!items.length) {
      grid.innerHTML = '<div class="card delivery-tracking-empty"><p class="text-muted" style="margin:0">No active deliveries right now.</p></div>';
      return;
    }
    grid.innerHTML = items.map(renderCard).join('');
  }

  async function refresh() {
    try {
      const response = await fetch(DATA_ENDPOINT, {
        headers: { Accept: 'application/json' },
        cache: 'no-store',
      });
      if (!response.ok) return;
      const data = await response.json();
      render(data.deliveries || []);
      const updated = document.getElementById('delivery-tracking-updated');
      if (updated) updated.textContent = 'Updated ' + new Date().toLocaleTimeString();
    } catch (err) {
      /* keep last known good view */
    }
  }

  function init() {
    const grid = document.getElementById('delivery-tracking-grid');
    if (!grid) return;

    const refreshButton = document.getElementById('delivery-tracking-refresh');
    if (refreshButton) refreshButton.addEventListener('click', refresh);

    const socket = window.sweetCrumbsSocket;
    if (socket) {
      ['order_updated', 'order_status_updated', 'delivery_assignment', 'delivery_location_updated'].forEach((event) => {
        socket.on(event, refresh);
      });
    }

    const indicator = document.getElementById('delivery-tracking-indicator');
    if (indicator && !socket) {
      indicator.innerHTML =
        '<span class="delivery-tracking-live-dot"></span> Polling for updates';
    }

    setInterval(refresh, POLL_INTERVAL_MS);
  }

  document.addEventListener('DOMContentLoaded', init);
})();