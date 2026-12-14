// Odontograma del paciente: arcadas SVG animadas, pendientes por asignar y
// ficha del diente. Todo el estado viene de GET /crm/pacientes/<id>/odontograma
// y cada escritura devuelve el odontograma completo para repintar.
const Odonto = (() => {
  const root = document.getElementById('odo-root');
  const PID = Number(root.dataset.pacienteId);
  const URL_BASE = `/crm/pacientes/${PID}/odontograma`;
  const { CARAS, AUSENTES, ESTADO_TEXTO, etiquetaCara, nombreDiente, rosetaSVG } = window.Arcadas;
  const ESTADOS = ['presente', 'ausente', 'extraido', 'exfoliado', 'no_erupcionado'];
  // Estado de cada asignación (lo deriva el servidor de la cotización).
  const ESTADO_TRAT = {
    espera: ['En espera', 'bg-amber-100 text-amber-800'],
    aprobado: ['Aprobado', 'bg-blue-100 text-blue-700'],
    realizado: ['Realizado', 'bg-emerald-100 text-emerald-700'],
    historial: ['Historial', 'bg-slate-100 text-slate-600'],
  };
  const VIGENTES = ['espera', 'aprobado', 'realizado'];
  const COT_EDITABLE = ['borrador', 'enviada'];
  const BTN = 'odo-btn inline-flex items-center justify-center gap-1 rounded-lg px-2.5 py-1.5 text-xs font-medium cursor-pointer transition-colors duration-150 disabled:opacity-50 disabled:cursor-default';
  const BTN_PRIMARIO = `${BTN} bg-primary-500 hover:bg-primary-600 text-white`;
  const BTN_BORDE = `${BTN} border border-border text-text-secondary hover:bg-surface-hover`;

  let data = null;
  let seleccionado = null;  // número de diente
  let modo = null;          // { pendiente, elegidos: Map<numero, Set<cara>> }
  let emerger = null;       // número que debe animarse al aparecer
  let filtro = null;        // 'espera' | 'aprobado' | 'realizado' | 'ausente'
  let busca = '';           // texto del buscador de pendientes

  const $ = (id) => document.getElementById(id);
  const esAdmin = () => ['admin', 'editor'].includes(window.__userRole);
  const puedeCapturar = () => window.__userRole && window.__userRole !== 'viewer';
  const diente = (n) => data.dientes.find(d => d.numero === n);
  const estadoTexto = (e) => ESTADO_TEXTO[e] || e.replace('_', ' ');
  const mayus = (s) => s.charAt(0).toUpperCase() + s.slice(1);
  const pasaFiltro = (d, f) => f === 'ausente'
    ? AUSENTES.includes(d.estado)
    : d.tratamientos.some(t => t.estado === f);

  // ── Pintado ──────────────────────────────────────────────────────────────
  function pintarArcadas() {
    $('odo-cargando').classList.add('hidden');
    const svg = $('odo-svg');
    svg.classList.remove('hidden');
    Arcadas.render(svg, data.dientes, {
      denticion: data.paciente.denticion,
      caras: true,
      guias: true,
      onClick: clicDiente,
      onHover: mostrarTip,
      seleccionados: modo ? modo.elegidos.keys() : [],
      atenuar: d => Boolean(modo) && d.estado !== 'presente',
      filtro: d => Boolean(modo) || !filtro || pasaFiltro(d, filtro),
      clases: d => [
        !modo && seleccionado === d.numero ? 'sel' : null,
        emerger === d.numero ? 'emerge' : null,
      ].filter(Boolean),
    });
    emerger = null;
    $('odo-pista').textContent = modo
      ? 'Toca los dientes donde va el tratamiento. Los dientes ausentes no se pueden elegir.'
      : 'Toca un diente para ver su ficha. El color de cada cara indica el estado del tratamiento.';
  }

  function pintarEncabezado() {
    const p = data.paciente;
    const den = { temporal: 'temporal', mixta: 'mixta', permanente: 'permanente' }[p.denticion];
    $('odo-nombre').textContent = p.nombre;
    const chip = (t, cls) => `<span class="inline-flex items-center rounded-full px-2 py-0.5 font-medium ${cls}">${esc(t)}</span>`;
    $('odo-sub').innerHTML =
      (p.edad != null ? chip(`${p.edad} años`, 'bg-slate-100 text-slate-600') : '')
      + chip(`Dentición ${den}`, 'bg-primary-50 text-primary-700');
    $('odo-aviso').classList.toggle('hidden', !p.sin_fecha_nacimiento);
  }

  // Leyenda con contadores; cada estado filtra las arcadas.
  function pintarLeyenda() {
    const cuenta = { espera: 0, aprobado: 0, realizado: 0, ausente: 0 };
    data.dientes.forEach(d => {
      if (AUSENTES.includes(d.estado)) cuenta.ausente++;
      d.tratamientos.forEach(t => { if (t.estado in cuenta) cuenta[t.estado]++; });
    });
    if (filtro && !cuenta[filtro]) filtro = null;
    const items = [['espera', 'En espera'], ['aprobado', 'Aprobado'], ['realizado', 'Realizado'], ['ausente', 'Ausente']];
    const cont = $('odo-leyenda');
    cont.innerHTML = items.map(([k, texto]) => `
      <button type="button" class="odo-filtro" data-f="${k}" aria-pressed="${filtro === k}"
              ${cuenta[k] && !modo ? '' : 'disabled'}
              title="${cuenta[k] ? `Resaltar dientes: ${texto.toLowerCase()}` : ''}">
        <span class="odo-leyenda ${k}"></span>
        <span>${texto}</span>
        <span class="font-bold text-text-primary tabular-nums">${cuenta[k]}</span>
      </button>`).join('')
      + (filtro ? `<button type="button" id="odo-filtro-quitar" class="odo-btn ml-auto text-xs font-medium text-primary-600 hover:underline cursor-pointer px-2">Ver todos</button>` : '');
    cont.querySelectorAll('button[data-f]').forEach(b => b.addEventListener('click', () => {
      filtro = filtro === b.dataset.f ? null : b.dataset.f;
      pintarLeyenda();
      pintarArcadas();
    }));
    const quitar = $('odo-filtro-quitar');
    if (quitar) quitar.addEventListener('click', () => { filtro = null; pintarLeyenda(); pintarArcadas(); });
  }

  function barra(hechas, total, color = 'bg-primary-500') {
    const pct = total ? Math.min(100, Math.round(hechas * 100 / total)) : 0;
    return `<span class="block h-1.5 rounded-full bg-slate-200 overflow-hidden">
      <span class="block h-full rounded-full ${color} transition-all duration-300" style="width:${pct}%"></span></span>`;
  }

  function pintarPendientes() {
    const cont = $('odo-pendientes');
    const n = $('odo-pendientes-n');
    const total = data.pendientes.length;
    n.textContent = total;
    n.classList.toggle('hidden', !total);
    // El buscador solo aparece cuando la lista ya no cabe de un vistazo.
    $('odo-busca-caja').classList.toggle('hidden', total <= 6);
    if (total <= 6) { busca = ''; $('odo-busca').value = ''; }
    if (!total) {
      cont.innerHTML = `<div class="flex items-center gap-2 py-2 text-xs text-text-muted font-body">
        <i data-lucide="check-circle-2" class="w-4 h-4 text-emerald-500"></i>Todo está asignado a un diente.</div>`;
      return;
    }
    const esActivo = (p) => modo && modo.pendiente.origen_tipo === p.origen_tipo && modo.pendiente.origen_id === p.origen_id;
    const q = busca.trim().toLowerCase();
    const visibles = data.pendientes
      .map((p, i) => [p, i])
      .filter(([p]) => !q || esActivo(p) || `${p.descripcion} ${p.origen} ${p.fecha}`.toLowerCase().includes(q));
    if (!visibles.length) {
      cont.innerHTML = '<p class="py-2 text-xs text-text-muted font-body">Ningún tratamiento coincide con la búsqueda.</p>';
      return;
    }
    cont.innerHTML = visibles.map(([p, i]) => {
      const activo = esActivo(p);
      return `<button type="button" data-i="${i}" ${puedeCapturar() ? '' : 'disabled'} aria-pressed="${Boolean(activo)}"
          title="${esc(p.descripcion)}"
          class="odo-btn w-full rounded-lg border px-3 py-2 text-left font-body cursor-pointer transition-colors duration-150 disabled:cursor-default
                 ${activo ? 'border-primary-500 bg-primary-50 ring-1 ring-primary-500' : 'border-border hover:border-border-strong hover:bg-surface-hover'}">
          <span class="flex items-center justify-between gap-2">
            <span class="min-w-0">
              <span class="block text-sm font-medium text-text-primary truncate">${esc(p.descripcion)}</span>
              <span class="block text-xs text-text-muted truncate">${esc(p.origen)} · ${esc(p.fecha)}</span>
            </span>
            <span class="shrink-0 rounded-full px-2 py-0.5 text-xs font-bold tabular-nums ${activo ? 'bg-primary-500 text-white' : 'bg-slate-100 text-text-secondary'}">${p.asignadas}/${p.unidades}</span>
          </span>
          ${p.unidades > 1 ? `<span class="block mt-1.5">${barra(p.asignadas, p.unidades, 'bg-amber-500')}</span>` : ''}
        </button>`;
    }).join('');
    cont.querySelectorAll('button[data-i]').forEach(b =>
      b.addEventListener('click', () => { if (puedeCapturar()) iniciarAsignacion(data.pendientes[Number(b.dataset.i)]); }));
    const act = cont.querySelector('button[aria-pressed="true"]');
    // El activo queda a la vista dentro de la lista, sin mover la página.
    if (act) {
      const arriba = act.offsetTop - cont.offsetTop;
      if (arriba < cont.scrollTop) cont.scrollTop = arriba - 8;
      else if (arriba + act.offsetHeight > cont.scrollTop + cont.clientHeight) {
        cont.scrollTop = arriba + act.offsetHeight - cont.clientHeight + 8;
      }
    }
  }

  function chipsCaras(n, activas, accion) {
    return CARAS.map(c => `<button type="button" data-n="${n}" data-cara="${c}" data-accion="${accion}"
        aria-pressed="${activas.has(c)}" aria-label="Cara ${etiquetaCara(n, c)}"
        class="odo-btn w-8 h-8 rounded-lg border text-xs font-bold cursor-pointer transition-colors duration-150
               ${activas.has(c) ? 'bg-primary-500 border-primary-500 text-white' : 'bg-surface border-border text-text-secondary hover:bg-surface-hover'}">
        ${etiquetaCara(n, c)}</button>`).join('');
  }

  // Barra sobre las arcadas: qué se asigna, cuánto falta, las caras de cada
  // diente elegido y Guardar. Todo junto al dibujo, sin bajar por la lista.
  function pintarBarraAsignacion() {
    const cont = $('odo-barra-asig');
    if (!modo) { cont.classList.add('hidden'); cont.innerHTML = ''; return; }
    const p = modo.pendiente;
    const faltan = p.unidades - p.asignadas;
    const n = modo.elegidos.size;
    const caras = [...modo.elegidos.entries()].map(([num, set]) => `
      <div class="flex items-center gap-1.5">
        <span class="text-sm font-bold text-text-primary tabular-nums">${num}</span>
        <div class="flex gap-1">${chipsCaras(num, set, 'cara-asignar')}</div>
      </div>`).join('');
    cont.classList.remove('hidden');
    cont.innerHTML = `
      <div class="flex flex-wrap items-center gap-x-4 gap-y-2">
        <div class="flex-1 min-w-[12rem]">
          <p class="text-xs text-primary-700 font-body">Asignando · ${esc(p.origen)} · ${esc(p.fecha)}</p>
          <p class="text-sm font-semibold text-text-primary truncate">${esc(p.descripcion)}</p>
          <div class="flex items-center gap-2 mt-1.5">
            <span class="flex-1">${barra(n, faltan)}</span>
            <span class="text-xs font-bold text-text-primary tabular-nums whitespace-nowrap">${n} de ${faltan} ${faltan === 1 ? 'diente' : 'dientes'}</span>
          </div>
        </div>
        <div class="flex gap-2">
          <button type="button" id="odo-cancelar-asig" class="${BTN_BORDE} bg-surface">Cancelar</button>
          <button type="button" id="odo-guardar-asig" class="${BTN_PRIMARIO} px-4" ${n ? '' : 'disabled'}>
            <i data-lucide="check" class="w-3.5 h-3.5"></i>Guardar</button>
        </div>
      </div>
      ${n ? `<div class="mt-2.5 pt-2.5 border-t border-primary-200">
        <p class="text-xs text-primary-700 font-body mb-1.5">Caras tratadas (opcional). Sin caras se toma el diente completo.</p>
        <div class="flex flex-wrap gap-x-5 gap-y-2">${caras}</div>
      </div>` : ''}`;
    cont.querySelectorAll('button[data-accion="cara-asignar"]').forEach(b => b.addEventListener('click', () => {
      const set = modo.elegidos.get(Number(b.dataset.n));
      set.has(b.dataset.cara) ? set.delete(b.dataset.cara) : set.add(b.dataset.cara);
      pintarBarraAsignacion();
    }));
    $('odo-guardar-asig').addEventListener('click', (ev) => {
      ev.currentTarget.disabled = true;
      guardarAsignacion();
    });
    $('odo-cancelar-asig').addEventListener('click', () => { modo = null; pintar(); });
    if (window.lucide) lucide.createIcons();
  }

  function tarjetaTratamiento(d, t) {
    const [etiqueta, color] = ESTADO_TRAT[t.estado] || ESTADO_TRAT.aprobado;
    const esHistorial = t.estado === 'historial';
    // Las piezas de una cotización sin aprobar se cambian editando la
    // cotización; el servidor rechazaría editar o quitar aquí.
    const deCotEditable = COT_EDITABLE.includes(t.cotizacion_estatus);
    // Pieza de un concepto por pieza en un plan aprobado/liquidado: se
    // corrige, no se quita (quitarla rompería cantidad = número de piezas).
    const piezaFija = Boolean(t.concepto_por_pieza)
      && ['aprobada', 'liquidada'].includes(t.cotizacion_estatus);
    const detalleEstado = esHistorial && t.cotizacion_estatus
      ? ` (${COT_EDITABLE.includes(t.cotizacion_estatus) ? 'vencida' : t.cotizacion_estatus})` : '';
    const caras = t.caras.length
      ? `Caras ${t.caras.map(c => etiquetaCara(d.numero, c)).join(', ')}` : 'Diente completo';
    const acciones = [
      t.estatus === 'planeado' && t.estado === 'aprobado' && puedeCapturar()
        ? `<button type="button" data-accion="realizar" data-id="${t.id}" class="${BTN} bg-emerald-600 hover:bg-emerald-700 text-white"><i data-lucide="check" class="w-3.5 h-3.5"></i>Marcar realizado</button>` : '',
      esAdmin() && !deCotEditable
        ? `<button type="button" data-accion="editar" data-id="${t.id}" class="${BTN_BORDE}"><i data-lucide="pencil" class="w-3.5 h-3.5"></i>Editar</button>` : '',
      esAdmin() && !deCotEditable && !piezaFija
        ? `<button type="button" data-accion="desasignar" data-id="${t.id}" class="${BTN} border border-border text-red-600 hover:bg-red-50 hover:border-red-200"><i data-lucide="unlink" class="w-3.5 h-3.5"></i>Desasignar</button>` : '',
    ].join('');
    return `
      <li class="rounded-lg border border-border p-3 ${esHistorial ? 'opacity-60' : ''}">
        <div class="flex items-start justify-between gap-2">
          <span class="text-sm font-medium text-text-primary">${esc(t.descripcion)}</span>
          <span class="text-xs font-medium px-2 py-0.5 rounded-full whitespace-nowrap ${color}">${etiqueta}${esc(detalleEstado)}</span>
        </div>
        <p class="text-xs text-text-secondary mt-0.5">${esc(caras)}</p>
        <p class="text-xs text-text-muted mt-0.5">${t.fecha_realizado ? esc(t.fecha_realizado) + ' · ' : ''}${esc(t.especialista_nombre || 'Sin doctor')} · ${esc(t.origen || 'origen eliminado')}${t.origen_eliminado ? ' (eliminado)' : ''}</p>
        ${acciones ? `<div class="flex flex-wrap gap-2 mt-2">${acciones}</div>` : ''}
        <div data-editor="${t.id}"></div>
      </li>`;
  }

  function pintarDiente() {
    const titulo = $('odo-diente-titulo');
    const cont = $('odo-diente');
    const d = seleccionado != null ? diente(seleccionado) : null;
    const abierta = Boolean(d) && !modo;
    $('odo-hoja').classList.toggle('abierta', abierta);
    root.classList.toggle('con-hoja', abierta);
    // Sin diente elegido la ficha no se muestra (la pista está bajo las arcadas).
    if (!d) { titulo.textContent = 'Diente'; cont.innerHTML = ''; return; }
    titulo.textContent = `Diente ${d.numero}`;
    // Vigentes primero (en el orden del servidor) y el historial al final,
    // atenuado: rechazadas, canceladas y vencidas no se borran de la ficha.
    const tratamientos = [
      ...d.tratamientos.filter(t => t.estado !== 'historial'),
      ...d.tratamientos.filter(t => t.estado === 'historial'),
    ];
    const lista = tratamientos.length
      ? `<ul class="grid gap-2 ${tratamientos.length > 1 ? 'xl:grid-cols-2' : ''}">${tratamientos.map(t => tarjetaTratamiento(d, t)).join('')}</ul>`
      : '<p class="rounded-lg border border-dashed border-border px-3 py-4 text-center text-xs text-text-muted">Este diente no tiene tratamientos.</p>';

    const presente = d.estado === 'presente';
    const estadoAdmin = esAdmin() ? `
      <div class="mt-3">
        <p class="text-xs font-medium text-text-secondary mb-1.5">Estado del diente</p>
        <div class="flex flex-wrap gap-1.5" role="group" aria-label="Estado del diente">
          ${ESTADOS.map(e => `<button type="button" data-estado="${e}" aria-pressed="${e === d.estado}"
            class="${BTN} border ${e === d.estado ? 'border-primary-500 bg-primary-50 text-primary-700' : 'border-border text-text-secondary hover:bg-surface-hover'}">${mayus(estadoTexto(e))}</button>`).join('')}
        </div>
      </div>` : '';

    cont.innerHTML = `
      <div class="flex flex-col lg:flex-row gap-4 lg:gap-6">
        <div class="lg:w-72 shrink-0">
          <div class="flex items-center gap-4">
            ${rosetaSVG(d, 96, true)}
            <div class="min-w-0">
              <p class="text-3xl font-bold font-heading text-text-primary leading-none tabular-nums">${d.numero}</p>
              <p class="text-sm text-text-secondary mt-1">${esc(nombreDiente(d.numero))}</p>
              <span class="inline-flex mt-1.5 text-xs font-medium px-2 py-0.5 rounded-full ${presente ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-600'}">${mayus(estadoTexto(d.estado))}</span>
            </div>
          </div>
          ${estadoAdmin}
        </div>
        <div class="flex-1 min-w-0">
          <p class="text-xs font-medium text-text-secondary mb-1.5">Tratamientos${tratamientos.length ? ` (${tratamientos.length})` : ''}</p>
          ${lista}
        </div>
      </div>`;

    cont.querySelectorAll('button[data-accion="realizar"]').forEach(b =>
      b.addEventListener('click', () => { b.disabled = true; accion(() => API.post(`${URL_BASE}/asignaciones/${b.dataset.id}/realizar`, {}), 'Marcado como realizado'); }));
    cont.querySelectorAll('button[data-accion="desasignar"]').forEach(b =>
      b.addEventListener('click', () => { b.disabled = true; accion(() => API.delete(`${URL_BASE}/asignaciones/${b.dataset.id}`), 'Tratamiento desasignado'); }));
    cont.querySelectorAll('button[data-accion="editar"]').forEach(b =>
      b.addEventListener('click', () => abrirEditor(d, d.tratamientos.find(t => t.id === Number(b.dataset.id)))));
    cont.querySelectorAll('button[data-estado]').forEach(b =>
      b.addEventListener('click', () => cambiarEstado(d, b.dataset.estado)));
  }

  function abrirEditor(d, t) {
    const caja = $('odo-diente').querySelector(`[data-editor="${t.id}"]`);
    if (caja.childElementCount) { caja.innerHTML = ''; return; }
    const caras = new Set(t.caras);
    const render = () => {
      const fecha = caja.querySelector('#odo-ed-fecha');
      const valorFecha = fecha ? fecha.value : (t.fecha_realizado || '');
      caja.innerHTML = `<div class="mt-2 space-y-2 rounded-lg bg-surface-alt border border-border p-2.5">
        <p class="text-xs font-medium text-text-secondary">Caras tratadas</p>
        <div class="flex gap-1">${chipsCaras(d.numero, caras, 'cara-editar')}</div>
        ${t.estatus === 'realizado' ? `<label class="block text-xs font-medium text-text-secondary">Fecha en que se realizó
          <input type="date" id="odo-ed-fecha" value="${esc(valorFecha)}" class="mt-1 block rounded-lg border border-border px-2 py-1.5 text-xs bg-surface"></label>` : ''}
        <div class="flex gap-2">
          <button type="button" id="odo-ed-guardar" class="${BTN_PRIMARIO}">Guardar cambios</button>
          <button type="button" id="odo-ed-cancelar" class="${BTN_BORDE} bg-surface">Cancelar</button>
        </div>
      </div>`;
      caja.querySelectorAll('button[data-accion="cara-editar"]').forEach(b => b.addEventListener('click', () => {
        caras.has(b.dataset.cara) ? caras.delete(b.dataset.cara) : caras.add(b.dataset.cara);
        render();
      }));
      caja.querySelector('#odo-ed-cancelar').addEventListener('click', () => { caja.innerHTML = ''; });
      caja.querySelector('#odo-ed-guardar').addEventListener('click', () => {
        const body = { caras: [...caras] };
        const f = caja.querySelector('#odo-ed-fecha');
        if (f && f.value) body.fecha_realizado = f.value;
        accion(() => API.put(`${URL_BASE}/asignaciones/${t.id}`, body), 'Tratamiento actualizado');
      });
    };
    render();
  }

  // Vista rápida al pasar el cursor (o enfocar) un diente.
  const conHover = window.matchMedia('(hover: hover)').matches;
  function mostrarTip(d, g) {
    const tip = $('odo-tip');
    if (!d || !conHover && document.activeElement !== g) { tip.classList.remove('visible'); return; }
    const vigentes = d.tratamientos.filter(t => VIGENTES.includes(t.estado));
    const filas = vigentes.slice(0, 3).map(t => `
      <li class="flex items-center gap-1.5"><span class="odo-leyenda ${t.estado}"></span>
        <span class="truncate">${esc(t.descripcion)}</span></li>`).join('');
    tip.innerHTML = `
      <p class="font-bold">${d.numero} · ${esc(nombreDiente(d.numero))}</p>
      ${d.estado !== 'presente' ? `<p class="text-slate-300">${mayus(estadoTexto(d.estado))}</p>` : ''}
      ${vigentes.length ? `<ul class="mt-1 space-y-0.5">${filas}</ul>` : '<p class="text-slate-300">Sin tratamientos</p>'}
      ${vigentes.length > 3 ? `<p class="text-slate-300 mt-0.5">y ${vigentes.length - 3} más</p>` : ''}`;
    const r = g.getBoundingClientRect();
    const abajo = r.top < 110;  // sin espacio arriba: se muestra debajo
    tip.style.left = `${Math.min(window.innerWidth - 140, Math.max(140, r.left + r.width / 2))}px`;
    tip.style.top = `${abajo ? r.bottom + 8 : r.top - 8}px`;
    tip.style.transform = abajo ? 'translate(-50%, 0)' : 'translate(-50%, -100%)';
    tip.classList.add('visible');
  }

  function pintar() {
    $('odo-tip').classList.remove('visible');
    pintarEncabezado();
    pintarLeyenda();
    pintarArcadas();
    pintarPendientes();
    pintarBarraAsignacion();
    pintarDiente();
    if (window.lucide) lucide.createIcons();
  }

  // ── Acciones ─────────────────────────────────────────────────────────────
  async function accion(llamada, mensaje, alFallar, alExito) {
    try {
      data = await llamada();
      if (alExito) alExito();
      Toast.success(mensaje);
      pintar();
    } catch (e) {
      Toast.error(e.message || 'No se pudo guardar');
      if (alFallar) alFallar();
    }
  }

  function clicDiente(n) {
    const d = diente(n);
    $('odo-tip').classList.remove('visible');
    if (modo) {
      if (d.estado !== 'presente') return;
      const faltan = modo.pendiente.unidades - modo.pendiente.asignadas;
      if (modo.elegidos.has(n)) modo.elegidos.delete(n);
      else if (modo.elegidos.size >= faltan) { Toast.warning(`Solo faltan ${faltan} por asignar`); return; }
      else modo.elegidos.set(n, new Set());
      pintarArcadas();
      pintarBarraAsignacion();
        return;
    }
    seleccionado = seleccionado === n ? null : n;
    pintarArcadas();
    pintarDiente();
    // En escritorio la ficha va bajo las arcadas: se acerca lo justo para verla.
    if (seleccionado != null && window.matchMedia('(min-width: 1024px)').matches) {
      $('odo-hoja').scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    }
    if (window.lucide) lucide.createIcons();
  }

  function iniciarAsignacion(p) {
    const mismo = modo && modo.pendiente.origen_tipo === p.origen_tipo && modo.pendiente.origen_id === p.origen_id;
    modo = mismo ? null : { pendiente: p, elegidos: new Map() };
    pintar();
    if (modo) $('odo-barra-asig').scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }

  function guardarAsignacion() {
    const p = modo.pendiente;
    const body = {
      origen_tipo: p.origen_tipo,
      origen_id: p.origen_id,
      dientes: [...modo.elegidos.entries()].map(([numero, caras]) => ({ numero, caras: [...caras] })),
    };
    accion(() => API.post(`${URL_BASE}/asignaciones`, body), 'Tratamiento asignado',
      () => pintarBarraAsignacion(), () => { modo = null; });
  }

  function cambiarEstado(d, estado) {
    if (estado === d.estado) return;
    $('odo-diente').querySelectorAll('button[data-estado]').forEach(b => { b.disabled = true; });
    const fallo = () => { emerger = null; pintar(); };
    const llamar = () => accion(() => API.put(`${URL_BASE}/dientes/${d.numero}/estado`, { estado }),
      'Estado actualizado', fallo);
    if (!AUSENTES.includes(estado)) { llamar(); return; }
    // El diente "se cae" antes de repintar; si es temporal, su sucesor emerge.
    if (estado === 'exfoliado' && d.numero > 50) {
      emerger = (Math.floor(d.numero / 10) - 4) * 10 + (d.numero % 10);
    }
    const g = document.querySelector(`#odo-svg g[data-n="${d.numero}"]`);
    const reducir = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (g && !reducir) { g.classList.add('cae'); setTimeout(llamar, 700); } else { llamar(); }
  }

  async function cargar() {
    $('odo-hoja-cerrar').addEventListener('click', () => {
      seleccionado = null;
      if (data) { pintarArcadas(); pintarDiente(); if (window.lucide) lucide.createIcons(); }
    });
    $('odo-busca').addEventListener('input', (ev) => {
      busca = ev.target.value;
      if (data) { pintarPendientes(); if (window.lucide) lucide.createIcons(); }
    });
    document.addEventListener('keydown', (ev) => {
      if (ev.key !== 'Escape' || !data) return;
      if (modo) { modo = null; pintar(); }
    });
    try {
      data = await API.get(URL_BASE);
      pintar();
    } catch (e) {
      $('odo-cargando').classList.remove('animate-pulse');
      Toast.error(e.message || 'No se pudo cargar el odontograma');
    }
  }

  return { cargar };
})();

document.addEventListener('DOMContentLoaded', () => Odonto.cargar());
