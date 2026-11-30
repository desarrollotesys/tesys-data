"""Repara textos de catálogos AFIP donde un carácter no ASCII llegó como '?'.

Dos reglas, ambas con evidencia y sin adivinar:
  1. Palabras: se reemplaza solo si el diccionario (nomenclador-fixes.csv) tiene esa palabra. El arreglo
     solo puede cambiar los '?'; el resto de las letras tiene que coincidir.
  2. Símbolos con contexto inequívoco: ?zoom? -> "zoom", N? 10 -> Nº 10, g/m? -> g/m², cilindrada en cm? -> cm³,
     3/8? -> 3/8" (pulgadas).
Lo que no se puede resolver queda con '?'. No se inventa nada.
"""
import csv
import re
from pathlib import Path

FIXES_CSV = Path(__file__).with_name("nomenclador-fixes.csv")
_TOKEN = re.compile(r"[^\W\d_?]*\?[^\W\d_]*[^\W\d_?]*|[\w?]+", re.UNICODE)


def cargar_fixes(ruta: Path = FIXES_CSV) -> dict[str, str]:
    fixes: dict[str, str] = {}
    with open(ruta, encoding="utf-8", newline="") as f:
        for fila in csv.reader(f):
            if len(fila) == 2 and "?" in fila[0] and fila[0] != "palabra_problema":
                fixes[fila[0]] = fila[1]
                fixes.setdefault(fila[0].upper(), fila[1].upper())
    return fixes


def _aplicar_palabra(tok: str, fixes: dict[str, str]) -> str:
    if "?" not in tok:
        return tok
    exacto = fixes.get(tok)
    if exacto and len(exacto) == len(tok):
        return exacto
    mayus = fixes.get(tok.upper())
    if mayus and len(mayus) == len(tok):
        hay_min = any(c.islower() for c in tok)
        return "".join((b.lower() if hay_min else b) if a == "?" else a for a, b in zip(tok, mayus))
    return tok


def reparar_texto(texto: str, fixes: dict[str, str]) -> str:
    out = re.sub(r"[\w?]+", lambda m: _aplicar_palabra(m.group(0), fixes), texto)
    out = re.sub(r"([0-9])\?C\b", r"\1°C", out)                        # 90?C -> 90°C
    out = out.replace('"pelletizaci"n?', 'pelletización')  # lo dejó roto una versión anterior de esta regla
    out = re.sub(r"\?HDA \(Head Disk Assembly\)Ó", '"HDA (Head Disk Assembly)"', out)
    out = re.sub(r"\?([A-Za-z][^?()\"]*?[A-Za-z0-9])\?", r'"\1"', out)  # ?fly-back? -> "fly-back"
    out = re.sub(r"\b([Nn])\?(?=\s?[0-9A-Za-z])", r"\1º", out)       # N? 10 / N? C.1-03 -> Nº
    out = re.sub(r"([0-9])Ó", r"\1º", out)                              # 90Ó, 1Ó y 3Ó -> 90º, 1º y 3º
    out = re.sub(r"([0-9])\?(?=y\s)", r"\1º ", out)                    # 1?y 3 -> 1º y 3
    out = re.sub(r"\b(g|grs)/m\?", r"\1/m²", out)
    out = out.replace("CILINDRADA EN cm?", "CILINDRADA EN cm³")
    out = re.sub(r"([0-9]/[0-9]+)\?", r'\1"', out)
    out = re.sub(r"\(([0-9]+)\?\)", r'(\1")', out)
    return out
