"""Oráculo independiente para INFOAR EXPO histórico (enero y febrero de 2024).

Lee los bytes que firman las cargas, sin importar el parser ni el transformador de ingestión.
"""
import hashlib
import re
from collections import Counter
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

PARTES = ("ARTICULO", "CABECERA", "VENTAJAS")
TABLAS = {
    "zR1": ("despachos", 2, "cuit_exportador estado_declaracion condicion_venta fob_divisa fob_monto "
            "flete_divisa flete_monto seguro_divisa seguro_monto via_medio_transporte cantidad_bultos peso_bultos"),
    "zR5": ("items", 3, "posicion_sim codigo_unidad estado_mercaderia cod_pais_origen cod_pais_destino "
            "cantidad_unidades kgs_netos monto_fob_dolar monto_fob_divisa"),
    "zR8": ("ventajas", 4, ""),
    "zR9": ("subitems", 4, "cantidad_unidades_subitem fob_dolar_subitem detalle_completo"),
}


def huella(partes):
    h = hashlib.sha256()
    for nombre in PARTES:
        h.update(nombre.encode())
        h.update(hashlib.sha256(partes[nombre]).digest())
    return h.hexdigest()


def originales(raiz, mes, cargas):
    firmas = [sha for periodo, archivo, sha, _ in cargas
              if periodo == mes and archivo.endswith(".infoar")]
    nombres = sorted(a for m, a, _, _ in cargas if m == mes and a.endswith(".infoar"))
    if nombres != sorted(t + ".infoar" for t in TABLAS) or len(set(firmas)) != 1:
        raise ValueError("se requieren cuatro cargas INFOAR únicas con la misma huella")
    sufijo = f"-EXPO-{mes[4:]}-{mes[2:4]}-.txt"
    candidatas = sorted((raiz / mes[:4]).glob(f"{mes[4:]}_*/raw/**/CABECERA{sufijo}"))
    for cab in candidatas:
        rutas = {n: cab.with_name(n + sufijo) for n in PARTES}
        if all(p.is_file() for p in rutas.values()):
            datos = {n: p.read_bytes() for n, p in rutas.items()}
            if huella(datos) == firmas[0]:
                return datos, cab.parent.relative_to(raiz), len(candidatas)
    raise ValueError(f"ningún juego completo de {len(candidatas)} candidatos coincide con SHA256 {firmas[0]}")


def filas(datos, nombre, ancho):
    for n, linea in enumerate(datos[nombre].decode("utf-8").split("\n"), 1):
        linea = linea.rstrip("\r")
        if not linea.strip():
            continue
        campos = linea.split("|", 13 if nombre == "ARTICULO" else -1)
        if campos[0] == "Destinación":
            continue
        if len(campos) != ancho:
            raise ValueError(f"{nombre} fila {n}: {len(campos)} columnas")
        yield n, [x.strip().strip('"') for x in campos], linea


def numero(x):
    if not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", x):
        raise ValueError(f"decimal inválido {x!r}")
    return Decimal(x)


def escala(x, digitos):
    return x.quantize(Decimal(1).scaleb(-digitos), rounding=ROUND_HALF_UP)


def codigo(x):
    if not re.fullmatch("[0-9]{1,4}", x):
        raise ValueError(f"identificador de ítem inválido {x!r}")
    return x.zfill(4)


def unico(tabla, clave, valores):
    if clave in tabla:
        raise ValueError(f"clave duplicada {clave}")
    tabla[clave] = valores


def reconstruir(datos, mes):
    tablas = {t: {} for t in TABLAS}
    fechas, rechazos = {}, Counter()
    for n, f, linea in filas(datos, "CABECERA", 30):
        d = f[0]
        if not d:
            rechazos["zR1", str(n), "", "campo obligatorio vacío: despacho_id", linea] += 1
            continue
        if len(d) != 16 or d in fechas:
            raise ValueError(f"CABECERA fila {n}: despacho inválido o ambiguo")
        fechas[d] = date.fromisoformat(f[2]).isoformat()
        tablas["zR1"][d, fechas[d]] = (
            f[1], f[4], f[5], f[6], escala(numero(f[7]), 2), f[8], escala(numero(f[9]), 2),
            f[10], escala(numero(f[11]), 2), f[13], numero(f[14]).to_integral_value(), escala(numero(f[15]), 3))
    items = tablas["zR5"]
    for n, f, _ in filas(datos, "ARTICULO", 14):
        d = f[0]
        if d not in fechas:
            raise ValueError(f"ARTICULO fila {n} sin cabecera")
        k = (d, fechas[d], codigo(f[1]))
        sub = codigo(f[2] or "0")
        qty, kg, usd = map(numero, (f[4], f[9], f[8]))
        # Mismo contrato de texto crudo: DEL y controles no imprimibles pasan a espacio.
        detalle = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", f[13]).strip()
        unico(tablas["zR9"], (*k, sub), (escala(qty, 3), escala(usd, 2), detalle))
        if k in items and (sub == "0000" or (*k, "0000") in tablas["zR9"]):
            raise ValueError(f"ARTICULO fila {n}: mezcla de 0000 y subítems numerados")
        item = items.setdefault(k, [f[3], f[5], f[10] or "1", f[11], f[12], 0, 0, 0])
        item[5] += qty
        item[6] += kg
        item[7] += usd
    for k, item in items.items():
        usd = escala(item[7], 2)
        items[k] = (*item[:5], escala(item[5], 3), escala(item[6], 3), usd, usd)
    for n, f, _ in filas(datos, "VENTAJAS", 3):
        d, i, ventaja = f
        if d not in fechas:
            raise ValueError(f"VENTAJAS fila {n} sin cabecera")
        k = (d, fechas[d], codigo(i))
        if k not in items:
            motivo = f"item inexistente en exportacion_items: ({d},{k[2]},{mes})"
            rechazos["zR8", str(n), "item", motivo, ""] += 1
        else:
            unico(tablas["zR8"], (*k, ventaja), ())
    return tablas, rechazos


def comparar(tipo, esperado, reales, zr):
    _, ancho, campos = TABLAS[tipo]
    errores, ejemplos = Counter(), []
    vistos = set()
    for fila in reales:
        k = tuple(fila[:ancho])
        if k in zr:
            continue
        if k in vistos:
            errores["repetida"] += 1
        vistos.add(k)
        if k not in esperado:
            errores["sobrante"] += 1
            if len(ejemplos) < 3:
                ejemplos.append("/".join(k))
            continue
        for campo, val, db in zip(campos.split(), esperado[k], fila[ancho:], strict=True):
            if isinstance(val, Decimal):
                db = Decimal(db) if db else None
            if val != db:
                errores[campo] += 1
                if len(ejemplos) < 3:
                    ejemplos.append(f"{'/'.join(k)} {campo}")
    faltan = esperado.keys() - vistos
    if faltan:
        errores["faltante"] = len(faltan)
        ejemplos.extend("/".join(k) for k in sorted(faltan)[:3])
    return errores, ejemplos


def conciliar(raiz, mes, cargas, lect, psql, anotar, exceptuar=None):
    if mes not in {"202401", "202402"}:
        raise ValueError("período fuera del contrato histórico")
    datos, carpeta, candidatas = originales(raiz, mes, cargas)
    firma = next(sha for p, a, sha, _ in cargas if p == mes and a.endswith(".infoar"))
    anotar(mes, "INFOAR SHA256", huella(datos), firma, f"{carpeta} ({candidatas} candidatos)")
    tablas, rechazos = reconstruir(datos, mes)
    zr = lect["zR1"].ids if "zR1" in lect else set()
    if mes == "202401" and not all(t in lect for t in ("zR1", "zR5", "zR9")):
        raise ValueError("enero requiere las fuentes zR complementarias")
    if mes == "202402" and zr:
        raise ValueError("febrero histórico requiere INFOAR solo")
    if any(k[0] in zr for k in tablas["zR1"]):
        raise ValueError("despacho compartido por INFOAR y zR")
    # Descontar solo las claves zR exactas. Un sobrante del mismo despacho también es un error.
    excluir = {t: set() for t in TABLAS}
    if zr:
        fechas = lect["zR1"].fechas
        if any(len(fechas.get(d, ())) != 1 for d in zr):
            raise ValueError("fecha zR ambigua o ausente")
        excluir["zR1"] = {(d, next(iter(fechas[d]))) for d in zr}
        for t in ("zR5", "zR9"):
            for d, *resto in lect[t].ocurrencias:
                if d not in zr:
                    raise ValueError(f"{t} sin cabecera zR: {d}")
                excluir[t].add((d, next(iter(fechas[d])), *resto))
    control = psql("COPY (SELECT archivo, insertados, actualizados FROM ingest.carga_control "
                   f"WHERE periodo='{mes}' AND kind='exportacion' AND estado='promoted' "
                   "AND archivo LIKE '%.infoar') TO STDOUT WITH (FORMAT csv);")
    esperado = sorted((t + ".infoar", str(len(tablas[t])), "0") for t in TABLAS)
    anotar(mes, "INFOAR altas y cambios", esperado, sorted(map(tuple, control)))
    for tipo, (tabla, ancho, campos) in TABLAS.items():
        claves = ["despacho_id", "fecha_oficializacion", "item_id",
                  "ventaja" if tipo == "zR8" else "subitem_id"][:ancho]
        columnas = ", ".join(claves + campos.split())
        filas_db = psql(f"COPY (SELECT {columnas} FROM exportacion_{tabla} "
                        f"WHERE mes_archivo='{mes}') TO STDOUT WITH (FORMAT csv);")
        if excluir[tipo]:
            presentes = {tuple(f[:ancho]) for f in filas_db if f[0] in zr}
            anotar(mes, f"{tipo} claves zR complementarias", len(excluir[tipo] - presentes), 0)
        errores, ejemplos = comparar(tipo, tablas[tipo], filas_db, excluir[tipo])
        if tipo == "zR5":
            fob_db = sum(Decimal(f[10]) for f in filas_db if f[0] not in zr and f[10])
            anotar(mes, "INFOAR FOB ítems USD", sum(v[7] for v in tablas[tipo].values()), fob_db)
        anotar(mes, f"INFOAR {tipo} claves y valores", sum(errores.values()), 0,
               f"{len(tablas[tipo])} esperados; {dict(errores)} {'; '.join(ejemplos)}")
        del filas_db
    registrados = Counter(tuple(r) for r in psql(
        "COPY (SELECT split_part(c.archivo,'.',1), r.linea,r.campo,r.motivo,r.crudo "
        "FROM ingest.carga_control c JOIN ingest.carga_rechazo r USING(carga_id) "
        f"WHERE c.periodo='{mes}' AND c.kind='exportacion' AND c.estado='promoted' "
        "AND c.archivo LIKE '%.infoar' AND r.nivel='rechazo') TO STDOUT WITH (FORMAT csv);"))
    anotar(mes, "INFOAR rechazos por línea y causa",
           sum((registrados-rechazos).values()) + sum((rechazos-registrados).values()), 0)
    lineas_zr8 = [k[1] for k in rechazos if k[0] == "zR8"]
    if lineas_zr8:
        anotar(mes, "INFOAR zR8 rechazos de origen", len(lineas_zr8), 0, f"primeras líneas {lineas_zr8[:3]}",
               estado="AVISO")
    # A34: un rechazo de cabecera bloquea salvo que coincida exactamente con una excepción de origen aprobada.
    pendientes = []
    for _, linea, campo, motivo, crudo in (k for k in rechazos if k[0] == "zR1"):
        exc_id, nota = exceptuar(mes, "zR1", "infoar", huella(datos), int(linea), campo, motivo, crudo) \
            if exceptuar else (None, "")
        if exc_id:
            anotar(mes, "INFOAR zR1 rechazo de origen exceptuado", detalle=f"línea {linea}: {motivo}; {exc_id}",
                   estado="AVISO")
        else:
            pendientes.append((linea, nota))
    if pendientes:
        anotar(mes, "INFOAR zR1 rechazos de origen", len(pendientes), 0,
               f"primeras líneas {[n for n, _ in pendientes[:3]]} " + " ".join(x for _, x in pendientes if x),
               estado="DIFERENCIA")
    total = sum(v[7] for v in tablas["zR5"].values())
    anotar(mes, "INFOAR resumen de origen", detalle=f"cabeceras {len(tablas['zR1'])}, ítems {len(tablas['zR5'])}, "
           f"subítems {len(tablas['zR9'])}, ventajas {len(tablas['zR8'])}, FOB ítems USD {total}", estado="AVISO")
