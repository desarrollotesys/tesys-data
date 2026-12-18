#!/usr/bin/env python3
"""Concilia los archivos AFIP de exportación (zR1 cabeceras, zR5 ítems) contra lo cargado en la base local.

Para cada carga promovida en ingest.carga_control (kind = exportacion) toma el archivo EXACTO que se cargó
(nombre_origen) y verifica:
  1. el archivo existe y su SHA256 (los 64 caracteres) coincide con el registrado al cargarlo; si hay más de una
     carga promovida del mismo mes y archivo, el linaje es ambiguo y el archivo no se concilia;
  2. totales por archivo: filas, despachos y FOB de zR1 (fob_monto, en la moneda de cada despacho: control
     técnico, no es USD) y filas y FOB USD de zR5, contra las filas con ese mes_archivo;
  3. ítem por ítem (despacho + ítem): FOB USD del zR5 contra la base. Las claves repetidas en el archivo se
     comprueban contra la regla del cargador (ítems de exportación: se conserva la PRIMERA ocurrencia). Las claves
     que en la base aparecen con dos fechas no se pueden conciliar y cuentan como DIFERENCIA.
  4. subítem por subítem (zR9, despacho + ítem + subítem): FOB contra exportacion_subitems; y AVISO de los ítems
     cuyos subítems no suman el FOB en divisa del ítem en el propio archivo de AFIP (diferencia de fuente).
Los importes deben tener formato AFIP (dígitos con un separador decimal '.' o ','); vacíos, inválidos o columnas
faltantes se informan con archivo, fila y campo (nunca se convierten en cero).
INFOAR histórico 202401 y 202402: en modo completo, valida los tres originales, las cuatro tablas y los
rechazos. La cabecera sin identificador de febrero se mantiene como DIFERENCIA. En rápido queda NO_EVALUADO.

Estados de cada control: OK, DIFERENCIA, AVISO (informativo), NO_APLICA, NO_EVALUADO.
Códigos de salida: 0 todo conciliado; 1 hay diferencias; 2 nada que conciliar (rango sin datos, o solo NO_APLICA);
3 con --estricto, quedó algo NO_EVALUADO (p. ej. la parte INFOAR de un mes mixto).

Con --estricto, --hasta es obligatorio (así se detecta también la falta del último mes esperado) y se exige carga
promovida y cabeceras en cada mes desde --desde (202401 por defecto) hasta --hasta. Sin datos en todo el intervalo
se devuelve 2.
Instantánea común (M13): todas las consultas de una corrida leen la MISMA instantánea de la base. Una transacción
REPEATABLE READ READ ONLY queda abierta durante toda la corrida, exporta su snapshot y cada consulta lo importa. Una
publicación concurrente no puede mezclar generaciones; si la transacción exportadora se pierde, la corrida aborta.
Solo lee. Uso:
    python3 conciliar_exportacion_crudos.py [--desde 202401] [--hasta 202611] [--raiz DIR] [--salida informe.csv] [--rapido] [--estricto]
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import subprocess
import sys
import threading
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

RAIZ_DEFECTO = Path.home() / "Code" / "Tesys" / "tesys-data" / "data" / "mensuales"
EXCEPCIONES_DEFECTO = Path(__file__).with_name("excepciones_origen.json")
CAMPOS_EXCEPCION = {"id", "periodo", "tipo", "fuente", "sha256", "linea", "campo", "motivo", "crudo",
                    "justificacion", "aprobado"}
CAMPOS_CORRECCION = {"corregido_en", "despacho_id", "fecha_oficializacion", "fob_esperado", "divisa_esperada"}
# Opcional, solo junto con una corrección: el subítem que la versión vigente tiene que traer (ítem, subítem, detalle).
CAMPO_SUBITEM = "subitem_esperado"
CLAVE_DEFECTO = ("periodo", "tipo", "fuente", "sha256", "linea", "campo", "motivo", "crudo")


def _clave_defecto(e):
    return tuple(e[k] for k in CLAVE_DEFECTO)


def cargar_excepciones(ruta: Path) -> list[dict]:
    """A34: defectos de origen aprobados uno por uno. Cada excepción vale solo para un registro exacto: período, tipo,
    fuente, SHA256 del archivo (o la huella combinada INFOAR), línea, campo, motivo y texto crudo completo. Si además
    declara `corregido_en`, la versión vigente del despacho tiene que venir de ese archivo posterior con el FOB y la divisa declarados."""
    lista = json.loads(ruta.read_text(encoding="utf-8"))
    if not isinstance(lista, list):
        raise ValueError(f"{ruta.name}: se espera una lista")
    ids, defectos = set(), set()
    for e in lista:
        if not isinstance(e, dict):
            raise ValueError(f"{ruta.name}: excepción que no es un objeto")
        faltan, sobran = CAMPOS_EXCEPCION - e.keys(), e.keys() - CAMPOS_EXCEPCION - CAMPOS_CORRECCION - {CAMPO_SUBITEM}
        correccion = CAMPOS_CORRECCION & e.keys()
        if faltan or sobran or correccion not in (set(), CAMPOS_CORRECCION) or (CAMPO_SUBITEM in e and not correccion):
            raise ValueError(f"{ruta.name} {e.get('id')}: campos faltantes {sorted(faltan)}, sobrantes {sorted(sobran)} "
                             f"o corrección incompleta {sorted(correccion)}")
        if any(not isinstance(v, str) for k, v in e.items() if k not in ("linea", CAMPO_SUBITEM)) or not e["id"].strip():
            raise ValueError(f"{ruta.name}: se requiere id no vacío y texto salvo en linea")
        sub = e.get(CAMPO_SUBITEM)
        if CAMPO_SUBITEM in e and not (isinstance(sub, list) and len(sub) == 3 and all(isinstance(x, str) for x in sub)
                                       and re.fullmatch(r"[0-9]{4}", sub[0]) and re.fullmatch(r"[0-9]{4}", sub[1])
                                       and sub[2].strip()):
            raise ValueError(f"{ruta.name} {e['id']}: {CAMPO_SUBITEM} debe ser [ítem, subítem, detalle]")
        for campo in ("aprobado", "fecha_oficializacion"):
            if campo in e:
                try:
                    fecha = date.fromisoformat(e[campo])
                except ValueError as exc:
                    raise ValueError(f"{ruta.name} {e['id']}: fecha inválida en {campo}") from exc
                if fecha.isoformat() != e[campo]:
                    raise ValueError(f"{ruta.name} {e['id']}: {campo} debe tener formato AAAA-MM-DD")
        if e["id"] in ids:
            raise ValueError(f"{ruta.name}: id repetido {e['id']}")
        ids.add(e["id"])
        if not (re.fullmatch(r"20[0-9]{2}(0[1-9]|1[0-2])", e["periodo"]) and e["tipo"] in ("zR1", "zR5", "zR8", "zR9")
                and e["fuente"] in ("mes", "infoar") and re.fullmatch(r"[0-9a-f]{64}", e["sha256"])
                and type(e["linea"]) is int and e["linea"] > 0 and e["crudo"] and e["justificacion"].strip()):
            raise ValueError(f"{ruta.name} {e['id']}: valores inválidos")
        if correccion and not (re.fullmatch(r"[0-9A-Z]{16}", e["despacho_id"]) and e["despacho_id"] in e["crudo"]
                               and re.fullmatch(r"20[0-9]{2}(0[1-9]|1[0-2])", e["corregido_en"])
                               and e["corregido_en"] > e["periodo"] and
                               re.fullmatch(r"[0-9]+[.][0-9]{2}", e["fob_esperado"])
                               and re.fullmatch(r"[A-Z]{3}", e["divisa_esperada"])):
            raise ValueError(f"{ruta.name} {e['id']}: corrección inválida")
        # A50: un subítem huérfano solo se exceptúa con evidencia posterior verificable (corrección y subítem esperado).
        # Una dispensa sin evidencia tendría que ser otra clase de regla, explícita y revisada aparte.
        if (e["tipo"], e["fuente"], e["campo"]) == ("zR9", "mes", "item") and not (correccion and CAMPO_SUBITEM in e):
            raise ValueError(f"{ruta.name} {e['id']}: un huérfano zR9 requiere corrección y {CAMPO_SUBITEM}")
        clave = _clave_defecto(e)
        if clave in defectos:
            raise ValueError(f"{ruta.name} {e['id']}: defecto duplicado")
        defectos.add(clave)
    return lista


class Excepciones:
    def __init__(self, lista: list[dict], consultar):
        self.lista, self.consultar, self.usadas = lista, consultar, set()

    def buscar(self, periodo, tipo, fuente, sha, linea, campo, motivo, crudo):
        """(id, "") si el registro coincide exactamente con una excepción vigente; (None, motivo) si no."""
        clave = (periodo, tipo, fuente, sha, linea, campo, motivo, crudo)
        for e in self.lista:
            if clave != _clave_defecto(e):
                continue
            if "corregido_en" in e:
                vigente = self.consultar(
                    "COPY (SELECT v.mes_archivo, v.fecha_oficializacion, d.fob_monto, d.fob_divisa "
                    "FROM exportacion_version_vigente v "
                    "LEFT JOIN exportacion_despachos d USING (despacho_id, fecha_oficializacion, mes_archivo) "
                    f"WHERE v.despacho_id = '{e['despacho_id']}') TO STDOUT WITH (FORMAT csv);")
                if (len(vigente) != 1 or len(vigente[0]) != 4
                        or vigente[0][:2] != [e["corregido_en"], e["fecha_oficializacion"]]
                        or not vigente[0][2] or Decimal(vigente[0][2]) != Decimal(e["fob_esperado"])
                        or vigente[0][3] != e["divisa_esperada"]):
                    return None, f"{e['id']}: la versión vigente no es la corrección declarada ({vigente})"
                if CAMPO_SUBITEM in e:
                    item, sub, detalle = e[CAMPO_SUBITEM]
                    filas = self.consultar(
                        "COPY (SELECT s.detalle_completo FROM exportacion_subitems s JOIN exportacion_version_vigente v "
                        "USING (despacho_id, fecha_oficializacion, mes_archivo) "
                        f"WHERE s.despacho_id = '{e['despacho_id']}' AND s.item_id = '{item}' AND s.subitem_id = '{sub}') "
                        "TO STDOUT WITH (FORMAT csv);")
                    if filas != [[detalle]]:
                        return None, (f"{e['id']}: la versión vigente no trae el subítem {item}/{sub} con el detalle "
                                      f"declarado ({filas})")
            self.usadas.add(e["id"])
            return e["id"], ""
        return None, ""


def _lineas_fisicas(ruta: Path, numeros: set[int]) -> dict[int, str]:
    """Texto crudo de las líneas pedidas (latin-1, sin fin de línea)."""
    salida = {}
    with ruta.open("rb") as f:
        for n, linea in enumerate(f, start=1):
            if n in numeros:
                salida[n] = linea.decode("latin-1").rstrip("\r\n")
                if len(salida) == len(numeros):
                    break
    return salida
CONTENEDOR = "postgres_tesys"
BASE = "comercio_exterior_argentina"
CENTAVO = Decimal("0.01")
# Formato AFIP: dígitos con a lo sumo un separador decimal ('.' en v1, ',' en v0tab). Sin miles, exponentes ni '_'.
PATRON_IMPORTE = re.compile(r"[+-]?[0-9]+(?:[.,][0-9]+)?")
# Regla del cargador para ítems de exportación duplicados en el archivo (loader.EXPORT_ITEMS, on_conflict="nothing").
CONSERVA_PRIMERA = True


_GUARDA_INSTANTANEA = threading.Lock()
_INSTANTANEA: str | None = None   # id del snapshot exportado mientras corre abrir_instantanea()
PATRON_SNAPSHOT = re.compile(r"[0-9A-F]+-[0-9A-F]+-[0-9]+")


def _comando_psql() -> list[str]:
    return ["docker", "exec", "-i", CONTENEDOR, "psql", "-X", "-U", "postgres", "-d", BASE, "-qAt",
            "-v", "ON_ERROR_STOP=1"]


def psql(sql: str) -> list[list[str]]:
    entrada = "SET max_parallel_workers_per_gather = 0;\n"
    if _INSTANTANEA:
        entrada += ("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
                    f"SET TRANSACTION SNAPSHOT '{_INSTANTANEA}';\n{sql}\nCOMMIT;\n")
    else:
        entrada += sql
    res = subprocess.run(_comando_psql(), input=entrada, capture_output=True, text=True, check=True)
    return list(csv.reader(res.stdout.splitlines()))


@contextmanager
def abrir_instantanea():
    """M13: abre la transacción exportadora y deja su snapshot para todas las consultas de psql(). Una sola por
    proceso: el id es global. A56: el candado se toma de forma atómica, así que tampoco entran dos hilos."""
    if not _GUARDA_INSTANTANEA.acquire(blocking=False):
        raise RuntimeError("ya hay una instantánea abierta en este proceso: no se anidan corridas")
    try:
        with _abrir_instantanea_interna() as sid:
            yield sid
    finally:
        _GUARDA_INSTANTANEA.release()


@contextmanager
def _abrir_instantanea_interna():
    global _INSTANTANEA
    proc = subprocess.Popen(_comando_psql(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        proc.stdin.write("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\nSELECT pg_export_snapshot();\n")
        proc.stdin.flush()
        sid = proc.stdout.readline().strip()
        if not PATRON_SNAPSHOT.fullmatch(sid):
            raise RuntimeError(f"no se pudo exportar la instantánea de la base: {sid!r}")
        _INSTANTANEA = sid
        print(f"instantánea común de la base: {sid}", file=sys.stderr)
        yield sid
    finally:
        _INSTANTANEA = None
        try:
            proc.stdin.write("COMMIT;\n")
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()


@dataclass
class Lectura:
    filas: int = 0
    ids: set = field(default_factory=set)
    fob: Decimal = Decimal(0)
    meses_fecha: Counter = field(default_factory=Counter)
    ocurrencias: dict = field(default_factory=lambda: defaultdict(list))   # clave -> [(fila, fob, divisa|cantidad)]
    divisas: dict = field(default_factory=dict)                            # zR1: despacho -> moneda del FOB
    fechas: dict = field(default_factory=lambda: defaultdict(set))         # zR1: despacho -> fechas AAAA-MM-DD
    problemas: list = field(default_factory=list)                          # (fila, campo, motivo)


def _importe(texto: str) -> Decimal:
    """Importe AFIP: '1234.56' (v1) o '1234,56' (v0tab). Vacío o con otro formato → ValueError (nunca cero)."""
    valor = texto.strip()
    if not valor:
        raise ValueError("vacío")
    if not PATRON_IMPORTE.fullmatch(valor):
        raise ValueError(f"formato inválido {texto!r}")
    return Decimal(valor.replace(",", "."))


def _fecha_iso(fecha: str) -> str | None:
    """dd/mm/aa, dd/mm/aaaa o aaaa-mm-dd -> aaaa-mm-dd (como fecha_oficializacion en la base)."""
    if len(fecha) >= 8 and fecha[2] == "/":
        anio = fecha[6:]
        return f"{'20' + anio if len(anio) == 2 else anio}-{fecha[3:5]}-{fecha[0:2]}"
    if len(fecha) >= 10 and fecha[4] == "-":
        return fecha[:10]
    return None


def _mes(fecha: str) -> str:
    """dd/mm/aa, dd/mm/aaaa o aaaa-mm-dd -> aaaa-mm."""
    if len(fecha) >= 8 and fecha[2] == "/":
        anio = fecha[6:]
        return f"{'20' + anio if len(anio) == 2 else anio}-{fecha[3:5]}"
    if len(fecha) >= 7 and fecha[4] == "-":
        return fecha[:7]
    return "?"


def _filas(ruta: Path):
    """(número de fila, campos). Detecta separador '|' (v1) o tabulador (v0tab) y salta el encabezado."""
    with ruta.open(encoding="latin-1", newline="") as f:
        primera = f.readline()
        f.seek(0)
        sep = "\t" if "\t" in primera and "|" not in primera else "|"
        for n, fila in enumerate(csv.reader(f, delimiter=sep, quotechar='"'), start=1):
            fila = [c.strip() for c in fila]
            if not fila or not fila[0]:
                continue
            if n == 1 and fila[0].upper() == "DESPACHO":
                continue
            yield n, fila


def leer(ruta: Path, tipo: str, detalle: bool) -> Lectura:
    """zR1: FOB de cabecera (campo 11). zR5: FOB USD (campo 10) y FOB en divisa (campo 11) por ítem.
    zR9: FOB del subítem (campo 6, en la divisa del despacho) y cantidad (campo 5)."""
    lec = Lectura()
    col_fob = {"zR1": 10, "zR5": 9, "zR9": 5}[tipo]
    for n, f in _filas(ruta):
        lec.filas += 1
        lec.ids.add(f[0])
        if tipo == "zR1":
            lec.meses_fecha[_mes(f[1]) if len(f) > 1 else "?"] += 1
            if len(f) > 7:
                lec.divisas.setdefault(f[0], f[7])
            if len(f) > 1 and _fecha_iso(f[1]):
                lec.fechas[f[0]].add(_fecha_iso(f[1]))
        if len(f) <= col_fob:
            lec.problemas.append((n, f"campo {col_fob + 1}", f"faltan columnas ({len(f)})"))
            continue
        try:
            fob = _importe(f[col_fob])
        except ValueError as e:
            lec.problemas.append((n, f"campo {col_fob + 1}", str(e)))
            continue
        lec.fob += fob
        if tipo == "zR5" and detalle:
            try:
                divisa = _importe(f[10]) if len(f) > 10 else None
            except ValueError as e:
                lec.problemas.append((n, "campo 11", str(e)))
                divisa = None
            lec.ocurrencias[(f[0], f[1])].append((n, fob, divisa))
        elif tipo == "zR9" and detalle:
            try:
                cantidad = _importe(f[4])
            except ValueError as e:
                lec.problemas.append((n, "campo 5", str(e)))
                continue
            lec.ocurrencias[(f[0], f[1], f[2])].append((n, fob, cantidad))
    return lec


def sha256(ruta: Path) -> str:
    h = hashlib.sha256()
    with ruta.open("rb") as f:
        for bloque in iter(lambda: f.read(1 << 20), b""):
            h.update(bloque)
    return h.hexdigest()


def _periodo_de_carpeta(ruta: Path) -> str | None:
    """'…/202408Expo (2)/202408Expo/zR1.txt' -> '202408' (la carpeta *Expo más cercana)."""
    for parte in [ruta.parent, *ruta.parent.parents]:
        m = re.match(r"(\d{6})Expo", parte.name)
        if m:
            return m.group(1)
    return None


def _conciliar_subitems(mes, items, subitems, mixto: bool, anotar, divisas=None, fechas=None,
                        exceptuar=None, ruta=None, sha=None) -> None:
    """zR9 contra exportacion_subitems (clave despacho + ítem + subítem; FOB y cantidad; un NULL en la base es un
    error, no se salta), y aviso de ítems cuyos subítems no suman el FOB en divisa del ítem en el propio archivo de
    AFIP (diferencia de fuente, no de carga), agrupado por moneda y por si afecta a la versión vigente."""
    filas_base: dict[tuple, list] = defaultdict(list)
    for despacho, item, sub, fob, cant in psql(
            "COPY (SELECT despacho_id, item_id, subitem_id, fob_dolar_subitem, cantidad_unidades_subitem "
            f"FROM exportacion_subitems WHERE mes_archivo = '{mes}') TO STDOUT WITH (FORMAT csv);"):
        filas_base[(despacho, item, sub)].append((Decimal(fob) if fob else None, Decimal(cant) if cant else None))
    ambiguas = {k for k, v in filas_base.items() if len(v) > 1}
    huerfanos = [k for k in subitems if (k[0], k[1]) not in items]   # sin ítem en zR5: el cargador los rechaza (FK)
    faltan = [k for k in subitems if k not in filas_base and (k[0], k[1]) in items]
    anotar(mes, "subítems faltantes en base", len(faltan), 0, " ".join("/".join(k) for k in faltan[:5]))
    for pos, nombre in ((0, "FOB"), (1, "cantidad")):
        errores = []
        for k, oc in subitems.items():
            if k not in filas_base or k in ambiguas:
                continue
            esperado = oc[0 if CONSERVA_PRIMERA else -1][pos + 1]
            actual = filas_base[k][0][pos]
            # FOB: escala 2, tolerancia menor a un centavo. Cantidad: escala 3, igualdad exacta (A41).
            if actual is None or (actual != esperado if pos == 1 else abs(actual - esperado) >= CENTAVO):
                errores.append(k)
        anotar(mes, f"subítems con {nombre} nulo o distinto", len(errores), 0,
               " ".join("/".join(k) for k in errores[:5]))
    anotar(mes, "subítems sin conciliar (dos fechas en base)", len(ambiguas), 0)
    # A34: un subítem sin ítem es una fila que el cargador rechazó por FK. Bloquea salvo excepción exacta por línea.
    lineas = sorted((n, k) for k in huerfanos for n, *_ in subitems[k])
    crudos = _lineas_fisicas(ruta, {n for n, _ in lineas}) if lineas and ruta else {}
    restantes = []
    for n, k in lineas:
        motivo = f"subítem sin ítem en zR5: ítem {k[1]!r}"
        exc_id, nota = exceptuar(mes, "zR9", "mes", sha, n, "item", motivo, crudos.get(n)) if exceptuar else (None, "")
        if exc_id:
            anotar(mes, "subítem sin ítem en zR5", detalle=f"fila {n} {'/'.join(k)}; defecto de origen exceptuado "
                   f"{exc_id}", estado="AVISO")
        else:
            restantes.append(f"fila {n} {'/'.join(k)}" + (f" ({nota})" if nota else ""))
    if restantes:
        anotar(mes, "subítems sin ítem en zR5", len(restantes), 0,
               "rechazados por FK al cargar: " + "; ".join(restantes[:5]), estado="DIFERENCIA")
    if mixto:
        anotar(mes, "subítems sobrantes en base", detalle="fuente mixta", estado="NO_APLICA")
    else:
        sobran = [k for k in filas_base if k not in subitems]
        anotar(mes, "subítems sobrantes en base", len(sobran), 0, " ".join("/".join(k) for k in sobran[:5]))
    # Suma de subítems contra el FOB en divisa del ítem (zR5 campo 11), con medio centavo de tolerancia por subítem.
    # Misma regla que la descarga: el subítem '0000' no reparte (la descarga usa el FOB del ítem), así que se excluye.
    suma = defaultdict(lambda: [Decimal(0), 0])
    for (d, i, sub), oc in subitems.items():
        if sub == "0000":
            continue
        suma[(d, i)][0] += oc[0 if CONSERVA_PRIMERA else -1][1]
        suma[(d, i)][1] += 1
    no_suman = []
    for clave, (total, n) in suma.items():
        oc = items.get(clave)
        divisa = oc[0 if CONSERVA_PRIMERA else -1][2] if oc else None
        if divisa is not None and abs(total - divisa) > Decimal("0.005") * n:
            no_suman.append((clave, divisa, total))
    if no_suman:
        # Versión vigente por despacho y FECHA exacta: si el archivo trae el despacho con dos fechas, no se puede
        # atribuir el ítem a una versión (los ítems del zR5 no traen la fecha de su cabecera) y se cuenta aparte.
        vigentes = {(r[0], r[1]) for r in psql(
            "COPY (SELECT despacho_id, fecha_oficializacion FROM exportacion_version_vigente "
            f"WHERE mes_archivo = '{mes}') TO STDOUT WITH (FORMAT csv);")}
        por_moneda = defaultdict(lambda: [0, 0, 0, Decimal(0)])   # moneda -> [ítems, vigentes, ambiguos, neto]
        for (d, i), dv, t in no_suman:
            g = por_moneda[(divisas or {}).get(d, "?")]
            g[0] += 1
            fs = (fechas or {}).get(d, set())
            if len(fs) == 1:
                g[1] += (d, next(iter(fs))) in vigentes
            else:
                g[2] += 1
            g[3] += t - dv
        resumen = "; ".join(f"{m}: {n} ítems ({v} en la versión vigente" + (f", {a} sin fecha única" if a else "")
                            + f"), neto {neto} {m}" for m, (n, v, a, neto) in sorted(por_moneda.items()))
        anotar(mes, "subítems que no suman el ítem (AFIP), por moneda", detalle=resumen, estado="AVISO")
        ejemplos = " ".join(f"{'/'.join(k)}:{dv}≠{t}" for k, dv, t in sorted(no_suman, key=lambda x: -abs(x[1] - x[2]))[:5])
        anotar(mes, "subítems que no suman el ítem (AFIP), ejemplos",
               detalle=f"{len(no_suman)} ítems (importes en la moneda de cada despacho, no USD): {ejemplos}",
               estado="AVISO")


def _cobertura_lista(mes: str, raiz: Path, anotar) -> None:
    """Alerta de cobertura con la lista ExpoMesAAAA.txt que llega con los zR (despachos oficializados en el mes).

    Verificado en 20 listas (2024-2026): todos sus despachos están en la base y el 99,6 % en el zR1 del mismo mes; la
    lista excluye anulados y trae despachos cuya fecha cambió a otro mes. NO certifica ítems ni FOB (es una lista de
    despachos) y no llega todos los meses. Un despacho de la lista que falta en el zR1 del mes pero aparece en un
    archivo posterior es AVISO; si no aparece en ningún archivo cargado es DIFERENCIA cuando ya hay meses posteriores,
    o AVISO pendiente si es el último mes cargado."""
    carpeta_mes = next(iter(sorted((raiz / mes[:4]).glob(f"{mes[4:]}_*"))), None)
    listas = sorted(carpeta_mes.glob("raw/**/Expo*.txt")) if carpeta_mes else []
    if not listas:
        anotar(mes, "lista Expo del mes", detalle="no llegó lista ExpoMesAAAA.txt", estado="NO_APLICA")
        return
    contenidos = {p.read_bytes() for p in listas}
    if len(contenidos) > 1:
        anotar(mes, "lista Expo del mes", detalle=f"{len(listas)} listas distintas: {', '.join(map(str, listas))}",
               estado="DIFERENCIA")
        return
    with listas[0].open(encoding="latin-1", newline="") as f:
        lector = csv.reader(f, delimiter="\t")
        filas, inicios = [], []
        # line_num indica la última línea consumida, incluso en campos multilínea.
        inicio = 1
        for fila in lector:
            filas.append(fila)
            inicios.append(inicio)
            inicio = lector.line_num + 1
    # Tres variantes reales: encabezado "Declaracion…" (la mayoría), "Destinacion…" (ExpoMarzoAbril2024) y SIN
    # encabezado (ExpoAgosto2024: la primera fila ya es un despacho; descartarla perdía un despacho).
    primera = (filas[0][0].strip() if filas and filas[0] else "")
    patron = re.compile(r"[0-9]{5}[A-Z0-9]{4}[0-9]{6}[A-Z0-9]")
    if patron.fullmatch(primera.upper()):
        desde = 0
    elif primera.casefold() in {"declaracion", "declaración", "destinacion", "destinación"}:
        desde = 1
    else:
        anotar(mes, "lista Expo inválida", detalle=f"{listas[0].name}: primera fila inesperada {filas[0][:3] if filas else []}",
               estado="DIFERENCIA")
        return
    ids = set()
    invalidas = []
    for n, fila in zip(inicios[desde:], filas[desde:], strict=True):
        if not any(campo.strip() for campo in fila):
            continue
        codigo = fila[0].strip().upper()
        if not patron.fullmatch(codigo):
            invalidas.append(n)
        else:
            ids.add(codigo)
    if invalidas:
        anotar(mes, "identificador Expo inválido", len(invalidas), 0,
               f"{listas[0].name}, primeras filas: {invalidas[:10]}")
        if not ids:
            return
    if not ids:
        anotar(mes, "lista Expo vacía", detalle=listas[0].name, estado="DIFERENCIA")
        return
    en_mes = {r[0] for r in psql("COPY (SELECT DISTINCT despacho_id FROM exportacion_despachos "
                                 f"WHERE mes_archivo = '{mes}') TO STDOUT WITH (FORMAT csv);")}
    pendientes = sorted(ids - en_mes)
    if not pendientes:
        anotar(mes, "despachos de la lista Expo en el zR1 del mes", len(ids), len(ids), listas[0].name)
        return
    validos = [d for d in pendientes if re.fullmatch(r"[0-9A-Z]{16}", d)]
    lista_sql = ",".join(f"'{d}'" for d in validos) or "''"
    posteriores = {r[0] for r in psql(
        f"COPY (SELECT DISTINCT despacho_id FROM exportacion_despachos WHERE despacho_id IN ({lista_sql}) "
        f"AND mes_archivo > '{mes}') TO STDOUT WITH (FORMAT csv);")}
    hay_meses_posteriores = bool(psql(
        f"COPY (SELECT 1 FROM exportacion_despachos WHERE mes_archivo > '{mes}' LIMIT 1) TO STDOUT WITH (FORMAT csv);"))
    sin_explicar = [d for d in pendientes if d not in posteriores]
    if posteriores:
        anotar(mes, "despachos de la lista Expo en un archivo posterior",
               detalle=f"{len(posteriores)} de {len(ids)}: {' '.join(sorted(posteriores)[:5])}", estado="AVISO")
    if sin_explicar:
        anotar(mes, "despachos de la lista Expo sin cabecera", len(sin_explicar), 0,
               " ".join(sin_explicar[:5]), estado="DIFERENCIA" if hay_meses_posteriores else "AVISO")


def _meses(desde: str, hasta: str):
    """Intervalo inclusivo de meses AAAAMM ya validados."""
    anio, mes = int(desde[:4]), int(desde[4:])
    while (periodo := f"{anio:04d}{mes:02d}") <= hasta:
        yield periodo
        anio, mes = (anio + 1, 1) if mes == 12 else (anio, mes + 1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--desde", default="202401")
    ap.add_argument("--hasta", help="último período (obligatorio con --estricto; sin él, hasta 209912)")
    ap.add_argument("--raiz", type=Path, default=RAIZ_DEFECTO)
    ap.add_argument("--salida")
    ap.add_argument("--rapido", action="store_true", help="sin conciliación ítem por ítem")
    ap.add_argument("--excepciones", type=Path, default=EXCEPCIONES_DEFECTO,
                    help="defectos de origen aprobados (JSON); cada uno vale para un registro exacto")
    ap.add_argument("--estricto", action="store_true",
                    help="para publicar: si algo quedó NO_EVALUADO (p. ej. la parte INFOAR de un mes) sale con 3")
    args = ap.parse_args(argv)
    if args.hasta is None:
        if args.estricto:
            ap.error("--estricto requiere --hasta: el último mes esperado se indica, no se deduce de lo cargado")
        args.hasta = "209912"
    for valor in (args.desde, args.hasta):
        if not re.fullmatch(r"20[0-9]{2}(0[1-9]|1[0-2])", valor):
            ap.error(f"período inválido {valor!r}: se espera AAAAMM")
    if args.desde > args.hasta:
        ap.error("--desde es posterior a --hasta")
    try:
        excepciones = Excepciones(cargar_excepciones(args.excepciones), psql)
    except (OSError, ValueError) as exc:
        ap.error(f"excepciones de origen: {exc}")
    with abrir_instantanea():
        return _conciliar_rango(args, excepciones)


def _conciliar_rango(args, excepciones: Excepciones) -> int:
    cargas = psql(f"""
        COPY (SELECT periodo, archivo, sha256, nombre_origen
              FROM ingest.carga_control
              WHERE kind = 'exportacion' AND estado = 'promoted' AND periodo BETWEEN '{args.desde}' AND '{args.hasta}'
              ORDER BY 1, 2) TO STDOUT WITH (FORMAT csv);""")
    base_tot = {r[0]: r[1:] for r in psql(f"""
        COPY (SELECT d.mes_archivo, d.n, d.ids, d.fob, coalesce(i.n, 0), coalesce(i.fob, 0)
              FROM (SELECT mes_archivo, count(*) n, count(DISTINCT despacho_id) ids, coalesce(sum(fob_monto), 0) fob
                    FROM exportacion_despachos WHERE mes_archivo BETWEEN '{args.desde}' AND '{args.hasta}' GROUP BY 1) d
              LEFT JOIN (SELECT mes_archivo, count(*) n, sum(monto_fob_dolar) fob
                         FROM exportacion_items WHERE mes_archivo BETWEEN '{args.desde}' AND '{args.hasta}' GROUP BY 1) i
              USING (mes_archivo)) TO STDOUT WITH (FORMAT csv);""")}
    if not cargas and not base_tot:
        print(f"sin datos de exportación entre {args.desde} y {args.hasta}: nada que conciliar", file=sys.stderr)
        return 2

    informe = []   # (mes, control, estado, crudo, base, detalle)

    def anotar(mes, control, crudo=None, base=None, detalle="", estado=None):
        if estado is None:
            estado = "OK" if crudo == base else "DIFERENCIA"
        informe.append((mes, control, estado, crudo, base, detalle))

    fuentes: dict[str, set] = defaultdict(set)
    archivos: dict[tuple, list] = defaultdict(list)
    for periodo, archivo, sha, origen in cargas:
        # Verificar el nombre completo antes de considerar cubierta la fuente del mes.
        nombre = re.fullmatch(r"(zR[1589])\.(mes|infoar)", archivo)
        if not nombre:
            anotar(periodo, "archivo de carga no reconocido", detalle=repr(archivo), estado="DIFERENCIA")
            continue
        tipo, fuente = nombre.groups()
        fuentes[periodo].add(fuente)
        if fuente == "mes" and tipo in ("zR1", "zR5", "zR9"):
            archivos[(periodo, tipo)].append((sha, origen))
    for (periodo, tipo), lista in archivos.items():
        if len(lista) > 1:
            anotar(periodo, f"{tipo} cargas promovidas", len(lista), 1, "más de una carga promovida del mismo archivo")

    if args.estricto:
        for mes in _meses(args.desde, args.hasta):
            if mes not in fuentes or mes not in base_tot:
                anotar(mes, "mes obligatorio ausente", estado="DIFERENCIA",
                       detalle=f"carga promovida={mes in fuentes}, cabeceras={mes in base_tot}")

    usados = set()
    for mes in sorted(set(fuentes) | set(base_tot)):
        otras = sorted(fuentes.get(mes, set()) - {"mes"})
        if otras:
            anotar(mes, "fuente", detalle=f"también cargado desde {', '.join(otras)}", estado="AVISO")
        b = base_tot.get(mes)
        lect, huellas = {}, {}
        for tipo in ("zR1", "zR5", "zR9"):
            if not archivos.get((mes, tipo)):
                anotar(mes, f"{tipo} archivo", detalle="sin carga desde zR",
                       estado="NO_APLICA" if otras else "DIFERENCIA")
                continue
            if len(archivos[(mes, tipo)]) > 1:
                anotar(mes, f"{tipo} archivo", detalle="más de una carga promovida: linaje ambiguo, no se concilia",
                       estado="DIFERENCIA")
                continue
            sha_reg, origen = archivos[(mes, tipo)][0]
            ruta = args.raiz / origen
            usados.add(ruta.parent.resolve())
            if not ruta.exists():
                anotar(mes, f"{tipo} archivo", detalle=f"no existe {ruta}", estado="DIFERENCIA")
                continue
            # Se comparan los 64 caracteres; solo la presentación se acorta.
            calculado = sha256(ruta)
            huellas[tipo] = (ruta, calculado)
            anotar(mes, f"{tipo} sha256", calculado, sha_reg,
                   "" if calculado == sha_reg else f"registrado {sha_reg} calculado {calculado}")
            # zR5 y zR9 se deduplican siempre (también en --rapido) para comparar la misma población que la base.
            lect[tipo] = leer(ruta, tipo, detalle=tipo in ("zR5", "zR9"))
            problemas = lect[tipo].problemas
            crudos = _lineas_fisicas(ruta, {fila for fila, *_ in problemas}) if problemas else {}
            restantes = []
            for fila, campo, motivo in problemas:
                exc_id, nota = excepciones.buscar(mes, tipo, "mes", calculado, fila, campo, motivo, crudos.get(fila))
                if exc_id:
                    anotar(mes, f"{tipo} valor", detalle=f"{origen} fila {fila} {campo}: {motivo}; defecto de origen "
                           f"exceptuado {exc_id}", estado="AVISO")
                else:
                    restantes.append((fila, campo, motivo, nota))
            for fila, campo, motivo, nota in restantes[:20]:
                anotar(mes, f"{tipo} valor", detalle=f"{origen} fila {fila} {campo}: {motivo}" + (f"; {nota}" if nota else ""),
                       estado="DIFERENCIA")
            if len(restantes) > 20:
                anotar(mes, f"{tipo} valor", detalle=f"… y {len(restantes) - 20} problemas más",
                       estado="DIFERENCIA")
        if "zR1" in lect:
            meses = ", ".join(f"{k}:{v}" for k, v in sorted(lect["zR1"].meses_fecha.items()))
            print(f"{mes}  fechas en zR1 → {meses}")

        if mes in {"202401", "202402"} and not args.rapido:
            import runpy
            conciliar = runpy.run_path(str(Path(__file__).with_name("conciliar_infoar.py")))["conciliar"]
            try:
                conciliar(args.raiz, mes, cargas, lect, psql, anotar, excepciones.buscar)
            except (ValueError, OSError) as exc:
                anotar(mes, "INFOAR por clave", detalle=str(exc), estado="DIFERENCIA")
        elif "infoar" in otras:
            anotar(mes, "INFOAR por clave", detalle="modo rápido o período fuera del contrato histórico",
                   estado="NO_EVALUADO")
        if b is None and lect:
            anotar(mes, "mes ausente en base", detalle="hay archivos cargados pero ninguna fila con ese mes_archivo",
                   estado="DIFERENCIA")
        if b and not otras:
            if "zR1" in lect:
                anotar(mes, "zR1 filas", lect["zR1"].filas, int(b[0]))
                anotar(mes, "zR1 despachos", len(lect["zR1"].ids), int(b[1]))
                anotar(mes, "zR1 fob_monto (moneda de origen)", lect["zR1"].fob, Decimal(b[2]))
            if "zR5" in lect:
                oc = lect["zR5"].ocurrencias  # lo que el cargador debía guardar: una fila por clave
                filas_esp = len(oc)
                fob_esp = sum(v[0 if CONSERVA_PRIMERA else -1][1] for v in oc.values())
                nota = "una fila por clave (regla del cargador)" if filas_esp != lect["zR5"].filas else ""
                anotar(mes, "zR5 filas", filas_esp, int(b[3]), nota)
                anotar(mes, "zR5 fob USD", fob_esp, Decimal(b[4]), nota)
        elif otras:
            anotar(mes, "totales exclusivos zR", detalle="hay cargas de otra fuente", estado="NO_APLICA")

        if "zR5" in lect and not args.rapido:
            crudo = lect["zR5"].ocurrencias
            filas_base: dict[tuple, list] = defaultdict(list)
            for despacho, item, fecha, importe in psql(
                    "COPY (SELECT despacho_id, item_id, fecha_oficializacion, monto_fob_dolar FROM exportacion_items "
                    f"WHERE mes_archivo = '{mes}') TO STDOUT WITH (FORMAT csv);"):
                filas_base[(despacho, item)].append((fecha, Decimal(importe) if importe else None))
            ambiguas = {k for k, v in filas_base.items() if len(v) > 1}
            if ambiguas:
                anotar(mes, "claves sin conciliar (dos fechas en base)", len(ambiguas), 0,
                       " ".join("/".join(k) for k in sorted(ambiguas)[:5]))
            nulos = [k for k, v in filas_base.items() if any(x[1] is None for x in v)]
            base_items = {k: v[0][1] for k, v in filas_base.items() if len(v) == 1}

            faltan = [k for k in crudo if k not in filas_base]
            distintos, regla = [], []
            for k, ocurr in crudo.items():
                if k not in base_items or base_items[k] is None:
                    continue
                esperado = ocurr[0 if CONSERVA_PRIMERA else -1][1]
                if abs(esperado - base_items[k]) >= CENTAVO:
                    (regla if len(ocurr) > 1 else distintos).append(k)
            anotar(mes, "ítems faltantes en base", len(faltan), 0, " ".join("/".join(k) for k in faltan[:5]))
            anotar(mes, "ítems con FOB distinto", len(distintos), 0,
                   " ".join(f"{'/'.join(k)}:{crudo[k][0][1]}≠{base_items[k]}" for k in distintos[:5]))
            anotar(mes, "repetidos que no siguen la regla del cargador", len(regla), 0,
                   " ".join("/".join(k) for k in regla[:5]))
            anotar(mes, "ítems con FOB nulo en base", len(nulos), 0, " ".join("/".join(k) for k in nulos[:5]))
            if otras:
                anotar(mes, "ítems sobrantes en base", detalle="fuente mixta: la otra fuente aporta ítems",
                       estado="NO_APLICA")
            else:
                sobran = [k for k in filas_base if k not in crudo]
                anotar(mes, "ítems sobrantes en base", len(sobran), 0, " ".join("/".join(k) for k in sobran[:5]))
            repetidas = {k: v for k, v in crudo.items() if len(v) > 1}
            if repetidas:
                iguales = sum(1 for v in repetidas.values() if len({x[1] for x in v}) == 1)
                anotar(mes, "claves repetidas en el archivo",
                       detalle=f"{len(repetidas)} claves ({iguales} con FOB idéntico, {len(repetidas) - iguales} distinto); "
                               f"regla del cargador: se conserva la {'primera' if CONSERVA_PRIMERA else 'última'}",
                       estado="AVISO")

        if "zR9" in lect and "zR5" in lect and not args.rapido:
            _conciliar_subitems(mes, lect["zR5"].ocurrencias, lect["zR9"].ocurrencias, bool(otras), anotar,
                                divisas=lect["zR1"].divisas if "zR1" in lect else None,
                                fechas=lect["zR1"].fechas if "zR1" in lect else None,
                                exceptuar=excepciones.buscar, ruta=huellas["zR9"][0], sha=huellas["zR9"][1])
        elif args.rapido and lect:
            anotar(mes, "ítems y subítems contra la base", detalle="modo rápido: sin comparación por clave",
                   estado="NO_EVALUADO")
        if b:
            _cobertura_lista(mes, args.raiz, anotar)

    candidatas = {p.parent.resolve() for p in args.raiz.glob("*/*/raw/exportacion/**/zR1.txt")
                  if (per := _periodo_de_carpeta(p)) and args.desde <= per <= args.hasta}
    for c in sorted(candidatas - usados):
        anotar(_periodo_de_carpeta(c / "zR1.txt") or "?", "carpeta sin uso",
               detalle=f"{c} (ninguna carga promovida la usó)", estado="AVISO")

    for e in excepciones.lista:
        if args.desde <= e["periodo"] <= args.hasta and e["id"] not in excepciones.usadas:
            anotar(e["periodo"], "excepción de origen sin uso", detalle=f"{e['id']} (el registro no apareció o no se "
                   "evaluó en esta corrida)", estado="AVISO")

    diferencias = [x for x in informe if x[2] == "DIFERENCIA"]
    print(f"\n{'mes':7} {'estado':11} {'control':44} {'crudo':>20} {'base':>20}  detalle")
    for mes, control, estado, vc, vb, det in informe:
        if estado != "OK":
            print(f"{mes:7} {estado:11} {control:44} {'' if vc is None else str(vc):>20} "
                  f"{'' if vb is None else str(vb):>20}  {det}")
    resumen = Counter(x[2] for x in informe)
    print(f"\n{len({m for m, _ in archivos})} meses con zR, {len(base_tot)} meses en la base; controles: "
          + ", ".join(f"{k} {v}" for k, v in sorted(resumen.items())))
    if args.salida:
        with open(args.salida, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["mes_archivo", "control", "estado", "crudo", "base", "detalle"])
            w.writerows(informe)
    if diferencias:
        return 1
    if args.estricto and resumen.get("NO_EVALUADO"):
        print(f"modo estricto: {resumen['NO_EVALUADO']} controles NO_EVALUADO", file=sys.stderr)
        return 3
    if not resumen.get("OK"):
        print("nada conciliado: todos los controles fueron NO_APLICA, AVISO o NO_EVALUADO", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
