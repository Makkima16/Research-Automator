"""
Configuración de la búsqueda de papers (OpenAlex, Semantic Scholar, Scopus y
Sci-Hub).
Edita las cadenas de búsqueda y los parámetros según el tema que investigues.

La configuración del procesamiento de los papers (Nemotron Parse y
fichas con Nemotron) está en ../procesamiento/config_proc.py.
"""

import os
import threading
import time


def _leer_env(ruta):
    """Lee un archivo .env (CLAVE=valor, una por línea) sin depender de
    python-dotenv. Si el archivo no existe, devuelve un diccionario vacío."""
    valores = {}
    try:
        with open(ruta, encoding="utf-8") as f:
            for linea in f:
                linea = linea.strip()
                if not linea or linea.startswith("#") or "=" not in linea:
                    continue
                clave, valor = linea.split("=", 1)
                valores[clave.strip()] = valor.strip().strip('"').strip("'")
    except OSError:
        pass
    return valores


# Las claves se leen de ../.env (el de proyecto_cafe/automatización) o de las
# variables de entorno; así no quedan escritas en este archivo.
_ENV = _leer_env(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env"))


def _clave(nombre):
    return os.environ.get(nombre) or _ENV.get(nombre, "")


# Tu correo se usa como parámetro "mailto" en OpenAlex: entra al "polite pool"
# (respuestas más rápidas y estables). No implica ningún registro.
CONTACT_EMAIL = "andres.padilla34809@ucaldas.edu.co"

# Búsquedas de papers en OpenAlex, con la sintaxis booleana de
# fetch_papers.py (AND / OR / NOT, igual que en la búsqueda avanzada de
# ScienceDirect; ver el docstring de ese archivo para el detalle). Importa
# más la precisión de cada búsqueda que la cantidad: pocas búsquedas bien
# armadas, con AND entre los conceptos que un paper relevante SÍ debe tener
# juntos, encuentran menos ruido que muchas búsquedas cortas sueltas. Los
# resultados de todas se combinan y se deduplican por DOI.
PAPER_QUERIES = [
    # Ejemplos genéricos: reemplázalos por las cadenas de tu tema (o genéralas
    # desde la interfaz web con servidor.py)
    # Concepto principal AND variable de interés
    '"machine learning" OR "deep learning" '
    'AND diagnosis OR prediction OR "risk assessment"',

    # Intervención AND resultado, limitando a revisiones
    '"intervention" OR "treatment" '
    'AND "systematic review" OR meta-analysis',
]

# Año mínimo de publicación a considerar (None = sin límite inferior)
MIN_PUBLICATION_YEAR = 2015

# Papers que se traen por cada cadena de búsqueda en cada plataforma (OpenAlex,
# Semantic Scholar y Scopus): con N cadenas y 3 plataformas, hasta N × 3 × este
# valor antes de deduplicar por DOI. El valor anterior era 10; se subió a 25
# tras medir (pruebas/cadenas/amplitud.py) que el tope, y no la falta de
# resultados, era lo que limitaba cuántos papers veía el usuario.
MAX_RESULTS_PER_QUERY = 25

# Cadenas por niveles (experimental; ver niveles.py). Con 2 o más términos
# obligatorios (anclas), las cadenas se arman como combinaciones de K_MIN a
# K_MAX anclas unidas con AND, en lugar de que el LLM escriba estrategias
# libres. La búsqueda corre primero el nivel más estricto y baja al siguiente
# solo si los papers únicos no llegan a UMBRAL_NIVEL. Los términos importantes
# (no obligatorios) que detecta el LLM suben el ranking; como filtro solo se
# usan si el proyecto activa `filtrar_importantes`.
CADENAS_POR_NIVELES = True
K_MIN = 2
K_MAX = 5
UMBRAL_NIVEL = 20
# Corrige el peso que el LLM da a cada ancla con su especificidad (cuántos
# papers la mencionan en OpenAlex: menos papers = más específica). Una
# solicitud a OpenAlex por ancla al generar las cadenas.
VALIDAR_PESOS_CON_CONTEO = True

# Segundos que se dejan pasar entre una solicitud y la siguiente a las
# plataformas de papers (las tres de arriba y Sci-Hub), sin importar a cuál
# vayan, para no saturarlas
PAUSA_ENTRE_PETICIONES_S = 2

_candado_ritmo = threading.Lock()
_ultima_peticion = 0.0


def esperar_turno():
    """Llamar justo antes de cada solicitud: duerme lo que falte para cumplir
    la pausa desde la solicitud anterior (también cuenta los reintentos)."""
    global _ultima_peticion
    with _candado_ritmo:  # servidor.py busca en hilos: que no se cuelen dos a la vez
        falta = _ultima_peticion + PAUSA_ENTRE_PETICIONES_S - time.monotonic()
        if falta > 0:
            time.sleep(falta)
        _ultima_peticion = time.monotonic()


# OpenAlex funciona sin key (con el "polite pool" vía mailto), pero su
# presupuesto diario gratuito se comparte por IP y se agota con facilidad
# (HTTP 429 "Insufficient budget"). Una key propia es gratis y se pide en
# https://openalex.org/users/me (botón "Create an API key"); va en ../.env como
# OPENALEX_API_KEY y fetch_papers.py la envía sola si existe.
OPENALEX_API_KEY = _clave("OPENALEX_API_KEY")

# Semantic Scholar (https://www.semanticscholar.org): segunda fuente de
# papers, independiente de OpenAlex. Se usa para encontrar más papers y,
# sobre todo, para los que ya trajo OpenAlex con el PDF bloqueado: a veces
# tiene un enlace a otro repositorio que sí funciona (ver
# fetch_semantic_scholar.py).
#
# Sin key su cuota es muy baja y compartida (muchos 429; el código los salta
# con un aviso). Cuando llegue la key, ponla abajo.
USAR_SEMANTIC_SCHOLAR = True
SEMANTIC_SCHOLAR_API_KEY = _clave("SEMANTIC_SCHOLAR_API_KEY")

# Scopus (Elsevier): tercera fuente. Key gratis en https://dev.elsevier.com
# (ver fetch_scopus.py). Sin key se salta con un aviso. La key es la misma de
# Elsevier que antes se usaba para ScienceDirect, así que también se acepta
# con su nombre anterior en ../.env.
USAR_SCOPUS = True
SCOPUS_API_KEY = _clave("SCOPUS_API_KEY") or _clave("SCIENCEDIRECT_API_KEY")

# Sci-Hub: cuarto motor (ver fetch_scihub.py). No busca por palabras clave:
# resuelve por DOI el PDF de los papers que los otros motores dejaron sin PDF
# accesible. No es acceso abierto legal (ver el aviso en fetch_scihub.py);
# ponlo en False para no usarlo.
USAR_SCIHUB = True
# Dominios de Sci-Hub, en el orden en que se prueban. Cambian con el tiempo:
# si uno deja de responder, quítalo o reemplázalo.
SCIHUB_MIRRORS = ["sci-hub.ru", "sci-hub.ee", "sci-hub.ren"]
# Cuántos de los papers mejor rankeados sin PDF accesible se buscan en
# Sci-Hub (hasta una solicitud por mirror por cada paper)
MAX_PAPERS_SCIHUB = 30
# Sci-Hub dejó de agregar papers en 2021: los publicados después no se buscan
# ahí (se perdería una solicitud por mirror por nada). Sin año conocido sí se prueba.
SCIHUB_ULTIMO_ANIO = 2021

# Cuántos de los papers mejor rankeados se revisan contra bloqueo de PDF
# (una o dos solicitudes HTTP por paper; con muchos se vuelve lento)
MAX_PAPERS_VERIFICAR_PDF = 30

# Rutas base de la carpeta (los scripts de pruebas/cadenas aún leen bases
# SQLite antiguas desde output/, por eso OUTPUT_DIR y PROYECTOS_DIR siguen
# definidos)
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")

# Interfaz web (servidor.py)
WEB_PUERTO = 8000
PROYECTOS_DIR = os.path.join(OUTPUT_DIR, "proyectos")

# Base de datos PostgreSQL donde se guarda todo: papers, proyectos de la
# interfaz web, estructuras y fichas del procesamiento (ver database.py).
# Los datos de conexión van separados en ../.env (NEON_HOST, NEON_DATABASE,
# NEON_USER, NEON_PASSWORD, NEON_SSL_MODE) para poder cambiar solo uno (por
# ejemplo la base de otra rama) sin reescribir una URL entera. El plan
# gratuito de Neon (neon.tech) sirve para desarrollo.
NEON_HOST = _clave("NEON_HOST")
NEON_DATABASE = _clave("NEON_DATABASE")
NEON_USER = _clave("NEON_USER")
NEON_PASSWORD = _clave("NEON_PASSWORD")
NEON_SSL_MODE = _clave("NEON_SSL_MODE") or "require"


def _armar_url_postgres():
    """Arma la cadena de conexión con las variables NEON_*. Vacía si falta
    alguna obligatoria (database.conectar() avisa cuál)."""
    if not (NEON_HOST and NEON_DATABASE and NEON_USER and NEON_PASSWORD):
        return ""
    from urllib.parse import quote
    return (f"postgresql://{quote(NEON_USER, safe='')}:{quote(NEON_PASSWORD, safe='')}"
            f"@{NEON_HOST}/{quote(NEON_DATABASE, safe='')}?sslmode={NEON_SSL_MODE}")


DATABASE_URL = _armar_url_postgres()

# LLM que convierte el tema escrito en la interfaz web en cadenas de búsqueda
# (generar_cadenas.py): Nemotron en build.nvidia.com (el mismo que usa
# ../procesamiento). En ../.env: NVIDIA_API_KEY. Si no responde, la interfaz
# arma cadenas básicas con las palabras del tema y lo avisa.
NVIDIA_API_KEY = _clave("NVIDIA_API_KEY")
NVIDIA_PARSE_API_KEY = _clave("NVIDIA_PARSE_API_KEY")
NVIDIA_MODELO = "nvidia/nemotron-3.5-super-vl-120b-a12b"
NVIDIA_URL_CHAT = "https://integrate.api.nvidia.com/v1/chat/completions"
NVIDIA_URL_PARSE = "https://ai.api.nvidia.com/v1/retrieval/nvidia/nemotron-3.5-parse/parse"
