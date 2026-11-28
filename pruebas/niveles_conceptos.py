"""
Mide cuántos papers trae cada nivel k (cantidad de conceptos unidos con AND)
en OpenAlex, Semantic Scholar y Scopus, con los conceptos del proyecto sobre
DIAAS + INFOGEST + Machine Learning. Sirve para decidir el mínimo y el máximo
de conceptos por cadena y el umbral para bajar de nivel.

No modifica `busqueda/` ni la base de datos: solo consulta las APIs de búsqueda
y guarda el resultado en un JSON. Consume cuota de los tres motores.

Se ejecuta desde la carpeta `pruebas/`:
    ../venv/bin/python niveles_conceptos.py [max_resultados] [salida.json]
"""

import itertools
import json
import os
import sys
import time

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(RAIZ, "busqueda"))

import config  # noqa: E402
import fetch_papers  # noqa: E402
import fetch_scopus  # noqa: E402
import fetch_semantic_scholar  # noqa: E402

MAX_RESULTADOS = int(sys.argv[1]) if len(sys.argv) > 1 else 100
SALIDA = sys.argv[2] if len(sys.argv) > 2 else "niveles_conceptos.json"
MIN_YEAR = 2022
UMBRAL = 20

# Conceptos obligatorios (los que fijó el usuario) y complementarios del proyecto
OBLIGATORIOS = {
    "DIAAS": ['DIAAS', '"digestible indispensable amino acid score"',
              '"protein quality score"', '"amino acid digestibility score"'],
    "INFOGEST": ['INFOGEST', '"static in vitro digestion"', '"INFOGEST protocol"',
                 '"harmonized digestion method"'],
    "ML": ['"machine learning"', 'ML', '"artificial intelligence"', '"predictive modeling"'],
}
EXTRAS = {
    "legumbres": ['legume', 'legumes', 'pulse', 'pulses', 'chickpea', 'lentil', 'pea', 'bean',
                  'soybean', 'lupin'],
    "digestibilidad": ['"protein digestibility"', 'digestibility', '"in vitro protein digestibility"'],
    "diseño": ['"food design"', '"food formulation"', '"product development"'],
}
TERMINOS_BUSCADOS = {
    "DIAAS": ["diaas", "digestible indispensable amino acid score"],
    "INFOGEST": ["infogest"],
    "machine learning": ["machine learning", "artificial intelligence", "predictive model"],
}


def grupo(alternativas):
    return " OR ".join(alternativas)


def variantes():
    """[(nivel k, nombre, cadena)]: los obligatorios más los extras que hagan falta."""
    obl = list(OBLIGATORIOS)
    ext = list(EXTRAS)
    salida = []
    for k in (2, 3, 4, 5):
        if k <= len(obl):
            combos = [list(c) for c in itertools.combinations(obl, k)]
        else:
            combos = [obl + list(c) for c in itertools.combinations(ext, k - len(obl))]
        for combo in combos:
            todos = {**OBLIGATORIOS, **EXTRAS}
            cadena = " AND ".join(grupo(todos[n]) for n in combo)
            salida.append((k, "+".join(combo), cadena))
    return salida


def buscar(motor, cadena):
    try:
        if motor == "openalex":
            filtro = fetch_papers.construir_filtro(cadena) + f",from_publication_date:{MIN_YEAR}-01-01"
            filas, error = fetch_papers._paginar(filtro, cadena, config.CONTACT_EMAIL, MAX_RESULTADOS, 200)
            return filas, bool(error)
        if motor == "semantic_scholar":
            return fetch_semantic_scholar.buscar_semantic_scholar(
                cadena, config.SEMANTIC_SCHOLAR_API_KEY, MIN_YEAR, MAX_RESULTADOS), False
        if motor == "scopus":
            return fetch_scopus.buscar_scopus(cadena, config.SCOPUS_API_KEY, MIN_YEAR, MAX_RESULTADOS), False
    except Exception as exc:  # noqa: BLE001
        print(f"    [error {motor}] {exc}")
    return [], True


def contiene(fila, alternativas):
    texto = f"{fila.get('title') or ''} {fila.get('abstract') or ''}".lower()
    return any(a in texto for a in alternativas)


def main():
    motores = ["openalex", "semantic_scholar"]
    if config.SCOPUS_API_KEY:
        motores.append("scopus")
    else:
        print("[aviso] sin SCOPUS_API_KEY: se omite Scopus")
    resultados = []
    for k, nombre, cadena in variantes():
        for motor in motores:
            print(f"k={k} {nombre} [{motor}]", flush=True)
            filas, error = buscar(motor, cadena)
            resultados.append({
                "k": k, "variante": nombre, "motor": motor, "error": error, "n": len(filas),
                "con_termino": {t: sum(contiene(f, a) for f in filas) for t, a in TERMINOS_BUSCADOS.items()},
                "con_los_tres": sum(all(contiene(f, a) for a in TERMINOS_BUSCADOS.values()) for f in filas),
                "dois": [f.get("doi") or f.get("openalex_id") for f in filas],
                "titulos": [f.get("title") for f in filas[:5]],
            })
            time.sleep(1.5)
    with open(SALIDA, "w", encoding="utf-8") as f:
        json.dump(resultados, f, ensure_ascii=False, indent=1)

    print(f"\n=== Resumen por nivel (únicos por DOI entre variantes y motores; umbral {UMBRAL}) ===")
    for k in (2, 3, 4, 5):
        del_nivel = [r for r in resultados if r["k"] == k]
        unicos = {d for r in del_nivel for d in r["dois"] if d}
        por_motor = {m: sum(r["n"] for r in del_nivel if r["motor"] == m) for m in motores}
        errores = sum(r["error"] for r in del_nivel)
        print(f"k={k}: {len(unicos)} únicos | por motor {por_motor} | errores {errores} | "
              f"{'ALCANZA' if len(unicos) >= UMBRAL else 'no alcanza'} el umbral")


if __name__ == "__main__":
    main()
