# PROD-10E1 — Preparación de validación real de WhatsApp Cloud API

Fecha: 2026-11-29. Solo auditoría y documentación: no se modificó código, `.env`, datos ni recursos externos. No se leyeron valores secretos: los inventarios usan nombres de variables y código.

- Mi Rubro: `mirubrodigital-release`, `feat/recepcionista`, HEAD `b699474`.
- Bot: `agenterecep-lead-handoff`, `feat/recepcionista`, HEAD `de7e932`, publicado en `origin`.

## 0. Resumen

| | |
|---|---|
| Recomendación | **NO-GO para el procedimiento completo de 10E2. GO para una Fase A de solo lectura** (§8) |
| Bloqueante técnico | **B1 — `platform_type`**. La referencia oficial vigente de `GET /{WABA}/phone_numbers` documenta el campo como `host_platform` (valores `CLOUD_API`, `ON_PREMISE`, `NOT_APPLICABLE`), no `platform_type`. Mi Rubro pide `fields=…,platform_type` y desde 10C1 **exige** `platform_type == CLOUD_API`. Si la API real no lo devuelve, toda vinculación real falla: `phone_platform_not_supported`, o `meta_request_rejected` si Meta rechaza el campo |
| Bloqueantes de administración | Recursos de Meta propios, token de system user, URLs públicas HTTPS, secretos coherentes entre repos, entorno de prueba aislado (§7) |
| Sin bloqueo para recursos propios | App Review, Advanced Access, Business Verification, Tech Provider y Embedded Signup. Son requisitos para clientes externos (PROD-11/12) |

## 1. Inventario de configuración

### 1.1 Mi Rubro (`services/api/src/config/settings.py`)

| Variable | Alcance | Uso | Estado para la prueba |
|---|---|---|---|
| `WHATSAPP_APP_ID` | Global (app central) | `debug_token`: app del token (10B1) | Requerida |
| `WHATSAPP_APP_SECRET` | Global, **secreto** | App token `app_id\|secret` solo en el header | Requerida. **Debe ser el mismo secreto que usa el bot** |
| `WHATSAPP_GRAPH_VERSION` | Global | Default `v23.0`, vigente hasta 2027-10-08 | OK |
| `WHATSAPP_LINK_AGENT_INSTANCE_ID` | Por despliegue | `external_id` de la instancia compartida (10B2) | Requerida. **Debe coincidir con `MIRUBRO_AGENT_INSTANCE_ID` del bot** |
| `AGENT_INTEGRATION_ENABLED` | Por despliegue (flag) | Endpoints HMAC del agente; apagados devuelven 503 | `true` |
| `AGENT_SECRET_ENCRYPTION_KEY` | Global, **secreto** (Fernet) | Cifrado de secretos HMAC y tokens de Meta | Requerida. No rotar: no hay MultiFernet |
| `AI_USAGE_METERING_ENABLED` | Flag | Autorización comercial de IA | `true` para el paso 13 |
| `AGENT_AI_TELEMETRY_ENABLED` | Flag | Ingesta de telemetría IA (02E4A) | Opcional |
| `AGENT_TAKEOVER_ENABLED`, `AGENT_TAKEOVER_BASE_URL`, `AGENT_TAKEOVER_KEY_ID`, `AGENT_TAKEOVER_SECRET` (**secreto**) | Por despliegue | Mi Rubro → bot: takeover, release y mensajes humanos | Requeridas para el paso 14. Credencial propia, distinta de la del agente |
| `ADMIN_WHATSAPP_LINK_THROTTLE_RATE` | Opcional | Throttle de las operaciones con Meta (default 10/min) | Default |
| `MFA_ENCRYPTION_KEY`, `MFA_BOOTSTRAP_ENABLED` | Global | MFA de Platform Admin | MFA activo para el superadmin de la prueba |
| `DJANGO_DEBUG`, `DJANGO_LOG_LEVEL`, `LOG_FORMAT` | Por despliegue | Nivel de logs | `DEBUG=false`. La redacción de urllib3 cubre igual el nivel DEBUG (10B1) |
| `BASE_PUBLIC_URL`, `FRONTEND_URL`, `ADMIN_FRONTEND_URL`, `DJANGO_ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, `CORS_ALLOWED_ORIGINS`, `TRUSTED_PROXY_DEPTH` | Por despliegue | URLs públicas y proxy | Coherentes con la URL HTTPS del API |
| `POSTGRES_*`, `REDIS_URL`, `CACHE_REDIS_URL`, `CELERY_BROKER_URL` | Por despliegue | Base, cache (throttles) y Celery | **Base de prueba aislada**, nunca producción |

Datos por comercio, que no van en env:

- Cliente HQ con Recepcionista (cualquier tier del catálogo interno) y `ReceptionistConfig` lista.
- `AgentChannel` (pnid, WABA) y `WhatsAppAuthorization` (token del comercio, cifrado), creados por la vinculación de Platform Admin.

Datos por despliegue, también fuera de env:

- `AgentInstance` (el `external_id` compartido) y `AgentCredential` (`key_id` + secreto HMAC cifrado). Platform Admin no los crea: se aprovisionan con `python manage.py provision_agent --external-id <id> --name <n> --key-id <k> --secret-stdin`, con el secreto solo por stdin.

Migraciones: aplicar todas las de la rama sobre la base de prueba. Las relevantes:

- `leads/0013` a `0017`: configuración, autorizaciones, atención, `meta_verification`.
- `billing/0030`.
- `business/0029`.

`docker-entrypoint.sh migrate` las aplica al iniciar el contenedor `api`.

Servicios (`infra/docker-compose.yml`): `postgres`, `redis`, `api` (gunicorn), `web`, `celery-worker` y `celery-beat`. Beat es necesario para el outbox de takeover, el vencimiento de holds y los recordatorios. `ngrok` está disponible en el compose.

### 1.2 Bot (`src/config/env.validation.ts`, `.env.example`; solo nombres)

| Variable | Alcance | Uso | Estado |
|---|---|---|---|
| `WHATSAPP_APP_SECRET` | Global, **secreto** | Verifica `X-Hub-Signature-256` (`whatsapp-signature.guard.ts`) | El mismo valor que en Mi Rubro |
| `WHATSAPP_VERIFY_TOKEN` | Por despliegue, **secreto** | `GET /webhooks/whatsapp` (`hub.verify_token`/`hub.challenge`) | Requerida. Se carga también en el App Dashboard |
| `WHATSAPP_GRAPH_VERSION` | Global | Envío `POST /{pnid}/messages` | Igual a la de Mi Rubro |
| `WHATSAPP_REPLY_MODE` | Por despliegue | `fixed` u `openai` | `openai` para el paso 11 |
| `BOT_ENABLED` | Flag | Respuesta automática global | `true` solo desde el paso 10 |
| `OPENAI_API_KEY` (**secreto**), `OPENAI_MODEL` | Global | LLM | Requeridas para el paso 11 |
| `AI_USAGE_METERING_ENABLED` | Flag | Pide autorización a Mi Rubro antes de cada llamada al LLM | `true`. Requiere `MIRUBRO_SYNC_ENABLED` |
| `MIRUBRO_SYNC_ENABLED` | Flag | Outbox lead.sync y llamadas HMAC | `true` |
| `MIRUBRO_BASE_URL` | Por despliegue | URL del API de Mi Rubro, HTTPS | URL pública o interna del API |
| `MIRUBRO_AGENT_INSTANCE_ID` | Por despliegue | `AgentInstance.external_id` | El mismo que `WHATSAPP_LINK_AGENT_INSTANCE_ID` |
| `MIRUBRO_AGENT_KEY_ID`, `MIRUBRO_AGENT_SECRET` (**secreto**) | Por despliegue | HMAC bot → Mi Rubro | Los mismos que la `AgentCredential` aprovisionada |
| `MIRUBRO_CONVERSATION_ID_KEY` | Global, **secreto** | `external_conversation_id`. **No rotar nunca** con leads existentes | Requerida |
| `MIRUBRO_TAKEOVER_ENABLED`, `MIRUBRO_INBOUND_KEY_ID`, `MIRUBRO_INBOUND_SECRET` (**secreto**) | Por despliegue | Mi Rubro → bot (takeover y release) | Iguales a `AGENT_TAKEOVER_KEY_ID` y `AGENT_TAKEOVER_SECRET` |
| `MIRUBRO_HUMAN_MESSAGES_ENABLED` | Flag | Mensajes humanos | `true` para el paso 14 |
| `MIRUBRO_AI_TELEMETRY_ENABLED` | Flag | Telemetría IA | Opcional |
| `NODE_ENV` | Por despliegue | **`production`**: bloquea `dev/openai` con `DevOnlyGuard` | **`production`** si el bot es accesible desde Internet |
| `DATABASE_URL`, `PORT` | Por despliegue | Postgres propio del bot (compose: `postgres:16`) | Base aislada |

El bot ya no tiene número, negocio ni token global (06C): cada número resuelve su credencial por el GET HMAC (04C/06A).

### 1.3 URLs

| URL | Quién la usa | Requisito |
|---|---|---|
| `https://<bot>/webhooks/whatsapp` | Meta (callback de la app) | HTTPS con certificado válido. Meta no acepta certificados autofirmados |
| `https://<api>/api/v1/integrations/agent/...` | Bot (HMAC) | Alcanzable desde el bot. HTTPS fuera de desarrollo |
| `https://<bot>/integrations/mirubro/conversations/...` | Mi Rubro (takeover, mensajes humanos) | Alcanzable desde `api` y `celery-worker` |
| `https://<web>/admin/clientes/<id>` | Superadmin | Platform Admin con MFA |

## 2. Requisitos de Meta

Fuente: documentación oficial, leída el 2026-11-29. Referencias en §9.

### 2.1 Sandbox con recursos propios (10E2)

- **App de Meta propia**, tipo Business, con el producto WhatsApp.
  - Modo **Live**: la guía de webhooks advierte que en modo Dev algunos webhooks no se envían, sin precisar cuáles.
  - Callback y verify token configurados en *App Dashboard → WhatsApp → Configuration*, con suscripción al campo **`messages`**.
- **Nivel de acceso:** para activos propios alcanza *Standard Access*. App Review, Advanced Access, Business Verification y Tech Provider **no son necesarios**: son para operar activos de otros negocios.
  - No queda explícito si un *system user* cuenta como «rol» de la app (ver §4).
- **WABA y número:** los propios del portfolio de Mi Rubro.
  - El número de prueba que Meta genera está registrado en Cloud API.
  - Los destinatarios se agregan como «To phone number» en el panel. La documentación no precisa cuántos se admiten.
  - Fuera de la ventana de 24 h solo se pueden enviar plantillas. Las respuestas del bot ocurren dentro de la ventana.
- **Token:** de un *system user* con acceso (Partial o Full) a la WABA y al número.
  - Permisos `whatsapp_business_management` y `whatsapp_business_messaging` (y `business_management`).
  - El vencimiento se elige al generarlo.
  - El *temporary user token* del panel vence en horas: no sirve para la prueba operativa.
- **Límites:** 250 destinatarios únicos cada 24 h fuera de la ventana; hasta 2 números registrados en un portfolio nuevo.

### 2.2 Clientes externos (PROD-11/12, no requerido ahora)

- Business Verification → App Review → **Advanced Access** a `whatsapp_business_management` y `whatsapp_business_messaging`. Sin eso, las llamadas sobre activos ajenos devuelven el código 200.
- Tech Provider y **Embedded Signup**, con *Business Integration System User token* por cliente.
- `request_code`/`verify_code` y el registro con PIN sobre números ajenos requieren Advanced Access.
- La vinculación asistida de 10C1 con tokens que el cliente genere para nuestra app sigue **sin validar** (supuesto S1 de 10A).

## 3. Estado verificable de preparación

| Área | Estado | Evidencia |
|---|---|---|
| Backend de conexiones: vincular, verificar, suscribir, rotar, revocar, desactivar, lectura de emergencia | Listo y probado con Graph simulado | 10B1–10D3; `apps.leads` 1119 tests |
| UI de Platform Admin | Lista (Vitest); no verificada en navegador | 10D1–10D3 |
| Entrega de credenciales al bot (GET HMAC) | Lista | 04C/06A |
| Bot multi-negocio, firma de webhook y envío por canal | Listo en `de7e932` | 06B/07C/09C2 |
| Pausa de la atención: Mi Rubro y bot (pre-send estricto) | Lista | 09C1/09C2.1/10C1.1 |
| Redacción de secretos en logs: Mi Rubro (urllib3, auditorías) y bot (`[REDACTED]`) | Lista | 10B1; `whatsapp-credential.ts` |
| Llamadas reales a Meta | **Nunca ejecutadas** | — |
| Campo de plataforma del número | **Probablemente incorrecto** (B1) | Referencia oficial |
| Recursos de Meta, secretos y URLs del entorno de prueba | **No verificados**: requieren al administrador | §7 |

## 4. Supuestos pendientes de validación real

| # | Supuesto (slice) | Qué dice la documentación | Cómo se valida |
|---|---|---|---|
| S-1 | `debug_token` acepta el app token en `Authorization: Bearer` (10B1) | Solo muestra `input_token` en la query y el token del llamador vía SDK. No lo confirma ni lo niega | Fase A. Si falla, el ajuste es pasar el app token como `access_token` en la query, con la redacción de urllib3 ya activa |
| S-2 | `expires_at=0` y `data_access_expires_at=0` significan «sin vencimiento» (10B1) | No define el 0 | Fase A con el token de system user |
| S-3 | `granular_scopes` sin `target_ids` cubre todos los activos (10B1) | **Confirmado**: si el permiso aplica a todo, no se muestran targets | Fase A: observar los `target_ids` reales |
| S-4 | `platform_type` en `phone_numbers` (10B1/10C1) | **La referencia documenta `host_platform`**. La guía no menciona ninguno | Fase A (B1) |
| S-5 | Códigos de error: 190 → token inválido, 200/10 → permiso, etc. (10B1/10C2) | Parcial | Observar, sin forzarlos, los que aparezcan |
| S-6 | `POST subscribed_apps` sin parámetros suscribe la app del token y responde `{"success": true}`; el GET confirma con `whatsapp_business_api_data.id` (10C2) | **Confirmado** en la referencia y la guía de override | Paso 8 |
| S-7 | Si el App Dashboard suscribe la WABA propia por sí solo | No lo aclara | Paso 7: ver `app_subscribed_observed` antes de suscribir |
| S-8 | Webhooks entregados en modo Dev/Live | «Algunos» no se envían en Dev | Usar Live |
| S-9 | Token de system user «sin vencimiento» | Se elige al generar; no dice que nunca venza | Fase A (`expires_at`) |
| S-10 | Envío `POST /{pnid}/messages` con el token del comercio (06B) | Documentado | Paso 11 |
| S-11 | Reintentos de Meta ante una respuesta distinta de 200: inmediatos y luego durante 7 días (deduplicación del bot) | Confirmado; el timeout no está documentado | Paso 9: el bot responde 200 explícito |
| S-12 | Versión v23.0 | Vigente hasta 2027-10-08. Los ejemplos ya usan v27.0, que no figura en la tabla | Mantener v23.0 en ambos repos |

## 5. Procedimiento de prueba (para 10E2; no ejecutado)

Condición previa: entorno aislado (bases propias de Mi Rubro y del bot), solo recursos propios de Meta, y ningún cliente real en esas bases.

| # | Etapa | Acción | Evidencia de éxito |
|---|---|---|---|
| A | **Fase A: lectura en Meta** | Desde `manage.py shell`, con el token de system user leído de stdin, llamar a `debug_token`, `phone_numbers` (pidiendo `host_platform`, `platform_type` y los demás campos) y `subscribed_apps` con `MetaGraphClient` (10B1). Sin escrituras locales ni externas | Se resuelven S-1, S-2, S-4 y S-9; queda registrado qué campos devuelve Meta (sin el token). **Decide B1** |
| 1 | App central | El administrador confirma app Live, producto WhatsApp, App ID y secreto cargados en ambos repos, callback y verify token, y el campo `messages` | El dashboard verifica el callback: el bot responde `hub.challenge` |
| 2 | Recursos propios | WABA y número propios (o el de prueba); system user con acceso a ambos; token con los 3 permisos | Fase A: `is_valid`, app correcta, scopes y número dentro de la WABA |
| 3 | Comercio de prueba | Cliente HQ ficticio con Recepcionista bonificada (alta de Platform Admin, 02F) | Visible en Platform Admin; `admin_reception_business` lo resuelve |
| 4 | Instancia y HMAC | `provision_agent --external-id … --key-id … --secret-stdin`, **sin canal**. Cargar los mismos valores en el bot | El bot arranca y la sonda de canal no da 401 de firma; log sin secretos |
| 5 | Configuración del agente | Completar «lista» desde Platform Admin. **Dejar la atención automática pausada** | Checklist: configuración lista y atención pausada |
| 6 | Vinculación | Platform Admin → «Vincular número» (WABA, pnid, token, motivo) | 201 `linked`; evidencia `valid`; `local_status=credential_ready`; auditoría `WHATSAPP_CHANNEL_LINKED` |
| 7 | Reverificación | «Verificar en Meta» | 200 `verified`; `verified_at` nuevo; `expires_at` coherente (solo se adelanta) |
| 8 | Webhook | «Suscribir webhook» (con la atención pausada) | `subscribed` o `already_subscribed`, confirmado por lectura posterior; `app_subscribed_observed=true`, sin override |
| 9 | Recepción con atención pausada | Enviar un mensaje desde un destinatario de prueba | El bot recibe y valida la firma; el GET HMAC entrega la credencial; **no responde** (09C2: pausa → handoff); Lead visible en Mi Rubro |
| 10 | Habilitación explícita | Platform Admin → atención automática: Habilitar; bot `BOT_ENABLED=true`, modo `openai` | Auditoría `RECEPTIONIST_CONFIG_UPDATED` (`enabled`) |
| 11 | Respuesta automática | Nuevo mensaje | Respuesta dentro de la ventana de 24 h, enviada con el token del comercio |
| 12 | Leads | Revisar la bandeja de Leads | Lead sincronizado (outbox → PUT HMAC), con actividad y estado |
| 13 | Consumo IA | Revisar «Consumo IA» del cliente | Sesión, recibo y cargo `included`; sin excedente (Recepcionista) |
| 14 | Atención humana | Tomar la conversación, mensaje humano, liberar | El bot no responde mientras está tomada; el mensaje humano llega; el release devuelve el control (05A/05B) |
| 15 | Pausa operativa | Pausar la atención | `authorize` rechaza con `automatic_attention_disabled`; el bot no responde; el pre-send estricto bloquea lo pendiente |
| 16 | Cierre seguro | Pausar, desactivar el canal y revocar la autorización en Platform Admin; **revocar el token en Meta** (Business Settings); desuscribir la app si corresponde (manual en Meta); apagar los flags | El GET HMAC responde 403 a `channel_disabled`/`revoked`; el token deja de funcionar en Meta; la auditoría completa queda registrada |

Las capturas y los logs de evidencia se guardan **sin tokens**: verificar antes de adjuntarlos.

## 6. Seguridad previa a pruebas reales

| Riesgo | Clasificación | Mitigación |
|---|---|---|
| Tokens en logs u observabilidad | **Bloqueante para el sandbox (verificación)** | La redacción ya está implementada. En 10E2: `DJANGO_LOG_LEVEL` no DEBUG, revisar que el access log de gunicorn y ngrok no registren bodies (registran solo método y path), y buscar el token en los logs al terminar. El token se ingresa solo por la UI o por stdin |
| MFA y permisos administrativos | **Bloqueante** | Superadmin con MFA activo. Operations no puede operar (probado) |
| Ejecutar sobre canales de clientes | **Bloqueante** | Base aislada, sin datos de clientes; solo la WABA y el número propios |
| Credenciales revocadas o rechazadas por Meta | Puede esperar (PROD-12) | Reverificación manual; señal de rechazo del bot (F8) pendiente |
| Solicitudes en curso tras una desconexión | Puede esperar | Documentado (10C3B): revocar también en Meta en el cierre |
| Ventana entre la comprobación de pausa y la suscripción | Puede esperar | Un único operador en la prueba; queda auditado (10C2) |
| Protección de números históricos | Puede esperar | Una vez desactivado, el número no se revincula: **usar un número que no se vaya a necesitar después** o planificar la recuperación (PROD-12) |
| `provision_agent` frente a Platform Admin | **Bloqueante de procedimiento** | `provision_agent` crea y asocia canales **sin** verificar en Meta, sin la regla de pausa y sin la protección de historia. Usarlo solo para la instancia y la credencial HMAC (paso 4); vincular siempre por Platform Admin |
| Endpoint `dev/openai` del bot | **Bloqueante de configuración** | `NODE_ENV=production` si el bot es público |
| Un solo `AGENT_SECRET_ENCRYPTION_KEY` (sin MultiFernet) | Puede esperar | No rotarla durante la prueba |

## 7. Bloqueantes y acciones del administrador

### Bloqueante técnico (código)

- **B1 — campo de plataforma del número.** Primero se confirma con la Fase A. Si Meta devuelve `host_platform` y no `platform_type`:
  - Hace falta un micro-slice (PROD-10E1.1) que pida `host_platform`, lo normalice en `PhoneNumberInfo.platform_type` y mantenga la regla `CLOUD_API`.
  - Con sus tests, es un cambio de unas pocas líneas en `meta_graph.py`.
  - Hasta entonces, **no ejecutar los pasos 6 a 16**.
- **Condicional — S-1 (Bearer en `debug_token`).** Si la Fase A muestra que no se acepta, hace falta un ajuste análogo.

### Acciones del administrador (no automatizables)

1. Crear o confirmar la app de Meta propia en modo Live con el producto WhatsApp. Cargar App ID y secreto en ambos entornos, y el verify token en el bot.
2. Crear un system user con acceso a la WABA y al número propios, y generar el token con los 3 permisos. Elegir el vencimiento y guardarlo en un gestor de secretos.
3. Exponer el bot y el API con HTTPS y certificado válido; configurar el callback en el dashboard con el campo `messages`.
4. Generar los secretos del despliegue de prueba:
   - El secreto HMAC del agente y el de takeover, distintos entre sí.
   - `AGENT_SECRET_ENCRYPTION_KEY` y `MIRUBRO_CONVERSATION_ID_KEY`.
   - Cargarlos sin copiarlos en documentos ni chats.
5. Preparar las bases aisladas, aplicar las migraciones y crear el superadmin con MFA.
6. Ejecutar `provision_agent` solo para la instancia y la credencial (stdin).
7. Decidir si se usa el número de prueba de Meta o un número propio desechable (por la protección de números históricos).
8. Tener a mano el procedimiento para revocar el token en Meta (paso 16).

## 8. Recomendación

- **NO-GO** para ejecutar 10E2 completo tal como está, por B1, que afecta la vinculación real, y por las acciones pendientes del administrador.
- **GO para una Fase A de 10E2** con estas condiciones:
  - Solo lectura (`debug_token`, `phone_numbers`, `subscribed_apps`) con recursos y token propios, desde el shell, sin escrituras locales ni externas.
  - Resuelve B1, S-1, S-2 y S-9.
  - Con ese resultado, aplicar si hace falta el micro-ajuste PROD-10E1.1 y continuar con los pasos 1 a 16.

## 9. Referencias oficiales (consultadas 2026-11-29)

- Cloud API — Get started: https://developers.facebook.com/docs/whatsapp/cloud-api/get-started
- Set up webhooks: https://developers.facebook.com/docs/whatsapp/cloud-api/guides/set-up-webhooks
- Create webhook endpoint (firma, verificación, reintentos): https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/create-webhook-endpoint
- Access tokens: https://developers.facebook.com/docs/whatsapp/access-tokens
- `debug_token`: https://developers.facebook.com/docs/graph-api/reference/debug_token
- Manage phone numbers: https://developers.facebook.com/docs/whatsapp/business-management-api/manage-phone-numbers
- Phone Number Management API (referencia, `host_platform`): https://developers.facebook.com/documentation/business-messaging/whatsapp/reference/whatsapp-business-account/phone-number-management-api
- Subscribed Apps API: https://developers.facebook.com/documentation/business-messaging/whatsapp/reference/whatsapp-business-account/subscribed-apps-api
- Webhook overrides: https://developers.facebook.com/docs/whatsapp/embedded-signup/webhooks/override
- Tech Providers: https://developers.facebook.com/docs/whatsapp/solution-providers/get-started-for-tech-providers
- Access levels: https://developers.facebook.com/docs/graph-api/overview/access-levels
- Permissions: https://developers.facebook.com/docs/permissions
- Messaging limits: https://developers.facebook.com/documentation/business-messaging/whatsapp/messaging-limits
- Graph API versions: https://developers.facebook.com/docs/graph-api/changelog/versions/
