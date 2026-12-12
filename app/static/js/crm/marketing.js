/* CRM → Marketing: de dónde llegan los pacientes, cuánto convierten y cuánto rinden.
 * Consume GET /crm/marketing y /crm/marketing/inversiones (ver app/crm/marketing.py). */
const Marketing = (() => {
  const SIN_DATO = '—';
  // Paleta categórica de referencia (slots 1 y 2): azul = nuevos, naranja = convertidos.
  const COLOR_NUEVOS = '#257de0';
  const COLOR_CONVERTIDOS = '#f47230';
  const TIPOS_REC = {
    potenciar: { icono: 'trending-up', caja: 'bg-emerald-50 border-emerald-200', ico: 'text-emerald-700', etiqueta: 'Potenciar' },
    revisar: { icono: 'alert-triangle', caja: 'bg-amber-50 border-amber-200', ico: 'text-amber-700', etiqueta: 'Revisar' },
    dato: { icono: 'info', caja: 'bg-sky-50 border-sky-200', ico: 'text-sky-700', etiqueta: 'Dato' },
  };

  const fmtMoneda = new Intl.NumberFormat('es-MX', { style: 'currency', currency: 'MXN' });
  const fmtEntero = new Intl.NumberFormat('es-MX');
  const fmtMes = new Intl.DateTimeFormat('es-MX', { month: 'short', year: 'numeric', timeZone: 'UTC' });

  let grafica = null;
  let puedeEditar = true;   // se ajusta con /auth/me; si falla, el API responde 403
  let montosVisibles = false;
  let _inversiones = [];    // última lista pintada (para el texto de confirmación)

  const $ = (id) => document.getElementById(id);
  const vacio = (v) => v === null || v === undefined;
  const dinero = (v) => (vacio(v) ? SIN_DATO : fmtMoneda.format(v));
  const pct = (v) => (vacio(v) ? SIN_DATO : `${Number(v).toLocaleString('es-MX', { maximumFractionDigits: 1 })}%`);
  const roiTexto = (r) => {
    if (vacio(r)) return SIN_DATO;
    const p = Math.round(r * 100);
    return `${p > 0 ? '+' : ''}${p.toLocaleString('es-MX')}%`;
  };
  const roiClase = (r) => (vacio(r) || r === 0 ? 'text-text-primary' : r > 0 ? 'text-emerald-700' : 'text-red-700');
  const textoVacio = (msg) => `<p class="text-sm text-text-muted font-body">${esc(msg)}</p>`;

  /** 'YYYY-MM' del mes local actual desplazado `delta` meses. */
  function mesISO(delta = 0) {
    const d = new Date();
    d.setDate(1);
    d.setMonth(d.getMonth() + delta);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
  }

  function mesLegible(iso) {
    // iso: 'YYYY-MM' o 'YYYY-MM-DD'
    const [a, m] = String(iso).split('-').map(Number);
    if (!a || !m) return String(iso || '');
    return fmtMes.format(new Date(Date.UTC(a, m - 1, 1)));
  }

  function rango() {
    return { desde: $('mk-desde').value, hasta: $('mk-hasta').value };
  }

  function query() {
    const { desde, hasta } = rango();
    const p = new URLSearchParams();
    if (desde) p.set('desde', desde);
    if (hasta) p.set('hasta', hasta);
    const s = p.toString();
    return s ? `?${s}` : '';
  }

  // ── KPIs ──────────────────────────────────────────────────────────────────
  function pintarKpis(data) {
    const t = data.totales || {};
    const tiles = [
      ['Pacientes nuevos', fmtEntero.format(t.nuevos || 0), 'user-plus', `${fmtEntero.format(t.convertidos || 0)} ya vinieron a consulta`],
      ['Tasa de conversión', pct(t.tasa_conversion), 'percent', 'Nuevos que ya tuvieron visita'],
    ];
    if (data.montos_visibles) {
      tiles.push(
        ['Inversión', dinero(t.inversion), 'wallet', `Ingresos de esos pacientes: ${dinero(t.ingresos)}`],
        ['Costo por paciente', dinero(t.costo_paciente), 'receipt', 'Inversión ÷ convertidos de las estrategias pagadas'],
        ['ROI', roiTexto(t.roi), 'trending-up', 'Solo estrategias con inversión; sin contar pacientes sin origen'],
      );
    }
    $('mk-kpis').innerHTML = tiles.map(([label, val, icon, nota]) => `
      <div class="bg-surface rounded-xl border border-border p-4 shadow-sm">
        <div class="flex items-center justify-between gap-2">
          <p class="text-sm font-medium text-text-secondary font-body">${esc(label)}</p>
          <i data-lucide="${icon}" class="h-4 w-4 text-primary-600 shrink-0" aria-hidden="true"></i>
        </div>
        <p class="mt-2 text-xl xl:text-2xl font-bold font-heading tabular-nums break-words ${label === 'ROI' ? roiClase(t.roi) : 'text-text-primary'}">${esc(val)}</p>
        <p class="mt-1 text-xs text-text-muted font-body">${esc(nota)}</p>
      </div>`).join('');

    const sinOrigen = Number(t.sin_origen || 0);
    const aviso = $('mk-sin-origen');
    aviso.classList.toggle('hidden', sinOrigen <= 0);
    if (sinOrigen > 0) {
      aviso.textContent = `${fmtEntero.format(sinOrigen)} ${sinOrigen === 1 ? 'paciente' : 'pacientes'} sin origen registrado. `
        + 'Captura en su ficha cómo llegaron para que el reporte sea más preciso.';
    }
  }

  // ── Recomendaciones ───────────────────────────────────────────────────────
  function pintarRecomendaciones(recs) {
    const cont = $('mk-recomendaciones');
    if (!recs || !recs.length) {
      cont.innerHTML = `<li>${textoVacio('Aún no hay suficientes datos para recomendar algo. Registra el origen de tus pacientes y lo que inviertes en cada estrategia.')}</li>`;
      return;
    }
    cont.innerHTML = recs.map((r) => {
      const t = TIPOS_REC[r.tipo] || TIPOS_REC.dato;
      return `
        <li class="flex items-start gap-3 rounded-lg border ${t.caja} px-3 py-2.5">
          <i data-lucide="${t.icono}" class="h-4 w-4 mt-0.5 shrink-0 ${t.ico}" aria-hidden="true"></i>
          <p class="text-sm font-body text-text-primary"><span class="sr-only">${esc(t.etiqueta)}: </span>${esc(r.texto)}</p>
        </li>`;
    }).join('');
  }

  // ── Gráfica ───────────────────────────────────────────────────────────────
  function pintarGrafica(estrategias) {
    const filas = (estrategias || []).filter((e) => Number(e.nuevos) > 0);
    const caja = $('mk-grafica-caja');
    $('mk-grafica-vacia').classList.toggle('hidden', filas.length > 0);
    caja.classList.toggle('hidden', !filas.length);
    if (grafica) { grafica.destroy(); grafica = null; }
    if (!filas.length || typeof Chart === 'undefined') return;

    caja.style.height = `${Math.max(160, filas.length * 48 + 70)}px`;
    const gris = '#666666';
    grafica = new Chart($('mk-grafica'), {
      type: 'bar',
      data: {
        labels: filas.map((e) => e.nombre),
        datasets: [
          { label: 'Nuevos', data: filas.map((e) => e.nuevos), backgroundColor: COLOR_NUEVOS,
            borderRadius: 4, borderSkipped: 'start', borderColor: '#ffffff', borderWidth: { right: 0, top: 1, bottom: 1 },
            maxBarThickness: 18 },
          { label: 'Convertidos', data: filas.map((e) => e.convertidos), backgroundColor: COLOR_CONVERTIDOS,
            borderRadius: 4, borderSkipped: 'start', borderColor: '#ffffff', borderWidth: { right: 0, top: 1, bottom: 1 },
            maxBarThickness: 18 },
        ],
      },
      options: {
        indexAxis: 'y',
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', axis: 'y', intersect: false },
        plugins: {
          legend: { position: 'top', align: 'end', labels: { color: gris, boxWidth: 10, boxHeight: 10, useBorderRadius: true, borderRadius: 2 } },
          tooltip: {
            callbacks: {
              afterBody: (items) => {
                const e = filas[items[0].dataIndex];
                return e && !vacio(e.tasa_conversion) ? `Conversión: ${pct(e.tasa_conversion)}` : '';
              },
            },
          },
        },
        scales: {
          x: { beginAtZero: true, ticks: { precision: 0, color: gris }, grid: { color: 'rgba(0,0,0,0.06)' }, border: { display: false } },
          y: { ticks: { color: '#191919' }, grid: { display: false }, border: { display: false } },
        },
      },
    });
  }

  // ── Tabla por estrategia ──────────────────────────────────────────────────
  function pintarTabla(data) {
    const montos = data.montos_visibles;
    const cols = [
      { t: 'Estrategia', a: 'left' }, { t: 'Nuevos' }, { t: 'Convertidos' }, { t: 'Conversión' },
    ];
    if (montos) {
      cols.push(
        { t: 'Ingresos', title: 'Lo que han pagado en total los pacientes captados' },
        { t: 'Ingreso prom.', title: 'Ingresos ÷ pacientes convertidos' },
        { t: 'Inversión' },
        { t: 'Costo/paciente', title: 'Inversión ÷ pacientes convertidos' },
        { t: 'ROI', title: '(Ingresos − inversión) ÷ inversión' },
      );
    }
    $('mk-tabla-head').innerHTML = `<tr>${cols.map((c) => `
      <th scope="col" class="px-4 py-2.5 font-semibold whitespace-nowrap text-${c.a || 'right'}"
          ${c.title ? `title="${esc(c.title)}"` : ''}>${esc(c.t)}</th>`).join('')}</tr>`;

    const celda = (v, extra = '') => `<td class="px-4 py-2.5 text-right tabular-nums whitespace-nowrap ${extra}">${esc(v)}</td>`;
    const fila = (r, esTotal) => {
      const sinRegistrar = !esTotal && vacio(r.estrategia_id);
      let html = `<th scope="row" class="px-4 py-2.5 text-left font-medium whitespace-nowrap ${sinRegistrar ? 'text-text-muted italic' : 'text-text-primary'}">${esc(esTotal ? 'Total' : r.nombre)}</th>`;
      html += celda(fmtEntero.format(r.nuevos || 0));
      html += celda(fmtEntero.format(r.convertidos || 0));
      html += celda(pct(r.tasa_conversion));
      if (montos) {
        const prom = esTotal
          ? (vacio(r.ingresos) || !r.convertidos ? null : r.ingresos / r.convertidos)
          : r.ingreso_promedio;
        html += celda(dinero(r.ingresos));
        html += celda(dinero(prom));
        html += celda(dinero(r.inversion));
        html += celda(dinero(r.costo_paciente));
        html += celda(roiTexto(r.roi), `font-semibold ${roiClase(r.roi)}`);
      }
      return html;
    };

    const estrategias = data.estrategias || [];
    $('mk-tabla-body').innerHTML = estrategias.length
      ? estrategias.map((r) => `<tr class="hover:bg-surface-hover">${fila(r, false)}</tr>`).join('')
      : `<tr><td colspan="${cols.length}" class="px-4 py-6 text-center text-text-muted">
           Sin estrategias registradas. Créalas en <a href="/ajustes" class="text-primary-600 underline">Configuración</a>.
         </td></tr>`;
    $('mk-tabla-foot').innerHTML = estrategias.length ? `<tr>${fila(data.totales || {}, true)}</tr>` : '';
  }

  // ── Inversión mensual ─────────────────────────────────────────────────────
  async function cargarInversiones() {
    const cont = $('mk-inversiones');
    try {
      const { inversiones = [] } = await API.get(`/crm/marketing/inversiones${query()}`);
      _inversiones = [];
      if (!inversiones.length) {
        cont.innerHTML = textoVacio('No hay inversiones registradas en este periodo.');
        return;
      }
      const ordenadas = [...inversiones].sort((a, b) =>
        String(b.mes).localeCompare(String(a.mes))
        || String(a.estrategia_nombre || '').localeCompare(String(b.estrategia_nombre || ''), 'es'));
      cont.innerHTML = `
        <div class="overflow-x-auto">
          <table class="w-full text-sm font-body">
            <thead class="text-text-secondary text-xs uppercase tracking-wide border-b border-border">
              <tr>
                <th scope="col" class="px-3 py-2 text-left font-semibold">Mes</th>
                <th scope="col" class="px-3 py-2 text-left font-semibold">Estrategia</th>
                <th scope="col" class="px-3 py-2 text-right font-semibold">Monto</th>
                <th scope="col" class="px-3 py-2 text-left font-semibold">Notas</th>
                ${puedeEditar ? '<th scope="col" class="px-3 py-2"><span class="sr-only">Acciones</span></th>' : ''}
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              ${ordenadas.map((i) => `
                <tr>
                  <td class="px-3 py-2 whitespace-nowrap capitalize">${esc(mesLegible(i.mes))}</td>
                  <td class="px-3 py-2">${esc(i.estrategia_nombre || SIN_DATO)}</td>
                  <td class="px-3 py-2 text-right tabular-nums whitespace-nowrap">${esc(dinero(i.monto))}</td>
                  <td class="px-3 py-2 text-text-muted">${esc(i.notas || '')}</td>
                  ${puedeEditar ? `
                  <td class="px-3 py-2 text-right whitespace-nowrap">
                    <button type="button" onclick="Marketing.eliminarInversion(${Number(i.id)})"
                            class="p-1.5 rounded-lg text-text-muted hover:text-red-700 hover:bg-red-50 cursor-pointer"
                            aria-label="Eliminar inversión de ${esc(i.estrategia_nombre || '')} en ${esc(mesLegible(i.mes))}">
                      <i data-lucide="trash-2" class="h-4 w-4"></i>
                    </button>
                  </td>` : ''}
                </tr>`).join('')}
            </tbody>
          </table>
        </div>`;
      _inversiones = ordenadas;
      lucide.createIcons();
    } catch (e) {
      cont.innerHTML = textoVacio(e.message || 'No se pudieron cargar las inversiones.');
    }
  }

  async function pintarSeccionInversion() {
    const card = $('mk-inversiones-card');
    card.classList.toggle('hidden', !montosVisibles);
    if (!montosVisibles) return;
    const estrategias = await estrategiasCrm();
    const hayEstrategias = estrategias.length > 0;
    $('mk-sin-estrategias').classList.toggle('hidden', hayEstrategias);
    $('mk-btn-inversion').classList.toggle('hidden', !(puedeEditar && hayEstrategias));
    await cargarInversiones();
  }

  async function formularioInversion() {
    const estrategias = await estrategiasCrm(true);
    if (!estrategias.length) {
      Toast.warning('Primero crea tus estrategias de marketing en Configuración.');
      return;
    }
    const pendiente = Prompt.show({
      title: 'Registrar inversión',
      message: 'Una inversión por estrategia y mes; si ya existe, se reemplaza.',
      confirmText: 'Guardar',
      fields: [
        { name: 'estrategia_id', label: 'Estrategia', type: 'select', required: true,
          value: String(estrategias[0].id),
          options: estrategias.map((e) => [String(e.id), e.nombre]) },
        { name: 'mes', label: 'Mes', type: 'month', required: true, value: rango().hasta || mesISO(0) },
        { name: 'monto', label: 'Monto invertido (MXN)', type: 'number', required: true,
          value: '' },
        { name: 'notas', label: 'Notas', type: 'textarea', value: '' },
      ],
    });
    // Prompt arma el diálogo en cuanto se llama: permitir centavos en el monto.
    const campoMonto = document.getElementById('prompt-field-monto');
    if (campoMonto) { campoMonto.step = '0.01'; campoMonto.min = '0'; }
    const res = await pendiente;
    if (!res) return;
    const monto = Number(res.monto);
    if (!/^\d{4}-\d{2}$/.test(res.mes || '')) { Toast.error('Elige el mes de la inversión'); return; }
    if (res.monto === '' || !Number.isFinite(monto) || monto < 0) { Toast.error('Escribe un monto válido (0 o mayor)'); return; }
    try {
      await API.put('/crm/marketing/inversiones', {
        estrategia_id: Number(res.estrategia_id),
        mes: res.mes,
        monto,
        notas: (res.notas || '').trim() || null,
      });
      Toast.success('Inversión guardada');
      cargar();
    } catch (e) {
      Toast.error(e.message || 'No se pudo guardar la inversión');
    }
  }

  async function eliminarInversion(id) {
    const inv = _inversiones.find((i) => Number(i.id) === Number(id));
    const ok = await Confirm.show({
      title: 'Eliminar inversión',
      message: inv
        ? `Se eliminará la inversión de ${inv.estrategia_nombre || 'la estrategia'} en ${mesLegible(inv.mes)} (${dinero(inv.monto)}).`
        : 'Se eliminará esta inversión.',
      confirmText: 'Eliminar',
      cancelText: 'Cancelar',
      danger: true,
    });
    if (!ok) return;
    try {
      await API.delete(`/crm/marketing/inversiones/${Number(id)}`);
      Toast.success('Inversión eliminada');
      cargar();
    } catch (e) {
      Toast.error(e.message || 'No se pudo eliminar la inversión');
    }
  }

  // ── Tarjetas inferiores ───────────────────────────────────────────────────
  function barra(etiqueta, valor, max, detalle) {
    const ancho = max > 0 ? Math.max(4, Math.round((valor / max) * 100)) : 0;
    return `
      <li>
        <div class="flex items-baseline justify-between gap-3 text-sm font-body">
          <span class="text-text-primary truncate">${esc(etiqueta)}</span>
          <span class="tabular-nums text-text-secondary shrink-0">${esc(detalle)}</span>
        </div>
        <div class="mt-1 h-1.5 rounded-full bg-surface-hover overflow-hidden" aria-hidden="true">
          <div class="h-full rounded-full bg-primary-500" style="width:${ancho}%"></div>
        </div>
      </li>`;
  }

  function pintarReferidores(lista) {
    const cont = $('mk-referidores');
    if (!lista || !lista.length) {
      cont.innerHTML = textoVacio('Ningún paciente captado en el periodo llegó referido por otro.');
      return;
    }
    cont.innerHTML = `<ol class="space-y-2">${lista.map((r, i) => `
      <li class="flex items-center gap-3">
        <span class="w-6 h-6 rounded-full bg-primary-50 text-primary-700 text-xs font-bold flex items-center justify-center shrink-0">${i + 1}</span>
        <span class="flex-1 min-w-0 text-sm font-body text-text-primary truncate">${esc(r.nombre)}</span>
        <span class="text-sm tabular-nums text-text-secondary shrink-0">${esc(fmtEntero.format(r.referidos))} ${r.referidos === 1 ? 'referido' : 'referidos'}</span>
      </li>`).join('')}</ol>
      <p class="mt-3 text-xs text-text-muted font-body">Agradéceles: los pacientes que refieren son tu mejor canal.</p>`;
  }

  function pintarMotivos(lista) {
    const cont = $('mk-motivos');
    if (!lista || !lista.length) {
      cont.innerHTML = textoVacio('No hay pacientes dados de baja.');
      return;
    }
    const max = Math.max(...lista.map((m) => m.pacientes));
    const total = lista.reduce((s, m) => s + m.pacientes, 0);
    cont.innerHTML = `<ul class="space-y-3">${lista.map((m) => barra(
      CRM_ETIQUETAS.motivoBaja[m.motivo] || m.motivo,
      m.pacientes, max,
      `${fmtEntero.format(m.pacientes)} (${Math.round((m.pacientes / total) * 100)}%)`,
    )).join('')}</ul>`;
  }

  function pintarSeguimientos(lista) {
    const cont = $('mk-seguimientos');
    if (!lista || !lista.length) {
      cont.innerHTML = textoVacio('No se completaron seguimientos en este periodo.');
      return;
    }
    cont.innerHTML = `
      <div class="overflow-x-auto">
        <table class="w-full text-sm font-body">
          <thead class="text-text-secondary text-xs uppercase tracking-wide border-b border-border">
            <tr>
              <th scope="col" class="py-2 pr-2 text-left font-semibold">Motivo</th>
              <th scope="col" class="py-2 px-2 text-right font-semibold">Total</th>
              <th scope="col" class="py-2 px-2 text-right font-semibold">Agendó</th>
              <th scope="col" class="py-2 pl-2 text-right font-semibold" title="Seguimientos que terminaron en cita">Tasa cita</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            ${lista.map((s) => `
              <tr>
                <td class="py-2 pr-2 text-text-primary">${esc(CRM_ETIQUETAS.motivoSeguimiento[s.motivo] || s.motivo)}</td>
                <td class="py-2 px-2 text-right tabular-nums">${esc(fmtEntero.format(s.total))}</td>
                <td class="py-2 px-2 text-right tabular-nums">${esc(fmtEntero.format(s.agendo))}</td>
                <td class="py-2 pl-2 text-right tabular-nums font-semibold">${esc(pct(s.tasa_cita))}</td>
              </tr>`).join('')}
          </tbody>
        </table>
      </div>
      ${lista.some((s) => s.sin_resultado > 0)
        ? '<p class="mt-3 text-xs text-text-muted font-body">Algunos seguimientos se cerraron sin registrar el resultado; anótalo para medir mejor.</p>'
        : ''}`;
  }

  // ── Carga ─────────────────────────────────────────────────────────────────
  async function cargar() {
    const { desde, hasta } = rango();
    if (desde && hasta && desde > hasta) {
      Toast.error('El mes inicial no puede ser posterior al final');
      return;
    }
    try {
      const data = await API.get(`/crm/marketing${query()}`);
      montosVisibles = !!data.montos_visibles;
      $('mk-periodo-texto').textContent =
        `Periodo: ${mesLegible(data.desde)} – ${mesLegible(data.hasta)}. Cada paciente cuenta para la estrategia por la que llegó.`;
      pintarKpis(data);
      pintarRecomendaciones(data.recomendaciones);
      pintarGrafica(data.estrategias);
      pintarTabla(data);
      pintarReferidores(data.referidores);
      pintarMotivos(data.motivos_baja);
      pintarSeguimientos(data.seguimientos);
      lucide.createIcons();
      await pintarSeccionInversion();
    } catch (e) {
      Toast.error(e.message || 'No se pudo cargar el reporte de marketing');
    }
  }

  async function detectarRol() {
    try {
      const data = await API.get('/auth/me');
      const user = (data && (data.user || data)) || {};
      // La inversión es solo del admin (el API lo exige igual).
      if (user.role) puedeEditar = user.is_superuser || user.role === 'admin';
    } catch { /* sin rol conocido: se muestra el editor y el API decide (403) */ }
  }

  async function init() {
    $('mk-hasta').value = mesISO(0);
    $('mk-desde').value = mesISO(-11);
    await detectarRol();
    cargar();
  }

  return { init, cargar, registrarInversion: formularioInversion, eliminarInversion };
})();

document.addEventListener('DOMContentLoaded', () => Marketing.init());
