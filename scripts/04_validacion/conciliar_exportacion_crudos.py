#!/usr/bin/env python3
"""Concilia los archivos AFIP de exportación (zR1 cabeceras, zR5 ítems) contra lo cargado en la base local.

Para cada carga promovida en ingest.carga_control (kind = exportacion) toma el archivo EXACTO que se cargó
(nombre_origen) y verifica:
  1. el archivo existe y su SHA256 coincide con el registrado al cargarlo;
  2. totales por archivo: filas, despachos y FOB de zR1 (fob_monto, en la moneda de cada despacho: control
     técnico, no es USD) y filas y FOB USD de zR5, contra las filas con ese mes_archivo;
  3. ítem por ítem (despacho + ítem): FOB USD del zR5 contra la base; informa faltantes, sobrantes, diferencias
     y claves repetidas dentro del archivo.
Los valores vacíos, inválidos o columnas faltantes no se convierten en cero: se informan con archivo, fila y campo.
Los meses con otra fuente (INFOAR) se informan aparte, porque este script no los puede conciliar.
Avisa si hay carpetas con zR1.txt que ninguna carga usó.

Solo lee. Uso:
    python3 conciliar_exportacion_crudos.py [--desde 202401] [--hasta 202611] [--raiz DIR] [--salida informe.csv] [--rapido]
--rapido omite la conciliación ítem por ítem. Código de salida 1 si hay diferencias.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

RAIZ_DEFECTO = Path.home() / "Code" / "Tesys" / "tesys-data" / "data" / "mensuales"
CONTENEDOR = "postgres_tesys"
BASE = "comercio_exterior_argentina"
CENTAVO = Decimal("0.01")


def psql(sql: str) -> list[list[str]]:
    res = subprocess.run(
        ["docker", "exec", "-i", CONTENEDOR, "psql", "-X", "-U", "postgres", "-d", BASE, "-qAt", "-v", "ON_ERROR_STOP=1"],
        input="SET max_parallel_workers_per_gather = 0;\n" + sql, capture_output=True, text=True, check=True,
    )
    return list(csv.reader(res.stdout.splitlines()))


@dataclass
class Lectura:
    filas: int = 0
    ids: set = field(default_factory=set)
    fob: Decimal = Decimal(0)
    meses_fecha: Counter = field(default_factory=Counter)
    por_item: dict = field(default_factory=dict)      # (despacho, item) -> fob
    repetidas: Counter = field(default_factory=Counter)
    problemas: list = field(default_factory=list)     # (fila, campo, motivo)


def _importe(texto: str) -> Decimal:
    """Importe AFIP: '1234.56' (v1) o '1234,56' (v0tab). Vacío o inválido → ValueError (nunca cero)."""
    valor = texto.strip()
    if not valor:
        raise ValueError("vacío")
    if "," in valor:
        valor = valor.replace(".", "").replace(",", ".")
    try:
        d = Decimal(valor)
    except InvalidOperation:
        raise ValueError(f"inválido {texto!r}") from None
    if not d.is_finite():
        raise ValueError(f"no finito {texto!r}")
    return d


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
    lec = Lectura()
    col_fob = 10 if tipo == "zR1" else 9
    for n, f in _filas(ruta):
        lec.filas += 1
        lec.ids.add(f[0])
        if tipo == "zR1":
            lec.meses_fecha[_mes(f[1]) if len(f) > 1 else "?"] += 1
        if len(f) <= col_fob:
            lec.problemas.append((n, f"campo {col_fob + 1}", f"faltan columnas ({len(f)})"))
            continue
        try:
            fob = _importe(f[col_fob])
        except ValueError as e:
            lec.problemas.append((n, f"campo {col_fob + 1}", str(e)))
            continue
        lec.fob += fob
        if tipo == "zR5" and detalle and len(f) > 1:
            clave = (f[0], f[1])
            if clave in lec.por_item:
                lec.repetidas[clave] += 1
            else:
                lec.por_item[clave] = fob
    return lec


def sha256(ruta: Path) -> str:
    h = hashlib.sha256()
    with ruta.open("rb") as f:
        for bloque in iter(lambda: f.read(1 << 20), b""):
            h.update(bloque)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--desde", default="202401")
    ap.add_argument("--hasta", default="209912")
    ap.add_argument("--raiz", type=Path, default=RAIZ_DEFECTO)
    ap.add_argument("--salida")
    ap.add_argument("--rapido", action="store_true", help="sin conciliación ítem por ítem")
    args = ap.parse_args()

    cargas = psql(f"""
        COPY (SELECT periodo, split_part(archivo, '.', 1), split_part(archivo, '.', 2), sha256, nombre_origen
              FROM ingest.carga_control
              WHERE kind = 'exportacion' AND estado = 'promoted' AND periodo BETWEEN '{args.desde}' AND '{args.hasta}'
              ORDER BY 1, 2) TO STDOUT WITH (FORMAT csv);""")
    fuentes: dict[str, set] = defaultdict(set)
    archivos: dict[tuple, tuple] = {}
    for periodo, tipo, fuente, sha, origen in cargas:
        fuentes[periodo].add(fuente)
        if fuente == "mes" and tipo in ("zR1", "zR5"):
            archivos[(periodo, tipo)] = (sha, origen)

    base_tot = {r[0]: r[1:] for r in psql(f"""
        COPY (SELECT d.mes_archivo, d.n, d.ids, d.fob, coalesce(i.n, 0), coalesce(i.fob, 0)
              FROM (SELECT mes_archivo, count(*) n, count(DISTINCT despacho_id) ids, coalesce(sum(fob_monto), 0) fob
                    FROM exportacion_despachos WHERE mes_archivo BETWEEN '{args.desde}' AND '{args.hasta}' GROUP BY 1) d
              LEFT JOIN (SELECT mes_archivo, count(*) n, sum(monto_fob_dolar) fob
                         FROM exportacion_items WHERE mes_archivo BETWEEN '{args.desde}' AND '{args.hasta}' GROUP BY 1) i
              USING (mes_archivo)) TO STDOUT WITH (FORMAT csv);""")}

    informe = []   # (mes, control, crudo, base, diferencia, detalle)
    problemas = 0

    def anotar(mes, control, crudo, base, detalle=""):
        nonlocal problemas
        dif = (crudo - base) if isinstance(crudo, (int, Decimal)) and isinstance(base, (int, Decimal)) else None
        if dif != 0:
            problemas += 1
        informe.append((mes, control, crudo, base, dif, detalle))

    usados = set()
    for mes in sorted(set(fuentes) | set(base_tot)):
        otras = sorted(fuentes.get(mes, set()) - {"mes"})
        if otras:
            print(f"{mes}  aviso: también cargado desde {', '.join(otras)}: los totales no son conciliables solo con zR")
        b = base_tot.get(mes)
        lect = {}
        for tipo in ("zR1", "zR5"):
            if (mes, tipo) not in archivos:
                anotar(mes, f"{tipo} archivo", None, None, "sin carga desde zR")
                continue
            sha_reg, origen = archivos[(mes, tipo)]
            ruta = args.raiz / origen
            usados.add(ruta.parent.resolve())
            if not ruta.exists():
                anotar(mes, f"{tipo} archivo", None, None, f"no existe {ruta}")
                continue
            sha_act = sha256(ruta)
            if sha_act != sha_reg:
                anotar(mes, f"{tipo} sha256", None, None, f"registrado {sha_reg[:12]}… actual {sha_act[:12]}…")
            lect[tipo] = leer(ruta, tipo, detalle=not args.rapido)
            for fila, campo, motivo in lect[tipo].problemas[:20]:
                anotar(mes, f"{tipo} valor", None, None, f"{origen} fila {fila} {campo}: {motivo}")
            if len(lect[tipo].problemas) > 20:
                anotar(mes, f"{tipo} valor", None, None, f"… y {len(lect[tipo].problemas) - 20} problemas más")
        if "zR1" in lect:
            meses = ", ".join(f"{k}:{v}" for k, v in sorted(lect["zR1"].meses_fecha.items()))
            print(f"{mes}  fechas en zR1 → {meses}")
        if not otras and b:
            if "zR1" in lect:
                anotar(mes, "zR1 filas", lect["zR1"].filas, int(b[0]))
                anotar(mes, "zR1 despachos", len(lect["zR1"].ids), int(b[1]))
                anotar(mes, "zR1 fob_monto (moneda de origen)", lect["zR1"].fob, Decimal(b[2]))
            if "zR5" in lect:
                anotar(mes, "zR5 filas", lect["zR5"].filas, int(b[3]))
                anotar(mes, "zR5 fob USD", lect["zR5"].fob, Decimal(b[4]))
        if "zR5" in lect and not args.rapido and not otras:
            crudo = lect["zR5"].por_item
            base_items = {(r[0], r[1]): Decimal(r[2]) for r in psql(
                f"COPY (SELECT despacho_id, item_id, monto_fob_dolar FROM exportacion_items WHERE mes_archivo = '{mes}') "
                "TO STDOUT WITH (FORMAT csv);")}
            rep = lect["zR5"].repetidas
            faltan = [k for k in crudo if k not in base_items and k not in rep]
            sobran = [k for k in base_items if k not in crudo]
            distintos = [k for k in crudo if k in base_items and k not in rep
                         and abs(crudo[k] - base_items[k]) >= CENTAVO]
            anotar(mes, "ítems faltantes en base", len(faltan), 0, " ".join("/".join(k) for k in faltan[:5]))
            anotar(mes, "ítems sobrantes en base", len(sobran), 0, " ".join("/".join(k) for k in sobran[:5]))
            anotar(mes, "ítems con FOB distinto", len(distintos), 0,
                   " ".join(f"{'/'.join(k)}:{crudo[k]}≠{base_items[k]}" for k in distintos[:5]))
            if rep:
                anotar(mes, "claves repetidas en el archivo", sum(rep.values()), 0,
                       f"{len(rep)} claves; la base guarda una versión de cada una")

    candidatas = {p.parent.resolve() for p in args.raiz.glob("*/*/raw/exportacion/**/zR1.txt")}
    for c in sorted(candidatas - usados):
        print(f"aviso: carpeta con zR1.txt que ninguna carga promovida usó: {c}")

    print(f"\n{'mes':7} {'control':34} {'crudo':>20} {'base':>20} {'diferencia':>18}  detalle")
    for mes, control, vc, vb, dif, det in informe:
        if dif != 0:
            print(f"{mes:7} {control:34} {str(vc):>20} {str(vb):>20} {str(dif):>18}  {det}")
    print(f"\n{len(set(m for m, _ in archivos))} meses con zR, {len(base_tot)} meses en la base, {problemas} controles con diferencias")
    if args.salida:
        with open(args.salida, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["mes_archivo", "control", "crudo", "base", "diferencia", "detalle"])
            w.writerows(informe)
    return 1 if problemas else 0


if __name__ == "__main__":
    sys.exit(main())
