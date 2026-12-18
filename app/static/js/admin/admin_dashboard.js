// Panel super-admin / Dashboard
(function () {
  const { kpiCard, currency, formatMonth, statusBadge } = window.adminUI;

  let mrrChart = null;

  // "2026-07" → "vs. jul". Se parsea por componentes en vez de con new Date(str)
  // para no arrastrar el corrimiento de un día que sufren las cadenas de solo
  // fecha en zonas detrás de UTC (mismo motivo que parseLocalDate en admin_shared).
  function etiquetaMesAnterior(mesIso) {
    const m = /^(\d{4})-(\d{2})$/.exec(mesIso || '');
    if (!m) return null;
    const d = new Date(+m[1], +m[2] - 1, 1);
    return `vs. ${d.toLocaleDateString('es-MX', { month: 'short' })}`;
  }

  async function loadKpis() {
    const data = await adminApi.get('/stats/overview');
    const grid = document.getElementById('kpi-grid');
    invDom.clearChildren(grid);
    const etiquetaMes = etiquetaMesAnterior(data.mes_anterior);
    grid.appendChild(kpiCard({
      label: 'Clínicas totales',
      value: data.total_tenants,
      icon: 'building-2',
      href: '/admin/tenants',
      delta: data.total_tenants - data.total_tenants_mes_anterior,
      deltaLabel: etiquetaMes,
    }));
    grid.appendChild(kpiCard({
      label: 'Activas',
      value: data.activos,
      icon: 'check-circle',
      hint: `${data.suspendidos} suspendidas, ${data.rechazados} rechazadas`,
      href: '/admin/tenants?status=active',
    }));
    grid.appendChild(kpiCard({
      label: 'Pendientes',
      value: data.pendientes,
      icon: 'hourglass',
      hint: 'Esperando aprobación',
      href: '/admin/tenants?status=pending',
    }));
    grid.appendChild(kpiCard({
      label: 'Nuevas este mes',
      value: data.nuevos_este_mes,
      icon: 'sparkles',
      hint: `${data.total_users} usuarios totales`,
      href: '/admin/tenants?nuevas=mes',
      delta: data.nuevos_este_mes - data.nuevos_mes_anterior,
      deltaLabel: etiquetaMes,
    }));

    if (data.en_mora > 0) {
      grid.appendChild(kpiCard({
        label: 'En mora',
        value: data.en_mora,
        icon: 'alert-triangle',
        hint: 'Cobro vencido, sin pagar',
        href: '/admin/tenants?sub_estado=mora&tipo=paga',
      }));
    }

    if (data.en_gracia > 0) {
      grid.appendChild(kpiCard({
        label: 'En gracia',
        value: data.en_gracia,
        icon: 'clock',
        hint: 'Cobro pendiente, en periodo de gracia',
        href: '/admin/tenants?sub_estado=gracia',
      }));
    }

    if (data.por_cobrar > 0) {
      grid.appendChild(kpiCard({
        label: 'Por cobrar',
        value: data.por_cobrar,
        icon: 'bell-ring',
        hint: `${currency(data.por_cobrar_monto)} por transferencia (vencidos + 7 días)`,
        href: '/admin/vencimientos',
      }));
    }

    if (data.subs_by_plan && data.subs_by_plan.length > 0) {
      const planHint = data.subs_by_plan.map(s => `${s.plan}: ${s.count}`).join(', ');
      grid.appendChild(kpiCard({
        label: 'Suscripciones',
        value: data.subs_by_plan.reduce((sum, s) => sum + s.count, 0),
        icon: 'credit-card',
        hint: planHint,
        href: '/admin/planes',
      }));
    }

    await loadSolicitudesPendientes(grid);

    if (typeof lucide !== 'undefined') lucide.createIcons();
  }

  async function loadSolicitudesPendientes(grid) {
    try {
      const r = await adminApi.get('/asientos?estado=pendiente');
      const n = (r.asientos || []).length;
      grid.appendChild(kpiCard({
        label: 'Solicitudes recepcionista',
        value: String(n),
        icon: 'user-plus',
        hint: n ? 'Pendientes de aprobar' : 'Sin pendientes',
        href: '/admin/solicitudes?estado=pendiente',
      }));
    } catch (_) {}
  }

  // ── Ingresos de la web ────────────────────────────────────────────────────
  const COLOR_COBRADO = '#005db6';
  const COLOR_PENDIENTE = '#e3a008';
  const METODO_LABEL = {
    transferencia: 'Transferencia', efectivo: 'Efectivo', tarjeta: 'Tarjeta',
    clip: 'Clip', otro: 'Otro',
  };
  let ingresos = null;
  let mesesSel = 12;
  let desgloseSel = 'por_plan';

  // Montos cortos para ejes: $950, $1.5k, $12k, $1.2M
  function currencyShort(v) {
    const n = Number(v) || 0;
    if (Math.abs(n) >= 1e6) return `$${(n / 1e6).toFixed(1)}M`;
    if (Math.abs(n) >= 1e3) return `$${(n / 1e3).toFixed(n >= 1e4 ? 0 : 1)}k`;
    return `$${n.toFixed(0)}`;
  }

  function marcarActivo(selector, attr, valor) {
    document.querySelectorAll(selector).forEach(b => {
      const on = b.dataset[attr] === String(valor);
      b.classList.toggle('bg-cs-surface-bright', on);
      b.classList.toggle('text-cs-on-surface', on);
      b.classList.toggle('shadow-sm', on);
      b.classList.toggle('text-cs-on-surface-var', !on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  function renderIngresosKpis(d) {
    const grid = document.getElementById('ingresos-kpis');
    invDom.clearChildren(grid);
    grid.appendChild(kpiCard({
      label: 'MRR',
      value: currency(d.mrr),
      icon: 'repeat',
      hint: `${d.clientes_pago} clínicas de paga · ${currency(d.arpu)} promedio`,
      href: '/admin/tenants?tipo=paga',
    }));
    grid.appendChild(kpiCard({
      label: 'ARR',
      value: currency(d.arr),
      icon: 'trending-up',
      hint: 'MRR × 12, si nadie cancela',
    }));
    grid.appendChild(kpiCard({
      label: 'Cobrado este mes',
      value: currency(d.cobrado_mes),
      icon: 'wallet',
      hint: `${currency(d.cobrado_mes_anterior)} en todo el mes anterior`,
      href: '/admin/pagos',
      delta: d.cobrado_mes - d.cobrado_mes_anterior,
      deltaLabel: etiquetaMesAnterior(d.mes_anterior),
      deltaFormat: currency,
    }));
    grid.appendChild(kpiCard({
      label: 'Pendiente en Clip',
      value: currency(d.pendiente_total),
      icon: 'hourglass',
      hint: d.pendiente_count
        ? `${d.pendiente_count} cobro${d.pendiente_count === 1 ? '' : 's'} sin pagar`
        : 'Sin cobros pendientes',
      href: '/admin/pagos?clip_status=PENDING',
    }));
  }

  function renderSerie(d) {
    const labels = d.serie.map(p => formatMonth(p.mes + '-01'));
    document.getElementById('serie-subtitulo').textContent =
      `${currency(d.cobrado_rango)} cobrados en los últimos ${d.meses} meses`;

    const ctx = document.getElementById('mrr-chart').getContext('2d');
    if (mrrChart) mrrChart.destroy();
    const barra = {
      borderRadius: 4, borderSkipped: 'start', maxBarThickness: 28,
      borderColor: '#ffffff', borderWidth: { top: 2 },
    };
    mrrChart = new Chart(ctx, {
      type: 'bar',
      data: {
        labels,
        datasets: [
          { label: 'Cobrado', data: d.serie.map(p => p.cobrado),
            backgroundColor: COLOR_COBRADO, stack: 'mes', ...barra },
          { label: 'Pendiente en Clip', data: d.serie.map(p => p.pendiente),
            backgroundColor: COLOR_PENDIENTE, stack: 'mes', ...barra },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (c) => `${c.dataset.label}: ${currency(c.parsed.y)}`,
              footer: (items) => {
                const p = d.serie[items[0].dataIndex];
                return p.fallido ? `Fallido: ${currency(p.fallido)}` : '';
              },
            },
          },
        },
        scales: {
          y: {
            stacked: true,
            beginAtZero: true,
            ticks: { callback: (v) => currencyShort(v), color: '#6b7280' },
            grid: { color: 'rgba(138, 145, 153, 0.15)' },
            border: { display: false },
          },
          x: { stacked: true, grid: { display: false }, ticks: { color: '#6b7280' } },
        },
      },
    });

    const tbody = document.getElementById('serie-tabla');
    invDom.clearChildren(tbody);
    d.serie.slice().reverse().forEach(p => {
      const tr = document.createElement('tr');
      [formatMonth(p.mes + '-01'), currency(p.cobrado), currency(p.pendiente), currency(p.fallido)]
        .forEach((v, i) => {
          const td = document.createElement('td');
          td.className = `py-1.5 text-cs-on-surface ${i ? 'text-right tabular-nums' : ''}`;
          td.textContent = v;
          tr.appendChild(td);
        });
      tbody.appendChild(tr);
    });
  }

  function renderDesglose() {
    if (!ingresos) return;
    marcarActivo('.ing-desglose', 'desglose', desgloseSel);
    const rows = ingresos[desgloseSel] || [];
    const total = rows.reduce((s, r) => s + r.total, 0);
    document.getElementById('desglose-subtitulo').textContent =
      `Cobrado por ${desgloseSel === 'por_plan' ? 'plan' : 'método'}, últimos ${ingresos.meses} meses`;
    const list = document.getElementById('desglose-list');
    invDom.clearChildren(list);
    if (!rows.length) {
      const li = document.createElement('li');
      li.className = 'text-sm text-cs-on-surface-var py-6 text-center';
      li.textContent = 'Sin cobros en este periodo';
      list.appendChild(li);
      return;
    }
    const max = rows[0].total || 1;
    rows.forEach(r => {
      const li = document.createElement('li');
      li.className = 'space-y-1';
      const top = document.createElement('div');
      top.className = 'flex items-baseline justify-between gap-2 text-sm';
      const name = document.createElement('span');
      name.className = 'text-cs-on-surface font-medium truncate';
      name.textContent = desgloseSel === 'por_metodo' ? (METODO_LABEL[r.nombre] || r.nombre) : r.nombre;
      const val = document.createElement('span');
      val.className = 'text-cs-on-surface tabular-nums shrink-0';
      const pct = total ? Math.round((r.total / total) * 100) : 0;
      val.textContent = `${currency(r.total)} · ${pct}%`;
      top.appendChild(name);
      top.appendChild(val);
      const track = document.createElement('div');
      track.className = 'h-2 rounded-full bg-cs-surface-container overflow-hidden';
      const bar = document.createElement('div');
      bar.className = 'h-full rounded-full';
      bar.style.background = COLOR_COBRADO;
      bar.style.width = `${Math.max(2, (r.total / max) * 100)}%`;
      track.appendChild(bar);
      li.appendChild(top);
      li.appendChild(track);
      list.appendChild(li);
    });
  }

  // ── Clínicas por tipo de plan ─────────────────────────────────────────────
  const TIPO_PLAN = {
    paga:   { label: 'De paga',  cls: 'bg-cs-primary-container text-cs-on-primary-container' },
    gratis: { label: 'Gratuito', cls: 'bg-cs-surface-container text-cs-on-surface-var' },
    prueba: { label: 'Prueba',   cls: 'bg-cs-surface-container text-cs-on-surface-var' },
  };

  function renderTablaPlanes(d) {
    const tbody = document.getElementById('planes-tabla');
    invDom.clearChildren(tbody);
    const filas = d.por_plan.slice();
    if (d.sin_plan_vigente.clinicas) {
      filas.push({ plan: 'Sin plan vigente', tipo: null, precio: null, ...d.sin_plan_vigente });
    }
    if (!filas.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 6;
      td.className = 'py-6 text-center text-cs-on-surface-var';
      td.textContent = 'Sin planes todavía';
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    const max = Math.max(1, ...filas.map(f => f.clinicas));
    filas.forEach(f => {
      const tr = document.createElement('tr');
      tr.className = 'border-t border-cs-surface-container';
      const sinPlan = f.tipo === null;

      const tdPlan = document.createElement('td');
      tdPlan.className = `py-2 pr-3 font-medium ${sinPlan ? 'text-cs-on-surface-var italic' : 'text-cs-on-surface'}`;
      tdPlan.textContent = f.plan;

      const tdTipo = document.createElement('td');
      tdTipo.className = 'py-2 pr-3';
      if (!sinPlan) {
        const t = TIPO_PLAN[f.tipo] || TIPO_PLAN.gratis;
        const badge = document.createElement('span');
        badge.className = `inline-flex px-2 py-0.5 rounded-md text-[11px] font-semibold ${t.cls}`;
        badge.textContent = t.label;
        tdTipo.appendChild(badge);
      }

      const tdPrecio = document.createElement('td');
      tdPrecio.className = 'py-2 pr-3 text-right tabular-nums text-cs-on-surface-var';
      tdPrecio.textContent = sinPlan ? '—' : currency(f.precio);

      const tdClin = document.createElement('td');
      tdClin.className = 'py-2 pr-3 text-right tabular-nums font-cs-display font-semibold text-cs-on-surface';
      tdClin.textContent = String(f.clinicas);

      const tdBar = document.createElement('td');
      tdBar.className = 'py-2 pr-3';
      const track = document.createElement('div');
      track.className = 'h-2 rounded-full bg-cs-surface-container overflow-hidden';
      const bar = document.createElement('div');
      bar.className = 'h-full rounded-full';
      bar.style.background = sinPlan ? '#9aa4b2' : (f.tipo === 'paga' ? '#005db6' : '#9aa4b2');
      bar.style.width = f.clinicas ? `${Math.max(3, (f.clinicas / max) * 100)}%` : '0';
      track.appendChild(bar);
      tdBar.appendChild(track);

      const tdUsr = document.createElement('td');
      tdUsr.className = 'py-2 text-right tabular-nums text-cs-on-surface';
      tdUsr.textContent = String(f.usuarios);

      [tdPlan, tdTipo, tdPrecio, tdClin, tdBar, tdUsr].forEach(td => tr.appendChild(td));
      tbody.appendChild(tr);
    });
  }

  async function loadPlanes() {
    const d = await adminApi.get('/stats/planes');
    const pct = (n) => (d.total ? Math.round((n / d.total) * 100) : 0);

    document.getElementById('planes-conversion').textContent = d.total
      ? `${d.alguna_vez_pagaron} de ${d.total} clínicas han pagado alguna vez (${d.conversion_pct}%)`
      : 'Sin clínicas aprobadas todavía';

    const grupos = [
      {
        label: 'En plan de paga', value: d.de_paga, color: '#005db6',
        hint: d.de_paga_por_plan.length
          ? d.de_paga_por_plan.map(p => `${p.plan}: ${p.count}`).join(' · ')
          : 'Ninguna por ahora',
        href: '/admin/tenants?tipo=paga',
      },
      {
        label: 'Solo plan gratuito', value: d.solo_gratis, color: '#9aa4b2',
        hint: `${d.solo_gratis_activos} siguen usándolo · ${d.solo_gratis - d.solo_gratis_activos} ya no`,
        href: '/admin/tenants?tipo=prueba',
      },
      {
        label: 'Pagaron y se fueron', value: d.ex_paga, color: '#7c3aed',
        hint: 'Tuvieron pagos, hoy sin plan de paga vigente',
      },
    ];

    const barra = document.getElementById('planes-barra');
    invDom.clearChildren(barra);
    grupos.forEach(g => {
      if (!g.value) return;
      const seg = document.createElement('div');
      seg.className = 'h-full';
      seg.style.background = g.color;
      seg.style.width = `${(g.value / d.total) * 100}%`;
      seg.title = `${g.label}: ${g.value}`;
      barra.appendChild(seg);
    });

    renderTablaPlanes(d);

    const wrap = document.getElementById('planes-grupos');
    invDom.clearChildren(wrap);
    grupos.forEach(g => {
      const el = document.createElement(g.href ? 'a' : 'div');
      if (g.href) el.href = g.href;
      el.className = 'rounded-md p-3 space-y-1'
        + (g.href ? ' hover:bg-cs-surface-container transition-colors' : '');
      const head = document.createElement('div');
      head.className = 'flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-cs-on-surface-var';
      const dot = document.createElement('span');
      dot.className = 'w-2.5 h-2.5 rounded-sm shrink-0';
      dot.style.background = g.color;
      head.appendChild(dot);
      head.appendChild(document.createTextNode(g.label));
      const val = document.createElement('p');
      val.className = 'font-cs-display text-3xl font-bold text-cs-on-surface';
      val.textContent = String(g.value);
      const sub = document.createElement('span');
      sub.className = 'ml-2 text-sm font-medium text-cs-on-surface-var';
      sub.textContent = `${pct(g.value)}%`;
      val.appendChild(sub);
      const hint = document.createElement('p');
      hint.className = 'text-xs text-cs-on-surface-var';
      hint.textContent = g.hint;
      el.appendChild(head);
      el.appendChild(val);
      el.appendChild(hint);
      wrap.appendChild(el);
    });
  }

  async function loadIngresos() {
    marcarActivo('.ing-rango', 'meses', mesesSel);
    ingresos = await adminApi.get(`/stats/mrr?meses=${mesesSel}`);
    renderIngresosKpis(ingresos);
    renderSerie(ingresos);
    renderDesglose();
    if (typeof lucide !== 'undefined') lucide.createIcons();
  }

  function saludGroup({ title, icon, rows, valueKey, emptyLabel }) {
    const { formatDate } = window.adminUI;
    const wrap = document.createElement('div');
    wrap.className = 'space-y-2';

    const head = document.createElement('div');
    head.className = 'flex items-center gap-2';
    const ic = document.createElement('span');
    const critical = rows.length > 0;
    ic.className = `inline-flex items-center justify-center w-7 h-7 rounded-md ${critical ? 'bg-cs-error-container/40 text-cs-on-error-container' : 'bg-cs-primary-container text-cs-on-primary-container'}`;
    const i = document.createElement('i');
    i.setAttribute('data-lucide', icon);
    i.className = 'h-3.5 w-3.5';
    ic.appendChild(i);
    const tx = document.createElement('span');
    tx.className = 'text-sm font-semibold text-cs-on-surface';
    tx.textContent = `${title} (${rows.length})`;
    head.appendChild(ic);
    head.appendChild(tx);
    wrap.appendChild(head);

    if (rows.length === 0) {
      const empty = document.createElement('p');
      empty.className = 'text-xs text-cs-on-surface-var pl-9';
      empty.textContent = emptyLabel || 'Sin clínicas en este grupo.';
      wrap.appendChild(empty);
      return wrap;
    }

    rows.forEach(r => {
      const a = document.createElement('a');
      a.href = `/admin/tenants/${r.tenant_id}`;
      a.className = 'flex items-center justify-between gap-2 px-3 py-2 rounded-md bg-cs-surface-container hover:bg-cs-surface-container-high transition-colors';
      const left = document.createElement('span');
      left.className = 'text-sm text-cs-on-surface truncate';
      left.textContent = r.tenant_name || '—';
      const right = document.createElement('span');
      right.className = 'text-xs text-cs-on-surface-var shrink-0';
      const dateStr = r[valueKey];
      right.textContent = dateStr ? formatDate(dateStr) : '—';
      a.appendChild(left);
      a.appendChild(right);
      wrap.appendChild(a);
    });
    return wrap;
  }

  async function loadSalud() {
    const data = await adminApi.get('/stats/salud');
    const list = document.getElementById('salud-list');
    invDom.clearChildren(list);

    // Cola de aprobación: enlace directo a la lista filtrada
    if (data.cola_pendientes > 0) {
      const a = document.createElement('a');
      a.href = '/admin/tenants?status=pending';
      a.className = 'flex items-center justify-between gap-3 px-3 py-3 rounded-lg bg-cs-error-container/40 text-cs-on-error-container hover:opacity-90 transition-opacity';
      const lbl = document.createElement('span');
      lbl.className = 'text-sm font-semibold';
      lbl.textContent = 'Cola de aprobación';
      const v = document.createElement('span');
      v.className = 'font-cs-display text-xl font-bold';
      v.textContent = data.cola_pendientes;
      a.appendChild(lbl);
      a.appendChild(v);
      list.appendChild(a);
    }

    list.appendChild(saludGroup({
      title: 'En mora', icon: 'alert-triangle',
      rows: data.en_mora_list || [], valueKey: 'proximo_cobro',
    }));
    list.appendChild(saludGroup({
      title: 'En gracia', icon: 'clock',
      rows: data.en_gracia_list || [], valueKey: 'grace_expires_at',
    }));
    list.appendChild(saludGroup({
      title: 'Por vencer (7 días)', icon: 'calendar-clock',
      rows: data.por_vencer_7d_list || [], valueKey: 'proximo_cobro',
    }));

    if (typeof lucide !== 'undefined') lucide.createIcons();
  }

  async function loadUso(metric) {
    const data = await adminApi.get(`/stats/uso?metric=${encodeURIComponent(metric)}`);
    const tbody = document.getElementById('uso-rows');
    invDom.clearChildren(tbody);
    if (!data.top || data.top.length === 0) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 4;
      td.className = 'py-6 text-center text-sm text-cs-on-surface-var';
      td.textContent = 'Sin datos todavía';
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    data.top.forEach((row, idx) => {
      const tr = document.createElement('tr');
      tr.className = 'hover:bg-cs-surface-container transition-colors';

      const tdNum = document.createElement('td');
      tdNum.className = 'py-2.5 pr-2 text-cs-on-surface-var font-mono text-xs';
      tdNum.textContent = String(idx + 1).padStart(2, '0');

      const tdName = document.createElement('td');
      tdName.className = 'py-2.5 pr-2 text-cs-on-surface font-medium';
      tdName.textContent = row.tenant_name;

      const tdCount = document.createElement('td');
      tdCount.className = 'py-2.5 pr-2 text-right font-cs-display font-semibold text-cs-on-surface';
      tdCount.textContent = row.count;

      const tdLink = document.createElement('td');
      tdLink.className = 'py-2.5 text-right';
      const a = document.createElement('a');
      a.href = `/admin/tenants/${row.tenant_id}`;
      a.className = 'inline-flex items-center gap-1 text-cs-primary text-xs font-semibold hover:underline';
      a.textContent = 'Ver';
      tdLink.appendChild(a);

      tr.appendChild(tdNum);
      tr.appendChild(tdName);
      tr.appendChild(tdCount);
      tr.appendChild(tdLink);
      tbody.appendChild(tr);
    });
  }

  async function init() {
    try {
      await Promise.all([loadKpis(), loadIngresos(), loadPlanes(), loadSalud(), loadUso('tratamientos')]);
    } catch (err) {
      console.error(err);
      Toast.show(err.message || 'Error al cargar el dashboard', 'error');
    }
    document.querySelectorAll('.ing-rango').forEach(b => b.addEventListener('click', () => {
      mesesSel = Number(b.dataset.meses);
      loadIngresos().catch(err => Toast.show(err.message, 'error'));
    }));
    document.querySelectorAll('.ing-desglose').forEach(b => b.addEventListener('click', () => {
      desgloseSel = b.dataset.desglose;
      renderDesglose();
    }));
    document.getElementById('uso-metric').addEventListener('change', (e) => {
      loadUso(e.target.value).catch(err => Toast.show(err.message, 'error'));
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
