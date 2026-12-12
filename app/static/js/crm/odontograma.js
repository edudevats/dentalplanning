// Odontograma del paciente: arcadas SVG animadas, pendientes por asignar y
// ficha del diente. Todo el estado viene de GET /crm/pacientes/<id>/odontograma
// y cada escritura devuelve el odontograma completo para repintar.
const Odonto = (() => {
  const root = document.getElementById('odo-root');
  const PID = Number(root.dataset.pacienteId);
  const URL_BASE = `/crm/pacientes/${PID}/odontograma`;
  const { CARAS, AUSENTES, etiquetaCara } = window.Arcadas;
  const ESTADOS = ['presente', 'ausente', 'extraido', 'exfoliado', 'no_erupcionado'];
  // Estado de cada asignación (lo deriva el servidor de la cotización).
  const ESTADO_TRAT = {
    espera: ['En espera', 'bg-amber-100 text-amber-800'],
    aprobado: ['Aprobado', 'bg-blue-100 text-blue-700'],
    realizado: ['Realizado', 'bg-red-100 text-red-700'],
    historial: ['Historial', 'bg-slate-100 text-slate-600'],
  };
  const COT_EDITABLE = ['borrador', 'enviada'];

  let data = null;
  let seleccionado = null;  // número de diente
  let modo = null;          // { pendiente, elegidos: Map<numero, Set<cara>> }
  let emerger = null;       // número que debe animarse al aparecer

  const esAdmin = () => ['admin', 'editor'].includes(window.__userRole);
  const puedeCapturar = () => window.__userRole && window.__userRole !== 'viewer';
  const diente = (n) => data.dientes.find(d => d.numero === n);

  // ── Pintado ──────────────────────────────────────────────────────────────
  function pintarArcadas() {
    Arcadas.render(document.getElementById('odo-svg'), data.dientes, {
      denticion: data.paciente.denticion,
      onClick: clicDiente,
      seleccionados: modo ? modo.elegidos.keys() : [],
      atenuar: d => Boolean(modo) && d.estado !== 'presente',
      clases: d => [
        !modo && seleccionado === d.numero ? 'sel' : null,
        emerger === d.numero ? 'emerge' : null,
      ].filter(Boolean),
    });
    emerger = null;
  }

  function pintarEncabezado() {
    const p = data.paciente;
    const den = { temporal: 'Temporal', mixta: 'Mixta', permanente: 'Permanente' }[p.denticion];
    document.getElementById('odo-nombre').textContent = p.nombre;
    document.getElementById('odo-sub').textContent =
      `${p.edad != null ? p.edad + ' años · ' : ''}Dentición ${den.toLowerCase()}`;
    document.getElementById('odo-aviso').classList.toggle('hidden', !p.sin_fecha_nacimiento);
  }

  function pintarPendientes() {
    const cont = document.getElementById('odo-pendientes');
    if (!data.pendientes.length) {
      cont.innerHTML = '<p class="text-xs text-text-muted font-body">Sin tratamientos por asignar.</p>';
      return;
    }
    cont.innerHTML = data.pendientes.map((p, i) => {
      const activo = modo && modo.pendiente.origen_tipo === p.origen_tipo && modo.pendiente.origen_id === p.origen_id;
      return `<button type="button" data-i="${i}"
          class="w-full flex items-center justify-between gap-2 rounded-lg border px-3 py-2 text-left text-xs font-body cursor-pointer transition-colors duration-200
                 ${activo ? 'border-primary-500 bg-primary-50' : 'border-border hover:bg-surface-hover'}">
          <span class="min-w-0">
            <span class="block font-medium text-text-primary truncate">${esc(p.descripcion)}</span>
            <span class="block text-[10px] text-text-muted">${esc(p.origen)} · ${esc(p.fecha)}</span>
          </span>
          <span class="font-bold text-text-primary">${p.asignadas}/${p.unidades}</span>
        </button>`;
    }).join('');
    cont.querySelectorAll('button[data-i]').forEach(b =>
      b.addEventListener('click', () => { if (puedeCapturar()) iniciarAsignacion(data.pendientes[Number(b.dataset.i)]); }));
  }

  function chipsCaras(n, activas, accion) {
    return CARAS.map(c => `<button type="button" data-n="${n}" data-cara="${c}" data-accion="${accion}"
        class="w-7 h-7 rounded border text-xs font-bold cursor-pointer
               ${activas.has(c) ? 'bg-primary-500 border-primary-500 text-white' : 'border-border text-text-secondary'}">
        ${etiquetaCara(n, c)}</button>`).join('');
  }

  function pintarAsignando() {
    const cont = document.getElementById('odo-asignando');
    if (!modo) { cont.classList.add('hidden'); cont.innerHTML = ''; return; }
    const p = modo.pendiente;
    const faltan = p.unidades - p.asignadas;
    const filas = [...modo.elegidos.entries()].map(([n, caras]) => `
      <div class="flex items-center justify-between gap-2">
        <span class="text-xs font-bold text-text-primary w-8">${n}</span>
        <div class="flex gap-1">${chipsCaras(n, caras, 'cara-asignar')}</div>
      </div>`).join('');
    cont.classList.remove('hidden');
    cont.innerHTML = `
      <p class="text-xs font-body text-text-secondary">Asignando <b>${esc(p.descripcion)}</b>:
        elige ${faltan === 1 ? '1 diente' : `hasta ${faltan} dientes`} en el odontograma
        (${modo.elegidos.size}/${faltan}). Las caras son opcionales.</p>
      ${filas}
      <div class="flex gap-2 pt-1">
        <button type="button" id="odo-guardar-asig" class="flex-1 rounded-lg bg-primary-500 hover:bg-primary-600 text-white px-3 py-1.5 text-xs font-medium cursor-pointer"
          ${modo.elegidos.size ? '' : 'disabled'}>Guardar</button>
        <button type="button" id="odo-cancelar-asig" class="rounded-lg border border-border px-3 py-1.5 text-xs cursor-pointer">Cancelar</button>
      </div>`;
    cont.querySelectorAll('button[data-accion="cara-asignar"]').forEach(b => b.addEventListener('click', () => {
      const set = modo.elegidos.get(Number(b.dataset.n));
      set.has(b.dataset.cara) ? set.delete(b.dataset.cara) : set.add(b.dataset.cara);
      pintarAsignando();
    }));
    document.getElementById('odo-guardar-asig').addEventListener('click', (ev) => {
      ev.currentTarget.disabled = true;
      guardarAsignacion();
    });
    document.getElementById('odo-cancelar-asig').addEventListener('click', () => { modo = null; pintar(); });
  }

  // Cada cara toma el estado más avanzado de los tratamientos vigentes que la
  // tocan (realizado > aprobado > en espera); el historial no pinta.
  function diagramaCaras(d) {
    const PRIORIDAD = { espera: 1, aprobado: 2, realizado: 3 };
    const porCara = {};
    d.tratamientos.forEach(t => {
      if (!PRIORIDAD[t.estado]) return;
      const caras = t.caras.length ? t.caras : CARAS;
      caras.forEach(c => {
        if (!porCara[c] || PRIORIDAD[t.estado] > PRIORIDAD[porCara[c]]) porCara[c] = t.estado;
      });
    });
    const cls = (c) => `odo-cara${porCara[c] ? ' ' + porCara[c] : ''}`;
    return `<svg viewBox="0 0 60 60" width="72" height="72" class="shrink-0">
      <polygon class="${cls('V')}" points="0,0 60,0 45,15 15,15"/>
      <polygon class="${cls('D')}" points="60,0 60,60 45,45 45,15"/>
      <polygon class="${cls('L')}" points="0,60 60,60 45,45 15,45"/>
      <polygon class="${cls('M')}" points="0,0 0,60 15,45 15,15"/>
      <rect class="${cls('O')}" x="15" y="15" width="30" height="30"/>
    </svg>`;
  }

  function pintarDiente() {
    const titulo = document.getElementById('odo-diente-titulo');
    const cont = document.getElementById('odo-diente');
    const d = seleccionado != null ? diente(seleccionado) : null;
    if (!d) {
      titulo.textContent = 'Diente';
      cont.innerHTML = 'Haz clic en un diente para ver su historial.';
      return;
    }
    titulo.textContent = `Diente ${d.numero} · ${d.estado.replace('_', ' ')}`;
    // Vigentes primero (en el orden del servidor) y el historial al final,
    // atenuado: rechazadas, canceladas y vencidas no se borran de la ficha.
    const tratamientos = [
      ...d.tratamientos.filter(t => t.estado !== 'historial'),
      ...d.tratamientos.filter(t => t.estado === 'historial'),
    ];
    const historial = tratamientos.length ? tratamientos.map(t => {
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
      return `
      <li class="py-2 border-b border-border last:border-0 ${esHistorial ? 'opacity-60' : ''}">
        <div class="flex items-center justify-between gap-2">
          <span class="text-xs font-medium text-text-primary">${esc(t.descripcion)}
            ${t.caras.length ? `<span class="text-text-muted">(${t.caras.map(c => etiquetaCara(d.numero, c)).join(', ')})</span>` : ''}</span>
          <span class="text-[10px] px-1.5 rounded-full whitespace-nowrap ${color}">${etiqueta}${esc(detalleEstado)}</span>
        </div>
        <p class="text-[10px] text-text-muted">${t.fecha_realizado ? esc(t.fecha_realizado) + ' · ' : ''}${esc(t.especialista_nombre || 'Sin doctor')} · ${esc(t.origen || 'origen eliminado')}${t.origen_eliminado ? ' (eliminado)' : ''}</p>
        <div class="flex flex-wrap gap-x-3 gap-y-1 mt-1">
          ${t.estatus === 'planeado' && t.estado === 'aprobado' && puedeCapturar() ? `<button type="button" data-accion="realizar" data-id="${t.id}" class="text-[10px] font-bold text-emerald-600 hover:underline cursor-pointer whitespace-nowrap">Marcar realizado</button>` : ''}
          ${esAdmin() && !deCotEditable ? `<button type="button" data-accion="editar" data-id="${t.id}" class="text-[10px] font-bold text-primary-600 hover:underline cursor-pointer whitespace-nowrap">Editar</button>` : ''}
          ${esAdmin() && !deCotEditable && !piezaFija ? `<button type="button" data-accion="desasignar" data-id="${t.id}" class="text-[10px] font-bold text-red-600 hover:underline cursor-pointer whitespace-nowrap">Desasignar</button>` : ''}
        </div>
        <div data-editor="${t.id}"></div>
      </li>`;
    }).join('') : '<li class="py-2 text-xs text-text-muted">Sin tratamientos.</li>';

    const estadoAdmin = esAdmin() ? `
      <div class="flex items-center gap-2 pt-2">
        <select id="odo-estado" class="flex-1 rounded-lg border border-border px-2 py-1 text-xs bg-surface">
          ${ESTADOS.map(e => `<option value="${e}" ${e === d.estado ? 'selected' : ''}>${e.replace('_', ' ')}</option>`).join('')}
        </select>
        <button type="button" id="odo-guardar-estado" class="rounded-lg border border-border px-2 py-1 text-xs cursor-pointer">Cambiar estado</button>
      </div>` : '';

    cont.innerHTML = `<div class="flex gap-3 items-start">${diagramaCaras(d)}
      <ul class="flex-1 min-w-0">${historial}</ul></div>${estadoAdmin}`;

    cont.querySelectorAll('button[data-accion="realizar"]').forEach(b =>
      b.addEventListener('click', () => accion(() => API.post(`${URL_BASE}/asignaciones/${b.dataset.id}/realizar`, {}), 'Marcado como realizado')));
    cont.querySelectorAll('button[data-accion="desasignar"]').forEach(b =>
      b.addEventListener('click', () => accion(() => API.delete(`${URL_BASE}/asignaciones/${b.dataset.id}`), 'Tratamiento desasignado')));
    cont.querySelectorAll('button[data-accion="editar"]').forEach(b =>
      b.addEventListener('click', () => abrirEditor(d, d.tratamientos.find(t => t.id === Number(b.dataset.id)))));
    const btnEstado = document.getElementById('odo-guardar-estado');
    if (btnEstado) btnEstado.addEventListener('click', () => cambiarEstado(d));
  }

  function abrirEditor(d, t) {
    const caja = document.getElementById('odo-diente').querySelector(`[data-editor="${t.id}"]`);
    const caras = new Set(t.caras);
    const render = () => {
      caja.innerHTML = `<div class="mt-2 space-y-2 rounded-lg border border-border p-2">
        <div class="flex gap-1">${chipsCaras(d.numero, caras, 'cara-editar')}</div>
        ${t.estatus === 'realizado' ? `<input type="date" id="odo-ed-fecha" value="${t.fecha_realizado || ''}" class="rounded-lg border border-border px-2 py-1 text-xs bg-surface">` : ''}
        <button type="button" id="odo-ed-guardar" class="rounded-lg bg-primary-500 text-white px-3 py-1 text-xs cursor-pointer">Guardar cambios</button>
      </div>`;
      caja.querySelectorAll('button[data-accion="cara-editar"]').forEach(b => b.addEventListener('click', () => {
        caras.has(b.dataset.cara) ? caras.delete(b.dataset.cara) : caras.add(b.dataset.cara);
        render();
      }));
      caja.querySelector('#odo-ed-guardar').addEventListener('click', () => {
        const body = { caras: [...caras] };
        const f = caja.querySelector('#odo-ed-fecha');
        if (f && f.value) body.fecha_realizado = f.value;
        accion(() => API.put(`${URL_BASE}/asignaciones/${t.id}`, body), 'Tratamiento actualizado');
      });
    };
    render();
  }

  function pintar() {
    pintarEncabezado();
    pintarArcadas();
    pintarPendientes();
    pintarAsignando();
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
    if (modo) {
      if (d.estado !== 'presente') return;
      const faltan = modo.pendiente.unidades - modo.pendiente.asignadas;
      if (modo.elegidos.has(n)) modo.elegidos.delete(n);
      else if (modo.elegidos.size >= faltan) { Toast.warning(`Solo faltan ${faltan} por asignar`); return; }
      else modo.elegidos.set(n, new Set());
      pintarArcadas();
      pintarAsignando();
      return;
    }
    seleccionado = n;
    pintarArcadas();
    pintarDiente();
  }

  function iniciarAsignacion(p) {
    modo = { pendiente: p, elegidos: new Map() };
    pintar();
  }

  function guardarAsignacion() {
    const p = modo.pendiente;
    const body = {
      origen_tipo: p.origen_tipo,
      origen_id: p.origen_id,
      dientes: [...modo.elegidos.entries()].map(([numero, caras]) => ({ numero, caras: [...caras] })),
    };
    accion(() => API.post(`${URL_BASE}/asignaciones`, body), 'Tratamiento asignado',
      () => pintarAsignando(), () => { modo = null; });
  }

  function cambiarEstado(d) {
    const estado = document.getElementById('odo-estado').value;
    if (estado === d.estado) return;
    const btn = document.getElementById('odo-guardar-estado');
    if (btn) btn.disabled = true;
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
    try {
      data = await API.get(URL_BASE);
      pintar();
    } catch (e) { Toast.error(e.message || 'No se pudo cargar el odontograma'); }
  }

  return { cargar };
})();

document.addEventListener('DOMContentLoaded', () => Odonto.cargar());
