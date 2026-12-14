// Dibujo de las arcadas dentales en SVG. Lo comparten la página del
// odontograma (odontograma.js) y el selector de piezas del formulario de
// cotización (cotizacion_form.js). Los estilos viven en
// templates/crm/_arcadas_estilos.html y los colores en los tokens --odo-* de
// base.html.
//
//   Arcadas.render(svgEl, dientes, {
//     denticion,      // 'permanente' | 'mixta' | 'temporal' (default permanente)
//     onClick(n),     // clic (o Enter/Espacio) en el diente n
//     seleccionados,  // Set|Array de números: se marcan como elegidos
//     atenuar(d),     // true → el diente se ve tenue y no recibe clics
//     clases(d),      // clases extra del grupo (p. ej. 'sel', 'emerge')
//     caras,          // true → pinta dentro de la corona las caras tratadas
//     guias,          // true → línea media, rótulos de arcada, lado y cuadrante
//     filtro(d),      // false → el diente queda tenue pero sigue recibiendo clics
//     onHover(d, g),  // puntero o foco sobre un diente; (null) al salir
//   })
//
// `dientes` es la lista de GET /crm/pacientes/<id>/odontograma: cada uno con
// numero, estado, tratamientos y estado_pintado (realizado > aprobado >
// espera, o null). `render` fija el viewBox del svg.
window.Arcadas = (() => {
  const NS = 'http://www.w3.org/2000/svg';
  const ANCHO = 720, ALTO = 400;
  const CX = ANCHO / 2, CY = ALTO / 2;
  const CARAS = ['O', 'M', 'D', 'V', 'L'];
  const AUSENTES = ['ausente', 'extraido', 'exfoliado'];
  const ESTADOS_PINTADOS = ['espera', 'aprobado', 'realizado'];
  const PRIORIDAD = { espera: 1, aprobado: 2, realizado: 3 };
  const ESTADO_TEXTO = {
    presente: 'presente', ausente: 'ausente', extraido: 'extraído',
    exfoliado: 'exfoliado', no_erupcionado: 'no erupcionado',
  };

  const PERM_SUP = [18, 17, 16, 15, 14, 13, 12, 11, 21, 22, 23, 24, 25, 26, 27, 28];
  const PERM_INF = [48, 47, 46, 45, 44, 43, 42, 41, 31, 32, 33, 34, 35, 36, 37, 38];
  const TEMP_SUP = [55, 54, 53, 52, 51, 61, 62, 63, 64, 65];
  const TEMP_INF = [85, 84, 83, 82, 81, 71, 72, 73, 74, 75];

  const el = (tag, attrs = {}, texto) => {
    const e = document.createElementNS(NS, tag);
    Object.entries(attrs).forEach(([k, v]) => e.setAttribute(k, v));
    if (texto != null) e.textContent = texto;
    return e;
  };

  // ── Anatomía ─────────────────────────────────────────────────────────────
  function tipo(n) {
    const d = n % 10;
    if (n > 50) return d <= 2 ? 'incisivo' : d === 3 ? 'canino' : 'molar';
    return d <= 2 ? 'incisivo' : d === 3 ? 'canino' : d <= 5 ? 'premolar' : 'molar';
  }
  const SILUETA = {
    molar: 'M-11,-8 Q-12,-14 -6,-14 Q0,-11 6,-14 Q12,-14 11,-8 L10,8 Q9,13 4,12 Q0,9 -4,12 Q-9,13 -10,8 Z',
    premolar: 'M-8,-8 Q-8,-13 0,-13 Q8,-13 8,-8 L7,8 Q6,12 0,12 Q-6,12 -7,8 Z',
    canino: 'M-6,-6 Q0,-16 6,-6 L6,8 Q5,12 0,12 Q-5,12 -6,8 Z',
    incisivo: 'M-6,-11 L6,-11 Q7,-11 7,-8 L6,8 Q5,12 0,12 Q-5,12 -6,8 L-7,-8 Q-7,-11 -6,-11 Z',
  };
  // Caja de cada silueta [medio ancho, arriba, abajo]: de ella salen las cinco
  // zonas de cara que se recortan con la propia silueta.
  const CAJA = {
    molar: [11.5, -14, 13], premolar: [8, -13, 12], canino: [6, -11, 12], incisivo: [7, -11, 12],
  };
  // Anteriores: la cara oclusal se rotula incisal. Superiores: lingual = palatino.
  const anterior = (n) => ['incisivo', 'canino'].includes(tipo(n));
  const cuadrante = (n) => Math.floor(n / 10);
  const superior = (n) => [1, 2, 5, 6].includes(cuadrante(n));
  // Lado derecho del paciente = izquierda de la pantalla.
  const derecho = (n) => [1, 4, 5, 8].includes(cuadrante(n));
  const etiquetaCara = (n, c) =>
    c === 'O' && anterior(n) ? 'I' : c === 'L' && superior(n) ? 'P' : c;

  function nombreDiente(n) {
    const pos = n % 10;
    const temporal = n > 50;
    const pieza = temporal
      ? [null, 'Incisivo central', 'Incisivo lateral', 'Canino', 'Primer molar', 'Segundo molar'][pos]
      : [null, 'Incisivo central', 'Incisivo lateral', 'Canino', 'Primer premolar',
        'Segundo premolar', 'Primer molar', 'Segundo molar', 'Tercer molar'][pos];
    return `${pieza || 'Diente'} ${superior(n) ? 'superior' : 'inferior'} ${derecho(n) ? 'derecho' : 'izquierdo'}${temporal ? ' temporal' : ''}`;
  }

  // Cada cara toma el estado más avanzado de los tratamientos vigentes que la
  // tocan (realizado > aprobado > en espera); sin caras = diente completo. El
  // historial no pinta.
  function estadosPorCara(d) {
    const porCara = {};
    (d.tratamientos || []).forEach(t => {
      if (!PRIORIDAD[t.estado]) return;
      const caras = t.caras && t.caras.length ? t.caras : CARAS;
      caras.forEach(c => {
        if (!porCara[c] || PRIORIDAD[t.estado] > PRIORIDAD[porCara[c]]) porCara[c] = t.estado;
      });
    });
    return porCara;
  }

  // Diagrama de 5 caras del diente, orientado como en la boca: vestibular
  // hacia afuera (arriba en superiores, abajo en inferiores) y mesial hacia
  // la línea media.
  function rosetaSVG(d, tam = 72, conLetras = false) {
    const n = d.numero;
    const porCara = estadosPorCara(d);
    const arriba = superior(n) ? 'V' : 'L';
    const abajo = superior(n) ? 'L' : 'V';
    const izq = derecho(n) ? 'D' : 'M';
    const der = derecho(n) ? 'M' : 'D';
    const cls = (c) => `odo-cara${porCara[c] ? ' ' + porCara[c] : ''}`;
    const letra = (c, x, y) => conLetras
      ? `<text x="${x}" y="${y}" class="odo-cara-letra${porCara[c] === 'realizado' ? ' clara' : ''}">${etiquetaCara(n, c)}</text>` : '';
    return `<svg viewBox="-1 -1 62 62" width="${tam}" height="${tam}" class="shrink-0" aria-hidden="true">
      <polygon class="${cls(arriba)}" points="0,0 60,0 43,17 17,17"/>
      <polygon class="${cls(der)}" points="60,0 60,60 43,43 43,17"/>
      <polygon class="${cls(abajo)}" points="0,60 60,60 43,43 17,43"/>
      <polygon class="${cls(izq)}" points="0,0 0,60 17,43 17,17"/>
      <rect class="${cls('O')}" x="17" y="17" width="26" height="26"/>
      ${letra(arriba, 30, 12)}${letra(der, 51.5, 33.5)}${letra(abajo, 30, 55)}${letra(izq, 8.5, 33.5)}${letra('O', 30, 33.5)}
    </svg>`;
  }

  // ── Geometría ────────────────────────────────────────────────────────────
  // Dientes a distancia uniforme sobre la longitud de arco de la semielipse
  // (no por ángulo igual: en los extremos el ángulo apelmaza los molares).
  function arco(fila, rx, ry, cy, arriba, escala) {
    const A0 = Math.PI * 0.04, A1 = Math.PI * 0.96, PASOS = 400;
    const pts = [], acum = [0];
    for (let k = 0; k <= PASOS; k++) {
      const ang = A0 + (A1 - A0) * (k / PASOS);
      pts.push([CX - Math.cos(ang) * rx, Math.sin(ang) * ry]);
      if (k) acum.push(acum[k - 1] + Math.hypot(pts[k][0] - pts[k - 1][0], pts[k][1] - pts[k - 1][1]));
    }
    const total = acum[PASOS];
    return fila.map((n, i) => {
      const objetivo = total * (i + 0.5) / fila.length;
      let k = 1;
      while (k < PASOS && acum[k] < objetivo) k++;
      const f = (objetivo - acum[k - 1]) / ((acum[k] - acum[k - 1]) || 1);
      const x = pts[k - 1][0] + (pts[k][0] - pts[k - 1][0]) * f;
      const sy = pts[k - 1][1] + (pts[k][1] - pts[k - 1][1]) * f;
      return { n, x, y: arriba ? cy - sy : cy + sy, arriba, escala };
    });
  }

  function layout(den) {
    if (den === 'temporal') {
      return [...arco(TEMP_SUP, 265, 115, CY - 30, true, 2), ...arco(TEMP_INF, 265, 115, CY + 30, false, 2)];
    }
    const perm = [...arco(PERM_SUP, 325, 135, CY - 22, true, 1.6), ...arco(PERM_INF, 325, 135, CY + 22, false, 1.6)];
    if (den === 'mixta') {
      return [...perm, ...arco(TEMP_SUP, 180, 62, CY - 17, true, 1.35), ...arco(TEMP_INF, 180, 62, CY + 17, false, 1.35)];
    }
    return perm;
  }

  // ── Pintado ──────────────────────────────────────────────────────────────
  function defs(svg) {
    const id = svg.id || 'odo';
    const d = el('defs');
    const grad = el('linearGradient', { id: `${id}-esmalte`, x1: 0, y1: 0, x2: 0, y2: 1 });
    grad.appendChild(el('stop', { offset: '0', class: 'odo-esmalte-a' }));
    grad.appendChild(el('stop', { offset: '1', class: 'odo-esmalte-b' }));
    d.appendChild(grad);
    // Rayado de "en espera": se distingue de "aprobado" también sin color.
    const rayas = el('pattern', {
      id: 'odo-rayas', width: 4, height: 4, patternUnits: 'userSpaceOnUse', patternTransform: 'rotate(45)',
    });
    rayas.appendChild(el('rect', { width: 4, height: 4, class: 'odo-rayas-fondo' }));
    rayas.appendChild(el('rect', { width: 1.6, height: 4, class: 'odo-rayas-linea' }));
    d.appendChild(rayas);
    svg.appendChild(d);
    return d;
  }

  function guias(svg, den) {
    const g = el('g', { class: 'odo-guias', 'aria-hidden': 'true' });
    g.appendChild(el('line', { x1: CX, y1: 22, x2: CX, y2: ALTO - 22, class: 'odo-guia' }));
    g.appendChild(el('line', { x1: 78, y1: CY, x2: ANCHO - 78, y2: CY, class: 'odo-guia' }));
    g.appendChild(el('text', { x: CX, y: CY - 32, class: 'odo-rotulo' }, 'SUPERIOR'));
    g.appendChild(el('text', { x: CX, y: CY + 39, class: 'odo-rotulo' }, 'INFERIOR'));
    g.appendChild(el('text', { x: 6, y: CY + 3.5, class: 'odo-rotulo izq' }, 'DERECHA'));
    g.appendChild(el('text', { x: ANCHO - 6, y: CY + 3.5, class: 'odo-rotulo der' }, 'IZQUIERDA'));
    const q = den === 'temporal' ? [5, 6, 8, 7] : [1, 2, 4, 3];
    [[-11, -6], [11, -6], [-11, 13], [11, 13]].forEach(([dx, dy], i) =>
      g.appendChild(el('text', { x: CX + dx, y: CY + dy, class: 'odo-cuadrante' }, q[i])));
    svg.appendChild(g);
  }

  // Zonas de cara en coordenadas de la silueta; se recortan con ella.
  function zonasCaras(n) {
    const [X, Y0, Y1] = CAJA[tipo(n)];
    const ix = X * 0.42, alto = Y1 - Y0;
    const iy0 = Y0 + alto * 0.32, iy1 = Y1 - alto * 0.32;
    const B = 3;  // margen: el recorte lo ajusta a la silueta
    const izq = `${-X - B},${Y0 - B} ${-ix},${iy0} ${-ix},${iy1} ${-X - B},${Y1 + B}`;
    const der = `${X + B},${Y0 - B} ${ix},${iy0} ${ix},${iy1} ${X + B},${Y1 + B}`;
    return {
      V: `${-X - B},${Y0 - B} ${X + B},${Y0 - B} ${ix},${iy0} ${-ix},${iy0}`,
      L: `${-X - B},${Y1 + B} ${X + B},${Y1 + B} ${ix},${iy1} ${-ix},${iy1}`,
      M: derecho(n) ? der : izq,
      D: derecho(n) ? izq : der,
      O: `${-ix},${iy0} ${ix},${iy0} ${ix},${iy1} ${-ix},${iy1}`,
    };
  }

  function etiquetaAria(d) {
    const vigentes = (d.tratamientos || []).filter(t => PRIORIDAD[t.estado]).length;
    const trat = vigentes ? `, ${vigentes} tratamiento${vigentes === 1 ? '' : 's'}` : '';
    return `Diente ${d.numero}, ${nombreDiente(d.numero).toLowerCase()}, ${ESTADO_TEXTO[d.estado] || d.estado}${trat}`;
  }

  function render(svg, dientes, opts = {}) {
    const elegidos = new Set(opts.seleccionados || []);
    const porNumero = new Map((dientes || []).map(d => [d.numero, d]));
    const den = opts.denticion || 'permanente';
    const id = svg.id || 'odo';
    // El repintado reemplaza los nodos: se devuelve el foco al mismo diente.
    const activo = document.activeElement;
    const conFoco = activo && svg.contains(activo) ? activo.getAttribute('data-n') : null;

    svg.setAttribute('viewBox', `0 0 ${ANCHO} ${ALTO}`);
    svg.replaceChildren();
    const d0 = defs(svg);
    if (opts.guias) guias(svg, den);

    layout(den).forEach(({ n, x, y, arriba, escala }) => {
      const d = porNumero.get(n);
      if (!d) return;
      const ausente = AUSENTES.includes(d.estado);
      const tenue = Boolean(opts.atenuar && opts.atenuar(d));
      const clases = ['odo-g'];
      if (ausente) clases.push('aus');
      if (d.estado === 'no_erupcionado') clases.push('fantasma');
      if (tenue) clases.push('atenuado');
      if (opts.filtro && !opts.filtro(d)) clases.push('fuera');
      if (elegidos.has(n)) clases.push('elegido');
      if (opts.clases) clases.push(...[].concat(opts.clases(d) || []));

      const g = el('g', { class: clases.join(' '), transform: `translate(${x},${y})`, 'data-n': n });
      if (opts.onClick && !tenue) {
        g.setAttribute('tabindex', '0');
        g.setAttribute('role', 'button');
        g.setAttribute('aria-label', etiquetaAria(d));
        if (elegidos.has(n) || clases.includes('sel')) g.setAttribute('aria-pressed', 'true');
      }
      g.appendChild(el('rect', {
        class: 'odo-anillo', x: -12.5 * escala, y: -17 * escala, width: 25 * escala, height: 34 * escala,
        rx: 7 * escala * 0.6,
      }));

      const t = el('g', { class: 'odo-tooth' });
      const s = el('g', { transform: `scale(${escala},${arriba ? escala : -escala})` });
      const silueta = SILUETA[tipo(n)];
      const pintado = ESTADOS_PINTADOS.includes(d.estado_pintado) ? d.estado_pintado : null;
      const corona = el('path', {
        d: silueta,
        class: `odo-crown${pintado ? ` ${opts.caras ? 'borde-' : ''}${pintado}` : ''}`,
      });
      if (!pintado || opts.caras) corona.style.fill = `url(#${id}-esmalte)`;
      s.appendChild(corona);

      if (opts.caras && !ausente && d.estado !== 'no_erupcionado') {
        const porCara = estadosPorCara(d);
        const caras = CARAS.filter(c => porCara[c]);
        if (caras.length) {
          const clip = el('clipPath', { id: `${id}-clip-${n}` });
          clip.appendChild(el('path', { d: silueta }));
          d0.appendChild(clip);
          const zonas = zonasCaras(n);
          const gc = el('g', { 'clip-path': `url(#${id}-clip-${n})` });
          caras.forEach(c => gc.appendChild(el('polygon', { points: zonas[c], class: `odo-fcara ${porCara[c]}` })));
          s.appendChild(gc);
          // El contorno va encima para que las caras no lo tapen.
          s.appendChild(el('path', { d: silueta, class: `odo-contorno borde-${pintado}` }));
        }
      }
      if (ausente) {
        s.appendChild(el('line', { x1: -8, y1: -9, x2: 8, y2: 9, class: 'odo-x' }));
        s.appendChild(el('line', { x1: 8, y1: -9, x2: -8, y2: 9, class: 'odo-x' }));
      }
      t.appendChild(s);
      g.appendChild(t);
      g.appendChild(el('text', {
        x: 0, y: arriba ? -14 * escala - 5 : 14 * escala + 13, class: 'odo-num',
      }, n));

      if (opts.onClick) {
        g.addEventListener('click', () => opts.onClick(n));
        g.addEventListener('keydown', (ev) => {
          if (ev.key !== 'Enter' && ev.key !== ' ') return;
          ev.preventDefault();
          opts.onClick(n);
        });
      }
      if (opts.onHover) {
        g.addEventListener('pointerenter', () => opts.onHover(d, g));
        g.addEventListener('pointerleave', () => opts.onHover(null));
        g.addEventListener('focus', () => opts.onHover(d, g));
        g.addEventListener('blur', () => opts.onHover(null));
      }
      svg.appendChild(g);
    });

    if (conFoco) {
      const g = svg.querySelector(`g[data-n="${conFoco}"]`);
      if (g && g.hasAttribute('tabindex')) g.focus({ preventScroll: true });
    }
  }

  return {
    render, etiquetaCara, estadosPorCara, rosetaSVG, nombreDiente,
    CARAS, AUSENTES, ESTADO_TEXTO,
  };
})();
