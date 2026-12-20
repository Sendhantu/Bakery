(function () {
  'use strict';

  const POLL_INTERVAL_MS = 20000;
  const DATA_ENDPOINT = '/admin/delivery/map/data';

  function escapeHtml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatTimestamp(value) {
    if (!value) return null;
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return null;
    return date.toLocaleString();
  }

  function setPanel(html) {
    const body = document.getElementById('delivery-map-panel-body');
    if (body) body.innerHTML = html;
  }

  function panelRow(label, value) {
    return `<div class="delivery-map-panel-row"><span>${escapeHtml(label)}</span><strong>${value}</strong></div>`;
  }

  function readData() {
    const node = document.getElementById('delivery-map-data');
    if (!node) return {};
    try {
      return JSON.parse(node.textContent) || {};
    } catch (err) {
      return {};
    }
  }

  function buildMap(el, data) {
    const map = window.L.map(el, { zoomControl: false });
    window.L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19,
      attribution: '&copy; OpenStreetMap contributors',
    }).addTo(map);

    const store = data.store || {};
    if (store.has_location) {
      map.setView([store.latitude, store.longitude], 13);
    } else {
      map.setView([20.5937, 78.9629], 4);
    }

    const layerGroups = {
      routes: window.L.layerGroup().addTo(map),
      zones: window.L.layerGroup().addTo(map),
      personnel: window.L.layerGroup().addTo(map),
      orders: window.L.layerGroup().addTo(map),
    };
    window.__deliveryMapState = { map, layerGroups };
  }

  function draw(data) {
    const state = window.__deliveryMapState;
    if (!state) return;
    const groups = state.layerGroups;
    Object.values(groups).forEach((group) => group.clearLayers());

    const store = data.store || {};
    const center = store.has_location ? [store.latitude, store.longitude] : null;

    (data.zones || []).forEach((zone) => {
      if (!center) return;
      const circle = window.L.circle(center, {
        radius: (zone.max_km || 0) * 1000,
        color: zone.color || '#C8873A',
        weight: 2,
        fillColor: zone.color || '#C8873A',
        fillOpacity: 0.08,
      });
      circle.bindTooltip(escapeHtml(zone.name) || 'Delivery zone');
      circle.on('click', () => showZone(zone));
      groups.zones.addLayer(circle);
    });

    (data.routes || []).forEach((route) => {
      const points = (route.points || []).map((point) => [point.lat, point.lng]);
      if (points.length < 2) return;
      const polyline = window.L.polyline(points, {
        color: route.has_live_location ? '#C8873A' : '#9E9E9E',
        weight: route.has_live_location ? 4 : 3,
        dashArray: route.has_live_location ? null : '6 8',
        opacity: 0.85,
      });
      polyline.bindTooltip(
        `#${escapeHtml(route.order_number)} · ${
          route.has_live_location ? 'Live route' : 'Live location unavailable'
        }`,
      );
      groups.routes.addLayer(polyline);
    });

    if (store.has_location) {
      const marker = window.L.circleMarker(center, {
        radius: 9,
        color: '#ffffff',
        weight: 2,
        fillColor: '#8D6748',
        fillOpacity: 1,
      });
      marker.bindTooltip(escapeHtml(store.name) || 'Store');
      marker.on('click', () => showStore(store));
      groups.orders.addLayer(marker);
    }

    (data.personnel || []).forEach((person) => {
      if (!person.has_location) return;
      const marker = window.L.circleMarker([person.latitude, person.longitude], {
        radius: 8,
        color: '#ffffff',
        weight: 2,
        fillColor: person.color || '#2E7D32',
        fillOpacity: 1,
      });
      marker.bindTooltip(
        `${escapeHtml(person.name)} · ${escapeHtml(person.status_label)}${
          person.order_number ? ' · #' + escapeHtml(person.order_number) : ''
        }`,
      );
      marker.on('click', () => showPersonnel(person));
      groups.personnel.addLayer(marker);
    });

    (data.orders || []).forEach((order) => {
      if (!order.has_location) return;
      const marker = window.L.circleMarker([order.latitude, order.longitude], {
        radius: 7,
        color: '#ffffff',
        weight: 2,
        fillColor: '#B4705E',
        fillOpacity: 1,
      });
      marker.bindTooltip(`#${escapeHtml(order.order_number)} · ${escapeHtml(order.customer)}`);
      marker.on('click', () => showOrder(order));
      groups.orders.addLayer(marker);
    });

    applyLayerToggles();
  }

  function applyLayerToggles() {
    const state = window.__deliveryMapState;
    if (!state) return;
    document.querySelectorAll('[data-map-layer]').forEach((input) => {
      const group = state.layerGroups[input.dataset.mapLayer];
      if (!group) return;
      if (input.checked) {
        if (!state.map.hasLayer(group)) state.map.addLayer(group);
      } else if (state.map.hasLayer(group)) {
        state.map.removeLayer(group);
      }
    });
  }

  function bindControls(data) {
    document.querySelectorAll('[data-map-control]').forEach((button) => {
      button.addEventListener('click', () => {
        const state = window.__deliveryMapState;
        if (!state) return;
        const control = button.dataset.mapControl;
        if (control === 'zoom-in') state.map.zoomIn();
        else if (control === 'zoom-out') state.map.zoomOut();
        else if (control === 'center-store') {
          const store = data.store || {};
          if (store.has_location) state.map.setView([store.latitude, store.longitude], 14);
          else setPanel('<p class="text-sm text-muted">Store location is not configured.</p>');
        } else if (control === 'show-all') {
          showAll();
        }
      });
    });
    document.querySelectorAll('[data-map-layer]').forEach((input) => {
      input.addEventListener('change', applyLayerToggles);
    });
  }

  function showAll() {
    const state = window.__deliveryMapState;
    if (!state) return;
    const bounds = window.L.latLngBounds([]);
    Object.values(state.layerGroups).forEach((group) => {
      group.eachLayer((layer) => {
        if (layer.getLatLng) bounds.extend(layer.getLatLng());
        else if (layer.getBounds) bounds.extend(layer.getBounds());
      });
    });
    if (bounds.isValid()) state.map.fitBounds(bounds.pad(0.2));
    else setPanel('<p class="text-sm text-muted">No delivery locations available to show.</p>');
  }

  function showStore(store) {
    setPanel(`
      <div class="delivery-map-panel-title">🏪 ${escapeHtml(store.name || 'Store')}</div>
      <p class="text-sm text-muted" style="margin:0.25rem 0 0.5rem">Store location</p>
      ${store.address ? panelRow('Address', escapeHtml(store.address)) : ''}
      ${store.phone ? panelRow('Phone', escapeHtml(store.phone)) : ''}
      ${panelRow('Coordinates', `${store.latitude}, ${store.longitude}`)}
    `);
  }

  function showZone(zone) {
    const freeText =
      zone.free_radius_km !== null && zone.free_radius_km !== undefined
        ? `Free within ${zone.free_radius_km} KM`
        : 'Not configured';
    const minOrder =
      zone.min_order_value !== null && zone.min_order_value !== undefined
        ? `₹${Math.round(zone.min_order_value)}`
        : 'Not configured';
    setPanel(`
      <div class="delivery-map-panel-title">📍 ${escapeHtml(zone.name)}</div>
      <p class="text-sm text-muted" style="margin:0.25rem 0 0.5rem">Delivery zone</p>
      ${panelRow('Distance range', `${zone.min_km} – ${zone.max_km} KM`)}
      ${panelRow('Delivery fee', `₹${Math.round(zone.delivery_fee)}`)}
      ${panelRow('Free delivery', escapeHtml(freeText))}
      ${panelRow('Min order for delivery', escapeHtml(minOrder))}
      ${panelRow('Active orders', zone.active_orders)}
      ${zone.branch_name ? panelRow('Branch', escapeHtml(zone.branch_name)) : ''}
    `);
  }

  function showPersonnel(person) {
    setPanel(`
      <div class="delivery-map-panel-title">🛵 ${escapeHtml(person.name)}</div>
      <p class="text-sm text-muted" style="margin:0.25rem 0 0.5rem">Delivery person</p>
      ${panelRow('Status', escapeHtml(person.status_label))}
      ${panelRow('Current order', person.order_number ? `#${escapeHtml(person.order_number)}` : 'None')}
      ${panelRow('Location', person.has_location ? `${person.latitude}, ${person.longitude}` : 'Location unavailable')}
      ${panelRow('Last update', formatTimestamp(person.last_location_at) || 'Location unavailable')}
      ${person.phone ? panelRow('Phone', escapeHtml(person.phone)) : ''}
      ${person.branch_name ? panelRow('Branch', escapeHtml(person.branch_name)) : ''}
    `);
  }

  function showOrder(order) {
    setPanel(`
      <div class="delivery-map-panel-title">📦 #${escapeHtml(order.order_number)}</div>
      <p class="text-sm text-muted" style="margin:0.25rem 0 0.5rem">Delivery order</p>
      ${panelRow('Customer', escapeHtml(order.customer))}
      ${panelRow('Status', escapeHtml(String(order.status || '').replace(/_/g, ' ')))}
      ${panelRow('Rider', order.agent_name ? escapeHtml(order.agent_name) : 'Unassigned')}
      ${panelRow('Location', order.has_location ? `${order.latitude}, ${order.longitude}` : 'Location unavailable')}
      ${order.address ? panelRow('Address', escapeHtml(order.address)) : ''}
      <div style="margin-top:0.6rem"><a class="btn btn-outline btn-sm" href="/admin/orders/${order.id}">View order</a></div>
    `);
  }

  function renderPanel(data) {
    const store = data.store || {};
    const zones = data.zones || [];
    const personnel = data.personnel || [];
    const orders = data.orders || [];
    const locatedPersonnel = personnel.filter((person) => person.has_location);
    const unlocatedPersonnel = personnel.filter((person) => !person.has_location);

    let html = '';
    if (!store.has_location) {
      html +=
        '<div class="delivery-map-notice">Store location is not configured, so the store marker and zones cannot be shown. Set <code>STORE_LATITUDE</code> and <code>STORE_LONGITUDE</code>.</div>';
    }
    html += '<div class="delivery-map-summary">';
    html += panelRow('Delivery zones', zones.length);
    html += panelRow('Personnel with location', locatedPersonnel.length);
    html += panelRow('Active deliveries', orders.length);
    html += panelRow('Store location', store.has_location ? `${store.latitude}, ${store.longitude}` : 'Unavailable');
    html += '</div>';

    if (unlocatedPersonnel.length) {
      html += `<p class="text-sm text-muted" style="margin-top:0.75rem">${unlocatedPersonnel.length} personnel have no live location yet: ${escapeHtml(
        unlocatedPersonnel.map((person) => person.name).join(', '),
      )}</p>`;
    }

    if (orders.length) {
      html += '<div class="delivery-map-list-title">Active deliveries</div><ul class="delivery-map-list">';
      orders.forEach((order) => {
        html += `<li><button type="button" data-map-focus-order="${order.id}">#${escapeHtml(order.order_number)} · ${escapeHtml(order.customer)}</button></li>`;
      });
      html += '</ul>';
    }

    setPanel(html);
    document.querySelectorAll('[data-map-focus-order]').forEach((button) => {
      button.addEventListener('click', () => {
        const orderId = Number(button.dataset.mapFocusOrder);
        const order = orders.find((item) => item.id === orderId);
        if (!order) return;
        const state = window.__deliveryMapState;
        if (state && order.has_location) state.map.setView([order.latitude, order.longitude], 15);
        showOrder(order);
      });
    });
  }

  function bindRealtime() {
    const socket = window.sweetCrumbsSocket;
    if (!socket) return;
    ['order_updated', 'order_status_updated', 'delivery_assignment', 'delivery_location_updated'].forEach(
      (event) => socket.on(event, refresh),
    );
  }

  function refresh() {
    if (!window.L) return;
    fetch(DATA_ENDPOINT, { headers: { Accept: 'application/json' }, cache: 'no-store' })
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        if (!data) return;
        draw(data);
        renderPanel(data);
      })
      .catch(() => {
        /* keep last known good view */
      });
  }

  function init() {
    const panel = document.getElementById('delivery-map-panel');
    if (!panel) return;
    const data = readData();

    if (!window.L) {
      const fallback = document.getElementById('delivery-map-fallback');
      if (fallback) fallback.hidden = false;
      const mapEl = document.getElementById('delivery-map');
      if (mapEl) mapEl.style.display = 'none';
      renderPanel(data);
      return;
    }

    buildMap(document.getElementById('delivery-map'), data);
    draw(data);
    bindControls(data);
    bindRealtime();
    renderPanel(data);
    setInterval(refresh, POLL_INTERVAL_MS);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();