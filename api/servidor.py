"""
Frontend web del proyecto (el "Buscador"). Corre con:

    python servidor.py            # API en http://127.0.0.1:8000  (desde api/)
    python servidor.py 8080       # otro puerto

Es un servidor local (solo escucha en 127.0.0.1) hecho con la librería
estándar. Es solo la API (rutas /api/*, JSON y el CSV de exportación): la
interfaz vive aparte en ../frontend/ (Next.js), que reenvía /api/* a este
servidor. La API combina dos módulos independientes del proyecto:
- ../busqueda: generación de cadenas, búsqueda de papers y ranking
  (fetch_papers, fetch_semantic_scholar, fetch_scopus, fetch_scihub,
  rank_and_filter, generar_cadenas, config).
- ../procesamiento: "Procesar PDFs" (texto completo + extracción con el LLM).

Todo se guarda en la base PostgreSQL compartida (variables NEON_* en ../.env;
esquema en busqueda/database.py): cada "proyecto" es una fila de `proyectos`
(ver almacen.py, en esta misma carpeta) y sus papers viven en la relación `papers_proyectos`;
"Procesar PDFs" escribe las tablas `estructuras` y `fichas` de los mismos
papers. La base NO es exclusiva de la interfaz: busqueda/main.py también
guarda sus papers en `papers` (sin proyecto asociado).
"""

import csv
import io
import json
import os
import re
import sys
import threading
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import psycopg

# El frontend no tiene lógica propia de búsqueda ni de procesamiento: reutiliza
# los módulos de ../busqueda y ../procesamiento.
_RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(os.path.join(_RAIZ, "busqueda"))
sys.path.append(os.path.join(_RAIZ, "procesamiento"))

import almacen
import config
import config_proc
import database_proc
import extract_ficha
import fetch_papers
import fetch_scihub
import fetch_scopus
import fetch_semantic_scholar
import completar_abstracts
import generar_cadenas
import niveles
import rank_and_filter

NOMBRE_SIN_TITULO = "Proyecto sin título"
MAX_CADENAS_BUSQUEDA = 20
MAX_RESULTADOS_POR_CADENA = 500

# Estado de "Procesar PDFs" de un proyecto:
#   activo          corriendo ahora
#   token           identifica la corrida vigente (una cancelada/vieja se descarta)
#   estado          None (nunca se procesó) | ok | error (resultados parciales)
#   error           motivo legible si estado == error
#   alcance         sel (solo se procesa la selección; "todos" queda en corridas antiguas)
#   hechos / total  papers resueltos / pedidos;  actual: qué se está haciendo
#   conteos         {estado de extracción: nº de papers} al terminar
#   inicio / fin    fecha y hora ISO
#   mensajes        log corto para la interfaz
#   tope            tope que se pidió en la última corrida (solo informativo)
#   tope_max        techo de papers por corrida (MAX_PAPERS_PROCESAR_WEB); la página lo usa
#                   como máximo y valor por defecto del campo editable
PROCESAMIENTO_VACIO = {"activo": False, "token": None, "estado": None, "error": None, "alcance": None,
                       "hechos": 0, "total": 0, "actual": None, "conteos": {}, "inicio": None, "fin": None,
                       "mensajes": [], "tope": config_proc.MAX_PAPERS_PROCESAR_WEB,
                       "tope_max": config_proc.MAX_PAPERS_PROCESAR_WEB}
MAX_MENSAJES_PROCESAMIENTO = 50
COLUMNAS_CSV = ["openalex_id", "doi", "title", "year", "cited_by_count", "is_oa", "oa_url", "source",
                "abstract", "matched_query", "motor_busqueda", "motor_pdf", "pdf_url", "pagina_origen", "score", "seleccionado"]

_CANDADO = threading.RLock()
_PROYECTOS = {}


class ErrorAPI(Exception):
    def __init__(self, estado, mensaje):
        super().__init__(mensaje)
        self.estado = estado
        self.mensaje = mensaje


# ---------- proyectos en la base ----------

def _guardar(proyecto, con_papers=False):
    almacen.guardar(proyecto, con_papers)


def cargar_proyectos():
    for archivo in almacen.listar():
        try:
            proyecto = almacen.cargar(archivo)
        except (ValueError, psycopg.Error) as exc:
            print(f"  [aviso] no se pudo leer {archivo}: {exc}")
            continue
        if proyecto is None:
            continue
        if proyecto.get("stage") == "loading":
            # El servidor se cerró a mitad de una búsqueda: se vuelve a las cadenas
            proyecto["stage"] = "queries"
            proyecto["aviso"] = "La búsqueda anterior se interrumpió; vuelve a iniciarla."
            _guardar(proyecto)
        # Campos que no tenían los proyectos guardados por versiones anteriores
        proyecto.setdefault("min_year", config.MIN_PUBLICATION_YEAR)
        proyecto.setdefault("max_resultados", config.MAX_RESULTS_PER_QUERY)
        proyecto.setdefault("terminos_clave", [])
        proyecto.setdefault("obligatorios", [])
        proyecto.setdefault("filtrar_importantes", False)
        proyecto.setdefault("niveles_ejecutados", [])
        proyecto.setdefault("cadenas_usadas", len(proyecto["queries"]) if proyecto.get("papers") else 0)
        proyecto["procesamiento"] = _normalizar_procesamiento(proyecto.get("procesamiento"))
        if proyecto["procesamiento"]["activo"]:
            # El servidor se cerró a mitad de un procesamiento: lo ya guardado
            # en la base no se pierde, solo se corta la corrida
            proyecto["procesamiento"].update(
                activo=False, token=None, estado="error", actual=None,
                error="El procesamiento anterior se interrumpió al cerrarse el servidor; vuelve a iniciarlo.")
            _guardar(proyecto)
        _PROYECTOS[proyecto["id"]] = proyecto


def _resumen(proyecto):
    return {k: v for k, v in proyecto.items() if k != "papers"}


def _obtener(pid):
    proyecto = _PROYECTOS.get(pid)
    if proyecto is None:
        raise ErrorAPI(404, "Ese proyecto no existe.")
    return proyecto


def crear_proyecto():
    proyecto = {
        "id": uuid.uuid4().hex[:12],
        "name": NOMBRE_SIN_TITULO,
        "stage": "empty",
        "creado": len(_PROYECTOS),
        "prompt": "",
        "num": 5,
        "idioma": "en",  # de las cadenas, no del tema: casi toda la literatura indexada está en inglés
        "queries": [],
        "terminos_clave": [],   # términos obligatorios que escribió el usuario
        "obligatorios": [],     # esos términos con sus alternativas (los arma generar_cadenas)
        "filtrar_importantes": False,  # cadenas por niveles: exigir también un término importante
        "niveles_ejecutados": [],      # niveles k que corrió la última búsqueda (ver niveles.py)
        "min_year": config.MIN_PUBLICATION_YEAR,       # None = sin límite inferior
        "max_resultados": config.MAX_RESULTS_PER_QUERY,  # por cadena y por plataforma
        "busqueda": None,       # identificador de la búsqueda en curso (ver _buscar)
        "cadenas_usadas": 0,    # cuántas cadenas produjeron los papers guardados
        "aviso": None,
        "progreso": [],
        "fuentes": 0,
        "seleccion": [],
        "papers": [],
        "procesamiento": dict(PROCESAMIENTO_VACIO),
    }
    with _CANDADO:
        proyecto["creado"] = max((p["creado"] for p in _PROYECTOS.values()), default=-1) + 1
        proyecto["archivo"] = almacen.nombre_archivo(proyecto["name"])
        _PROYECTOS[proyecto["id"]] = proyecto
        _guardar(proyecto)
    return proyecto


def _cadenas_validas(valor):
    if not isinstance(valor, list) or not all(isinstance(c, str) for c in valor):
        raise ErrorAPI(400, "Las cadenas deben ser una lista de textos.")
    return valor[:MAX_CADENAS_BUSQUEDA]


def _parametros_busqueda(proyecto, datos):
    """Año mínimo y resultados por cadena, tal como llegan de la página."""
    if "min_year" in datos:
        try:
            proyecto["min_year"] = max(1900, min(int(datos["min_year"]), 2100))
        except (TypeError, ValueError):
            proyecto["min_year"] = None  # campo vacío: sin límite inferior
    if "max_resultados" in datos:
        try:
            proyecto["max_resultados"] = max(1, min(int(datos["max_resultados"]), MAX_RESULTADOS_POR_CADENA))
        except (TypeError, ValueError):
            pass
    if isinstance(datos.get("filtrar_importantes"), bool):
        proyecto["filtrar_importantes"] = datos["filtrar_importantes"]


def actualizar_proyecto(pid, datos):
    with _CANDADO:
        proyecto = _obtener(pid)
        if "name" in datos:
            nombre = " ".join(str(datos["name"]).split())[:80]
            if not nombre:
                raise ErrorAPI(400, "El título no puede quedar vacío.")
            # Un título puesto a mano ya no se reemplaza al generar cadenas
            proyecto.update(name=nombre, nombre_manual=True)
            almacen.renombrar(proyecto)  # el .db se llama como el proyecto
            if set(datos) == {"name"}:  # renombrar sí se permite durante una búsqueda
                _guardar(proyecto)
                return dict(proyecto)
        if proyecto["stage"] == "loading":
            raise ErrorAPI(409, "Hay una búsqueda en curso en este proyecto.")
        if "prompt" in datos:
            proyecto["prompt"] = str(datos["prompt"])[:4000]
        if "num" in datos:
            try:
                proyecto["num"] = max(1, min(int(datos["num"]), generar_cadenas.MAX_CADENAS))
            except (TypeError, ValueError):
                pass
        if datos.get("idioma") in generar_cadenas.IDIOMAS:
            proyecto["idioma"] = datos["idioma"]
        if "terminos_clave" in datos and isinstance(datos["terminos_clave"], list):
            proyecto["terminos_clave"] = generar_cadenas.limpiar_terminos_clave(datos["terminos_clave"])
        if "queries" in datos:
            proyecto["queries"] = _cadenas_validas(datos["queries"])
        if "seleccion" in datos and isinstance(datos["seleccion"], list):
            proyecto["seleccion"] = [str(s) for s in datos["seleccion"]]
            almacen.guardar_seleccion(proyecto)
        _parametros_busqueda(proyecto, datos)
        if datos.get("stage") in ("empty", "queries"):
            proyecto["stage"] = datos["stage"]
            proyecto["aviso"] = None
        if datos.get("stage") == "results":  # volver a los resultados de la última búsqueda
            if not proyecto["papers"]:
                raise ErrorAPI(400, "Este proyecto todavía no tiene resultados.")
            proyecto["stage"] = "results"
            proyecto["aviso"] = None
        if datos.get("rehacer_prompt"):  # descarta la intención y las preguntas para volver a empezar
            proyecto.update(stage="empty", tema_refinado="", queries=[], aviso=None,
                            intencion_busqueda="", intencion_cadenas={}, aclaraciones=[],
                            papers=[], seleccion=[], progreso=[], fuentes=0, cadenas_usadas=0,
                            procesamiento=dict(PROCESAMIENTO_VACIO))
        if datos.get("reiniciar"):
            proyecto.update(stage="empty", prompt="", tema_refinado="", aclaraciones=[], queries=[], papers=[], seleccion=[],
                            progreso=[], fuentes=0, cadenas_usadas=0, aviso=None,
                            procesamiento=dict(PROCESAMIENTO_VACIO))
        _guardar(proyecto, con_papers=bool(datos.get("reiniciar") or datos.get("rehacer_prompt")))
        return dict(proyecto)


def borrar_proyecto(pid):
    """Borra el proyecto y su base. Si tiene una búsqueda en curso, el hilo
    termina sus solicitudes y descarta el resultado (ver _marcar y _terminar)."""
    with _CANDADO:
        almacen.borrar(_obtener(pid))
        del _PROYECTOS[pid]


def aclarar(pid, datos):
    """Primer paso del prompt: el LLM decide si el tema es lo bastante concreto
    y, si no, devuelve preguntas. `datos` = {prompt, historial: [{pregunta, respuesta, ronda}]}."""
    _obtener(pid)
    tema = str(datos.get("prompt") or "").strip()
    if not tema:
        raise ErrorAPI(400, "Escribe primero el tema que quieres investigar.")
    historial = datos.get("historial") or []
    if not isinstance(historial, list) or not all(isinstance(h, dict) for h in historial):
        raise ErrorAPI(400, "El historial de aclaraciones no tiene la forma esperada.")
    return generar_cadenas.aclarar(tema, historial)  # lento: fuera del candado


def _consolidar_intencion(tema, historial):
    historial = [h for h in (historial or []) if isinstance(h, dict)]
    if not historial:
        return tema
    partes = [f"Tema original: {tema}"]
    for h in historial:
        p = str(h.get("pregunta") or "").strip()
        r = str(h.get("respuesta") or "").strip()
        if not p:
            continue
        if r:
            partes.append(f"Pregunta: {p} Respuesta: {r}")
        else:
            partes.append(f"Pregunta: {p}")
    return " | ".join(partes)[:4000]


def _aclaraciones_validas(valor):
    """Preguntas mostradas al usuario con su respuesta (puede ir vacía), para volver a verlas."""
    if not isinstance(valor, list):
        return []
    return [{"pregunta": str(a.get("pregunta") or "").strip()[:500],
             "respuesta": str(a.get("respuesta") or "").strip()[:1000]}
            for a in valor[:40] if isinstance(a, dict) and str(a.get("pregunta") or "").strip()]


def generar(pid, datos):
    tema = str(datos.get("prompt") or "").strip()
    if not tema:
        raise ErrorAPI(400, "Escribe primero el tema que quieres investigar.")
    actualizar_proyecto(pid, {k: datos[k] for k in ("prompt", "num", "idioma", "terminos_clave") if k in datos})
    # Tras la ronda de aclaración, el tema refinado (con las respuestas del usuario)
    # reemplaza al prompt original para generar las cadenas y para juzgar la relevancia
    refinado = str(datos.get("tema_refinado") or "").strip()[:4000] or tema
    historial = datos.get("historial") or []
    intencion = str(datos.get("intencion") or datos.get("intencion_busqueda") or "").strip()[:4000] or _consolidar_intencion(tema, historial)
    with _CANDADO:
        proyecto = _obtener(pid)
        num, idioma, terminos = proyecto["num"], proyecto["idioma"], proyecto.get("terminos_clave") or []
    res = generar_cadenas.generar(refinado, num, idioma, terminos)
    if isinstance(res, tuple) and len(res) == 3:
        cadenas, aviso, info_cadenas = res[0], res[1], res[2]
    elif isinstance(res, tuple) and len(res) == 2:
        cadenas, aviso = res[0], res[1]
        info_cadenas = {}
    else:
        cadenas, aviso, info_cadenas = res, None, {}
    # Añadir info consolidada si viene
    if isinstance(info_cadenas, dict) and not info_cadenas.get('intencion_consolidada') and intencion:
        info_cadenas['intencion_consolidada'] = intencion
    with _CANDADO:
        proyecto = _obtener(pid)
        proyecto.update(stage="queries", queries=cadenas, aviso=aviso, tema_refinado=refinado,
                        aclaraciones=_aclaraciones_validas(datos.get("aclaraciones")),
                        intencion_busqueda=intencion, intencion_cadenas=info_cadenas,
                        obligatorios=(info_cadenas or {}).get("obligatorios") or [])
        if not proyecto.get("nombre_manual"):
            proyecto["name"] = tema if len(tema) <= 36 else tema[:34] + "…"
            almacen.renombrar(proyecto)
        _guardar(proyecto)
        return dict(proyecto)


# ---------- búsqueda ----------

def _fuentes(obligatorios=(), rescates=True):
    """(nombre, activa, función(cadenas, año mínimo, límite)) de cada plataforma, según config.py.
    OpenAlex recibe los términos obligatorios para que su rescate por pares de
    grupos no los descarte; con cadenas por niveles los rescates se apagan
    (rescates=False: el rescate es bajar de nivel)."""
    return [
        ("OpenAlex", True, lambda qs, anio, lim: fetch_papers.fetch_all(
            qs, config.CONTACT_EMAIL, anio, lim, obligatorios=obligatorios, rescates=rescates)),
        ("Semantic Scholar", config.USAR_SEMANTIC_SCHOLAR, lambda qs, anio, lim: fetch_semantic_scholar.fetch_all(
            qs, config.SEMANTIC_SCHOLAR_API_KEY, anio, lim)),
        ("Scopus", config.USAR_SCOPUS and bool(config.SCOPUS_API_KEY),
         lambda qs, anio, lim: fetch_scopus.fetch_all(
             qs, config.SCOPUS_API_KEY, anio, lim)),
    ]


class Cancelada(Exception):
    """La búsqueda se canceló (o se borró el proyecto) mientras corría."""


def _vigente(pid, token):
    """True si `token` sigue siendo la búsqueda en curso del proyecto. Cancelar
    o borrar el proyecto la invalida: el hilo lo nota y deja de buscar."""
    proyecto = _PROYECTOS.get(pid)
    return proyecto is not None and proyecto.get("busqueda") == token


def _unir(vistos, filas, cadena):
    """Suma a `vistos` los resultados de una cadena, sin repetir papers (igual
    que fetch_all de cada plataforma cuando recibe varias cadenas)."""
    for fila in filas:
        clave = fila.get("doi") or fila.get("openalex_id")
        if not clave:
            continue
        if clave in vistos:
            if cadena not in vistos[clave]["matched_query"]:
                vistos[clave]["matched_query"] += f"; {cadena}"
        else:
            vistos[clave] = fila


def _palabras_clave(cadenas):
    return rank_and_filter.palabras_clave(cadenas)


# Orden en que se consultan las plataformas: al fusionar, los datos de un paper
# (incluido su enlace de acceso abierto) quedan de la primera que lo encontró
ORDEN_MOTORES = ["openalex", "semantic_scholar", "scopus"]


def _marcar_origen_pdf(papers):
    """Llena motor_pdf y pdf_url: de qué plataforma salió el enlace al texto
    del paper ("ninguno" si ninguna dio uno). busqueda/main.py lo hace al
    revisar el acceso al PDF; aquí no se revisa, solo se anota el origen."""
    for paper in papers:
        if paper.get("motor_pdf"):
            continue
        if not paper.get("oa_url"):
            paper["motor_pdf"], paper["pdf_url"] = "ninguno", None
            continue
        motores = (paper.get("motor_busqueda") or "").split("; ")
        paper["motor_pdf"] = next((m for m in ORDEN_MOTORES if m in motores), motores[0])
        paper["pdf_url"] = paper["oa_url"]


def _marcar(pid, token, indice, estado, texto=None):
    with _CANDADO:
        if not _vigente(pid, token):
            raise Cancelada()
        paso = _PROYECTOS[pid]["progreso"][indice]
        paso["estado"] = estado
        if texto:
            paso["texto"] = texto
        _guardar(_PROYECTOS[pid])


def _terminar(pid, token, **cambios):
    with _CANDADO:
        if not _vigente(pid, token):
            return
        _PROYECTOS[pid].update(cambios, busqueda=None)
        _guardar(_PROYECTOS[pid], con_papers="papers" in cambios)


def _unicos(por_fuente):
    """Papers distintos entre todas las plataformas (por DOI, o por id si no tiene)."""
    return len({str(fila.get("doi") or clave).casefold()
                for vistos in por_fuente.values() for clave, fila in vistos.items()})


def _buscar(pid, token, cadenas, min_year, max_resultados, obligatorios=(), etapas=None, importantes=()):
    """Corre en un hilo aparte; la página consulta el avance en `progreso`.
    Busca cadena por cadena para poder mostrar el avance y parar pronto si
    cancelan la búsqueda.

    `etapas` (cadenas por niveles, ver niveles.etapas): se ejecutan en orden,
    del nivel más estricto al más amplio, y la búsqueda se detiene en cuanto
    los papers únicos alcanzan config.UMBRAL_NIVEL. Sin etapas, todas las
    cadenas se ejecutan juntas, como siempre."""
    fuentes = _fuentes(obligatorios, rescates=not etapas)
    etapas = etapas or [(None, [(c, c) for c in cadenas])]
    try:
        por_fuente = {nombre: {} for nombre, _, _ in fuentes}
        ejecutadas, niveles_corridos = [], []
        for e, (nivel, lista) in enumerate(etapas):
            etiqueta = f"nivel {nivel} · " if nivel else ""
            for i, (nombre, activa, buscar) in enumerate(fuentes, start=1):
                if not activa:
                    _marcar(pid, token, i, "done", f"{nombre} — desactivada en config.py")
                    continue
                print(f"== Buscando en {nombre} ({etiqueta or 'todas las cadenas'}) ==")
                for n, (cadena, original) in enumerate(lista, start=1):
                    _marcar(pid, token, i, "active", f"{nombre} — {etiqueta}cadena {n} de {len(lista)}…")
                    _unir(por_fuente[nombre], buscar([cadena], min_year, max_resultados), original)
            ejecutadas += [original for _, original in lista if original not in ejecutadas]
            if nivel is not None and nivel not in niveles_corridos:
                niveles_corridos.append(nivel)
            if e + 1 < len(etapas):
                unicos = _unicos(por_fuente)
                if unicos >= config.UMBRAL_NIVEL:
                    print(f"  Nivel {nivel}: {unicos} papers únicos; alcanza el umbral ({config.UMBRAL_NIVEL}).")
                    break
                print(f"  Nivel {nivel}: {unicos} papers únicos, menos que el umbral "
                      f"({config.UMBRAL_NIVEL}); se pasa a la etapa siguiente.")

        papers, con_resultados = [], 0
        for i, (nombre, activa, _) in enumerate(fuentes, start=1):
            if not activa:
                continue
            encontrados = list(por_fuente[nombre].values())
            _marcar(pid, token, i, "done", f"{nombre} — {len(encontrados)} resultados")
            if encontrados:
                con_resultados += 1
            # La primera fuente con resultados queda como base (fusionar_por_doi
            # descartaría sus papers sin DOI si entraran como secundarios)
            papers = fetch_semantic_scholar.fusionar_por_doi(papers, encontrados, nombre) if papers else encontrados

        ultimo = len(fuentes) + 1
        _marcar(pid, token, ultimo, "active")
        if not papers:
            _terminar(pid, token, stage="queries", aviso="Ninguna plataforma devolvió papers para estas cadenas. "
                      "Revisa la sintaxis (AND / OR / NOT) o prueba con términos más generales; si las "
                      "plataformas están saturadas (429), espera un momento y vuelve a intentar.")
            return
        # Scopus (y a veces los demás) no traen abstract: se pide por DOI antes de rankear
        completar_abstracts.completar(
            papers, lambda n, total: _marcar(pid, token, ultimo, "active", f"Completando abstracts — {n} de {total}…"))
        ranked = rank_and_filter.rank_papers(papers, _palabras_clave(ejecutadas), obligatorios, importantes)
        for n, paper in enumerate(ranked):
            paper["id"] = paper.get("doi") or paper.get("openalex_id") or f"sin-id-{n}"
        _marcar_origen_pdf(ranked)
        _marcar(pid, token, ultimo, "done", f"Deduplicación por DOI — {len(ranked)} papers únicos")
        # Sci-Hub no busca por cadenas: resuelve por DOI los papers sin PDF abierto
        if config.USAR_SCIHUB:
            en_scihub = fetch_scihub.completar(
                ranked, config.SCIHUB_MIRRORS, config.MAX_PAPERS_SCIHUB,
                lambda n, total: _marcar(pid, token, ultimo + 1, "active", f"Sci-Hub — paper {n} de {total}…"))
            _marcar(pid, token, ultimo + 1, "done", f"Sci-Hub — {en_scihub} PDF encontrados")
            if en_scihub:
                con_resultados += 1
        else:
            _marcar(pid, token, ultimo + 1, "done", "Sci-Hub — desactivado en config.py")
        _terminar(pid, token, stage="results", papers=ranked, fuentes=con_resultados, seleccion=[],
                  cadenas_usadas=len(ejecutadas), niveles_ejecutados=niveles_corridos, aviso=None)
    except Cancelada:
        print("  Búsqueda cancelada.")
    except Exception as exc:  # un fallo inesperado no debe dejar el proyecto en "loading" para siempre
        print(f"  [error] la búsqueda falló: {type(exc).__name__}: {exc}")
        _terminar(pid, token, stage="queries", aviso=f"La búsqueda falló ({type(exc).__name__}: {exc}).")


def _plan_niveles(proyecto, cadenas):
    """(etapas, importantes) para _buscar. Solo las cadenas generadas por niveles
    tienen etapas; las demás se ejecutan todas juntas (etapas = None)."""
    info = proyecto.get("intencion_cadenas") or {}
    importantes = list(info.get("importantes") or [])
    if info.get("modo") != "niveles":
        return None, importantes
    nivel_de = {d["cadena"]: d.get("nivel") for d in info.get("detalles") or [] if d.get("cadena")}
    grupo = niveles.grupo_importantes(importantes) if proyecto.get("filtrar_importantes") else ""
    return niveles.etapas(cadenas, nivel_de, grupo), importantes


def iniciar_busqueda(pid, datos):
    with _CANDADO:
        proyecto = _obtener(pid)
        if proyecto["stage"] == "loading":
            raise ErrorAPI(409, "Ya hay una búsqueda en curso en este proyecto.")
        cadenas = [c.strip() for c in _cadenas_validas(datos.get("queries", proyecto["queries"])) if c.strip()]
        if not cadenas:
            raise ErrorAPI(400, "Agrega al menos una cadena de búsqueda.")
        _parametros_busqueda(proyecto, datos)
        token = uuid.uuid4().hex
        pasos = ["Cadenas enviadas al servicio"] + [nombre for nombre, _, _ in _fuentes()] + ["Deduplicación por DOI", "Sci-Hub"]
        proyecto.update(
            stage="loading", queries=cadenas, aviso=None, busqueda=token,
            progreso=[{"texto": t, "estado": "done" if i == 0 else "pending"} for i, t in enumerate(pasos)],
        )
        _guardar(proyecto)
        respuesta = dict(proyecto)
    threading.Thread(target=_buscar, daemon=True,
                     args=(pid, token, cadenas, proyecto["min_year"], proyecto["max_resultados"],
                           list(proyecto.get("obligatorios") or []), *_plan_niveles(proyecto, cadenas))).start()
    return respuesta


def cancelar_busqueda(pid):
    """Vuelve a las cadenas de inmediato; el hilo de la búsqueda termina la
    solicitud que tenga en curso y descarta lo que llevaba (ver _vigente). Los
    resultados de la búsqueda anterior, si había, se conservan."""
    with _CANDADO:
        proyecto = _obtener(pid)
        if proyecto["stage"] == "loading":
            proyecto.update(stage="queries", busqueda=None, aviso="Búsqueda cancelada.")
            _guardar(proyecto)
        return dict(proyecto)


# ---------- procesar PDFs (texto completo + extracción con el LLM) ----------
#
# Escribe sobre los mismos papers del proyecto en la base compartida
# (tablas estructuras y fichas de busqueda/database.py), igual que lo hace el
# flujo de busqueda/main.py.

def _vigente_proc(pid, token):
    proyecto = _PROYECTOS.get(pid)
    return proyecto is not None and proyecto["procesamiento"].get("token") == token


def _ahora():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _normalizar_procesamiento(guardado):
    """Estado de procesamiento con todas las claves actuales, a partir de lo
    que haya en disco (versiones anteriores guardaban `resumen` y `aviso`)."""
    guardado = guardado or {}
    estado = {**PROCESAMIENTO_VACIO, **{k: guardado[k] for k in PROCESAMIENTO_VACIO if k in guardado}}
    # El techo sale siempre del config: antes se guardaba en `tope` junto con lo
    # pedido en la corrida, y una corrida con tope 1 dejaba el techo en 1
    estado["tope_max"] = config_proc.MAX_PAPERS_PROCESAR_WEB
    if not estado["estado"] and guardado.get("resumen"):
        conteos = {k: v for k, v in (guardado["resumen"].get("extraccion") or {}).items() if k != "cache"}
        estado.update(estado="ok", conteos=conteos, total=sum(conteos.values()), hechos=sum(conteos.values()))
    return estado


def _objetivo_procesamiento(proyecto, tope=None):
    """IDs de los papers a procesar: solo los seleccionados por el usuario en
    los resultados de búsqueda, con un tope para no saturar el plan gratis de
    NVIDIA (el que pidió la interfaz o, por defecto, el máximo del config)."""
    existentes = {p["id"] for p in proyecto["papers"]}
    ids = [i for i in proyecto["seleccion"] if i in existentes]
    return ids[:min(tope or config_proc.MAX_PAPERS_PROCESAR_WEB, config_proc.MAX_PAPERS_PROCESAR_WEB)]


def _conteos_por_paper(conn, ids):
    """Cuántos de los papers pedidos quedaron en cada estado de su ficha
    (ok, no_relevante, sin_abstract, error); `pendiente` = sin ficha."""
    marcadores = ", ".join("%s" for _ in ids)
    conteos = {f["estado"]: f["n"] for f in conn.execute(
        f"SELECT estado, COUNT(*) AS n FROM fichas WHERE paper_id IN ({marcadores}) GROUP BY estado", ids)}
    pendientes = len(ids) - sum(conteos.values())
    if pendientes:
        conteos["pendiente"] = pendientes
    return conteos


def _procesar(pid, token, ids, tema):
    def actualizar(**cambios):
        with _CANDADO:
            if not _vigente_proc(pid, token):
                raise Cancelada()
            _PROYECTOS[pid]["procesamiento"].update(cambios)
            _guardar(_PROYECTOS[pid])

    def reportar(msg):
        with _CANDADO:
            if not _vigente_proc(pid, token):
                raise Cancelada()
            proc = _PROYECTOS[pid]["procesamiento"]
            proc["mensajes"] = (proc["mensajes"] + [msg.strip()])[-MAX_MENSAJES_PROCESAMIENTO:]
            _guardar(_PROYECTOS[pid])

    hechos = 0

    def paper_terminado(paper, _estado):
        nonlocal hechos
        hechos += 1
        actualizar(hechos=hechos, actual=paper["title"])

    error, conteos = None, {}
    try:
        if not extract_ficha.verificar_configuracion():
            raise RuntimeError("Falta NVIDIA_API_KEY o NVIDIA_PARSE_API_KEY: revisa el archivo .env.")
        conn = database_proc.conectar()
        try:
            try:
                actualizar(actual="Leyendo abstract, introducción, conclusiones y tablas de cada paper")
                extract_ficha.procesar(conn, paper_ids=ids, tema=tema, avance=reportar,
                                       al_terminar_paper=paper_terminado, relanzar_fatal=True)
            except Cancelada:
                raise
            except Exception as exc:  # lo ya extraído queda guardado: se muestra como resultado parcial
                print(f"  [error] el procesamiento falló: {type(exc).__name__}: {exc}")
                error = " ".join(str(exc).split())[:500] or type(exc).__name__
            conteos = _conteos_por_paper(conn, ids)
        finally:
            conn.close()
    except Cancelada:
        return
    except Exception as exc:
        error = " ".join(str(exc).split())[:500] or type(exc).__name__
    with _CANDADO:
        if not _vigente_proc(pid, token):
            return
        _PROYECTOS[pid]["procesamiento"].update(
            activo=False, token=None, estado="error" if error else "ok", error=error,
            conteos=conteos, fin=_ahora(), actual=None)
        _guardar(_PROYECTOS[pid])


def iniciar_procesamiento(pid, datos):
    with _CANDADO:
        proyecto = _obtener(pid)
        if proyecto["procesamiento"]["activo"]:
            raise ErrorAPI(409, "Ya hay un procesamiento en curso en este proyecto.")
        # Solo se procesa la selección (el campo `alcance` de versiones
        # anteriores de la interfaz se ignora)
        alcance = "sel"
        # Tope de papers por corrida, editable desde la interfaz, con el máximo
        # del config como techo (MAX_PAPERS_PROCESAR_WEB protege el plan gratis)
        # Sin `tope` (la interfaz no lo envía cuando se deja en el máximo) se usa el
        # techo. Antes un tope ausente se convertía en 0 y max(1, 0) procesaba 1 solo paper
        pedido = datos.get("tope")
        try:
            tope = config_proc.MAX_PAPERS_PROCESAR_WEB if pedido in (None, "") else \
                max(1, min(int(pedido), config_proc.MAX_PAPERS_PROCESAR_WEB))
        except (TypeError, ValueError):
            tope = config_proc.MAX_PAPERS_PROCESAR_WEB
        ids = _objetivo_procesamiento(proyecto, tope)
        if not ids:
            raise ErrorAPI(400, "No hay papers seleccionados. Marca en Resultados de búsqueda los papers "
                                "que quieres procesar.")
        token = uuid.uuid4().hex
        proyecto["procesamiento"] = {
            **PROCESAMIENTO_VACIO, "activo": True, "token": token, "alcance": alcance, "tope": tope,
            "total": len(ids), "inicio": _ahora(), "mensajes": [f"Procesando {len(ids)} papers…"]}
        _guardar(proyecto)
        tema, respuesta = proyecto.get("tema_refinado") or proyecto.get("prompt") or "", dict(proyecto)
    threading.Thread(target=_procesar, daemon=True, args=(pid, token, ids, tema)).start()
    return respuesta


def cancelar_procesamiento(pid):
    """No interrumpe la llamada al LLM que esté en curso en ese momento (no se
    puede cancelar a medio HTTP), pero evita que el hilo siga con el siguiente
    lote. Lo que ya se extrajo queda guardado en la base del proyecto."""
    with _CANDADO:
        proyecto = _obtener(pid)
        proc = proyecto["procesamiento"]
        if proc["activo"]:
            proc.update(activo=False, token=None, estado="error", actual=None, fin=_ahora(),
                        error="Procesamiento cancelado; lo ya extraído quedó guardado.")
            _guardar(proyecto)
        return dict(proyecto)


ORDEN_RELEVANCIA = {"alta": 0, "media": 1, "baja": 2, "nula": 3}


def _relevancia_ficha(ficha, estado):
    """Nivel de relevancia de la ficha. Las fichas anteriores al esquema con
    niveles solo guardaban si el paper era relevante o no: quedan como
    "media" o "nula"."""
    nivel = ficha.get("relevancia")
    if nivel in ORDEN_RELEVANCIA:
        return nivel
    return "nula" if estado == "no_relevante" else "media"


def fichas_proyecto(pid):
    """Fichas que Nemotron armó de los papers de este proyecto (tabla
    `fichas`), con la fuente de donde se leyó cada paper, ordenadas por
    relevancia para el tema y, a igual relevancia, por el ranking de la
    búsqueda. [] si todavía no se ha procesado."""
    with _CANDADO:
        archivo = _obtener(pid)["archivo"]
    conn = database_proc.conectar()
    try:
        filas = conn.execute("""
            SELECT f.paper_id, p.title, p.year, p.doi, p.abstract, f.estado, f.cobertura, f.ficha_json, f.error,
                   e.fuente, e.url AS fuente_url, e.estructura_json
            FROM fichas f
            JOIN papers p ON p.paper_id = f.paper_id
            JOIN papers_proyectos pp ON pp.paper_id = f.paper_id AND pp.archivo = %s
            LEFT JOIN estructuras e ON e.paper_id = f.paper_id AND e.estado = 'ok'
            WHERE f.estado IN ('ok', 'no_relevante')
            ORDER BY pp.orden
        """, (archivo,)).fetchall()
        fichas = []
        for f in filas:
            # ficha_json y estructura_json son JSONB: llegan ya como diccionarios
            ficha = f["ficha_json"] or {}
            piezas = f["estructura_json"] or {}
            metodo = ficha.get("metodo") or {}
            fichas.append({**{k: f[k] for k in ("paper_id", "title", "year", "doi", "estado", "cobertura",
                                                "fuente", "fuente_url")},
                           # Lo que armó el modelo (las fichas anteriores no tienen todos los campos)
                           "relevancia": _relevancia_ficha(ficha, f["estado"]),
                           "motivo_relevancia": ficha.get("motivo_relevancia"),
                           "en_una_frase": ficha.get("en_una_frase") or ficha.get("resumen"),
                           "aporte_al_tema": ficha.get("aporte_al_tema"),
                           "objetivo": ficha.get("objetivo"),
                           "metodo": {k: metodo.get(k) for k in ("tipo_estudio", "poblacion", "contexto")},
                           "hallazgos_clave": ficha.get("hallazgos_clave") or [],
                           "conclusiones": ficha.get("conclusiones") or [],
                           "limitaciones": ficha.get("limitaciones") or [],
                           "tablas": ficha.get("tablas") or [],
                           # Las piezas tal como salen del paper, sin pasar por el modelo
                           "abstract": piezas.get("abstract") or f["abstract"],
                           "intro_penultimo": piezas.get("intro_penultimo_parrafo"),
                           "intro_ultimo": piezas.get("intro_ultimo_parrafo"),
                           "conclusion_texto": piezas.get("conclusion")})
        # sort es estable: a igual relevancia se conserva el orden del ranking
        fichas.sort(key=lambda x: ORDEN_RELEVANCIA[x["relevancia"]])
        return fichas
    finally:
        conn.close()


def _pagina_origen(paper):
    """Dominio de la página donde está el texto del paper (p. ej. mdpi.com):
    los motores de búsqueda solo lo indexan. '' si no trae enlace."""
    host = urlparse(paper.get("pdf_url") or paper.get("oa_url") or "").hostname or ""
    return host.removeprefix("www.")


def exportar_csv(pid, solo_seleccion=False):
    """Devuelve (nombre de archivo, contenido) del CSV de resultados."""
    with _CANDADO:
        proyecto = _obtener(pid)
        seleccion = set(proyecto["seleccion"])
        salida = io.StringIO()
        escritor = csv.DictWriter(salida, fieldnames=COLUMNAS_CSV, extrasaction="ignore")
        escritor.writeheader()
        for paper in proyecto["papers"]:
            if solo_seleccion and paper.get("id") not in seleccion:
                continue
            escritor.writerow({**paper, "pagina_origen": _pagina_origen(paper), "seleccionado": "si" if paper.get("id") in seleccion else ""})
        nombre = proyecto["archivo"] + ("_seleccion" if solo_seleccion else "") + ".csv"
        return nombre, salida.getvalue()


# ---------- HTTP ----------

RUTA_PROYECTO = re.compile(
    r"^/api/proyectos/([0-9a-f]{1,32})"
    r"(/cadenas|/aclarar|/buscar|/cancelar|/procesar|/cancelar-procesar|/fichas|/papers\.csv)?$")


class Manejador(BaseHTTPRequestHandler):
    def log_message(self, formato, *args):
        pass  # la página consulta el avance cada segundo: no llenar la consola

    def _responder(self, estado, cuerpo, tipo, extra=None):
        self.send_response(estado)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        for clave, valor in (extra or {}).items():
            self.send_header(clave, valor)
        self.end_headers()
        self.wfile.write(cuerpo)

    def _json(self, datos, estado=200):
        self._responder(estado, json.dumps(datos, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8")

    def _cuerpo(self):
        largo = int(self.headers.get("Content-Length") or 0)
        if not largo:
            return {}
        try:
            datos = json.loads(self.rfile.read(largo))
        except ValueError:
            raise ErrorAPI(400, "El cuerpo de la solicitud no es JSON válido.")
        if not isinstance(datos, dict):
            raise ErrorAPI(400, "El cuerpo de la solicitud debe ser un objeto JSON.")
        return datos

    def _atender(self, metodo):
        ruta = self.path.split("?", 1)[0]
        try:
            if ruta == "/api/proyectos":
                if metodo == "GET":
                    with _CANDADO:
                        lista = sorted(_PROYECTOS.values(), key=lambda p: p["creado"])
                        return self._json([_resumen(p) for p in lista])
                if metodo == "POST":
                    return self._json(crear_proyecto(), 201)
            coincide = RUTA_PROYECTO.match(ruta)
            if coincide:
                pid, accion = coincide.groups()
                if metodo == "GET" and accion is None:
                    with _CANDADO:
                        return self._json(_obtener(pid))
                if metodo == "GET" and accion == "/fichas":
                    return self._json(fichas_proyecto(pid))
                if metodo == "GET" and accion == "/papers.csv":
                    nombre, contenido = exportar_csv(pid, "seleccion=1" in self.path)
                    return self._responder(200, contenido.encode("utf-8"), "text/csv; charset=utf-8",
                                           {"Content-Disposition": f'attachment; filename="{nombre}"'})
                if metodo == "DELETE" and accion is None:
                    borrar_proyecto(pid)
                    return self._json({"ok": True})
                if metodo == "PUT" and accion is None:
                    return self._json(actualizar_proyecto(pid, self._cuerpo()))
                if metodo == "POST" and accion == "/aclarar":
                    return self._json(aclarar(pid, self._cuerpo()))
                if metodo == "POST" and accion == "/cadenas":
                    return self._json(generar(pid, self._cuerpo()))
                if metodo == "POST" and accion == "/cancelar":
                    return self._json(cancelar_busqueda(pid))
                if metodo == "POST" and accion == "/buscar":
                    return self._json(iniciar_busqueda(pid, self._cuerpo()))
                if metodo == "POST" and accion == "/procesar":
                    return self._json(iniciar_procesamiento(pid, self._cuerpo()))
                if metodo == "POST" and accion == "/cancelar-procesar":
                    return self._json(cancelar_procesamiento(pid))
            raise ErrorAPI(404, "No existe esa ruta.")
        except ErrorAPI as exc:
            self._json({"error": exc.mensaje}, exc.estado)
        except Exception as exc:
            print(f"  [error] {metodo} {ruta}: {type(exc).__name__}: {exc}")
            self._json({"error": f"Error interno: {type(exc).__name__}: {exc}"}, 500)

    def do_GET(self):
        self._atender("GET")

    def do_POST(self):
        self._atender("POST")

    def do_PUT(self):
        self._atender("PUT")

    def do_DELETE(self):
        self._atender("DELETE")


def main():
    puerto = int(sys.argv[1]) if len(sys.argv) > 1 else config.WEB_PUERTO
    cargar_proyectos()
    servidor = ThreadingHTTPServer(("127.0.0.1", puerto), Manejador)
    print(f"API lista en http://127.0.0.1:{puerto}/api/proyectos  ({len(_PROYECTOS)} proyectos guardados). Ctrl+C para salir.")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.")


if __name__ == "__main__":
    main()
