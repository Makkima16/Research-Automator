'use client';

import { useApp } from '@/context/AppContext';
import type { Idioma } from '@/lib/tipos';
import { EntradaTerminos } from '../ui/EntradaTerminos';
import { Aclaracion } from './Aclaracion';
import { PromptBloqueado } from './PromptBloqueado';
import css from './VistaPrompt.module.css';

const IDIOMAS: { valor: Idioma; etiqueta: string }[] = [
  { valor: 'en', etiqueta: 'Inglés' }, { valor: 'ambos', etiqueta: 'Ambos' }, { valor: 'es', etiqueta: 'Español' },
];
const MAX_CADENAS = 12;
const MAX_OBLIGATORIOS = 5;   // mismo tope que generar_cadenas.MAX_OBLIGATORIOS
const K_MIN = 2;              // mismos valores que config.K_MIN y config.K_MAX (cadenas por niveles)
const K_MAX = 5;

// Cadenas que cubren todas las combinaciones de k términos obligatorios, de K_MIN a K_MAX
// (lo mismo que niveles.recomendadas en el servidor), sin pasar del tope de cadenas
function recomendadas(n: number) {
  let total = 0;
  for (let k = K_MIN; k <= Math.min(n, K_MAX); k++) {
    let c = 1;
    for (let i = 0; i < k; i++) c = (c * (n - i)) / (i + 1);
    total += c;
  }
  return Math.min(total, MAX_CADENAS);
}

export function VistaPrompt() {
  const { proyecto, campos, editarPrompt, guardarCampos, generar, ocupado, aclaracion } = useApp();

  if (aclaracion.acl.fase === 'preguntando') return <Aclaracion />;
  if (proyecto?.tema_refinado) return <PromptBloqueado />;

  const cambiarNum = (n: number) => {
    const num = Math.max(1, Math.min(MAX_CADENAS, n));
    editarPrompt({ num });
    guardarCampos({ num });
  };
  const nTerminos = campos.terminos_clave.length;
  const recomendado = nTerminos >= K_MIN ? recomendadas(nTerminos) : null;

  return (
    <section className={`${css.seccion} fade-in`}>
      <div className={css.circulo1} />
      <div className={css.circulo2} />
      <div className={css.contenido}>
        <div className="kicker">Paso 1 · Tema</div>
        <h2 className={css.titulo}>¿Qué quieres investigar?</h2>
        <p className={css.intro}>
          Descríbelo con tus palabras. Nemotron revisará si el tema es lo bastante concreto y, si hace falta,
          te hará hasta dos rondas de preguntas.
        </p>
        <textarea className={`input ${css.texto}`} aria-label="Tema a investigar" autoFocus value={campos.prompt}
          placeholder="Ej.: modelos de aprendizaje automático para predecir la deserción universitaria…"
          onChange={(e) => editarPrompt({ prompt: e.target.value })}
          onBlur={(e) => guardarCampos({ prompt: e.target.value })} />

        <div className={css.obligatorios}>
          <label className={css.rotulo}>Términos obligatorios <small>(opcional)</small></label>
          <EntradaTerminos valores={campos.terminos_clave} maximo={MAX_OBLIGATORIOS}
            etiqueta="Términos obligatorios" placeholder="Ej.: mujeres · Enter para añadir"
            cambiar={(terminos_clave) => { editarPrompt({ terminos_clave }); guardarCampos({ terminos_clave }); }} />
          <p className={css.ayuda}>
            Cada término se busca traducido y con sinónimos, y los papers que lo mencionan suben en el ranking. Con
            uno solo, aparece en todas las cadenas. Con dos o más, las cadenas combinan los términos por niveles: primero
            todos a la vez y, si eso trae menos de 20 papers, de a menos (como mínimo de a dos). Para dar variantes de
            un mismo término, sepáralas con coma en el mismo chip (p. ej. «mujeres, estudiantes mujeres»).
          </p>
        </div>

        <div className={css.controles}>
          <div className="field">
            <label>Nº de cadenas</label>
            <div className={css.contador}>
              <button className="btn btn-icon" aria-label="Menos cadenas" onClick={() => cambiarNum(campos.num - 1)}>−</button>
              <span>{campos.num}</span>
              <button className="btn btn-icon" aria-label="Más cadenas" onClick={() => cambiarNum(campos.num + 1)}>+</button>
            </div>
            {recomendado != null && (
              recomendado === campos.num
                ? <small className={css.recomendado}>Recomendado para {nTerminos} términos</small>
                : <button className={`btn btn-ghost ${css.recomendado}`} onClick={() => cambiarNum(recomendado)}
                    title="Cubre todas las combinaciones de los términos obligatorios">
                    Recomendado: {recomendado} · usar
                  </button>
            )}
          </div>
          <div className="field">
            <label>Idioma de las cadenas</label>
            <div className={`seg ${css.segmento}`}>
              {IDIOMAS.map(({ valor, etiqueta }) => (
                <label className="seg-opt" key={valor}>
                  <input type="radio" name="idioma" checked={campos.idioma === valor}
                    onChange={() => { editarPrompt({ idioma: valor }); guardarCampos({ idioma: valor }); }} />
                  {etiqueta}
                </label>
              ))}
            </div>
          </div>
          <div className={css.espacio} />
          <button className={`btn btn-primary ${css.generar}`} onClick={generar} disabled={ocupado}>
            {ocupado ? 'Evaluando el tema…' : 'Generar cadenas →'}
          </button>
        </div>

        <p className={css.nota}>
          Puedes escribir el tema en español: las cadenas se traducen. Casi toda la literatura indexada está en inglés;
          «Ambos» añade los términos en español y «Español» solo encuentra una fracción pequeña de los papers.
        </p>
      </div>
    </section>
  );
}
