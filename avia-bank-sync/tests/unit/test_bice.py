import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from avia import oportunicars
from avia.connectors.base import BankError
from avia.connectors.bice import BicePortal, parse_pages, parse_rows
from avia.portal.banks import PORTALS

PAGINA1 = (Path(__file__).resolve().parent.parent / "fixtures" / "bice-pagina1.txt").read_text()


def test_lee_la_pagina_real_en_orden_cronologico():
    c = parse_pages([PAGINA1])
    assert c.account_number == "24-00518-6"
    assert c.until == date(2026, 12, 16)
    assert c.period_opening == 10_000_000 and c.booked == 6_938_086 and c.available == 6_938_086
    assert len(c.rows) == 10 and c.chain_errors() == []
    first, last = c.rows[0], c.rows[-1]
    assert (first.date, first.direction, first.amount, first.doc) == (date(2026, 12, 15), "SALIDA", 17_814_426, "265374259")
    assert (last.direction, last.amount, last.balance) == ("SALIDA", 5_700_000, 6_938_086)
    assert c.opening == 3_175_551 and not c.complete  # faltan páginas antiguas: el saldo inicial no calza
    assert sum(r.amount for r in c.rows if r.direction == "ENTRADA") == 28_276_961
    assert sum(r.amount for r in c.rows if r.direction == "SALIDA") == 24_514_426


def test_paginas_repetidas_no_duplican_y_se_ordenan():
    filas = PAGINA1.split("16 dic 2026\t\nCargos\n20574556")
    nueva = filas[0]                               # página «1»: encabezado + primera línea
    vieja = "16 dic 2026\t\nCargos\n20574556" + filas[1]  # página «2»: el resto
    c = parse_pages([nueva, vieja, vieja])
    assert len(c.rows) == 10 and c.chain_errors() == [] and c.pages == 3


def test_cartola_completa_cuando_el_saldo_inicial_calza():
    texto = PAGINA1.replace("CLP 10.000.000", "CLP 3.175.551")
    assert parse_pages([texto]).complete


def test_no_confunde_otros_textos():
    assert parse_rows("01/12/2026 TRANSFERENCIA 000123456 50.000 1.050.000") == []


def test_portal_bice_configurado():
    p = PORTALS["bice"]
    assert p.is_login("https://login.bice.cl/?client_id=x") and not p.is_success("https://login.bice.cl/x")
    assert p.is_success("https://banking.bice.cl/inicio")


def test_conector_entrega_cuenta_saldo_y_movimientos():
    con = BicePortal({}, "24-00518-6")
    con._cartola = parse_pages([PAGINA1])
    [acct] = con.get_accounts()
    assert acct.masked_number == "****5186"
    [bal] = con.get_balances([acct])
    assert int(bal.booked) == 6_938_086
    txs = con.get_transactions(acct, date(2026, 12, 1))
    assert len(txs) == 10 and len({t.external_id for t in txs}) == 10
    assert int(txs[0].amount) == -17_814_426 and txs[0].bank_reference == "265374259"


def _destino():
    return oportunicars.Destino(url="https://ejemplo.test/sistema", secreto="s" * 48, cuenta_bice="24-00518-6",
                                cuenta_id="CTA-BANCO-CHILE", horas=((9, 20), (18, 20)))


def test_envia_por_lotes_encadenados(monkeypatch):
    monkeypatch.setattr(oportunicars, "LOTE", 4)
    c = parse_pages([PAGINA1])
    vistos = []

    def servidor(req: httpx.Request) -> httpx.Response:
        assert req.headers["x-oc-robot"] == "s" * 48
        b = json.loads(req.content)
        vistos.append(b)
        return httpx.Response(200, json={"ok": True, "data": {"nuevos": len(b["rows"]), "repetidos": 0}})

    res = oportunicars.enviar(_destino(), c, httpx.Client(transport=httpx.MockTransport(servidor)))
    assert res == {"nuevos": 10, "repetidos": 0, "lotes": 3}
    assert [len(b["rows"]) for b in vistos] == [4, 4, 2]
    assert vistos[0]["opening"] == 3_175_551 and vistos[0]["format"] == "bice" and vistos[0]["op"] == "cartola"
    assert vistos[1]["opening"] == vistos[0]["rows"][-1]["balance"]  # cada lote parte donde terminó el anterior
    assert vistos[1]["offset"] == 4 and len({b["requestId"] for b in vistos}) == 3


def test_clave_rechazada_y_error_del_servidor():
    c = parse_pages([PAGINA1])
    with pytest.raises(BankError, match="clave del robot"):
        oportunicars.enviar(_destino(), c, httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401))))
    malo = httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": False, "error": "Descuadre en la línea 3"}))
    with pytest.raises(BankError, match="Descuadre"):
        oportunicars.enviar(_destino(), c, httpx.Client(transport=malo))


def test_no_envia_si_la_cartola_no_cuadra():
    c = parse_pages([PAGINA1])
    c.rows[3].balance += 1
    with pytest.raises(BankError, match="no cuadra"):
        oportunicars.enviar(_destino(), c, httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))))


def test_destino_desde_el_entorno(monkeypatch):
    monkeypatch.delenv("OPORTUNICARS_ROBOT_SECRET", raising=False)
    assert oportunicars.destino() is None
    monkeypatch.setenv("OPORTUNICARS_ROBOT_SECRET", "x" * 48)
    monkeypatch.setenv("OPORTUNICARS_HORAS", "9:20, 18:05")
    d = oportunicars.destino()
    assert d.horas == ((9, 20), (18, 5)) and d.cuenta_id == "CTA-BANCO-CHILE" and d.url.endswith("/sistema")
