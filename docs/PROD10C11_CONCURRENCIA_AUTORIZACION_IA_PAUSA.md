# PROD-10C1.1 — Concurrencia entre autorización IA y pausa operativa

Fecha: 2026-11-29. Rama `feat/recepcionista`, base `3ed0585`. Bot sin cambios (`de7e932`).
Solo backend. Sin modelos, migraciones, endpoints, dependencias ni cambios al motor de consumo.

## 1. Causa

| Transacción | Locks en orden |
|---|---|
| `authorize_ai_interaction` | Business `FOR UPDATE` → canal → `get_ai_usage_and_source`, que vuelve a tomar Business `FOR UPDATE` (`ai_usage.py:358`) → config `FOR UPDATE` |
| PATCH de atención (`update_receptionist_config`) | config `FOR UPDATE` → `UPDATE` config → `INSERT` de auditoría con FK a Business, que pide `FOR KEY SHARE` sobre Business |

- `FOR KEY SHARE` es incompatible con `FOR UPDATE`.
  - La autorización espera la config, y la tiene el PATCH.
  - El PATCH espera el Business para auditar, y lo tiene la autorización.
- PostgreSQL detecta el deadlock y aborta una de las dos: `deadlock detected`.
- Ocurre en ambos órdenes, tanto con la pausa como con la habilitación.

## 2. Corrección (solo `ai_usage_authorization.py`)

1. **El lock de Business pasa a `select_for_update(no_key=True)`.** Es la misma solución de PROD-10C1.
2. **El lock de la config se adelanta**: va inmediatamente después del canal y antes de `get_ai_usage_and_source`.
   - Así la espera por la config ocurre mientras solo se tiene `NO KEY UPDATE`.
   - El motor sube después a `FOR UPDATE`, sin cambios, con la config ya tomada.
   - El valor leído se aplica igual que antes: solo si la fuente actual es Recepcionista.

Con solo el punto 1 no alcanzaba: el motor re-bloquea Business `FOR UPDATE` antes de llegar a la config.

El orden de locks no cambia: Business → (canal) → config → suscripción y sesiones del motor.

## 3. Garantías de concurrencia

- **Autorizaciones concurrentes del mismo negocio:** `NO KEY UPDATE` choca consigo mismo y siguen serializadas.
  - Luego el motor toma `FOR UPDATE` como antes.
  - Sesiones, recibos, idempotencia, replays y hard cap no cambian. Los tests concurrentes de replay y de último cupo lo confirman.
- **Cambios de políticas, extensiones, cancelaciones y liquidación:** toman Business `FOR UPDATE`, que choca con `NO KEY UPDATE`. Siguen serializados con la autorización.
- **Pausa primero:**
  - La autorización espera la config. El `INSERT` de auditoría del PATCH ya no se bloquea, porque `KEY SHARE` es compatible con `NO KEY UPDATE`.
  - El PATCH confirma y la autorización ve la pausa: `automatic_attention_disabled`, sin sesión, recibo ni cargo.
- **Autorización primero:**
  - El PATCH espera la config hasta que la autorización confirma.
  - La autorización queda registrada legítimamente y la pausa se completa después. Lo siguiente ya ve la pausa.
- **Habilitación:** es simétrica. Si la habilitación va primero, la autorización la ve y pasa. Si va primero una autorización pausada, se rechaza y la habilitación se completa después.
- **Efecto lateral:** la config se bloquea ahora también cuando la fuente es Turnos IA, siempre que exista la fila (normalmente no existe). Es un lock breve, en el mismo orden, que no cambia ninguna regla.

## 4. Tests

`apps/leads/tests/test_attention_authorize_concurrency_10c11.py`: 6 tests con `TransactionTestCase` y hilos sobre PostgreSQL real.

| Test | Antes (baseline `3ed0585`) | Después |
|---|---|---|
| Pausa primero → autorización rechazada sin consumo | **deadlock detected** | OK |
| Autorización primero → registro preservado, pausa después | OK | OK |
| Habilitación primero → autorización admitida | **deadlock detected** | OK |
| Autorización pausada primero → habilitación después | **deadlock detected** | OK |
| Replays concurrentes del mismo `interaction_id`: sin duplicados | OK | OK |
| Último cupo con dos conversaciones: una sesión y `hard_cap_reached` | OK | OK |

- **Repetición:** 5 corridas seguidas OK de estos 6 tests más los concurrentes de vinculación (10B2 y 10C1), 12 tests por corrida.
- **Regresiones:**
  - `apps.leads` completo: **1034/1034 OK**. Incluye la vinculación WhatsApp, la configuración, la atención 09C1 y la entrega de credenciales.
  - Consumo IA y comercial: `appointments` `test_ai_usage_*` (S8A–S8I, complimentary) y `billing` 02B, 02E2A, 02E2B, 09D1, `test_cancellation` y `test_pr2_admin_cancel_subscription`: 486 tests.
    - 14 errores, todos en `test_cancellation.CancellationViewTest`.
    - Los 14 están en la línea base de 41 fallas de billing registrada en un export limpio de HEAD (PROD-09D1). No hay fallas nuevas.
  - `manage.py check`: sin problemas.
  - `makemigrations --check`: sin cambios.

## 5. Riesgos

- **Otros escritores sin cubrir:**
  - El patrón solo se da si un escritor bloquea la config y después escribe filas con FK a un Business que otro tiene `FOR UPDATE` esperando esa config.
  - Revisé los escritores de la config: el PATCH, la cancelación y la vinculación. La cancelación toma Business antes que la config, así que no le aplica.
  - Uno nuevo con ese patrón volvería a exponerlo.
- **Dentro del motor:** sigue usando `FOR UPDATE`, tal como se pidió no refactorizarlo. Es seguro porque solo lo toma con la config ya en mano.
- **Despliegue:** sin cambios de datos.
