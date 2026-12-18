"""Pruebas del conciliador de exportación. No usan la base: `psql` se reemplaza por una base simulada."""
import hashlib
from decimal import Decimal
from pathlib import Path

import pytest

import conciliar_exportacion_crudos as c

MES = "202611"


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
        f'"{d}"|"{i}"|"{s}"|"AA(X)-"|1|{f}\n' for d, i, s, f in zr9), encoding="latin-1")
    rel = Path("2026/11_noviembre/raw/exportacion") / f"{MES}Expo"
    return {t: (hashlib.sha256((carpeta / f"{t}.txt").read_bytes()).hexdigest(), str(rel / f"{t}.txt"))
            for t in ("zR1", "zR5", "zR9")}


def _base(monkeypatch, *, archivos, despachos, items, subitems, sha=None):
    """items: [(despacho, item, fecha, fob)], subitems: [(despacho, item, subitem, fob)]."""
    def psql(sql):
        if "ingest.carga_control" in sql:
            return [[MES, t, "mes", (sha or {}).get(t, h), o] for t, (h, o) in archivos.items()]
        if "GROUP BY 1) d" in sql:
            return [[MES, str(len(despachos)), str(len(despachos)), str(len(despachos)),
                     str(len(items)), str(sum(Decimal(f) for *_, f in items))]]
        if "FROM exportacion_items WHERE mes_archivo" in sql:
            return [[d, i, fe, f] for d, i, fe, f in items]
        if "FROM exportacion_subitems" in sql:
            return [[d, i, s, f, "1"] for d, i, s, f in subitems]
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
    assert "subítems con FOB distinto" in out and "D1/0001/0001" in out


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
