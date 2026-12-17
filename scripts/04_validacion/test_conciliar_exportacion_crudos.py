"""Pruebas de las funciones puras del conciliador de exportación (no usan la base)."""
from decimal import Decimal
from pathlib import Path

import pytest

import conciliar_exportacion_crudos as c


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
    assert [f for _, f in lec.ocurrencias[("D1", "0001")]] == [Decimal("100.00"), Decimal("90.00")]
    assert len(lec.problemas) == 2   # importe inválido y columnas faltantes, no ceros silenciosos
    assert lec.fob == Decimal("190.00")
