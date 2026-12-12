/* Utilidades compartidas de las páginas del CRM. */

/** Escapa texto para interpolar en innerHTML (previene XSS). */
function esc(s) {
  return String(s == null ? '' : s)
    .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;').replaceAll("'", '&#39;');
}

/** "A, B" o "AB" -> ["A", "B"]: letras A–Z en mayúscula, sin repetir. */
function letrasDeTexto(texto) {
  const letras = String(texto || '').toUpperCase().replace(/[^A-Z]/g, '').split('');
  return [...new Set(letras)];
}

/** Guarda el formato de numeración de expedientes (solo admin).
 *  Lanza Error con el mensaje a mostrar; el servidor valida el resto de las reglas. */
async function guardarConfigExpediente(formato, textoLetras) {
  if (!formato) throw new Error('Elige cómo numeran sus expedientes');
  const letras = formato === 'letra' ? letrasDeTexto(textoLetras) : [];
  if (formato === 'letra' && !letras.length) throw new Error('Escribe al menos una letra (A–Z)');
  return API.put('/crm/expediente/config', { formato, letras });
}

/** Etiquetas de los catálogos del CRM (mismas claves que app/crm/models.py). */
const CRM_ETIQUETAS = {
  canal: { llamada: 'Llamada', whatsapp: 'WhatsApp', email: 'Email', sms: 'SMS' },
  horario: { manana: 'Mañana', tarde: 'Tarde', noche: 'Noche' },
  prioridad: { alta: 'Alta', media: 'Media', baja: 'Baja' },
  genero: { femenino: 'Femenino', masculino: 'Masculino', otro: 'Otro' },
  motivoBaja: {
    precio: 'Precio', otra_clinica: 'Se fue a otra clínica', insatisfecho: 'Insatisfecho',
    se_mudo: 'Se mudó', sin_respuesta: 'Dejó de responder',
    termino_tratamiento: 'Terminó su tratamiento', otro: 'Otro', sin_motivo: 'Sin motivo registrado',
  },
  tipoSeguimiento: { llamada: 'Llamada', whatsapp: 'WhatsApp', email: 'Email', sms: 'SMS', otro: 'Otro' },
  motivoSeguimiento: {
    recall: 'Recall (revisión periódica)', reactivacion: 'Reactivación', post_tratamiento: 'Post-tratamiento',
    cotizacion: 'Cotización pendiente', primera_cita: 'Agendar primera cita', cumpleanos: 'Cumpleaños', otro: 'Otro',
  },
  resultado: {
    agendo: 'Agendó cita', no_contesto: 'No contestó', reagendar: 'Pidió que le llamen después',
    no_interesado: 'No le interesa', numero_equivocado: 'Número equivocado', otro: 'Otro',
  },
};

/** <option>s de un mapa {valor: etiqueta}; `vacio` agrega la opción "" al inicio. */
function opcionesCrm(mapa, actual, vacio) {
  const ops = vacio != null ? [['', vacio]] : [];
  Object.entries(mapa).forEach(([v, t]) => { if (v !== 'sin_motivo') ops.push([v, t]); });
  return ops.map(([v, t]) =>
    `<option value="${esc(v)}" ${String(actual ?? '') === v ? 'selected' : ''}>${esc(t)}</option>`
  ).join('');
}

/** Estrategias de marketing del tenant (Ajustes → Estrategias), una carga por página. */
let _estrategiasCrm = null;
async function estrategiasCrm(recargar = false) {
  if (_estrategiasCrm && !recargar) return _estrategiasCrm;
  try { _estrategiasCrm = (await API.get('/ajustes/estrategias')) || []; }
  catch { _estrategiasCrm = []; }
  return _estrategiasCrm;
}
