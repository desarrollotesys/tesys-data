"""Pruebas del conciliador de exportación. No usan la base: `psql` se reemplaza por una base simulada."""
import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

import conciliar_exportacion_crudos as c

MES = "202611"


ABRIR_INSTANTANEA = c.abrir_instantanea


@pytest.fixture(autouse=True)
def _sin_instantanea_real(monkeypatch):
    """Las pruebas de main() usan una base simulada: no se abre la transacción exportadora real."""
    from contextlib import nullcontext
    monkeypatch.setattr(c, "abrir_instantanea", lambda: nullcontext())


@pytest.mark.parametrize("texto,valor", [("1234.56", "1234.56"), ("24000,00", "24000.00"), ("0.00", "0.00"),
                                         ("1560,750", "1560.750"), ("-5.10", "-5.10"), ("7", "7")])
def test_importe_valido(texto, valor):
    assert c._importe(texto) == Decimal(valor)


@pytest.mark.parametrize("texto", ["", "  ", "2032949u.56", "12.34,56", "1_23", "1e2", "1.234.567", "NaN", "Infinity"])
def test_importe_invalido_no_es_cero(texto):
    with pytest.raises(ValueError):
        c._importe(texto)


def test_periodo_de_carpeta():
    base = Path("/d/2024/08_agosto/raw/exportacion")
    assert c._periodo_de_carpeta(base / "202408Expo" / "202408Expo" / "zR1.txt") == "202408"
    assert c._periodo_de_carpeta(base / "202408Expo (2)" / "zR1.txt") == "202408"
    assert c._periodo_de_carpeta(Path("/d/otra/zR1.txt")) is None


def test_lectura_registra_repetidas_y_problemas(tmp_path):
    zr5 = tmp_path / "zR5.txt"
    zr5.write_text(
        '"D1"|"0001"|"01/01/25"|"x"|"1"|"1"|"1"|1|1|100.00|100|"1"\n'
        '"D1"|"0001"|"01/01/25"|"x"|"1"|"1"|"1"|1|1|90.00|90|"1"\n'
        '"D2"|"0001"|"01/01/25"|"x"|"1"|"1"|"1"|1|1|abc|0|"1"\n'
        '"D3"|"0001"\n', encoding="latin-1")
    lec = c.leer(zr5, "zR5", detalle=True)
    assert lec.filas == 4
    assert [o[1] for o in lec.ocurrencias[("D1", "0001")]] == [Decimal("100.00"), Decimal("90.00")]
    assert len(lec.problemas) == 2   # importe inválido y columnas faltantes, no ceros silenciosos
    assert lec.fob == Decimal("190.00")


# --- main() contra una base simulada -----------------------------------------------------------------------------

def _crudos(raiz: Path, zr5: list[tuple], zr9: list[tuple]) -> dict:
    carpeta = raiz / "2026" / "11_noviembre" / "raw" / "exportacion" / f"{MES}Expo"
    carpeta.mkdir(parents=True)
    despachos = sorted({d for d, *_ in zr5})
    (carpeta / "zR1.txt").write_text("".join(
        f'"{d}"|"05/11/26"|"06/11/26"|"06/11/26"|"30715228277"|"PRES"|"FCA"|"DOL"|""|""|1.00|0.00|0.00|"4"|1|1.000\n'
        for d in despachos), encoding="latin-1")
    (carpeta / "zR5.txt").write_text("".join(
        f'"{d}"|"{i}"|"05/11/26"|"x"|"1"|"1"|"1"|1|1|{f}|{dv}|"1"\n' for d, i, f, dv in zr5), encoding="latin-1")
    (carpeta / "zR9.txt").write_text("".join(
        f'"{d}"|"{i}"|"{s}"|"AA(X)-"|{c}|{f}\n' for d, i, s, f, *resto in zr9 for c in [resto[0] if resto else "1"]),
        encoding="latin-1")
    rel = Path("2026/11_noviembre/raw/exportacion") / f"{MES}Expo"
    return {t: (hashlib.sha256((carpeta / f"{t}.txt").read_bytes()).hexdigest(), str(rel / f"{t}.txt"))
            for t in ("zR1", "zR5", "zR9")}


def _base(monkeypatch, *, archivos, despachos, items, subitems, sha=None, posteriores=(), infoar=False):
    """items: [(despacho, item, fecha, fob)], subitems: [(despacho, item, subitem, fob[, cantidad])].
    posteriores: despachos que existen en un mes_archivo posterior."""
    def psql(sql):
        if "exportacion_version_vigente" in sql:
            return [[d, "2026-11-05"] for d in despachos]
        if "SELECT DISTINCT despacho_id FROM exportacion_despachos WHERE mes_archivo" in sql:
            return [[d] for d in despachos]
        if "AND mes_archivo >" in sql:
            return [[d] for d in posteriores if f"'{d}'" in sql]
        if "SELECT 1 FROM exportacion_despachos WHERE mes_archivo >" in sql:
            return [["1"]] if posteriores else []
        if "ingest.carga_control" in sql:
            filas = [[MES, f"{t}.mes", (sha or {}).get(t, h), o] for t, (h, o) in archivos.items()]
            return filas + ([[MES, "zR1.infoar", "0" * 64, "INFOAR"]] if infoar else [])
        if "GROUP BY 1) d" in sql:
            return [[MES, str(len(despachos)), str(len(despachos)), str(len(despachos)),
                     str(len(items)), str(sum(Decimal(f) for *_, f in items))]]
        if "FROM exportacion_items WHERE mes_archivo" in sql:
            return [[d, i, fe, f] for d, i, fe, f in items]
        if "FROM exportacion_subitems" in sql:
            return [[d, i, s, f, resto[0] if resto else "1"] for d, i, s, f, *resto in subitems]
        raise AssertionError(sql)
    monkeypatch.setattr(c, "psql", psql)


def _correr(raiz, capsys, *extra):
    rc = c.main(["--desde", MES, "--hasta", MES, "--raiz", str(raiz), *extra])
    return rc, capsys.readouterr().out


def test_todo_conciliado(tmp_path, monkeypatch, capsys):
    archivos = _crudos(tmp_path, [("D1", "0001", "100.00", "100.00")], [("D1", "0001", "0001", "100.00")])
    _base(monkeypatch, archivos=archivos, despachos=["D1"], items=[("D1", "0001", "2026-11-05", "100.00")],
          subitems=[("D1", "0001", "0001", "100.00")])
    rc, out = _correr(tmp_path, capsys)
    assert rc == 0, out


def test_perdida_parcial_de_items(tmp_path, monkeypatch, capsys):
    """El zR5 tiene dos ítems del despacho; la base solo uno: DIFERENCIA y salida 1."""
    archivos = _crudos(tmp_path, [("D1", "0001", "100.00", "100.00"), ("D1", "0002", "200.00", "200.00")], [])
    _base(monkeypatch, archivos=archivos, despachos=["D1"], items=[("D1", "0001", "2026-11-05", "100.00")], subitems=[])
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1
    assert "ítems faltantes en base" in out and "D1/0002" in out


def test_sha256_se_compara_completo(tmp_path, monkeypatch, capsys):
    """Mismos 16 primeros caracteres y sufijo distinto: tiene que dar DIFERENCIA (A30)."""
    archivos = _crudos(tmp_path, [("D1", "0001", "100.00", "100.00")], [("D1", "0001", "0001", "100.00")])
    real = archivos["zR1"][0]
    falso = real[:16] + ("0" * 48 if real[16:] != "0" * 48 else "f" * 48)
    _base(monkeypatch, archivos=archivos, despachos=["D1"], items=[("D1", "0001", "2026-11-05", "100.00")],
          subitems=[("D1", "0001", "0001", "100.00")], sha={"zR1": falso})
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and "zR1 sha256" in out


def test_conciliacion_por_subitem(tmp_path, monkeypatch, capsys):
    """Subítem con FOB distinto en la base y subítem faltante: diferencias por subítem."""
    archivos = _crudos(tmp_path, [("D1", "0001", "300.00", "300.00")],
                       [("D1", "0001", "0001", "100.00"), ("D1", "0001", "0002", "200.00")])
    _base(monkeypatch, archivos=archivos, despachos=["D1"], items=[("D1", "0001", "2026-11-05", "300.00")],
          subitems=[("D1", "0001", "0001", "99.00")])
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1
    assert "subítems faltantes en base" in out and "D1/0001/0002" in out
    assert "subítems con FOB nulo o distinto" in out and "D1/0001/0001" in out


def test_subitems_que_no_suman_el_item_son_aviso(tmp_path, monkeypatch, capsys):
    """Caso real 05001EC03037701F (202505): ítem 7.257,95; subítems 3.810,24 + 3.413,76 = 7.224,00. Es de AFIP."""
    archivos = _crudos(tmp_path, [("05001EC03037701F", "0001", "7257.95", "7257.95")],
                       [("05001EC03037701F", "0001", "0001", "3810.24"), ("05001EC03037701F", "0001", "0002", "3413.76")])
    _base(monkeypatch, archivos=archivos, despachos=["05001EC03037701F"],
          items=[("05001EC03037701F", "0001", "2025-04-07", "7257.95")],
          subitems=[("05001EC03037701F", "0001", "0001", "3810.24"), ("05001EC03037701F", "0001", "0002", "3413.76")])
    rc, out = _correr(tmp_path, capsys)
    assert rc == 0, out   # la carga es fiel al archivo
    assert "subítems que no suman el ítem (AFIP)" in out and "-33.95" in out


def test_clave_ambigua_es_diferencia(tmp_path, monkeypatch, capsys):
    archivos = _crudos(tmp_path, [("D1", "0001", "100.00", "100.00")], [("D1", "0001", "0001", "100.00")])
    _base(monkeypatch, archivos=archivos, despachos=["D1"],
          items=[("D1", "0001", "2026-11-05", "100.00"), ("D1", "0001", "2026-11-20", "100.00")],
          subitems=[("D1", "0001", "0001", "100.00")])
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and "claves sin conciliar (dos fechas en base)" in out


@pytest.mark.parametrize("desde,hasta", [("2026-11", "202611"), ("202613", "202613"), ("202611", "202601"),
                                         ("202611; DROP", "202611")])
def test_rango_invalido(desde, hasta):
    with pytest.raises(SystemExit):
        c.main(["--desde", desde, "--hasta", hasta])


def test_subitem_con_fob_nulo_en_base_es_diferencia(tmp_path, monkeypatch, capsys):
    """A35: antes un FOB NULL en la base se salteaba y la clave contaba como conciliada."""
    archivos = _crudos(tmp_path, [("D1", "0001", "100.00", "100.00")], [("D1", "0001", "0001", "100.00")])
    _base(monkeypatch, archivos=archivos, despachos=["D1"], items=[("D1", "0001", "2026-11-05", "100.00")],
          subitems=[("D1", "0001", "0001", "")])
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and "subítems con FOB nulo o distinto" in out


def test_subitem_con_cantidad_distinta_es_diferencia(tmp_path, monkeypatch, capsys):
    archivos = _crudos(tmp_path, [("D1", "0001", "100.00", "100.00")], [("D1", "0001", "0001", "100.00", "10")])
    _base(monkeypatch, archivos=archivos, despachos=["D1"], items=[("D1", "0001", "2026-11-05", "100.00")],
          subitems=[("D1", "0001", "0001", "100.00", "999")])
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and "subítems con cantidad nulo o distinto" in out and "D1/0001/0001" in out


def test_modo_rapido_marca_lo_no_evaluado(tmp_path, monkeypatch, capsys):
    archivos = _crudos(tmp_path, [("D1", "0001", "100.00", "100.00")], [("D1", "0001", "0001", "100.00")])
    _base(monkeypatch, archivos=archivos, despachos=["D1"], items=[("D1", "0001", "2026-11-05", "100.00")],
          subitems=[("D1", "0001", "0001", "100.00")])
    rc, out = _correr(tmp_path, capsys, "--rapido")
    assert rc == 0 and "NO_EVALUADO" in out


def _lista(raiz: Path, ids):
    ruta = raiz / "2026" / "11_noviembre" / "raw" / "ExpoNoviembre2026.txt"
    ruta.write_text("Declaracion\tCuit Despachante\tCanal\tCUIT IMEX\tFecha de Cumplido\n"
                    + "".join(f"{d}\t1\tV\t2\t-\n" for d in ids), encoding="latin-1")


def test_lista_expo_reaparece_en_archivo_posterior_es_aviso(tmp_path, monkeypatch, capsys):
    archivos = _crudos(tmp_path, [("26001EC01000001A", "0001", "1.00", "1.00")],
                       [("26001EC01000001A", "0001", "0001", "1.00")])
    _lista(tmp_path, ["26001EC01000001A", "26001EC01000002B"])
    _base(monkeypatch, archivos=archivos, despachos=["26001EC01000001A"],
          items=[("26001EC01000001A", "0001", "2026-11-05", "1.00")],
          subitems=[("26001EC01000001A", "0001", "0001", "1.00")], posteriores=["26001EC01000002B"])
    rc, out = _correr(tmp_path, capsys)
    assert rc == 0, out
    assert "despachos de la lista Expo en un archivo posterior" in out and "26001EC01000002B" in out


def test_lista_expo_sin_cabecera_es_diferencia_si_hay_meses_posteriores(tmp_path, monkeypatch, capsys):
    archivos = _crudos(tmp_path, [("26001EC01000001A", "0001", "1.00", "1.00")],
                       [("26001EC01000001A", "0001", "0001", "1.00")])
    _lista(tmp_path, ["26001EC01000001A", "26001EC01000009Z"])
    _base(monkeypatch, archivos=archivos, despachos=["26001EC01000001A"],
          items=[("26001EC01000001A", "0001", "2026-11-05", "1.00")],
          subitems=[("26001EC01000001A", "0001", "0001", "1.00")], posteriores=["OTRO"])
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and "despachos de la lista Expo sin cabecera" in out and "26001EC01000009Z" in out


def test_cantidad_se_compara_exacta(tmp_path, monkeypatch, capsys):
    """A41: escala 3; 1.000 contra 1.001 es diferencia (antes la tolerancia era de un centavo)."""
    archivos = _crudos(tmp_path, [("D1", "0001", "100.00", "100.00")], [("D1", "0001", "0001", "100.00", "1.000")])
    _base(monkeypatch, archivos=archivos, despachos=["D1"], items=[("D1", "0001", "2026-11-05", "100.00")],
          subitems=[("D1", "0001", "0001", "100.00", "1.001")])
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and "subítems con cantidad nulo o distinto" in out


def test_estricto_no_aprueba_la_parte_infoar(tmp_path, monkeypatch, capsys):
    """A42: mes mixto; los zR concilian, pero INFOAR queda NO_EVALUADO: 0 sin --estricto, 3 con --estricto."""
    archivos = _crudos(tmp_path, [("D1", "0001", "100.00", "100.00")], [("D1", "0001", "0001", "100.00")])
    _base(monkeypatch, archivos=archivos, despachos=["D1"], items=[("D1", "0001", "2026-11-05", "100.00")],
          subitems=[("D1", "0001", "0001", "100.00")], infoar=True)
    rc, out = _correr(tmp_path, capsys)
    assert rc == 0 and "INFOAR por clave" in out and "NO_EVALUADO" in out
    rc, _ = _correr(tmp_path, capsys, "--estricto")
    assert rc == 3


def _base_lista(tmp_path, monkeypatch, contenido):
    archivos = _crudos(tmp_path, [("26001EC01000001A", "0001", "1.00", "1.00")],
                       [("26001EC01000001A", "0001", "0001", "1.00")])
    (tmp_path / "2026" / "11_noviembre" / "raw" / "ExpoNoviembre2026.txt").write_text(contenido, encoding="latin-1")
    _base(monkeypatch, archivos=archivos, despachos=["26001EC01000001A"],
          items=[("26001EC01000001A", "0001", "2026-11-05", "1.00")],
          subitems=[("26001EC01000001A", "0001", "0001", "1.00")])


def test_lista_expo_vacia_es_diferencia(tmp_path, monkeypatch, capsys):
    _base_lista(tmp_path, monkeypatch, "Declaracion\tCuit Despachante\tCanal\tCUIT IMEX\tFecha de Cumplido\n")
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and "lista Expo vacía" in out


def test_lista_expo_sin_encabezado_usa_la_primera_fila(tmp_path, monkeypatch, capsys):
    """ExpoAgosto2024 viene sin encabezado: la primera fila es un despacho y tiene que contarse."""
    _base_lista(tmp_path, monkeypatch, "26001EC01000001A\t1\tV\t2\t-\n")
    informe = tmp_path / "informe.csv"
    rc, out = _correr(tmp_path, capsys, "--salida", str(informe))
    assert rc == 0, out
    import csv
    fila = next(r for r in csv.DictReader(informe.open()) if r["control"] == "despachos de la lista Expo en el zR1 del mes")
    assert (fila["estado"], fila["crudo"], fila["base"]) == ("OK", "1", "1")


def test_lista_expo_con_encabezado_destinacion(tmp_path, monkeypatch, capsys):
    _base_lista(tmp_path, monkeypatch, "Destinacion\tDespachante\tCanal\n26001EC01000001A\t1\tV\n")
    rc, out = _correr(tmp_path, capsys)
    assert rc == 0, out


def test_lista_expo_con_primera_fila_desconocida_es_invalida(tmp_path, monkeypatch, capsys):
    _base_lista(tmp_path, monkeypatch, "basura\tx\n26001EC01000001A\t1\n")
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and "lista Expo inválida" in out


def test_fecha_iso():
    assert c._fecha_iso("05/11/26") == "2026-11-05"
    assert c._fecha_iso("2026-11-05") == "2026-11-05"
    assert c._fecha_iso("-") is None


def test_meses_cruzan_anio():
    assert list(c._meses("202611", "202701")) == ["202611", "202612", "202701"]


def test_estricto_sin_hasta_es_error(tmp_path, monkeypatch, capsys):
    """El último mes esperado se indica: deducirlo de lo cargado no detectaría la falta del último archivo."""
    _base_lista(tmp_path, monkeypatch, "26001EC01000001A\n")
    with pytest.raises(SystemExit) as e:
        c.main(["--desde", MES, "--raiz", str(tmp_path), "--estricto"])
    assert e.value.code == 2 and "--estricto requiere --hasta" in capsys.readouterr().err
    assert c.main(["--desde", MES, "--raiz", str(tmp_path)]) == 0          # exploratorio: sin --hasta, como antes


def test_estricto_detecta_el_ultimo_mes_ausente(tmp_path, monkeypatch, capsys):
    _base_lista(tmp_path, monkeypatch, "26001EC01000001A\n")
    assert c.main(["--desde", MES, "--hasta", MES, "--raiz", str(tmp_path), "--estricto"]) == 0
    assert c.main(["--desde", MES, "--hasta", "202612", "--raiz", str(tmp_path), "--estricto"]) == 1
    out = capsys.readouterr().out
    assert "202612" in out and "mes obligatorio ausente" in out


@pytest.mark.parametrize("fila", ["INVALIDO", "\t42", "26001EC01000001!"])
def test_lista_invalida_tras_fila_valida(tmp_path, monkeypatch, capsys, fila):
    _base_lista(tmp_path, monkeypatch, f"Declaracion\n26001EC01000001A\n{fila}\n")
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and "identificador Expo inválido" in out and "[3]" in out


def test_solo_infoar_estricto(tmp_path, monkeypatch, capsys):
    _base(monkeypatch, archivos={}, despachos=["D1"], items=[], subitems=[], infoar=True)
    assert _correr(tmp_path, capsys, "--estricto")[0] == 3
    assert _correr(tmp_path, capsys)[0] == 2


def _meses_extra(monkeypatch, cargas=(), cabeceras=()):
    """Agrega a la base simulada cargas promovidas y totales de cabeceras de otros meses."""
    original = c.psql

    def psql(sql):
        filas = original(sql)
        if "ingest.carga_control" in sql:
            return filas + [list(x) for x in cargas]
        if "GROUP BY 1) d" in sql:
            return filas + [list(x) for x in cabeceras]
        return filas
    monkeypatch.setattr(c, "psql", psql)


def _estricto(raiz, capsys, desde, hasta):
    rc = c.main(["--desde", desde, "--hasta", hasta, "--raiz", str(raiz), "--estricto"])
    return rc, capsys.readouterr().out


CARGA_202609 = ("202609", "zR1.infoar", "0" * 64, "INFOAR")


def test_estricto_hueco_entre_dos_meses_presentes(tmp_path, monkeypatch, capsys):
    _base_lista(tmp_path, monkeypatch, "26001EC01000001A\n")
    _meses_extra(monkeypatch, [CARGA_202609], [("202609", "1", "1", "1", "0", "0")])
    rc, out = _estricto(tmp_path, capsys, "202609", MES)
    assert rc == 1 and "202610" in out and "carga promovida=False, cabeceras=False" in out
    assert "202609  DIFERENCIA  mes obligatorio" not in out


@pytest.mark.parametrize("cargas,cabeceras,detalle", [
    ((), (("202610", "1", "1", "1", "0", "0"),), "carga promovida=False, cabeceras=True"),
    ((("202610", "zR1.infoar", "0" * 64, "INFOAR"),), (), "carga promovida=True, cabeceras=False"),
])
def test_estricto_mes_incompleto(tmp_path, monkeypatch, capsys, cargas, cabeceras, detalle):
    _base_lista(tmp_path, monkeypatch, "26001EC01000001A\n")
    _meses_extra(monkeypatch, cargas, cabeceras)
    rc, out = _estricto(tmp_path, capsys, "202610", MES)
    assert rc == 1 and detalle in out


def test_estricto_diferencia_tiene_prioridad_sobre_no_evaluado(tmp_path, monkeypatch, capsys):
    _base(monkeypatch, archivos={}, despachos=["D1"], items=[], subitems=[], infoar=True)
    rc, out = _estricto(tmp_path, capsys, MES, "202612")
    assert "NO_EVALUADO" in out and "mes obligatorio ausente" in out and rc == 1


def test_lista_numera_filas_fisicas_con_linea_blanca(tmp_path, monkeypatch, capsys):
    _base_lista(tmp_path, monkeypatch, "Declaracion\n26001EC01000001A\n\nMAL\n")
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and "identificador Expo inválido" in out and "[4]" in out


@pytest.mark.parametrize("archivo", ["zR1.INFOAR", "zR1.desconocida", "zR1.mes.extra", "zR1.", "zR2.mes", ""])
def test_fuente_no_reconocida_con_lista_valida(tmp_path, monkeypatch, capsys, archivo):
    _base_lista(tmp_path, monkeypatch, "Declaracion\n26001EC01000001A\n")
    original = c.psql

    def consultar(sql):
        if "ingest.carga_control" in sql:
            return [[MES, archivo, "0" * 64, "extra"]]
        return original(sql)

    monkeypatch.setattr(c, "psql", consultar)
    rc, out = _correr(tmp_path, capsys, "--estricto")
    assert rc == 1 and "archivo de carga no reconocido" in out


def test_fuente_desconocida_junto_a_cargas_validas(tmp_path, monkeypatch, capsys):
    _base_lista(tmp_path, monkeypatch, "Declaracion\n26001EC01000001A\n")
    _meses_extra(monkeypatch, cargas=[(MES, "zR1.infoar.extra", "0" * 64, "extra")])
    rc, out = _correr(tmp_path, capsys, "--estricto")
    assert rc == 1 and "archivo de carga no reconocido" in out


@pytest.mark.parametrize("titulo,esperado", [("DeclaracionesErroneas", 1), ("DestinacionX", 1),
                                            ("DECLARACIÓN", 0), ("Destinación", 0)])
def test_titulo_expo_exacto(tmp_path, monkeypatch, capsys, titulo, esperado):
    _base_lista(tmp_path, monkeypatch, f"{titulo}\n26001EC01000001A\n")
    rc, out = _correr(tmp_path, capsys)
    assert rc == esperado
    assert ("lista Expo inválida" in out) == (esperado == 1)


@pytest.mark.parametrize("cabecera,linea", [("Declaracion\n", 4), ("", 3)])
def test_inicio_fisico_despues_de_campo_multilinea(tmp_path, monkeypatch, capsys, cabecera, linea):
    _base_lista(tmp_path, monkeypatch, cabecera + '26001EC01000001A\t"uno\ndos"\nMAL\t"tres\ncuatro"\n')
    rc, out = _correr(tmp_path, capsys)
    assert rc == 1 and f"primeras filas: [{linea}]" in out


# --- A34: excepciones exactas de defectos de origen ----------------------------------------------------------------

D_EXC = "26001EC01000001A"
FILA_ROTA = (f'"{D_EXC}"|"05/11/26"|"06/11/26"|"06/11/26"|"30715228277"|"PRES"|"FCA"|"DOL"|""|""|1u.00|0.00|0.00|"4"|1'
             '|1.000')


def _defecto_zr1(tmp_path, monkeypatch, vigente=None):
    """zR1 con un FOB corrupto en la fila 1. vigente: respuesta simulada de la versión vigente del despacho."""
    archivos = _crudos(tmp_path, [(D_EXC, "0001", "1.00", "1.00")], [(D_EXC, "0001", "0001", "1.00")])
    zr1 = tmp_path / archivos["zR1"][1]
    zr1.write_text(FILA_ROTA + "\r\n", encoding="latin-1")
    archivos["zR1"] = (hashlib.sha256(zr1.read_bytes()).hexdigest(), archivos["zR1"][1])
    _base(monkeypatch, archivos=archivos, despachos=[D_EXC], items=[(D_EXC, "0001", "2026-11-05", "1.00")],
          subitems=[(D_EXC, "0001", "0001", "1.00")])
    original = c.psql

    def psql(sql):
        if "d.fob_monto" in sql and vigente is not None:
            return vigente
        filas = original(sql)
        if "GROUP BY 1) d" in sql:
            filas = [[*f[:3], "0", *f[4:]] for f in filas]     # como en la base real: el FOB ilegible queda NULL
        return filas
    monkeypatch.setattr(c, "psql", psql)
    return archivos["zR1"][0]


def _excepcion(tmp_path, sha, **cambios):
    e = {"id": "EXC-PRUEBA", "periodo": MES, "tipo": "zR1", "fuente": "mes", "sha256": sha, "linea": 1,
         "campo": "campo 11", "motivo": "formato inválido '1u.00'", "crudo": FILA_ROTA,
         "justificacion": "prueba", "aprobado": "2026-12-18"}
    e.update(cambios)
    ruta = tmp_path / "excepciones.json"
    ruta.write_text(json.dumps([{k: v for k, v in e.items() if v is not None}]), encoding="utf-8")
    return ruta


def test_defecto_de_origen_sin_excepcion_es_diferencia(tmp_path, monkeypatch, capsys):
    _defecto_zr1(tmp_path, monkeypatch)
    vacia = tmp_path / "vacia.json"
    vacia.write_text("[]")
    rc, out = _correr(tmp_path, capsys, "--excepciones", str(vacia))
    assert rc == 1 and "formato inválido '1u.00'" in out


def test_excepcion_exacta_pasa_a_aviso(tmp_path, monkeypatch, capsys):
    sha = _defecto_zr1(tmp_path, monkeypatch)
    rc, out = _correr(tmp_path, capsys, "--excepciones", str(_excepcion(tmp_path, sha)), "--estricto")
    assert rc == 0, out
    assert "defecto de origen exceptuado EXC-PRUEBA" in out and "sin uso" not in out


@pytest.mark.parametrize("cambio", [{"linea": 2}, {"crudo": FILA_ROTA + " "}, {"sha256": "a" * 64},
                                    {"motivo": "otro"}, {"campo": "campo 10"}, {"periodo": "202610"},
                                    {"fuente": "infoar"}])
def test_excepcion_que_no_coincide_en_todo_no_aplica(tmp_path, monkeypatch, capsys, cambio):
    sha = _defecto_zr1(tmp_path, monkeypatch)
    rc, out = _correr(tmp_path, capsys, "--excepciones", str(_excepcion(tmp_path, sha, **cambio)))
    assert rc == 1 and "exceptuado" not in out


CORRECCION = {"corregido_en": "202612", "despacho_id": D_EXC, "fecha_oficializacion": "2026-11-05",
              "fob_esperado": "1.00", "divisa_esperada": "PES"}
VIGENTE = ["202612", "2026-11-05", "1.00", "PES"]


@pytest.mark.parametrize("vigente,rc", [
    ([VIGENTE], 0), ([["202611", *VIGENTE[1:]]], 1), ([], 1), ([VIGENTE, VIGENTE], 1),
    ([["202612", "2026-11-06", "1.00", "PES"]], 1),
    ([VIGENTE[:3] + ["DOL"]], 1), ([VIGENTE[:3] + [""]], 1),
    *[([VIGENTE[:2] + [fob, "PES"]], 1) for fob in ("", "0.00", "0.99", "1.01", "999.99")],
])
def test_excepcion_con_correccion_verifica_la_version_vigente(tmp_path, monkeypatch, capsys, vigente, rc):
    sha = _defecto_zr1(tmp_path, monkeypatch, vigente=vigente)
    codigo, out = _correr(tmp_path, capsys, "--excepciones", str(_excepcion(tmp_path, sha, **CORRECCION)), "--estricto")
    assert codigo == rc, out
    if rc:
        assert "la versión vigente no es la corrección declarada" in out


def test_excepcion_sin_uso_es_aviso(tmp_path, monkeypatch, capsys):
    _base_lista(tmp_path, monkeypatch, "26001EC01000001A\n")
    rc, out = _correr(tmp_path, capsys, "--excepciones", str(_excepcion(tmp_path, "b" * 64)))
    assert rc == 0 and "excepción de origen sin uso" in out and "EXC-PRUEBA" in out


@pytest.mark.parametrize("cambio", [{"justificacion": None}, {"extra": 1}, {"sha256": "ABC"}, {"linea": "1"},
                                    {"aprobado": False}, {"aprobado": ""}, {"aprobado": "2026-02-30"},
                                    {"aprobado": "20261218"}, {"id": 3}, {"id": " "}, {"linea": True},
                                    {**CORRECCION, "fecha_oficializacion": "2026-04-31"},
                                    {**CORRECCION, "fob_esperado": 1.0}, {**CORRECCION, "fob_esperado": "1.001"},
                                    {**CORRECCION, "divisa_esperada": "pes"}, {**CORRECCION, "divisa_esperada": None},
                                    {"justificacion": "  "}, {"corregido_en": "202612"},
                                    {**CORRECCION, "corregido_en": "202611"},
                                    {**CORRECCION, "despacho_id": "26001EC01000002B"}])
def test_archivo_de_excepciones_invalido_es_error(tmp_path, monkeypatch, capsys, cambio):
    sha = _defecto_zr1(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as e:
        _correr(tmp_path, capsys, "--excepciones", str(_excepcion(tmp_path, sha, **cambio)))
    assert e.value.code == 2 and "excepciones de origen" in capsys.readouterr().err


def test_ids_repetidos_son_error(tmp_path):
    ruta = _excepcion(tmp_path, "c" * 64)
    ruta.write_text(json.dumps(json.loads(ruta.read_text()) * 2))
    with pytest.raises(ValueError, match="id repetido"):
        c.cargar_excepciones(ruta)


def test_excepciones_del_repositorio_son_validas():
    ids = [e["id"] for e in c.cargar_excepciones(c.EXCEPCIONES_DEFECTO)]
    assert ids == ["EXC-202402-INFOAR-CABECERA-10331", "EXC-202505-ZR1-70330", "EXC-202505-ZR9-112868"]


@pytest.mark.parametrize("invertir", [False, True])
def test_defecto_duplicado_con_otro_id_y_distinta_correccion(tmp_path, invertir):
    ruta = _excepcion(tmp_path, "c" * 64)
    original = json.loads(ruta.read_text())[0]
    reglas = [original, {**original, **CORRECCION, "id": "OTRA"}]
    ruta.write_text(json.dumps(reglas[::-1] if invertir else reglas))
    with pytest.raises(ValueError, match="defecto duplicado"):
        c.cargar_excepciones(ruta)


FILA_HUERFANA = f'"{D_EXC}"|b0002"|"0000"|"AA(SEDAL)-"|0.00|0.00'
MOTIVO_HUERFANA = "subítem sin ítem en zR5: ítem 'b0002\"'"
SUBITEM = ["0002", "0000", "AA(SEDAL)-"]


def _huerfano_zr9(tmp_path, monkeypatch, vigente=(VIGENTE,), detalle=(("AA(SEDAL)-",),)):
    """zR9 con un subítem cuyo ítem tiene un byte corrupto (fila 2): el cargador lo rechazó por FK."""
    archivos = _crudos(tmp_path, [(D_EXC, "0001", "1.00", "1.00")], [(D_EXC, "0001", "0001", "1.00")])
    zr9 = tmp_path / archivos["zR9"][1]
    zr9.write_bytes(zr9.read_bytes() + FILA_HUERFANA.encode("latin-1") + b"\r\n")
    archivos["zR9"] = (hashlib.sha256(zr9.read_bytes()).hexdigest(), archivos["zR9"][1])
    _base(monkeypatch, archivos=archivos, despachos=[D_EXC], items=[(D_EXC, "0001", "2026-11-05", "1.00")],
          subitems=[(D_EXC, "0001", "0001", "1.00")])
    original = c.psql

    def psql(sql):
        if "s.detalle_completo" in sql:
            return [list(f) for f in detalle]
        if "d.fob_monto" in sql:
            return [list(f) for f in vigente]
        return original(sql)
    monkeypatch.setattr(c, "psql", psql)
    return archivos["zR9"][0]


def _excepcion_huerfana(tmp_path, sha, **cambios):
    return _excepcion(tmp_path, sha, **{"tipo": "zR9", "linea": 2, "campo": "item", "motivo": MOTIVO_HUERFANA,
                                         "crudo": FILA_HUERFANA, **CORRECCION, "subitem_esperado": SUBITEM, **cambios})


def test_subitem_huerfano_sin_excepcion_es_diferencia(tmp_path, monkeypatch, capsys):
    _huerfano_zr9(tmp_path, monkeypatch)
    vacia = tmp_path / "vacia.json"
    vacia.write_text("[]")
    rc, out = _correr(tmp_path, capsys, "--excepciones", str(vacia))
    assert rc == 1 and "subítems sin ítem en zR5" in out and "fila 2" in out


def test_subitem_huerfano_con_excepcion_y_correccion_vigente(tmp_path, monkeypatch, capsys):
    sha = _huerfano_zr9(tmp_path, monkeypatch)
    rc, out = _correr(tmp_path, capsys, "--excepciones", str(_excepcion_huerfana(tmp_path, sha)), "--estricto")
    assert rc == 0, out
    assert "defecto de origen exceptuado EXC-PRUEBA" in out


@pytest.mark.parametrize("cambio", [{"linea": 1}, {"crudo": FILA_HUERFANA.replace("b0002", "c0002")},
                                    {"sha256": "a" * 64}, {"motivo": "otro"}, {"campo": "subitem"},
                                    {"tipo": "zR5"}])
def test_subitem_huerfano_excepcion_inexacta_no_aplica(tmp_path, monkeypatch, capsys, cambio):
    sha = _huerfano_zr9(tmp_path, monkeypatch)
    rc, out = _correr(tmp_path, capsys, "--excepciones", str(_excepcion_huerfana(tmp_path, sha, **cambio)))
    assert rc == 1 and "subítems sin ítem en zR5" in out


@pytest.mark.parametrize("detalle", [(), (("AA(OTRO)-",),), (("AA(SEDAL)-",), ("AA(SEDAL)-",))])
def test_subitem_huerfano_exige_el_subitem_en_la_vigente(tmp_path, monkeypatch, capsys, detalle):
    sha = _huerfano_zr9(tmp_path, monkeypatch, detalle=detalle)
    rc, out = _correr(tmp_path, capsys, "--excepciones", str(_excepcion_huerfana(tmp_path, sha)))
    assert rc == 1 and "no trae el subítem 0002/0000" in out


@pytest.mark.parametrize("valor", [["0002", "0000"], ["2", "0000", "x"], ["0002", "0000", " "], "0002/0000/x",
                                   ["0002", "0000", 1]])
def test_subitem_esperado_invalido_es_error(tmp_path, valor):
    ruta = _excepcion_huerfana(tmp_path, "c" * 64, subitem_esperado=valor)
    with pytest.raises(ValueError, match="subitem_esperado"):
        c.cargar_excepciones(ruta)


def test_subitem_esperado_sin_correccion_es_error(tmp_path):
    ruta = _excepcion(tmp_path, "c" * 64, subitem_esperado=SUBITEM)
    with pytest.raises(ValueError):
        c.cargar_excepciones(ruta)


@pytest.mark.parametrize("quitar", [("subitem_esperado",), ("subitem_esperado", *CORRECCION)])
def test_huerfano_sin_evidencia_posterior_es_error_de_argumentos(tmp_path, monkeypatch, capsys, quitar):
    """A50: sin subitem_esperado, o sin corrección, la regla de un huérfano zR9 no se carga (salida 2)."""
    sha = _huerfano_zr9(tmp_path, monkeypatch, detalle=())
    ruta = _excepcion_huerfana(tmp_path, sha)
    e = json.loads(ruta.read_text())[0]
    for k in quitar:
        del e[k]
    ruta.write_text(json.dumps([e]))
    with pytest.raises(SystemExit) as exc:
        _correr(tmp_path, capsys, "--excepciones", str(ruta), "--estricto")
    assert exc.value.code == 2 and "requiere corrección y subitem_esperado" in capsys.readouterr().err


# --- M13: instantánea común ------------------------------------------------------------------------------------

class _Proc:
    def __init__(self, salida):
        import io
        self.stdin, self.stdout, self.esperado = io.StringIO(), io.StringIO(salida), False
        self.stdin.close = lambda: None

    def wait(self, timeout=None):
        self.esperado = True

    def kill(self):
        pass


def test_todas_las_consultas_importan_la_misma_instantanea(monkeypatch, capsys):
    proc = _Proc("00000003-0000001B-1\n")
    entradas = []

    class _Res:
        stdout = ""

    monkeypatch.setattr(c.subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(c.subprocess, "run", lambda cmd, input, **kw: entradas.append(input) or _Res())
    with ABRIR_INSTANTANEA() as sid:
        c.psql("COPY (SELECT 1) TO STDOUT;")
        c.psql("COPY (SELECT 2) TO STDOUT;")
    c.psql("SELECT 3;")
    assert sid == "00000003-0000001B-1"
    for e in entradas[:2]:
        assert "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;" in e
        assert f"SET TRANSACTION SNAPSHOT '{sid}';" in e and e.rstrip().endswith("COMMIT;")
    assert "SNAPSHOT" not in entradas[2]          # fuera de la corrida, sin instantánea
    exportadora = proc.stdin.getvalue()
    assert exportadora.startswith("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;")
    assert "pg_export_snapshot()" in exportadora and exportadora.endswith("COMMIT;\n") and proc.esperado
    assert c._INSTANTANEA is None


@pytest.mark.parametrize("salida", ["", "ERROR:  algo\n", "00000003-0000001B-1; DROP\n"])
def test_sin_instantanea_valida_no_se_concilia(monkeypatch, salida):
    proc = _Proc(salida)
    monkeypatch.setattr(c.subprocess, "Popen", lambda *a, **kw: proc)
    with pytest.raises(RuntimeError, match="instantánea"):
        with ABRIR_INSTANTANEA():
            pass
    assert c._INSTANTANEA is None and proc.esperado


def test_main_concilia_dentro_de_la_instantanea(tmp_path, monkeypatch, capsys):
    from contextlib import contextmanager

    archivos = _crudos(tmp_path, [("D1", "0001", "100.00", "100.00")], [("D1", "0001", "0001", "100.00")])
    _base(monkeypatch, archivos=archivos, despachos=["D1"], items=[("D1", "0001", "2026-11-05", "100.00")],
          subitems=[("D1", "0001", "0001", "100.00")])
    consultar, dentro = c.psql, []

    @contextmanager
    def instantanea():
        c._INSTANTANEA = "1-1-1"
        try:
            yield "1-1-1"
        finally:
            c._INSTANTANEA = None

    def psql(sql):
        dentro.append(c._INSTANTANEA)
        return consultar(sql)

    monkeypatch.setattr(c, "abrir_instantanea", instantanea)
    monkeypatch.setattr(c, "psql", psql)
    rc, _ = _correr(tmp_path, capsys)
    assert rc == 0 and dentro and set(dentro) == {"1-1-1"}


def test_no_se_anidan_instantaneas(monkeypatch):
    proc = _Proc("00000003-0000001B-1\n")
    monkeypatch.setattr(c.subprocess, "Popen", lambda *a, **kw: proc)
    with ABRIR_INSTANTANEA():
        with pytest.raises(RuntimeError, match="no se anidan"):
            with ABRIR_INSTANTANEA():
                pass
        assert c._INSTANTANEA == "00000003-0000001B-1"
    assert c._INSTANTANEA is None


def test_dos_hilos_no_abren_dos_instantaneas(monkeypatch):
    """A56: el segundo hilo llega mientras el primero espera la respuesta de pg_export_snapshot."""
    import threading

    dentro, seguir, errores, abiertas = threading.Event(), threading.Event(), [], []

    class _Lento(_Proc):
        def __init__(self):
            super().__init__("")
            self.stdout = self

        def readline(self):
            dentro.set()
            seguir.wait(5)
            return "00000003-0000001B-1\n"

    monkeypatch.setattr(c.subprocess, "Popen", lambda *a, **kw: _Lento())

    def correr():
        try:
            with ABRIR_INSTANTANEA() as sid:
                abiertas.append(sid)
        except RuntimeError as exc:
            errores.append(str(exc))

    a = threading.Thread(target=correr)
    a.start()
    assert dentro.wait(5)
    b = threading.Thread(target=correr)
    b.start()
    b.join(5)
    seguir.set()
    a.join(5)
    assert len(abiertas) == 1 and len(errores) == 1 and "no se anidan" in errores[0]
    assert c._INSTANTANEA is None
