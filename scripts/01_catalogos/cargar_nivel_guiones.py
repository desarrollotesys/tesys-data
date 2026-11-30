#!/usr/bin/env python3
"""Genera el SQL que guarda en nomenclador.nivel_guiones la jerarquía que AFIP marca con guiones.

En el archivo del nomenclador de AFIP cada descripción puede empezar con "-", "--" o "---" (niveles del
árbol del NCM). Esos guiones se quitan del texto (ver generar_nomenclador.py y la limpieza de la base)
y su cantidad se guarda en la columna nivel_guiones (migración 013).

Uso (después de cargar o recargar el nomenclador):
    python3 cargar_nivel_guiones.py ../../data/catalogos/nomenclador_nomenclador_28102025.txt \
        | ssh tesys-prod-app 'sudo /usr/local/sbin/tesys-psql staging comercio_exterior_argentina'
Solo actualiza posiciones que existen en la tabla; las que no están en el archivo quedan como estaban.
"""
import re
import sys


def niveles(ruta: str) -> dict[str, int]:
    """Posición -> cantidad de guiones al inicio de la descripción (archivo ISO-8859-1, campos con '@')."""
    out: dict[str, int] = {}
    with open(ruta, encoding="iso-8859-1") as f:
        for linea in f:
            campos = linea.rstrip("\r\n").split("@")
            if len(campos) < 11:
                continue
            out[campos[1].strip()] = len(re.match(r"^\s*(-*)", campos[10]).group(1))
    return out


def sql(niv: dict[str, int]) -> str:
    q = lambda s: "'" + s.replace("'", "''") + "'"
    valores = ",".join(f"({q(p)},{n})" for p, n in niv.items())
    return (
        "BEGIN;\nCREATE TEMP TABLE niv(pos text PRIMARY KEY, n smallint);\n"
        f"INSERT INTO niv VALUES {valores};\n"
        "UPDATE nomenclador n SET nivel_guiones = niv.n FROM niv WHERE niv.pos = n.posicion_sim;\n"
        "SELECT nivel_guiones, count(*) FROM nomenclador GROUP BY 1 ORDER BY 1;\nCOMMIT;\n"
    )


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    sys.stdout.write(sql(niveles(sys.argv[1])))
