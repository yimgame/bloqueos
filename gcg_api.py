# -*- coding: utf-8 -*-
"""Consulta a la interfaz WS Trabajador de GCG Control (ver gcg/Trabajador.pdf).

GET https://api.gcgevolution.com/interfaces/api/{API_TOKEN}/trabajador/{DNI}
Devuelve, entre otras cosas, "documentos": [{nombre, fechaVto, estado}, ...] para
ese trabajador. Para sus propios documentos (no los del contratista), "nombre"
es el número de documento del catálogo de GCG con 3 dígitos (ej. "010"), no un
texto — por eso el mapeo se hace por número (ver gcg/criticos.xlsx y la columna
"Nº GCG" en Configuración → Documentos), no por nombre.
"""
import os
import re

import requests

import db

_ENV_PATH = os.path.join(os.path.dirname(__file__), "gcg", ".env")
_CLAVES_API_KEY_ENV = ("api_key", "api_ke", "apikey", "token", "api_token")

BASE_URL = "https://api.gcgevolution.com/interfaces/api/{api_key}/trabajador/{dni}"


def _cargar_api_key_env():
    """Lee la API key de gcg/.env (bootstrap inicial, antes de migrarla a la DB)."""
    if not os.path.exists(_ENV_PATH):
        return None
    with open(_ENV_PATH, "r", encoding="utf-8") as f:
        for linea in f:
            linea = linea.strip()
            if not linea or linea.startswith("#") or "=" not in linea:
                continue
            clave, _, valor = linea.partition("=")
            if clave.strip().lower() in _CLAVES_API_KEY_ENV:
                return valor.strip().strip('"').strip("'")
    return None


def _api_key():
    """La API key vive cifrada en la DB. Si todavía no se cargó ahí pero existe en
    gcg/.env, se migra automáticamente (se guarda cifrada en la DB) la primera vez."""
    clave_db = db.get_gcg_api_key()
    if clave_db:
        return clave_db
    clave_env = _cargar_api_key_env()
    if clave_env:
        db.set_gcg_api_key(clave_env)
        return clave_env
    return None


def api_key_configurada():
    return bool(_api_key())


class GCGError(RuntimeError):
    """Error al consultar GCG con un mensaje para mostrar: NUNCA lleva la URL (la URL tiene la API key)."""


def consultar_trabajador(dni, timeout=15):
    """Devuelve el JSON de GCG para ese DNI. Lanza GCGError (mensaje sin la API key) si no se puede consultar.
    Los errores de requests traen la URL completa, con la key adentro: no se muestran ni se encadenan (from None)."""
    api_key = _api_key()
    if not api_key:
        raise GCGError("No hay API key de GCG cargada (Configuración → GCG).")
    url = BASE_URL.format(api_key=api_key, dni=dni)
    try:
        resp = requests.get(url, headers={"Accept": "application/json"}, timeout=timeout)
    except requests.Timeout:
        raise GCGError("GCG no respondió a tiempo. Probá de nuevo en un rato.") from None
    except requests.RequestException:
        raise GCGError("No se pudo conectar con GCG (sin red o GCG caído).") from None
    if resp.status_code == 404:
        raise GCGError(f"GCG respondió 404: el DNI {dni} no figura en GCG (o la API key no es válida).")
    if resp.status_code in (401, 403):
        raise GCGError(f"GCG rechazó la consulta ({resp.status_code}): revisá la API key en Configuración → GCG.")
    if resp.status_code >= 400:
        raise GCGError(f"GCG respondió {resp.status_code} al consultar el DNI {dni}.")
    try:
        return resp.json()
    except ValueError:
        raise GCGError("GCG devolvió una respuesta que no se puede leer.") from None


_URL_CON_KEY = re.compile(r"(interfaces/api/)[^/\s'\"]+", re.I)


def ocultar_key(texto):
    """Tapa la API key si aparece en un texto (por las dudas: logs viejos, errores de otras librerías)."""
    if not texto:
        return texto
    s = _URL_CON_KEY.sub(r"\1***", str(texto))
    try:
        k = _api_key()
    except Exception:                       # noqa: BLE001
        k = None
    return s.replace(k, "***") if k and len(k) >= 8 else s


def _fecha(valor):
    """La API devuelve las fechas como 'DD-MM-AAAA'; las mostramos como 'DD/MM/AAAA'."""
    if not valor:
        return None
    return str(valor).replace("-", "/")


def _docs_por_numero(data):
    return {str(d.get("nombre") or "").strip().lstrip("0") or "0": d for d in (data.get("documentos") or [])}


def documentos_aplicables(data, documentos_control):
    """Los documentos críticos que se le controlan a este trabajador según su país
    (campo "iso" de la respuesta, ej. "AR", "BO")."""
    iso = (data.get("iso") or "").strip() or None
    return [d for d in documentos_control if db.documento_aplica_a_pais(d, iso)]


def evaluar_criticos(data, documentos_control):
    """Para cada documento crítico activo que aplica al país del trabajador (con su
    Nº GCG mapeado), busca su estado en la respuesta de GCG. Devuelve una lista de
    dicts: {nombre, numero, encontrado, estado (bool|None), fecha}."""
    docs_api = _docs_por_numero(data)
    detalle = []
    for doc in documentos_aplicables(data, documentos_control):
        numero = doc.get("gcg_doc_numero")
        if not numero:
            detalle.append({"nombre": doc["nombre"], "numero": None, "encontrado": False, "estado": None, "fecha": None})
            continue
        d = docs_api.get(str(int(numero)))
        detalle.append({
            "nombre": doc["nombre"],
            "numero": numero,
            "encontrado": d is not None,
            "estado": bool(d.get("estado")) if d else None,
            "fecha": _fecha(d.get("fechaVto")) if d else None,
        })
    return detalle


# Campo "situacion" de la API (lo crucé con la columna "Situacion" del exportado).
SITUACION_ACTIVO = 1
SITUACION_INACTIVO = 2
SITUACION_BAJA = 3


def es_baja(data):
    """True si el trabajador figura "Dado de baja" en GCG: ya no trabaja más, se
    lo mantiene bloqueado aunque tenga los documentos al día."""
    try:
        return int(data.get("situacion")) == SITUACION_BAJA
    except (TypeError, ValueError):
        return False


def habilitado_gcg(data):
    """El "verde" de GCG para el trabajador en sí (campo "estadoHabilitacion").
    No se usa "habilitado", que es la habilitación final y también se cae si la
    empresa contratista tiene algo vencido (ej. Inscripción en ARCA)."""
    return str(data.get("estadoHabilitacion") or "").strip().lower() == "habilitado"


def critico_ok(d, habilitado):
    """Un crítico (ver evaluar_criticos) está OK si figura vigente, o si no
    figura en GCG pero GCG lo da por habilitado en general (si GCG no se lo
    pide, no lo bloqueamos por eso). Un vencido nunca está OK, y uno sin Nº GCG
    mapeado tampoco (ni se llegó a mirar)."""
    if d["estado"]:
        return True
    return habilitado and d["numero"] and not d["encontrado"]


def faltantes(data, criticos):
    """Los críticos que impiden liberar (ver critico_ok)."""
    habilitado = habilitado_gcg(data)
    return [d for d in criticos if not critico_ok(d, habilitado)]


def documentos_criticos_verdes(data, numeros_documentos_criticos):
    """True si TODOS los documentos críticos (identificados por su número de GCG)
    aparecen en la respuesta con estado=true (no vencido). Uno que no aparece
    se acepta sólo si GCG da al trabajador por habilitado en general. Si alguno
    figura vencido, o falta y GCG no lo habilita, False. Un dado de baja nunca."""
    if not numeros_documentos_criticos or es_baja(data):
        return False
    docs_api = _docs_por_numero(data)
    habilitado = habilitado_gcg(data)
    for numero in numeros_documentos_criticos:
        d = docs_api.get(str(int(numero)))
        if d is None:
            if not habilitado:
                return False
        elif not d.get("estado"):
            return False
    return True


def listar_todos_los_documentos(data, catalogo):
    """Todos los documentos del trabajador (no sólo los críticos), con su nombre
    traducido usando el catálogo {numero: descripcion}. Si el código no está en
    el catálogo, se muestra tal cual vino."""
    filas = []
    for d in data.get("documentos") or []:
        codigo = str(d.get("nombre") or "").strip()
        numero = int(codigo) if codigo.isdigit() else None
        nombre = catalogo.get(numero, codigo) if numero is not None else codigo
        filas.append({
            "numero": numero,
            "nombre": nombre,
            "estado": bool(d.get("estado")),
            "fecha": _fecha(d.get("fechaVto")),
        })
    filas.sort(key=lambda f: f["nombre"])
    return filas
