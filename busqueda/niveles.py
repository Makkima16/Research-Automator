"""
Cadenas por niveles (experimental: config.CADENAS_POR_NIVELES).

Las anclas son los términos obligatorios que fija el usuario. Cada cadena es
una combinación de k anclas unidas con AND (cada ancla es un grupo OR con sus
alternativas), con k entre config.K_MIN y config.K_MAX:

- El nivel más alto (k = cantidad de anclas, hasta K_MAX) exige todas las
  anclas: es el más preciso y el que menos papers trae.
- Los niveles bajos sueltan anclas: sirven de rescate cuando la combinación
  completa casi no existe en la literatura (medido en
  pruebas/niveles_conceptos.py: DIAAS + INFOGEST + machine learning da 8
  papers únicos en tres motores; los pares de anclas, más de 300).

La búsqueda (api/servidor.py) corre los niveles de mayor a menor y se detiene
en cuanto los papers únicos alcanzan config.UMBRAL_NIVEL.

Con muchas anclas las combinaciones crecen rápido (5 anclas: 10 pares y 10
tríos), así que no caben todas en el tope de cadenas. Se reparten por turnos
entre los niveles, y dentro de cada nivel van primero las combinaciones de
mayor peso. El peso de cada ancla lo propone el LLM (qué tan central es para
la intención del tema) y, si config.VALIDAR_PESOS_CON_CONTEO, se corrige con
su especificidad: cuántos papers la mencionan en OpenAlex (menos papers = más
específica = vale más como filtro).
"""

import itertools
import math

import requests

import config
import fetch_papers

PESO_POR_DEFECTO = 3
MAX_BONUS_ESPECIFICIDAD = 2.0


def niveles_posibles(n_anclas):
    """Niveles k de mayor a menor para esa cantidad de anclas ([] si son menos de K_MIN)."""
    return list(range(min(n_anclas, config.K_MAX), config.K_MIN - 1, -1))


def recomendadas(n_anclas):
    """Cantidad de cadenas que cubre todas las combinaciones de todos los niveles."""
    return sum(math.comb(n_anclas, k) for k in niveles_posibles(n_anclas))


def conteo_openalex(alternativas):
    """Papers de OpenAlex que mencionan alguna alternativa en título o abstract (None si falla)."""
    filtro = fetch_papers.construir_filtro(" OR ".join(alternativas))
    params = {"filter": filtro, "per-page": 1, "mailto": config.CONTACT_EMAIL}
    if config.OPENALEX_API_KEY:
        params["api_key"] = config.OPENALEX_API_KEY
    try:
        config.esperar_turno()
        resp = requests.get(fetch_papers.OPENALEX_URL, params=params, timeout=30)
        if resp.status_code != 200:
            return None
        return resp.json().get("meta", {}).get("count")
    except (requests.RequestException, ValueError):
        return None


def ponderar(anclas):
    """Agrega a cada ancla "conteo" y "peso_final" (peso del LLM + bonus de especificidad).
    El bonus va de 0 (la más común) a MAX_BONUS_ESPECIFICIDAD (la más rara), en escala
    logarítmica; si algún conteo falla, se usa solo el peso del LLM."""
    anclas = [{**a, "peso": normalizar_peso(a.get("peso"))} for a in anclas]
    conteos = [conteo_openalex(a["alternativas"]) for a in anclas] if config.VALIDAR_PESOS_CON_CONTEO else []
    if conteos and all(c is not None for c in conteos):
        logs = [math.log10(c + 1) for c in conteos]
        rango = max(logs) - min(logs)
        for a, c, lg in zip(anclas, conteos, logs):
            a["conteo"] = c
            bonus = MAX_BONUS_ESPECIFICIDAD * (max(logs) - lg) / rango if rango else 0.0
            a["peso_final"] = round(a["peso"] + bonus, 2)
    else:
        for a in anclas:
            a["peso_final"] = float(a["peso"])
    return anclas


def normalizar_peso(valor):
    try:
        return max(1, min(int(round(float(valor))), 5))
    except (TypeError, ValueError):
        return PESO_POR_DEFECTO


def combinaciones(anclas, tope):
    """[(k, (índices de anclas))] elegidas hasta `tope`: una por nivel por turno, de mayor a
    menor nivel, y dentro de cada nivel de mayor a menor peso. Se devuelven ordenadas por nivel."""
    pesos = [a.get("peso_final", PESO_POR_DEFECTO) for a in anclas]
    pendientes = {k: sorted(itertools.combinations(range(len(anclas)), k),
                            key=lambda c: (-sum(pesos[i] for i in c), c))
                  for k in niveles_posibles(len(anclas))}
    elegidas = []
    while len(elegidas) < tope and any(pendientes.values()):
        for k in pendientes:
            if pendientes[k] and len(elegidas) < tope:
                elegidas.append((k, pendientes[k].pop(0)))
    return sorted(elegidas, key=lambda e: -e[0])


def armar(anclas, tope):
    """[{"cadena", "nivel", "anclas", "intencion", "alcance"}] con las combinaciones elegidas."""
    total = len(anclas)
    salida = []
    for k, combo in combinaciones(anclas, tope):
        nombres = [anclas[i]["termino"] for i in combo]
        cadena = " AND ".join(" OR ".join(anclas[i]["alternativas"]) for i in combo)
        if k == total:
            alcance = f"Nivel {k}: los {total} términos obligatorios a la vez (el más preciso)."
        else:
            alcance = (f"Nivel {k}: {k} de {total} términos obligatorios. Se ejecuta solo si los "
                       f"niveles superiores no alcanzan {config.UMBRAL_NIVEL} papers.")
        salida.append({"cadena": cadena, "nivel": k, "anclas": nombres,
                       "intencion": "Papers que tratan a la vez " + ", ".join(nombres) + ".",
                       "alcance": alcance})
    return salida


def grupo_importantes(importantes, tope=12):
    """Un grupo OR con las alternativas de los términos importantes, de mayor a menor peso."""
    alternativas = []
    for imp in sorted(importantes, key=lambda i: -i.get("peso", PESO_POR_DEFECTO)):
        for alt in imp.get("alternativas", []):
            if alt.casefold() not in {a.casefold() for a in alternativas}:
                alternativas.append(alt)
    return " OR ".join(alternativas[:tope])


def etapas(cadenas, nivel_de, grupo=""):
    """[(nivel, [(cadena a ejecutar, cadena original)])] en el orden en que la búsqueda debe
    ejecutarlas. La original es la que ve el usuario: con ella se anota qué cadena encontró
    cada paper. Las cadenas sin nivel conocido (editadas o agregadas a mano) van en la primera
    etapa. Con `grupo` (términos importantes como filtro), cada nivel se prueba primero con el
    grupo y, si no alcanza el umbral, sin él."""
    por_nivel = {}
    for c in cadenas:
        por_nivel.setdefault(nivel_de.get(c), []).append(c)
    sin_nivel = por_nivel.pop(None, [])
    orden = [(k, por_nivel[k]) for k in sorted(por_nivel, reverse=True)]
    if sin_nivel:
        orden = [(orden[0][0], sin_nivel + orden[0][1])] + orden[1:] if orden else [(None, sin_nivel)]
    salida = []
    for k, lista in orden:
        if grupo:
            salida.append((k, [(f"{c} AND {grupo}", c) for c in lista]))
        salida.append((k, [(c, c) for c in lista]))
    return salida
