"""Envío automático de la cartola BICE a Oportunicars (admin.oportunicars.cl).

Dos veces al día (OPORTUNICARS_HORAS, por defecto 09:20 y 18:20, hora de Santiago) AVIA entra a BICE con la
conexión «Banco BICE · Empresas» ya guardada (RUT y clave cifrados), lee la cartola provisoria completa y la
envía a la función «sistema» de Oportunicars con su clave de robot (cabecera x-oc-robot).

Oportunicars la importa con las mismas reglas que pegarla a mano en Administrar › Cartolas: valida que cada
saldo calce, guarda solo lo nuevo (huella: fecha, sentido, monto, saldo y N° de operación) y deja los
movimientos en «Por completar». Repetir el envío no duplica nada.

Uso manual dentro del contenedor:
    python -m avia.oportunicars           # lee y envía
    python -m avia.oportunicars --prueba  # solo lee y muestra el resumen (no envía)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from . import db
from .config import _read_secret
from .connectors.base import AuthorizationRequired, BankError
from .connectors.bice import BicePortal, Cartola
from .engine import repo

log = logging.getLogger("avia.oportunicars")

URL_DEFECTO = "https://lxyqosqgvkgjybgffdob.supabase.co/functions/v1/sistema"
LOTE = 200  # máximo de líneas por envío que acepta Oportunicars


@dataclass(frozen=True)
class Destino:
    """A dónde y cómo se envía la cartola."""
    url: str
    secreto: str
    cuenta_bice: str | None
    cuenta_id: str
    horas: tuple[tuple[int, int], ...]


def destino() -> Destino | None:
    """Configuración desde el entorno; None si falta la clave del robot (envío desactivado)."""
    secreto = _read_secret("OPORTUNICARS_ROBOT_SECRET") or ""
    if not secreto:
        return None
    horas = []
    for h in (os.environ.get("OPORTUNICARS_HORAS") or "09:20,18:20").split(","):
        if h.strip():
            hh, _, mm = h.strip().partition(":")
            horas.append((int(hh), int(mm or 0)))
    return Destino(url=os.environ.get("OPORTUNICARS_URL") or URL_DEFECTO, secreto=secreto,
                   cuenta_bice=os.environ.get("OPORTUNICARS_BICE_CUENTA") or None,
                   cuenta_id=os.environ.get("OPORTUNICARS_CUENTA_ID") or "CTA-BANCO-CHILE", horas=tuple(horas))


def lotes(c: Cartola) -> list[dict[str, Any]]:
    """Divide la cartola en envíos de hasta LOTE líneas, cada uno con su saldo de partida encadenado."""
    out, prev = [], c.opening
    for i in range(0, len(c.rows), LOTE):
        parte = c.rows[i:i + LOTE]
        out.append({"opening": prev, "offset": i, "rows": [r.as_oportunicars() for r in parte]})
        prev = parte[-1].balance
    return out


def enviar(d: Destino, c: Cartola, cliente: httpx.Client | None = None) -> dict[str, Any]:
    """Envía la cartola por lotes y devuelve cuántos movimientos eran nuevos y cuántos ya estaban."""
    if c.chain_errors():
        raise BankError(f"BICE: la cartola leída no cuadra en las líneas {c.chain_errors()[:5]}; no se envía")
    total = {"nuevos": 0, "repetidos": 0, "lotes": 0}
    run = uuid.uuid4().hex[:12]
    http = cliente or httpx.Client(timeout=120)
    try:
        for n, lote in enumerate(lotes(c)):
            cuerpo = {"op": "cartola", "accountId": d.cuenta_id, "requestId": f"robot-bice-{run}-{n}", "format": "bice", **lote}
            r = http.post(d.url, headers={"x-oc-robot": d.secreto, "Content-Type": "application/json"},
                          content=json.dumps(cuerpo))
            if r.status_code == 401:
                raise BankError("Oportunicars rechazó la clave del robot (OPORTUNICARS_ROBOT_SECRET)")
            data = r.json() if r.content else {}
            if r.status_code >= 400 or not data.get("ok"):
                raise BankError(f"Oportunicars no importó el lote {n + 1}: {str(data.get('error') or r.status_code)[:200]}")
            total["nuevos"] += int(data["data"].get("nuevos", 0))
            total["repetidos"] += int(data["data"].get("repetidos", 0))
            total["lotes"] += 1
    finally:
        if cliente is None:
            http.close()
    return total


def conexion_bice() -> dict | None:
    """La conexión BICE activa más reciente."""
    with db.tx() as conn:
        return conn.execute("SELECT c.*, b.connector FROM connections c JOIN banks b ON b.id = c.bank_id"
                            " WHERE c.bank_id = 'bice' AND c.deleted_at IS NULL ORDER BY c.updated_at DESC LIMIT 1").fetchone()


def ejecutar(engine, d: Destino | None = None, solo_leer: bool = False) -> dict[str, Any]:
    """Lee la cartola BICE con la conexión guardada y la envía; registra el resultado en la bitácora de AVIA."""
    d = d or destino()
    if d is None:
        return {"estado": "desactivado", "motivo": "Falta OPORTUNICARS_ROBOT_SECRET"}
    row = conexion_bice()
    if not row:
        return {"estado": "sin_conexion", "motivo": "Inicia sesión en «Banco BICE · Empresas» (Bancos chilenos)"}
    cid = row["id"]
    try:
        con = engine.build_connector(row)
        bice = BicePortal(con.credentials, d.cuenta_bice)
        c = bice.cartola()
        res = {"estado": "leida", "movimientos": len(c.rows), "paginas": c.pages, "completa": c.complete,
               "saldo_contable": c.booked, "hasta": c.until.isoformat() if c.until else None}
        if not solo_leer:
            res.update(enviar(d, c), estado="enviada")
        nivel, msg = ("info", f"Cartola BICE → Oportunicars: {res.get('nuevos', 0)} nuevos, {res.get('repetidos', 0)} ya estaban") \
            if not solo_leer else ("info", f"Cartola BICE leída: {len(c.rows)} movimientos")
        if not c.complete:
            nivel, msg = "warning", msg + " · faltan páginas antiguas (el saldo inicial no calza)"
    except AuthorizationRequired as exc:
        res, nivel, msg = {"estado": "reautorizar", "motivo": str(exc)}, "error", f"BICE pide volver a iniciar sesión: {exc}"
    except Exception as exc:  # noqa: BLE001 — se registra y se reintenta en la próxima hora programada
        res, nivel, msg = {"estado": "error", "motivo": f"{type(exc).__name__}: {exc}"[:300]}, "error", f"Envío a Oportunicars falló: {exc}"[:300]
    with db.tx() as conn:
        repo.event(conn, nivel, "oportunicars", msg, connection_id=cid,
                   data={k: v for k, v in res.items() if k != "motivo"})
    log.info("oportunicars", extra={"resultado": res.get("estado")})
    return res


def main(argv: list[str] | None = None) -> int:
    """Ejecución manual: lee la cartola BICE y la envía (o solo la lee con --prueba)."""
    from .api.main import build_service
    from .config import get_settings

    ap = argparse.ArgumentParser(description="Cartola BICE → Oportunicars")
    ap.add_argument("--prueba", action="store_true", help="solo leer y mostrar el resumen, sin enviar")
    a = ap.parse_args(argv)
    settings = get_settings()
    db.init_pool(settings.database_url)
    service = build_service(settings)
    res = ejecutar(service.engine, solo_leer=a.prueba)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("estado") in ("enviada", "leida") else 1


if __name__ == "__main__":
    sys.exit(main())
