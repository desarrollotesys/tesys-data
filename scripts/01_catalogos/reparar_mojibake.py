"""Repara letras con acento que quedaron como secuencias raras (mojibake) en textos de catálogos.

Cada secuencia se asignó a su letra por evidencia: se probó cada reemplazo posible sobre todas las
palabras afectadas y se eligió el que da palabras que existen en el vocabulario (nomenclador del sistema
anterior + textos sanos). Ejemplos: "pentÂ½xido" -> "pentóxido", "nÂ­quel" -> "níquel", "LÃ¿mparas" -> "Lámparas".
Mayúscula o minúscula según el resto de la palabra. Lo que no está en la tabla queda como está.
"""
import re

# secuencia -> letra en minúscula (votos sobre ~700 palabras; ver docs/sistema/18)
MAPA = {
    "Â½": "ó", "Â\xad": "í", "Ã¿": "á", "Ã\xad": "í", "Ãº": "ú", "Â¢": "ó",
    "Å“": "ú", "â€š": "é",
    "Ã\x8f": "ñ", "Ã\x81": "á", "Â¡": "í", "Â£": "ú", "Ã“": "ó", "Ã\x8d": "í", "Â¾": "ñ", "Âµ": "á", "Â¤": "ñ", "Â§": "º", "Â°": "°",
}
_SEQ = re.compile("|".join(re.escape(s) for s in sorted(MAPA, key=len, reverse=True)))
_PALABRA = re.compile(r"[^\s,.;:()\"\[\]/\-]+")


# Casos sueltos revisados a mano (no encajan en ninguna regla general)
_FIJOS = {
    "abacÂ (cÂ Â¤amo": "abacá (cáñamo",
    "domèstico": "doméstico",
    "OLEODINÀMICA": "OLEODINÁMICA",
}


def _caso(palabra: str, inicio: int, fin: int, letra: str) -> str:
    resto = palabra[:inicio] + palabra[fin:]
    hay_min = any(c.islower() for c in resto)
    hay_may = any(c.isupper() for c in resto)
    return letra.upper() if (hay_may and not hay_min) else letra


def _reparar_palabra(p: str) -> str:
    out, pos = [], 0
    for m in _SEQ.finditer(p):
        out.append(p[pos:m.start()])
        out.append(_caso(p, m.start(), m.end(), MAPA[m.group(0)]))
        pos = m.end()
    out.append(p[pos:])
    return "".join(out)


def reparar_mojibake(texto: str) -> str:
    # "Â " / "Ã " (letra base + espacio) es una "á" cuyo segundo carácter se perdió ("demÂ s" -> "demás").
    # Se hace antes de separar palabras porque el espacio las parte.
    t = texto
    for malo, bueno in _FIJOS.items():
        t = t.replace(malo, bueno)
    t = re.sub(r"(?<=[a-zñ])[ÂÃ] (?=[a-zñ(])", "á", t)
    t = re.sub(r"(?<=[A-ZÑ])[ÂÃ] (?=[A-ZÑ])", "Á", t)
    # Comillas que llegaron como "Â": ÂwetblueÂ -> "wetblue"
    t = re.sub(r"Â([A-Za-z][^ÂÃ\s]{0,30}?)Â", r'"\1"', t)
    t = _PALABRA.sub(lambda m: _reparar_palabra(m.group(0)), t)
    # Si el texto de origen estaba cortado a mitad de una letra queda un "Â"/"Ã" suelto al final de la
    # palabra: se quita (no se sabe qué letra era; el texto sigue cortado como lo entregó AFIP).
    t = re.sub(r"(?<=[A-Za-zñÑáéíóúÁÉÍÓÚ])[ÂÃ](?![A-Za-zñÑáéíóúÁÉÍÓÚ])", "", t)
    # Una comilla de apertura cuyo cierre se perdió ("Âcrepé"): se quita el carácter suelto
    return t.replace("Â", "").replace("Ã", "")
