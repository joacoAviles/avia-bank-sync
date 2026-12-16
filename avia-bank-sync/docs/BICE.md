# Banco BICE · Empresas → Oportunicars

AVIA entra al **Nuevo Portal Empresas** de BICE (banking.bice.cl) con el RUT y la clave guardados
(cifrados), lee la **Cartola provisoria** completa (todas las páginas) y la envía a
admin.oportunicars.cl **dos veces al día** (09:20 y 18:20, hora de Santiago).

- Login: Keycloak en `login.bice.cl` (`#username`, `#password`, `#kc-login`). Verificado el 2026-12-16
  sobre la página pública. Si el portal pide elegir empresa o una aprobación, se resuelve una vez en la vista en vivo.
- Lectura: `avia/connectors/bice.py`. Se recorre el menú por texto visible («Cartola provisoria»), se elige la
  cuenta (`OPORTUNICARS_BICE_CUENTA`), se sube «Filas por página» y se pasa con «Siguiente».
  El texto se lee con las mismas reglas que el importador de Oportunicars (`cartolas.js`, formato `bice`).
- Envío: `avia/oportunicars.py` → función `sistema` de Supabase con la cabecera `x-oc-robot`.
  Oportunicars valida la cadena de saldos y guarda solo lo nuevo: **reenviar no duplica**.
  Los movimientos llegan a «Por completar» de la cuenta BICE (`CTA-BANCO-CHILE`).
- Bitácora: cada envío queda en los eventos de AVIA (`GET /v1/events`, tipo `oportunicars`) y en
  `app.bitacora` de Supabase (acción `robot:cartola`). Si falla, avisa por `AVIA_NOTIFY_WEBHOOK_URL`.

## Puesta en marcha (una vez)

1. **Actualizar AVIA** en el servidor (respalda antes, como siempre): `git pull && sudo bash install.sh`.
2. **Clave del robot**: en Supabase › SQL Editor, `select valor from app.config where clave = 'robot';`
   Cópiala en el `.env` de AVIA como `OPORTUNICARS_ROBOT_SECRET=` (nunca en commits ni chat) y
   `docker compose up -d avia-api`.
3. **Conectar BICE**: en Actual › Bancos chilenos › *Banco BICE · Empresas*, ingresa RUT y clave Internet.
4. **Probar**: `docker compose exec avia-api python -m avia.oportunicars --prueba` (solo lee y muestra
   cuántos movimientos ve) y luego sin `--prueba` (envía). Revisa en el admin la cuenta BICE.

## Si BICE cambia su portal

El error dice en qué página quedó. `python -m avia.recon bice` registra la estructura (enmascarada) para
ajustar la navegación en `bice.py`.
