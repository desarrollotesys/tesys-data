"""Pruebas aisladas del contrato INFOAR EXPO histórico."""
from decimal import Decimal

import pytest

import conciliar_infoar as c

D = "24001EC01000001A"
F = "2024-02-01"


def datos():
    cab = [D, "123", F, "001", "OFIC", "FOB", "DOL", "12", "", "0", "", "0", "", "8", "1", "3"]
    return {
        "CABECERA": ("|".join(cab + [""] * 14) + "\n").encode(),
        "ARTICULO": (f"{D}|1|1|NCM|1.001|01|KG|0|4.00|1|1|BA|203|A\x7fB|C\n"
                     f"{D}|1|2|NCM|2|01|KG|0|5.00|2|1|BA|203|X\n"
                     f"{D}|2|0|NCM|1|01|KG|0|3.00|1|1|BA|203|Y\n").encode(),
        "VENTAJAS": (f"Destinación|Item|Código\n{D}|1|V\n{D}|3|Z\n").encode(),
    }


def preparar(tmp_path, partes):
    raw = tmp_path / "2024/02_febrero/raw/exportacion"
    raw.mkdir(parents=True)
    for nombre, valor in partes.items():
        (raw / f"{nombre}-EXPO-02-24-.txt").write_bytes(valor)
    return [("202402", t + ".infoar", c.huella(partes), "") for t in c.TABLAS]


def test_reconstruir():
    tablas, rechazos = c.reconstruir(datos(), "202402")
    assert tablas["zR5"][D, F, "0001"][5:] == (Decimal("3.001"), 3, 9, 9)
    assert tablas["zR9"][D, F, "0001", "0001"] == (Decimal("1.001"), 4, "A B|C")
    assert tablas["zR9"][D, F, "0002", "0000"] == (1, 3, "Y")
    assert set(tablas["zR8"]) == {(D, F, "0001", "V")}
    assert list(rechazos) == [("zR8", "3", "item", f"item inexistente en exportacion_items: ({D},0003,202402)", "")]


def test_huella_y_linaje(tmp_path):
    partes = datos()
    cargas = preparar(tmp_path, partes)
    assert c.originales(tmp_path, "202402", cargas)[0] == partes
    for mal in (cargas[:-1], cargas + cargas[:1], [(*cargas[0][:2], "otro", "")] + cargas[1:]):
        with pytest.raises(ValueError):
            c.originales(tmp_path, "202402", mal)
    next(tmp_path.rglob("ARTICULO-*.txt")).write_bytes(b"cambio")
    with pytest.raises(ValueError, match="SHA256"):
        c.originales(tmp_path, "202402", cargas)


@pytest.mark.parametrize("extra", ["duplicado", "mezcla", "huerfano"])
def test_no_ocultar_ambiguedad(extra):
    partes = datos()
    fila = partes["ARTICULO"].splitlines()[0]
    if extra == "mezcla":
        fila = fila.replace(b"|1|1|", b"|1|0|")
    if extra == "huerfano":
        fila = b"X" + fila[1:]
    partes["ARTICULO"] += fila
    with pytest.raises(ValueError):
        c.reconstruir(partes, "202402")


@pytest.mark.parametrize("campo,valor", [(1, "2024-02-02"), (4, "1.002"), (5, ""), (6, "otro")])
def test_mutacion_por_clave(campo, valor):
    fila = [D, F, "0001", "0001", "1.001", "4", "A"]
    esperado = {tuple(fila[:4]): (Decimal("1.001"), Decimal(4), "A")}
    assert not c.comparar("zR9", esperado, [fila], set())[0]
    fila[campo] = valor
    assert c.comparar("zR9", esperado, [fila], set())[0]


def test_sobrante_del_mismo_despacho_zr():
    fila = [D, F, "0001", "V"]
    assert c.comparar("zR8", {}, [fila], {(D, F, "0002", "V")})[0]["sobrante"] == 1


@pytest.mark.parametrize("cambio", ["ninguno", "rechazo", "compensacion", "cabecera"])
def test_conciliacion_completa(tmp_path, cambio):
    partes = datos()
    if cambio == "cabecera":
        partes["CABECERA"] += b"|" * 29 + b"\n"
    cargas = preparar(tmp_path, partes)
    tablas, rechazos = c.reconstruir(partes, "202402")

    def db(sql):
        if "carga_rechazo" in sql:
            return [] if cambio == "rechazo" else list(rechazos)
        if "carga_control" in sql:
            return [[t + ".infoar", str(len(tablas[t])), "0"] for t in c.TABLAS]
        for t, (tabla, _, _) in c.TABLAS.items():
            if "FROM exportacion_" + tabla in sql:
                rows = [[*k, *map(str, vals)] for k, vals in tablas[t].items()]
                if cambio == "compensacion" and t == "zR5":
                    rows[0][10], rows[1][10] = rows[1][10], rows[0][10]
                return rows
        raise AssertionError(sql)

    errores = []

    def anotar(mes, control, origen=None, base=None, detalle="", estado=None):
        if estado == "DIFERENCIA" or (estado is None and origen != base):
            errores.append(control)

    c.conciliar(tmp_path, "202402", cargas, {}, db, anotar)
    assert errores == {"ninguno": [], "rechazo": ["INFOAR rechazos por línea y causa"],
                       "compensacion": ["INFOAR zR5 claves y valores"],
                       "cabecera": ["INFOAR zR1 rechazos de origen"]}[cambio]


@pytest.mark.parametrize("coincide", [True, False])
def test_rechazo_de_cabecera_con_excepcion_exacta(tmp_path, coincide):
    partes = datos()
    partes["CABECERA"] += b"|" * 29 + b"\n"
    cargas = preparar(tmp_path, partes)
    tablas, rechazos = c.reconstruir(partes, "202402")

    def db(sql):
        if "carga_rechazo" in sql:
            return list(rechazos)
        if "carga_control" in sql:
            return [[t + ".infoar", str(len(tablas[t])), "0"] for t in c.TABLAS]
        for t, (tabla, _, _) in c.TABLAS.items():
            if "FROM exportacion_" + tabla in sql:
                return [[*k, *map(str, vals)] for k, vals in tablas[t].items()]
        raise AssertionError(sql)

    pedidos = []

    def exceptuar(*clave):
        pedidos.append(clave)
        esperada = ("202402", "zR1", "infoar", c.huella(partes), 2, "", "campo obligatorio vacío: despacho_id", "|" * 29)
        return ("EXC-X", "") if coincide and clave == esperada else (None, "")

    errores, avisos = [], []

    def anotar(mes, control, origen=None, base=None, detalle="", estado=None):
        if estado == "DIFERENCIA" or (estado is None and origen != base):
            errores.append(control)
        elif estado == "AVISO":
            avisos.append(control)

    c.conciliar(tmp_path, "202402", cargas, {}, db, anotar, exceptuar)
    assert len(pedidos) == 1
    if coincide:
        assert errores == [] and "INFOAR zR1 rechazo de origen exceptuado" in avisos
    else:
        assert errores == ["INFOAR zR1 rechazos de origen"]
