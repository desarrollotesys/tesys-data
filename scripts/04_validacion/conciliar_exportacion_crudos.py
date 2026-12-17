#!/usr/bin/env python3
"""Concilia los archivos AFIP de exportación (zR1 cabeceras, zR5 ítems) contra lo cargado en la base.

Por cada archivo mensual AAAAMMExpo compara, contra las filas con ese mes_archivo:
  - cabeceras: filas, despachos distintos, suma de fob_monto (campo 11 del zR1)
  - ítems: filas, suma de monto_fob_dolar (campo 10 del zR5)
Además informa en qué meses de "fecha" (campo 2) caen las cabeceras de cada archivo.

Solo lee. Uso:
    python3 conciliar_exportacion_crudos.py [--desde 202401] [--hasta 202611] [--salida informe.csv]
La base se consulta con `docker exec postgres_tesys psql` (base local).
"""
from __future__ import annotations

import argparse
import csv
import subprocess
import sys
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2] / "data" / "mensuales"
CONTENEDOR = "postgres_tesys"
BASE = "comercio_exterior_argentina"


def _dec(texto: str) -> Decimal:
    try:
        return Decimal(texto.strip() or "0")
    except InvalidOperation:
        return Decimal(0)


def _filas(ruta: Path):
    """Filas del archivo; detecta separador '|' (v1) o tabulador (v0tab)."""
    with ruta.open(encoding="latin-1", newline="") as f:
        primera = f.readline()
        f.seek(0)
        sep = "\t" if "\t" in primera and "|" not in primera else "|"
        for fila in csv.reader(f, delimiter=sep, quotechar='"'):
            if fila and fila[0].strip():
                yield [c.strip() for c in fila]


def _mes(fecha: str) -> str:
    """dd/mm/aa, dd/mm/aaaa o aaaa-mm-dd -> aaaa-mm."""
    if len(fecha) >= 8 and fecha[2] == "/":
        anio = fecha[6:]
        return f"{'20' + anio if len(anio) == 2 else anio}-{fecha[3:5]}"
    if len(fecha) >= 7 and fecha[4] == "-":
        return fecha[:7]
    return "?"


def carpetas_expo(desde: str, hasta: str) -> dict[str, Path]:
    """mes_archivo -> carpeta que contiene zR1.txt (la más profunda si hay anidadas)."""
    out: dict[str, Path] = {}
    for zr1 in sorted(RAIZ.glob("*/*/raw/exportacion/**/zR1.txt")):
        carpeta = zr1.parent
        nombre = next((p.name for p in [carpeta, *carpeta.parents] if p.name.endswith("Expo")), None)
        if not nombre:
            continue
        mes = nombre[:6]
        if desde <= mes <= hasta and (mes not in out or len(carpeta.parts) > len(out[mes].parts)):
            out[mes] = carpeta
    return out


def leer_crudo(carpeta: Path) -> dict:
    cab_filas = 0
    ids: set[str] = set()
    fob_cab = Decimal(0)
    meses_fecha: Counter = Counter()
    for f in _filas(carpeta / "zR1.txt"):
        cab_filas += 1
        ids.add(f[0])
        fob_cab += _dec(f[10]) if len(f) > 10 else 0
        meses_fecha[_mes(f[1]) if len(f) > 1 else "?"] += 1
    item_filas = 0
    fob_items = Decimal(0)
    for f in _filas(carpeta / "zR5.txt"):
        item_filas += 1
        fob_items += _dec(f[9]) if len(f) > 9 else 0
    return {
        "cab_filas": cab_filas, "cab_ids": len(ids), "fob_cab": fob_cab,
        "item_filas": item_filas, "fob_items": fob_items, "meses_fecha": meses_fecha,
    }


def leer_base(desde: str, hasta: str) -> dict[str, dict]:
    sql = f"""
        SET max_parallel_workers_per_gather = 0;
        COPY (
          SELECT d.mes_archivo, d.cab_filas, d.cab_ids, d.fob_cab, coalesce(i.item_filas,0), coalesce(i.fob_items,0)
          FROM (SELECT mes_archivo, count(*) cab_filas, count(DISTINCT despacho_id) cab_ids,
                       coalesce(sum(fob_monto),0) fob_cab
                FROM exportacion_despachos WHERE mes_archivo BETWEEN '{desde}' AND '{hasta}' GROUP BY 1) d
          LEFT JOIN (SELECT mes_archivo, count(*) item_filas, coalesce(sum(monto_fob_dolar),0) fob_items
                     FROM exportacion_items WHERE mes_archivo BETWEEN '{desde}' AND '{hasta}' GROUP BY 1) i
          USING (mes_archivo)
        ) TO STDOUT WITH (FORMAT csv);
    """
    res = subprocess.run(
        ["docker", "exec", "-i", CONTENEDOR, "psql", "-U", "postgres", "-d", BASE, "-qAt", "-v", "ON_ERROR_STOP=1"],
        input=sql, capture_output=True, text=True, check=True,
    )
    out = {}
    for fila in csv.reader(res.stdout.splitlines()):
        if len(fila) == 6:
            out[fila[0]] = {
                "cab_filas": int(fila[1]), "cab_ids": int(fila[2]), "fob_cab": Decimal(fila[3]),
                "item_filas": int(fila[4]), "fob_items": Decimal(fila[5]),
            }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--desde", default="202401")
    ap.add_argument("--hasta", default="209912")
    ap.add_argument("--salida")
    args = ap.parse_args()

    carpetas = carpetas_expo(args.desde, args.hasta)
    base = leer_base(args.desde, args.hasta)
    columnas = ["mes_archivo", "campo", "crudo", "base", "diferencia"]
    filas_out = []
    problemas = 0
    for mes in sorted(set(carpetas) | set(base)):
        crudo = leer_crudo(carpetas[mes]) if mes in carpetas else None
        b = base.get(mes)
        for campo in ("cab_filas", "cab_ids", "fob_cab", "item_filas", "fob_items"):
            vc = crudo[campo] if crudo else None
            vb = b[campo] if b else None
            dif = (vc - vb) if vc is not None and vb is not None else None
            if dif != 0:
                problemas += 1
            filas_out.append([mes, campo, vc, vb, dif])
        if crudo:
            meses = ", ".join(f"{k}:{v}" for k, v in sorted(crudo["meses_fecha"].items()))
            print(f"{mes}  fechas en zR1 → {meses}")
    print()
    print(f"{'mes':7} {'campo':10} {'crudo':>22} {'base':>22} {'diferencia':>18}")
    for mes, campo, vc, vb, dif in filas_out:
        if dif != 0:
            print(f"{mes:7} {campo:10} {str(vc):>22} {str(vb):>22} {str(dif):>18}")
    print(f"\n{len(carpetas)} archivos, {len(base)} meses en la base, {problemas} diferencias")
    if args.salida:
        with open(args.salida, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(columnas)
            w.writerows(filas_out)
    return 1 if problemas else 0


if __name__ == "__main__":
    sys.exit(main())
