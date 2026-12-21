# PROD-14 · PR 1: backend de Embedded Signup de WhatsApp

Permite que el owner o admin de un comercio conecte su propio número de WhatsApp
Business con el flujo de Embedded Signup de Meta, con el SDK de JavaScript. El
backend no depende del frontend (PR 2). La vinculación asistida por superadmin
(PROD-10) sigue igual.

**Estado:** implementado y validado solo con Graph simulado. Las banderas están
apagadas por defecto. Nunca se probó contra Meta (ver
`PROD14_SPIKE0_EMBEDDED_SIGNUP.md`).

## Flujo

```
start ──► complete ──► canje del code ──► verificación en Meta ──► reserva
                                                    │
                       [registro: deshabilitado] ◄──┘
                                    │
             link_whatsapp_channel(source='embedded_signup')
                                    │
             subscribe_whatsapp_webhook(source='embedded_signup') ──► completed
```

| Estado | Significado |
|---|---|
| `started` | Intento creado; espera la ventana de Meta (15 min) |
| `exchanging` | Código reservado; canje en curso |
| `exchanged` | Token cifrado guardado; falta verificar o el registro quedó pendiente |
| `registering` | Registro del número decidido (hoy nunca ocurre: lista vacía) |
| `registered` | Número listo para operar |
| `linked` | Canal y autorización creados; token temporal borrado |
| `completed` | Webhook suscripto o ya suscripto |
| `failed` / `canceled` / `expired` | Terminales, sin token |

## API (comercio)

Base: `/api/v1/whatsapp/embedded-signup/`.

**Acceso:** sesión, `X-Business-Id` explícito sin fallback, owner/admin,
`manage_agent_channels` y entitlement `reception.ai`.

**Respuestas:** siempre `Cache-Control: no-store`. Los errores tienen la forma
`{code, detail, field, retryable}`.

| Método | Ruta | Respuesta |
|---|---|---|
| GET | `` | Disponibilidad, `blockers` y valores públicos de `FB.init`/`FB.login` (app_id, config_id, versión, extras) |
| POST | `attempts/` | 201: `attempt_id`, `attempt_token` (**única vez**), `expires_at` |
| GET | `attempts/<id>/` | Estado, sin secretos |
| POST | `attempts/<id>/complete/` | `{attempt_token, code, event, waba_id, phone_number_id, meta_business_id?}` → 201 completo, 200 reenvío, 202 parcial, 409/422 fallido |
| POST | `attempts/<id>/cancel/` | `{attempt_token, event: CANCEL\|ERROR, current_step?, error_code?, meta_session_id?}` |
| POST | `attempts/<id>/resume/` | Retoma desde el último paso confirmado |

Con `WHATSAPP_EMBEDDED_SIGNUP_ENABLED=false` **todo responde 404** antes de
autenticar. Los POST se limitan a 5 por minuto por usuario
(`whatsapp_embedded_signup`).

## Garantías

- **Nada del navegador se usa sin verificarlo.**
  - Se canjea el `code` en el servidor.
  - `debug_token` debe nombrar la WABA en `target_ids`; un alcance universal se
    rechaza (`resource_scope_unverified`).
  - El número debe pertenecer a esa WABA.
  - El modo se deriva de `is_on_biz_app` leído de Meta. Si el evento declarado
    no coincide: `onboarding_mode_mismatch`.
- **Correlación.** El intento nace en el servidor, atado a Business, usuario y
  membership, con un token de intento de un solo uso (solo se guarda su HMAC).
  - Protege contra CSRF, contra completar intentos ajenos y contra reutilizar
    intentos.
  - **No** vincula criptográficamente el `code` con la ventana que lo generó:
    Embedded Signup no acepta `state`. Lo acotan la verificación y el
    aislamiento por WABA.
- **Un código, un canje.** `code_digest` es único. Un reenvío del mismo código
  devuelve el estado sin volver a Meta. Un canje con resultado incierto no se
  reintenta (`exchange_outcome_unknown`).
- **Aislamiento por WABA.** Regla mínima, en todas las vías: nada que otro
  comercio haya vinculado por Embedded Signup (canal activo) o esté vinculando
  (alta en curso) se asigna a otro comercio. Única fuente:
  `models.embedded_signup_claim`.

  | Vía de escritura | Control |
  |---|---|
  | Embedded Signup (reserva y vinculación) | Estricto bajo `lock_waba`: ningún canal activo ajeno en la WABA ni en sus números, aunque sea asistido. Reserva atómica con el chequeo; se repite al vincular. |
  | Embedded Signup concurrente (dos comercios) | Lock por WABA + reservas únicas por WABA y por número. |
  | Vinculación asistida (`link_whatsapp_channel`) | Regla mínima bajo `lock_waba`. |
  | Servicio de asociación (`associate_channel` y `_associate_channel`) | Regla mínima bajo `lock_waba`, tomado antes que los locks de fila. |
  | `provision_agent` (alta de canal y `--waba-id`) | Regla mínima sobre el número al crear el canal; la asociación pasa por el servicio. |
  | Admin de Django y shell (`AgentChannel.save`) | Regla mínima bajo `lock_waba`, en la transacción del guardado y en el mismo orden que la vinculación (instancia → WABA → fila). El formulario del admin la informa como error; la garantía es el `save`. Desactivar o guardar evidencia no se bloquea. |

  - **Escrituras masivas:** ningún código de la aplicación usa `update()`,
    `bulk_update()` o `bulk_create()` sobre `waba_id`, `phone_number_id`,
    `business` o `is_active` de `AgentChannel` (revisado en `apps/`). Las
    pruebas sí usan `update()` para armar estados, por eso no se bloquea.
  - **Límites residuales (el aislamiento no es absoluto):** lo evitan
    `QuerySet.update()`/`bulk_*` en un shell, SQL directo, `loaddata` (guarda
    con `raw=True`, sin `save()`) y migraciones de datos con modelos
    históricos. Todas requieren acceso de plataforma a la base o al shell; los
    demás invariantes del modelo (instancia dedicada, dueño de la
    autorización) tienen el mismo límite. Un alta de canal **sin WABA** sobre un
    número reservado no toma el lock de la WABA (no la conoce); si gana la
    carrera, la vinculación de Embedded Signup falla igual por la unicidad del
    número activo y por el chequeo estricto.
  - **Garantía en base de datos:** no se agrega en este PR. Una constraint
    declarativa no puede expresar "WABA de Embedded Signup exclusiva, WABA de
    plataforma compartible" (depende de otra tabla); haría falta un trigger
    PL/pgSQL que duplique la regla. Con las banderas apagadas, sin vías de la
    aplicación que la eviten y con el `save()` bajo lock, el riesgo restante es
    error operativo con acceso directo. Se recomienda evaluarlo en el PR 3
    (seguridad) o el PR 4 (producción), antes de habilitar la bandera en
    producción.
  - La WABA de plataforma compartida por la vía asistida (autorización
    `platform`) sigue funcionando mientras ningún canal suyo venga de Embedded
    Signup.
  - **Cambio respecto de la revisión 2:** se proponía una constraint de
    exclusión (btree_gist) "una WABA activa, un solo comercio". Se descartó en
    la implementación porque la arquitectura existente admite WABA de
    plataforma con canales de varios comercios (pruebas 04B/04C/10C2/13F), así
    que la constraint rompía esa semántica y podía hacer fallar la migración
    con datos reales. Se reemplazó por la regla en servicio bajo lock y la red
    de seguridad en `save()`.
- **Lease con generación.**
  - Toda escritura lleva `lease_generation` y `lease_until` en el WHERE.
  - Un trabajador que perdió la titularidad no escribe nada más.
  - Antes de cada llamada externa se revalida la titularidad.
- **Recuperación.**
  - El intento conserva el token cifrado y la reserva hasta 24 h.
  - `resume` relee el estado en Meta antes de repetir nada.
  - Si la vinculación ya ocurrió, `link_whatsapp_channel` devuelve `already_linked`.
  - La suscripción lee `subscribed_apps` antes de escribir.
  - El registro, cuando se habilite, se cuenta antes de llamar y relee el
    estado del número en vez de repetir.
- **Secretos.**
  - Token y PIN se guardan cifrados con Fernet, con la misma clave del agente.
  - Una constraint impide token en estados terminales o vinculados.
  - El PIN se conserva solo si el registro se intentó.
  - El `code` y el token de intento nunca se guardan ni se loguean.
  - Las pruebas verifican respuestas, auditoría, filas y logs.
- **Registro de números deshabilitado.**
  - `REGISTRATION_ALLOWED_STATUSES` está vacío: la documentación no publica el
    estado previo al registro.
  - Un número que no está `CONNECTED` queda en `registration_state_unknown`, sin
    escribir en Meta.
  - En coexistencia nunca se registra.
  - Nunca se llama a `deregister`.
- **Coexistencia.**
  - `WHATSAPP_COEXISTENCE_ENABLED=false`: el evento de coexistencia se rechaza
    antes de canjear.
  - Encendida, no se pide historial.
  - La atención automática no puede habilitarse con un canal en coexistencia
    (`coexistence_autoreply_not_supported`) hasta que el agente procese los ecos.

## Configuración

| Variable | Default | Notas |
|---|---|---|
| `WHATSAPP_EMBEDDED_SIGNUP_ENABLED` | `false` | Solo `true` literal lo enciende |
| `WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID` | vacío | Público. Vacío = bloqueante `not_configured` |
| `WHATSAPP_COEXISTENCE_ENABLED` | `false` | |
| `WHATSAPP_EMBEDDED_SIGNUP_THROTTLE_RATE` | `5/minute` | |
| `WHATSAPP_APP_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_GRAPH_VERSION`, `WHATSAPP_LINK_AGENT_INSTANCE_ID`, `AGENT_SECRET_ENCRYPTION_KEY` | existentes | Requeridas |

**Limpieza:**
- tarea Celery `leads.purge_whatsapp_signup_secrets`, cada hora al minuto 15;
- comando `manage.py purge_whatsapp_signup_secrets`;
- limpieza perezosa en cada lectura.

## Migración `leads.0019_whatsapp_embedded_signup`

- Solo crea la tabla `leads_whatsappembeddedsignup` con sus constraints.
- No modifica `leads_agentchannel` ni requiere extensiones. Es reversible.

### Validación de la migración

- Aplicada, revertida a `0018` y vuelta a aplicar con `migrate` sobre una base
  vacía (PostgreSQL 16, Django 5.0.14), y dentro de la suite
  (`MigrationTests`). `makemigrations --check`: sin cambios pendientes.
- **Modificación temporal, solo para ejecutar las pruebas (fuera del repo):**
  copias de `fiscal/0002` y `fiscal/0003` con `condition=` → `check=`, montadas
  en el contenedor de pruebas. Sin ellas Django no carga el grafo de
  migraciones (ver bloqueante).

### Bloqueante previo al despliegue (ajeno a este PR)

`apps/fiscal/migrations/0002_f2_dispatch_reconcile.py` y
`0003_voucher_discard_link_pos_attestations.py` (commit `f621539`, ya en
develop) usan `CheckConstraint(condition=...)`, argumento que recién existe en
Django 5.1. Con la versión fijada (`django>=5.0,<5.1`, imagen 5.0.14) cualquier
`migrate` falla con `TypeError: CheckConstraint.__init__() got an unexpected
keyword argument 'condition'`. Hay que corregirlo en su propio PR antes de
desplegar develop. No se corrige acá.

## Auditoría

Se agregan `WHATSAPP_EMBEDDED_SIGNUP_COMPLETED`, `WHATSAPP_EMBEDDED_SIGNUP_FAILED` y
`WHATSAPP_PHONE_REGISTRATION_REQUESTED`. Siguen las existentes:
`WHATSAPP_CHANNEL_LINKED` (con `source: embedded_signup`),
`WHATSAPP_AUTHORIZATION_CREATED` y `WHATSAPP_WEBHOOK_SUBSCRIBED`.

## Pendiente de validación real contra Meta

1. Emisión del `code` con la configuración existente (Spike 0: bloqueado por Meta).
2. Contenido real del evento `WA_EMBEDDED_SIGNUP` en v4 con
   `sessionInfoVersion: '3'` y diferencias entre A y B.
3. `debug_token` del business token: tipo, `granular_scopes` con `target_ids`,
   vencimientos.
4. Estado de un número nuevo antes del registro (`status`,
   `code_verification_status`) para completar `REGISTRATION_ALLOWED_STATUSES`.
5. `is_on_biz_app` y `platform_type` reales en coexistencia.
6. Respuesta de `POST /<PNID>/register` y errores (PIN, límite 10/72 h).
7. Suscripción de webhooks con el business token y campos de coexistencia.
8. Límites de acceso estándar (testers con rol) frente a acceso avanzado y
   verificación del negocio.

## Fuera de alcance (PRs siguientes)

- Frontend (PR 2).
- Desautorización y eliminación de datos, `account_update` y
  PARTNER_REMOVED (PR 3).
- Términos de Marketing Messages API: decidir si se quita el producto de la
  configuración o se documenta en privacidad y contrato (PR 3).
- Infraestructura y producción (PR 4).
- App Review (PR 5).
