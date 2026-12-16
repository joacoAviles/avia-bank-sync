"""Banco BICE · Nuevo Portal Empresas (banking.bice.cl): cartola provisoria de la cuenta corriente.

El conector entra con tu sesión (como tú), abre «Cartola provisoria» con los mismos clics que harías,
recorre todas sus páginas («Siguiente») y lee el texto que la página muestra. Es el mismo texto que se
copia y pega en el admin de Oportunicars, y se lee con las mismas reglas (cartolas.js · formato «bice»):

    16 dic 2026 ⏎ Cargos|Abonos ⏎ N° operación ⏎ Descripción ⏎ CLP monto ⏎ CLP saldo contable

La lista viene de lo más nuevo a lo más antiguo; aquí se deja en orden cronológico y se verifica que cada
saldo = saldo anterior ± monto. Si falta una página, el «Saldo inicial» del encabezado no calza y se avisa.

Navegación: el menú del portal se recorre por texto visible («Cartola provisoria», «Cartolas», «Cuentas»…).
Si BICE cambia su portal, el error dice en qué página quedó y `python -m avia.recon bice` muestra la estructura.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from ..portal.banks import PORTALS
from ..portal.client import PortalClient
from .base import Balance, BankAccount, BankError, BankTransaction, Capability
from .portal import PortalConnector

HOME = "https://banking.bice.cl/"
MES = {"ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6, "jul": 7, "ago": 8, "sep": 9, "set": 9,
       "oct": 10, "nov": 11, "dic": 12}
MES_LARGO = {"enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7, "agosto": 8,
             "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12}
MOV = re.compile(r"(\d{1,2}) (ene|feb|mar|abr|may|jun|jul|ago|sep|set|oct|nov|dic)[a-z]* (\d{4}) (Cargos|Abonos) "
                 r"(\d{4,14}) (.+?) CLP ?(-?[\d.]+) CLP ?(-?[\d.]+)(?= |$)", re.I)
MAX_PAGES = 60


def clp(s: str | None) -> int | None:
    """'5.700.000' | '-4.838.875' → entero; None si no es un monto chileno."""
    if s is None:
        return None
    t = str(s).strip()
    neg = t.startswith("-")
    t = t.lstrip("-").replace("$", "").strip()
    if not re.fullmatch(r"\d{1,3}(\.\d{3})*|\d+", t):
        return None
    n = int(t.replace(".", ""))
    return -n if neg else n


def _flat(text: str) -> str:
    """Texto en una sola línea con espacios simples."""
    return re.sub(r"\s+", " ", text or "").strip()


@dataclass
class Movimiento:
    """Una línea de la cartola, ya en orden cronológico."""
    date: date
    direction: str  # ENTRADA | SALIDA
    amount: int
    balance: int
    doc: str
    description: str

    def key(self) -> tuple:
        """Identidad de la línea (la misma operación puede repetirse entre páginas)."""
        return (self.doc, self.date, self.direction, self.amount, self.balance)

    def as_oportunicars(self) -> dict[str, Any]:
        """Fila en el formato del importador de cartolas de Oportunicars."""
        return {"date": self.date.isoformat(), "direction": self.direction, "amount": self.amount,
                "balance": self.balance, "description": self.description, "doc": self.doc}


@dataclass
class Cartola:
    """Cartola provisoria leída: encabezado + movimientos cronológicos + chequeos."""
    account_number: str | None = None
    until: date | None = None
    period_opening: int | None = None
    booked: int | None = None
    available: int | None = None
    rows: list[Movimiento] = field(default_factory=list)
    pages: int = 0

    @property
    def opening(self) -> int | None:
        """Saldo antes de la línea más antigua leída."""
        if not self.rows:
            return self.period_opening
        f = self.rows[0]
        return f.balance - f.amount if f.direction == "ENTRADA" else f.balance + f.amount

    @property
    def complete(self) -> bool:
        """El saldo de partida calza con el «Saldo inicial» del período (no faltan páginas antiguas)."""
        return self.period_opening is None or self.opening == self.period_opening

    def chain_errors(self) -> list[int]:
        """Líneas (1..n) donde el saldo no calza con el anterior ± monto."""
        bad, prev = [], self.opening
        for i, r in enumerate(self.rows, 1):
            if prev is not None and r.balance - prev != (r.amount if r.direction == "ENTRADA" else -r.amount):
                bad.append(i)
            prev = r.balance
        return bad


def parse_rows(text: str) -> list[Movimiento]:
    """Movimientos de un texto de cartola, en el orden en que aparecen (más nuevo primero)."""
    out = []
    for m in MOV.finditer(_flat(text)):
        try:
            d = date(int(m[3]), MES[m[2].lower()], int(m[1]))
        except ValueError:
            continue
        amount, balance = clp(m[7]), clp(m[8])
        if not amount or balance is None:
            continue
        out.append(Movimiento(d, "ENTRADA" if m[4].lower().startswith("abono") else "SALIDA", abs(amount), balance,
                              m[5], m[6].strip()[:200]))
    return out


def parse_header(text: str, c: Cartola) -> None:
    """Completa número de cuenta, fecha de corte y saldos del encabezado."""
    f = _flat(text)
    g = lambda rx: (re.search(rx, f, re.I) or [None, None])[1]  # noqa: E731
    c.account_number = c.account_number or g(r"Cuenta Corriente [A-Z]* ?N[º°o]\.? ?([\d-]{5,20})")
    c.period_opening = c.period_opening if c.period_opening is not None else clp(g(r"Saldo inicial CLP ?(-?[\d.]+)"))
    c.booked = c.booked if c.booked is not None else clp(g(r"Saldo contable CLP ?(-?[\d.]+)"))
    c.available = c.available if c.available is not None else clp(g(r"Saldo disponible CLP ?(-?[\d.]+)"))
    m = re.search(r"Hasta el (\d{1,2}) ([a-záéíóú]+) (\d{4})", f, re.I)
    if m and not c.until and MES_LARGO.get(m[2].lower()):
        c.until = date(int(m[3]), MES_LARGO[m[2].lower()], int(m[1]))


def parse_pages(texts: list[str]) -> Cartola:
    """Une las páginas leídas (cada una más nueva → más antigua) en una cartola cronológica sin repetidos."""
    c, seen, rows = Cartola(), set(), []
    for t in texts:
        parse_header(t, c)
        for r in parse_rows(t):
            if r.key() not in seen:
                seen.add(r.key())
                rows.append(r)
    rows.reverse()
    c.rows, c.pages = rows, len(texts)
    return c


# ---------------------------------------------------------------- navegación en el portal
def _click_text(page, pattern: str, timeout: int = 6000) -> bool:
    """Clic en el primer elemento visible cuyo texto calce con el patrón (links, botones y menú)."""
    rx = re.compile(pattern, re.I)
    for loc in (page.get_by_role("link", name=rx), page.get_by_role("button", name=rx),
                page.get_by_role("menuitem", name=rx), page.get_by_role("tab", name=rx), page.get_by_text(rx)):
        try:
            el = loc.first
            el.wait_for(state="visible", timeout=timeout)
            el.click(timeout=timeout)
            page.wait_for_timeout(1500)
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _body(page) -> str:
    """Texto visible de la página."""
    try:
        return page.inner_text("body", timeout=10000)
    except Exception:  # noqa: BLE001
        return ""


def _on_cartola(page) -> bool:
    """La página muestra la tabla de la cartola provisoria."""
    t = _flat(_body(page))
    return bool(re.search(r"Cartola provisoria", t, re.I) and re.search(r"Saldo contable", t, re.I))


def open_cartola(page, account_number: str | None) -> None:
    """Lleva la página a «Cartola provisoria» de la cuenta pedida."""
    if not _on_cartola(page):
        page.goto(HOME, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4000)
    routes = [[r"^\s*Cartola provisoria\s*$"], [r"^\s*Cartolas?\s*$", r"Cartola provisoria"],
              [r"^\s*Cuentas?\s*$", r"Cartola provisoria"], [r"^\s*Cuentas?\s*$", r"^\s*Cartolas?\s*$", r"Cartola provisoria"],
              [r"Saldos y movimientos", r"Cartola provisoria"]]
    for route in routes:
        if _on_cartola(page):
            break
        for step in route:
            _click_text(page, step)
            if _on_cartola(page):
                break
    if not _on_cartola(page):
        raise BankError(f"BICE: no encontré «Cartola provisoria» en el menú (página: {page.url.split('?')[0][:80]})")
    if account_number:
        _choose_account(page, account_number)
    _max_rows_per_page(page)


def _choose_account(page, number: str) -> None:
    """Elige la cuenta en «Elige una cuenta» si no está ya elegida."""
    digits = re.sub(r"\D", "", number)
    head = re.sub(r"\D", "", (re.search(r"N[º°o]\.? ?([\d-]{5,20})", _flat(_body(page))) or [None, ""])[1])
    if head == digits:
        return
    for sel in page.locator("select").all():
        try:
            opts = sel.locator("option").all_inner_texts()
            hit = next((o for o in opts if re.sub(r"\D", "", o).endswith(digits)), None)
            if hit:
                sel.select_option(label=hit)
                page.wait_for_timeout(2500)
                return
        except Exception:  # noqa: BLE001
            continue
    _click_text(page, r"Elige una cuenta|Cuenta Corriente")
    pat = r"\D*".join(re.escape(ch) for ch in number if ch.isdigit())
    if not _click_text(page, pat):
        raise BankError("BICE: no pude elegir la cuenta de la cartola")
    page.wait_for_timeout(2500)


def _max_rows_per_page(page) -> None:
    """Sube «Filas por página» al máximo disponible (menos páginas que recorrer)."""
    try:
        for sel in page.locator("select").all():
            opts = [o.strip() for o in sel.locator("option").all_inner_texts()]
            nums = [o for o in opts if o.isdigit()]
            if nums and "10" in nums:
                sel.select_option(label=max(nums, key=int))
                page.wait_for_timeout(2500)
                return
        if _click_text(page, r"^\s*10\s*$", timeout=2500):
            for n in ("100", "50", "25", "20"):
                if _click_text(page, rf"^\s*{n}\s*$", timeout=1500):
                    page.wait_for_timeout(2500)
                    return
    except Exception:  # noqa: BLE001 — si no se puede, se recorren más páginas
        pass


def _next_page(page) -> bool:
    """Pasa a la página siguiente; False si no hay o el botón está deshabilitado."""
    for loc in (page.get_by_role("button", name=re.compile(r"^\s*Siguiente\s*$", re.I)),
                page.get_by_role("link", name=re.compile(r"^\s*Siguiente\s*$", re.I)),
                page.get_by_text(re.compile(r"^\s*Siguiente\s*$", re.I))):
        try:
            el = loc.first
            if not el.is_visible(timeout=1500):
                continue
            if el.is_disabled() or (el.get_attribute("aria-disabled") or "").lower() == "true" or \
                    "disabled" in (el.get_attribute("class") or "").lower():
                return False
            el.click(timeout=5000)
            page.wait_for_timeout(2000)
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def read_cartola(page, account_number: str | None) -> Cartola:
    """Abre la cartola y lee todas sus páginas."""
    open_cartola(page, account_number)
    texts, last = [], None
    for _ in range(MAX_PAGES):
        t = _body(page)
        rows = parse_rows(t)
        sig = tuple(r.key() for r in rows)
        if sig and sig == last:
            break
        texts.append(t)
        last = sig
        if not _next_page(page):
            break
    c = parse_pages(texts)
    if not c.rows and not re.search(r"no (hay|existen|registra)", _flat(" ".join(texts)), re.I):
        raise BankError("BICE: la cartola no mostró movimientos que pudiera leer")
    return c


class BicePortal(PortalConnector):
    """Conector Banco BICE (Nuevo Portal Empresas): cuenta corriente desde la cartola provisoria."""
    bank_id = portal_id = "bice"
    display_name = "Banco BICE · Empresas"
    capabilities = frozenset({Capability.ACCOUNTS, Capability.BALANCES, Capability.AVAILABLE_BALANCE,
                              Capability.TRANSACTIONS})

    def __init__(self, credentials=None, account_number: str | None = None):
        """Guarda credenciales y, si se indica, la cuenta a leer (si no, la que muestre el portal)."""
        super().__init__(credentials)
        self.account_number = account_number or (credentials or {}).get("account_number")
        self._cartola: Cartola | None = None
        self.diagnostics: list = []

    def authenticate(self) -> dict[str, Any]:
        """La sesión se prueba al abrir el portal."""
        return self.credentials

    def cartola(self) -> Cartola:
        """Lee (una vez por ejecución) la cartola provisoria completa."""
        if self._cartola is None:
            with PortalClient(PORTALS[self.portal_id], self.credentials, "bice.cl") as c:
                self.diagnostics = c.log
                self._cartola = read_cartola(c.page, self.account_number)
        return self._cartola

    def get_accounts(self) -> list[BankAccount]:
        """La cuenta corriente de la cartola."""
        c = self.cartola()
        num = c.account_number or self.account_number or "bice"
        last4 = re.sub(r"\D", "", num)[-4:]
        return [BankAccount(num, "Cuenta Corriente BICE", "checking", "CLP", f"****{last4}")]

    def get_balances(self, accounts: list[BankAccount]) -> list[Balance]:
        """Saldo contable y disponible del encabezado."""
        c = self.cartola()
        return [Balance(a.external_id, "CLP", Decimal(c.booked) if c.booked is not None else None,
                        Decimal(c.available) if c.available is not None else None, c.until or date.today())
                for a in accounts]

    def get_transactions(self, account: BankAccount, since: date) -> list[BankTransaction]:
        """Movimientos contabilizados de la cartola desde la fecha pedida."""
        out = []
        for r in self.cartola().rows:
            if r.date < since:
                continue
            eid = "bice-" + hashlib.sha256(f"{r.doc}|{r.date}|{r.direction}|{r.amount}|{r.balance}".encode()).hexdigest()[:24]
            amt = Decimal(r.amount) if r.direction == "ENTRADA" else -Decimal(r.amount)
            out.append(BankTransaction(eid, "booked", r.date, amt, "CLP", r.description, booked_date=r.date,
                                       kind="transfer_in" if r.direction == "ENTRADA" else "transfer_out",
                                       bank_reference=r.doc))
        return out
