# Incremento 4: pantalla de emisión simulada (API DEV)

Rama local `feat/fiscal-inc3-api` (sin push). Se apoya en la API del incremento 3
([INCREMENTO3_API_DEV.md](INCREMENTO3_API_DEV.md)). No hubo llamadas a TusFacturasAPP: todo
se probó con el proveedor falso local. Producción y ARCA, sin cambios.

## 1. Alcance

Panel «Emisión simulada» en el detalle de la venta (`/app/gestion/ventas/<id>`):

1. **Preparar:** condición de pago y `prepare-invoice`.
2. **Revisar:** tipo, PV, fecha, receptor, renglones, neto, IVA, total, vencimiento, período y la
   huella del pedido (`request_sha256`, abreviada).
3. **Confirmar:** las cuatro confirmaciones del panel. Crea la autorización de un solo uso.
4. **Solicitar emisión DEV:** registra la solicitud; la procesa el proceso aparte.
5. **Seguimiento e historial.**

El aviso «Simulado (API DEV): sin validez fiscal» se muestra siempre, también sin comprobante.

**Estado del comprobante y estado de la solicitud, por separado.** Son dos tarjetas distintas.
Una solicitud «Terminada» aclara que el resultado es el estado del comprobante: puede estar
«En cola del proveedor», «Rechazado», «Resultado incierto», etc.

**El panel queda apagado por defecto.** Solo aparece con `FISCAL_DEV_UI_ENABLED=true` en el
servidor web (variable de servidor, no `NEXT_PUBLIC`). Además exige:
- la función de comprobantes del plan;
- el permiso `view_invoices`.

**Acciones según permisos efectivos de la sesión:**

| Permiso | Habilita |
|---|---|
| `issue_invoices` | Preparar, revisar, conciliar |
| `issue_invoices` + `emit_dev_invoices` | Confirmar y solicitar |
| Solo `view_invoices` | Lectura |

El servidor vuelve a decidir en cada llamada.

## 2. Puntos pedidos y cómo se cumplen

1. **Idempotency-Key por intención:**
   - Intención = (comprobante, autorización). La clave se genera una vez
     (`crypto.randomUUID()`) y se guarda en `localStorage`. Se reutiliza ante doble clic, timeout,
     error de red, 5xx y recarga.
   - Además, el botón no dispara un segundo POST mientras el primero está en curso.
   - Tras recargar, `GET vouchers/<id>/` trae `active_emission_request` y la pantalla retoma esa
     solicitud: no ofrece otra emisión.
   - Una solicitud `blocked` (sin envío) cierra la intención; el próximo intento lleva otra clave.
2. **Cambio de borrador o hash:**
   - Las confirmaciones quedan atadas a `voucher.id + request_sha256`. Si cambian (otro borrador,
     revisión nueva o 409 `request_changed`), se borran y se avisa «El borrador cambió…».
   - Una autorización de otro hash o vencida no habilita «Solicitar»: pide preparar de nuevo.
3. **Sondeo:**
   - Cada 5 s, como máximo 2 minutos por sesión de seguimiento.
   - Al agotarse, «Seguimiento pausado» con «Actualizar estado», que abre otra sesión. No marca
     rechazo ni habilita reenvío.
4. **`pending` más de 1 minuto:** «La solicitud sigue pendiente de procesamiento (pedida el …):
   todavía no la tomó el proceso aparte». No afirma que el proceso esté caído.
5. **`uncertain` / `review`:**
   - Sin reenvío: solo «Conciliar».
   - El botón se deshabilita mientras hay una conciliación pedida o no pasó el intervalo mínimo
     (`manual_available_at`). Ante un 429 del servidor muestra su motivo.
   - En `rejected` muestra los errores del proveedor y solo «Preparar otro comprobante».
6. **Credenciales:**
   - La web no carga ni muestra credenciales; no hay campos de contraseña ni token.
   - La clave de idempotencia no es un secreto y lo único guardado en `localStorage` es
     `{authorizationId, key, createdAt}`.

## 3. Cambios de API (compatibles con el incremento 3)

- **`GET vouchers/<id>/`** suma:
  - `fiscal_validity_notice`;
  - `dev_emission_available`;
  - `active_emission_request` (id de la solicitud `pending`/`processing` o `null`);
  - en `reconciliation`: `reconcilable`, `manual_min_interval_seconds` y `manual_available_at`.
- **`POST vouchers/<id>/reconcile/`** responde el mismo bloque `reconciliation`.
- **`prepare-invoice`** se niega con 422 `emission_request_in_progress` si el borrador tiene una
  solicitud `pending`/`processing` o la autorización ya usada. Antes, preparar de nuevo podía
  descartar un borrador a punto de salir.
- **Hora de fin de la solicitud y primera conciliación:** se cuentan desde que terminó el envío,
  no desde el inicio de la pasada del proceso aparte. Con un timeout de 30 s, el historial ya no
  muestra la solicitud «terminada» antes del intento.
- **Límites de conciliación como configuración DEV** (mismos valores que antes):
  - `FISCAL_DEV_RECONCILE_BACKOFF_MINUTES = (1, 2, 5, 10, 30)`;
  - `FISCAL_DEV_RECONCILE_MANUAL_MIN_INTERVAL_SECONDS = 60`;
  - `FISCAL_DEV_RECONCILE_CLAIM_TTL_SECONDS = 120`.
- **`FISCAL_DEV_PROVIDER_BASE_URL`**, solo con DEBUG: apunta el cliente al proveedor falso. Acepta
  únicamente `https` en `127.0.0.1`/`localhost`; cualquier otro valor detiene el arranque.
- **Protección de la demo** (`apps/fiscal/demo_guard.py`, agregada al cerrar la rama): las
  credenciales de demo llevan el prefijo `demo-local-`. Si falta el proveedor falso, el envío falla
  con `demo_requires_fake_provider` antes de consumir la autorización, la conciliación se rechaza
  sin cambiar estado y el transporte HTTPS se niega a enviarlas a un host que no sea local (cubierto por pruebas).

No se ampliaron permisos por defecto: `emit_dev_invoices` sigue fuera del encargado.

## 4. Base local de desarrollo

- En `fiscaldev-db` se aplicó `fiscal.0006` con `migrate fiscal 0006`. Arrastró sus dependencias
  obligatorias de develop: `accounts.0035`–`0037` y `business.0029`.
- El resto de las migraciones de develop (`billing`, `appointments`, `leads`) **siguen sin
  aplicar** en esa base.
- Respaldo previo (`pg_dump -Fc`) en el scratchpad de la sesión: `fiscaldev-pre-0006.dump`.

## 5. Demo local

Todo en 127.0.0.1. Material de la demo, fuera del repo, en
`%USERPROFILE%\Secretos\tusfacturas-dev\demo-pantalla\` (`clave-demo.key`, `ca.pem`,
`usuarios-demo.txt` con usuarios y ventas de prueba).

```
# 1. Proveedor falso (CA efímera; control en http://127.0.0.1:18444/mode)
python scripts/fiscal_dev_demo.py provider --out <demo-pantalla>

# 2. API y proceso aparte (desde services/api), con:
#    DJANGO_DEBUG=True, base fiscaldev-db (127.0.0.1:55433), REDIS_URL local,
#    FISCAL_DEV_CREDENTIALS_FILE= (vacío), FISCAL_PROVIDER_ENCRYPTION_KEY=<clave-demo.key>,
#    FISCAL_DEV_EMISSION_ENABLED=true, FISCAL_DEV_BILLING_PERIOD_ISSUE_DATE=true,
#    FISCAL_DEV_CASH_SAME_DAY_DUE_DATE=true,
#    FISCAL_DEV_PROVIDER_BASE_URL=https://127.0.0.1:18443/app/api/v2,
#    FISCAL_DEV_PROVIDER_CA_FILE=<demo-pantalla>/ca.pem
python manage.py runserver 127.0.0.1:8000
python manage.py fiscal_dev_worker --interval 5

# 3. Web (desde apps/web)
FISCAL_DEV_UI_ENABLED=true npx next dev -H localhost -p 3000
```

**Datos de demo:**
- `seed` ya corrió: negocios «Demo pantalla fiscal A» y «B», con credenciales ficticias con
  prefijo de demo, cifradas con la clave de demo, que no descifra las reales del espacio DEV.
- Usuarios:
  - dueño A: todos los permisos;
  - encargado A: sin `emit_dev_invoices`;
  - dueño B.
- 8 ventas en A y 2 en B.

**Escenarios del proveedor falso** (control `http://127.0.0.1:18444/mode`):
- `?enqueue=ok`;
- `?enqueue=reject` (HTTP 200 + error);
- `?enqueue=slow&slow=40` (supera el timeout de 30 s);
- `?enqueue=http500`;
- `?consult=not_found`.

## 6. Resultados

### Pruebas automáticas

- **Backend `apps.fiscal`: 173 OK**, las 170 del incremento 3 más 3 nuevas:
  - historial con solicitud activa y límites;
  - preparar bloqueado con emisión en curso;
  - preparar de nuevo con autorización sin usar.
- **Frontend: 74 pruebas OK** en `src/features/fiscal` y `src/app/app/gestion/ventas`, de las
  cuales **31 son nuevas**:
  - 7 de la clave por intención;
  - 24 del panel: recorrido completo, separación de estados, doble clic, timeout y error de red
    con la misma clave, recarga en envío, 409 de solicitud existente, rechazo, cambio de hash,
    autorización de otro hash, bloqueo al preparar, incierto con 429, intervalo mínimo, sondeo de
    5 s y pausa a los 2 min, aviso de `pending`, permisos, 403/404, emisión apagada, historial con
    webhooks duplicados y ausencia de credenciales.
- **`tsc --noEmit`:** sin errores. **ESLint** sobre los archivos nuevos: 0 errores y 0
  advertencias (las 5 `set-state-in-effect` se corrigieron al cerrar la rama: el hook de
  seguimiento y el panel ajustan estado durante el render o desde temporizadores, con los mismos
  intervalos, pausa y recuperación).

### Recorrido en navegador (Next + API + proceso aparte + proveedor falso)

| Escenario | Resultado |
|---|---|
| Éxito | Preparar → revisar → 4 confirmaciones → solicitar. Solicitud «Terminada» con comprobante «En cola del proveedor»; al conciliar, «Emitido (simulado)». El sondeo se detuvo solo. |
| Doble clic | 2 clics → **1 POST** (202) y 1 intención guardada. |
| Rechazo HTTP 200 | «Rechazado» con `TFC-9999`. Único botón: «Preparar otro comprobante». |
| Timeout + recarga durante el envío | Tras recargar, retoma «Enviando / En proceso» sin botones de emitir. Timeout → «Resultado incierto», solo «Conciliar». Manual 202; segundo pedido directo 429. Conciliado → «Emitido (simulado)». 1 envío. |
| `pending` > 1 min | Proceso aparte detenido: aviso de pendiente a los 60 s; «Seguimiento pausado» a los 2 min, sin rechazo ni reenvío. Con el proceso reiniciado, «Actualizar estado» siguió hasta «En cola». |
| Permisos | Encargado: prepara y revisa; sin confirmaciones ni «Solicitar». Autorizar directo por API: **403**. |
| Aislamiento | Dueño B en una venta de A: página 404. Las 8 rutas fiscales sobre datos de A: **404**. |
| Proveedor | 4 envíos y 3 consultas, todos al falso; ninguno repetido. URL efectiva `https://127.0.0.1:18443`. Sin credenciales en respuestas ni logs. |

## 7. Pendientes

1. **Webhooks en la demo:** el proveedor falso no envía webhooks, así que en el navegador se vio
   solo el camino por conciliación. El historial de webhooks duplicados está cubierto por pruebas
   (backend y frontend).
2. **Revisión de textos con negocio:** los cuatro textos de confirmación, el permiso «Emisión de
   prueba (API DEV)» y los mensajes de error.
3. **Accesibilidad:** las casillas están dentro de su `<label>`, pero conviene revisarlas con un
   lector de pantalla.
4. ~~Advertencias de ESLint en `features/fiscal/tracking.ts`~~: corregidas (ver
   `REVISION_RAMA_FISCAL.md`).
5. **Prueba en otro ambiente:** requiere el proceso aparte corriendo
   (`fiscal_dev_worker` o Celery beat con el interruptor) y `FISCAL_DEV_UI_ENABLED=true` solo ahí.
6. **Antes de cualquier uso real:** la regla de período/vencimiento fuera de DEV y la decisión de
   si `emit_dev_invoices` se puede otorgar por persona.
