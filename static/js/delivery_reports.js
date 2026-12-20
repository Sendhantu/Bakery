(function () {
  'use strict';

  var COLORS = {
    caramel: '#C8873A',
    caramelSoft: 'rgba(200,135,58,0.85)',
    sage: '#7A9E7E',
    sageSoft: 'rgba(122,158,126,0.85)',
    brown: '#5C3D2E',
    rose: '#D4847A',
    roseSoft: 'rgba(212,132,122,0.85)',
    grid: 'rgba(92,61,46,0.08)',
    tick: '#7A6A5A',
  };
  var FONT = 'DM Sans, sans-serif';

  var state = { modal: null, chart: null, charts: [] };
  var escapeBound = false;

  function baseOptions() {
    return {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { font: { family: FONT, size: 12 }, color: COLORS.tick, boxWidth: 12 } },
        tooltip: { backgroundColor: '#2C2418', titleColor: '#FDF6EC', bodyColor: '#FDF6EC' },
      },
    };
  }

  function makeOptions(opts) {
    opts = opts || {};
    var options = baseOptions();
    var x = {
      grid: { display: false },
      ticks: { color: COLORS.tick, font: { family: FONT } },
    };
    var y = {
      beginAtZero: true,
      grid: { color: COLORS.grid },
      ticks: { color: COLORS.tick, font: { family: FONT } },
    };
    if (opts.stacked) {
      x.stacked = true;
      y.stacked = true;
    }
    if (opts.yCurrency) {
      y.ticks.callback = function (value) { return '₹' + value; };
    }
    if (opts.yInteger) {
      y.ticks.precision = 0;
    }
    options.scales = { x: x, y: y };
    if (opts.dualAxis) {
      options.scales.y1 = {
        position: 'right',
        beginAtZero: true,
        grid: { drawOnChartArea: false },
        ticks: { color: COLORS.brown, precision: 0, font: { family: FONT } },
      };
    }
    return options;
  }

  function trendConfig(data) {
    return {
      type: 'bar',
      data: {
        labels: data.trend.labels,
        datasets: [
          {
            label: 'Successful',
            data: data.trend.successful,
            backgroundColor: COLORS.sageSoft,
            borderRadius: 6,
            stack: 'deliveries',
          },
          {
            label: 'Failed',
            data: data.trend.failed,
            backgroundColor: COLORS.roseSoft,
            borderRadius: 6,
            stack: 'deliveries',
          },
        ],
      },
      options: makeOptions({ stacked: true, yInteger: true }),
    };
  }

  function revenueConfig(data) {
    return {
      type: 'bar',
      data: {
        labels: data.revenue.labels,
        datasets: [
          {
            label: 'Delivery Fees',
            data: data.revenue.fees,
            backgroundColor: COLORS.caramelSoft,
            borderRadius: 6,
            yAxisID: 'y',
          },
          {
            label: 'Total Delivery Revenue',
            data: data.revenue.total,
            backgroundColor: COLORS.sageSoft,
            borderRadius: 6,
            yAxisID: 'y',
          },
          {
            type: 'line',
            label: 'Free Delivery Orders',
            data: data.revenue.free,
            borderColor: COLORS.brown,
            backgroundColor: 'rgba(92,61,46,0.08)',
            borderWidth: 2,
            tension: 0.35,
            pointBackgroundColor: COLORS.brown,
            pointRadius: 3,
            fill: false,
            yAxisID: 'y1',
          },
        ],
      },
      options: makeOptions({ dualAxis: true, yCurrency: true }),
    };
  }

  function peakConfig(data) {
    var busiest = data.peak.busiest_label;
    var background = data.peak.labels.map(function (label) {
      return label === busiest ? COLORS.caramelSoft : COLORS.sageSoft;
    });
    return {
      type: 'bar',
      data: {
        labels: data.peak.labels,
        datasets: [
          {
            label: 'Deliveries',
            data: data.peak.counts,
            backgroundColor: background,
            borderRadius: 6,
          },
        ],
      },
      options: makeOptions({ yInteger: true }),
    };
  }

  function destroyActiveCharts() {
    state.charts.forEach(function (chart) {
      try { chart.destroy(); } catch (err) { /* noop */ }
    });
    state.charts = [];
    if (state.chart) {
      try { state.chart.destroy(); } catch (err) { /* noop */ }
      state.chart = null;
    }
  }

  var CHART_TITLES = {
    trend: 'Deliveries by Day',
    revenue: 'Delivery Revenue by Day',
    peak: 'Peak Delivery Times',
  };

  function closeModal() {
    if (!state.modal) return;
    state.modal.classList.remove('is-open');
    state.modal.hidden = true;
    document.body.classList.remove('no-scroll');
    if (state.chart) {
      try { state.chart.destroy(); } catch (err) { /* noop */ }
      state.chart = null;
    }
  }

  function openModal(key, registry, rangeLabel) {
    if (!state.modal || !registry[key] || !window.Chart) return;
    var config = JSON.parse(JSON.stringify(registry[key]));
    var titleEl = document.getElementById('delivery-report-modal-title');
    var rangeEl = document.getElementById('delivery-report-modal-range');
    if (titleEl) titleEl.textContent = CHART_TITLES[key] || 'Chart';
    if (rangeEl) rangeEl.textContent = rangeLabel;
    state.modal.hidden = false;
    state.modal.classList.add('is-open');
    document.body.classList.add('no-scroll');
    var canvas = document.getElementById('delivery-report-modal-canvas');
    if (state.chart) {
      try { state.chart.destroy(); } catch (err) { /* noop */ }
    }
    state.chart = new Chart(canvas, config);
    var closeBtn = state.modal.querySelector('[data-delivery-report-close]');
    if (closeBtn) closeBtn.focus();
  }

  function init() {
    var root = document.getElementById('delivery-report-root');
    if (!root || root.dataset.deliveryReportReady === '1' || !window.Chart) return;
    var data;
    try {
      data = JSON.parse(root.dataset.deliveryReport || '{}');
    } catch (err) {
      console.warn('delivery report payload unparsable', err);
      return;
    }
    root.dataset.deliveryReportReady = '1';

    destroyActiveCharts();

    var rangeLabel = root.dataset.deliveryReportRange || data.range_label || '';
    var registry = {};

    var trendCanvas = document.getElementById('deliveryTrendChart');
    if (trendCanvas) {
      registry.trend = trendConfig(data);
      state.charts.push(new Chart(trendCanvas, registry.trend));
    }
    var revenueCanvas = document.getElementById('deliveryRevenueChart');
    if (revenueCanvas) {
      registry.revenue = revenueConfig(data);
      state.charts.push(new Chart(revenueCanvas, registry.revenue));
    }
    var peakCanvas = document.getElementById('deliveryPeakChart');
    if (peakCanvas) {
      registry.peak = peakConfig(data);
      state.charts.push(new Chart(peakCanvas, registry.peak));
    }

    state.modal = document.getElementById('delivery-report-modal');

    root.querySelectorAll('[data-delivery-chart]').forEach(function (card) {
      card.addEventListener('click', function () {
        openModal(card.dataset.deliveryChart, registry, rangeLabel);
      });
      card.addEventListener('keydown', function (event) {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          openModal(card.dataset.deliveryChart, registry, rangeLabel);
        }
      });
    });

    var modal = state.modal;
    if (modal) {
      modal.addEventListener('click', function (event) {
        if (event.target === modal || event.target.closest('[data-delivery-report-close]')) {
          event.preventDefault();
          closeModal();
        }
      });
    }

    if (!escapeBound) {
      escapeBound = true;
      document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && state.modal && state.modal.classList.contains('is-open')) {
          closeModal();
        }
      });
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
  document.addEventListener('sweetcrumbs:admin-page-loaded', init);
})();
