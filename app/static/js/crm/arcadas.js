// Dibujo de las arcadas dentales en SVG. Lo comparten la página del
// odontograma (odontograma.js) y el selector de piezas del formulario de
// cotización (cotizacion_form.js). Los estilos viven en
// templates/crm/_arcadas_estilos.html y los colores en los tokens --odo-* de
// base.html.
//
//   Arcadas.render(svgEl, dientes, {
//     denticion,      // 'permanente' | 'mixta' | 'temporal' (default permanente)
//     onClick(n),     // clic en el diente n
//     seleccionados,  // Set|Array de números: se marcan como elegidos
//     atenuar(d),     // true → el diente se ve tenue y no recibe clics
//     clases(d),      // clases extra del grupo (p. ej. 'sel', 'emerge')
//   })
//
// `dientes` es la lista de GET /crm/pacientes/<id>/odontograma: cada uno con
// numero, estado y estado_pintado (realizado > aprobado > espera, o null).
window.Arcadas = (() => {
  const NS = 'http://www.w3.org/2000/svg';
  const CX = 340;
  const CARAS = ['O', 'M', 'D', 'V', 'L'];
  const AUSENTES = ['ausente', 'extraido', 'exfoliado'];
  const ESTADOS_PINTADOS = ['espera', 'aprobado', 'realizado'];

  const PERM_SUP = [18, 17, 16, 15, 14, 13, 12, 11, 21, 22, 23, 24, 25, 26, 27, 28];
  const PERM_INF = [48, 47, 46, 45, 44, 43, 42, 41, 31, 32, 33, 34, 35, 36, 37, 38];
  const TEMP_SUP = [55, 54, 53, 52, 51, 61, 62, 63, 64, 65];
  const TEMP_INF = [85, 84, 83, 82, 81, 71, 72, 73, 74, 75];

  const el = (tag, attrs = {}) => {
    const e = document.createElementNS(NS, tag);
    Object.entries(attrs).forEach(([k, v]) => e.setAttribute(k, v));
    return e;
  };

  // ── Geometría ────────────────────────────────────────────────────────────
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
  // Anteriores: la cara oclusal se rotula incisal. Superiores: lingual = palatino.
  const anterior = (n) => ['incisivo', 'canino'].includes(tipo(n));
  const superior = (n) => [1, 2, 5, 6].includes(Math.floor(n / 10));
  const etiquetaCara = (n, c) =>
    c === 'O' && anterior(n) ? 'I' : c === 'L' && superior(n) ? 'P' : c;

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
      return [...arco(TEMP_SUP, 250, 90, 140, true, 1.8), ...arco(TEMP_INF, 250, 90, 190, false, 1.8)];
    }
    const perm = [...arco(PERM_SUP, 310, 110, 150, true, 1.55), ...arco(PERM_INF, 310, 110, 190, false, 1.55)];
    if (den === 'mixta') {
      return [...perm, ...arco(TEMP_SUP, 170, 55, 155, true, 1.3), ...arco(TEMP_INF, 170, 55, 185, false, 1.3)];
    }
    return perm;
  }

  // ── Pintado ──────────────────────────────────────────────────────────────
  function claseCorona(d) {
    return ESTADOS_PINTADOS.includes(d.estado_pintado)
      ? `odo-crown ${d.estado_pintado}` : 'odo-crown';
  }

  function render(svg, dientes, opts = {}) {
    const elegidos = new Set(opts.seleccionados || []);
    const porNumero = new Map((dientes || []).map(d => [d.numero, d]));
    svg.replaceChildren();
    layout(opts.denticion || 'permanente').forEach(({ n, x, y, arriba, escala }) => {
      const d = porNumero.get(n);
      if (!d) return;
      const clases = ['odo-g'];
      if (AUSENTES.includes(d.estado)) clases.push('aus');
      if (d.estado === 'no_erupcionado') clases.push('fantasma');
      if (opts.atenuar && opts.atenuar(d)) clases.push('atenuado');
      if (elegidos.has(n)) clases.push('elegido');
      if (opts.clases) clases.push(...[].concat(opts.clases(d) || []));

      const g = el('g', { class: clases.join(' '), transform: `translate(${x},${y})`, 'data-n': n });
      const t = el('g', { class: 'odo-tooth' });
      const s = el('g', { transform: `scale(${escala},${arriba ? escala : -escala})` });
      s.appendChild(el('path', { d: SILUETA[tipo(n)], class: claseCorona(d) }));
      if (AUSENTES.includes(d.estado)) {
        s.appendChild(el('line', { x1: -9, y1: -9, x2: 9, y2: 9, class: 'odo-x' }));
        s.appendChild(el('line', { x1: 9, y1: -9, x2: -9, y2: 9, class: 'odo-x' }));
      }
      t.appendChild(s);
      g.appendChild(t);
      const num = el('text', { x: 0, y: arriba ? -14 * escala - 4 : 14 * escala + 12, class: 'odo-num' });
      num.textContent = n;
      g.appendChild(num);
      if (opts.onClick) g.addEventListener('click', () => opts.onClick(n));
      svg.appendChild(g);
    });
  }

  return { render, etiquetaCara, CARAS, AUSENTES };
})();
