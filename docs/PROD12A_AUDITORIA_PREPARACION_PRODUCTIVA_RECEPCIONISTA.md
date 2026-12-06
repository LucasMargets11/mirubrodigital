# PROD-12A — Auditoría final de preparación productiva del Recepcionista IA

Fecha: 2026-12-03.

**Alcance:** primer cliente de Recepcionista IA sin agenda, con vinculación asistida de WhatsApp y gestión humana de leads.

**Tipo de trabajo:** solo auditoría de lectura.
- Sin cambios de código operativo ni de configuración.
- Sin llamadas a OpenAI ni a Meta.
- Sin tocar producción, los `.env` reales ni el comercio de prueba.
- No se revisaron POS, Gestión Comercial ni Turnos.

| Repositorio | Worktree | Rama | HEAD auditado |
|---|---|---|---|
| Mi Rubro | `mirubrodigital-release` | `feat/recepcionista` | `4f6f56d` (ADMIN-AUTH-01G) |
| Bot | `agenterecep-lead-handoff` | `feat/recepcionista` | `4dea166` (PROD-AI-COST-02B.4A) |

**Clasificación:**
- **P0:** impide producción.
- **P1:** necesario antes de activar al primer cliente.
- **P2:** puede resolverse después del piloto.

**Método:**
- Se leyó el código vigente de los dos repositorios.
- Se contrastó con los informes ya publicados: PROD-00, 09A, 10A, 10E1–10E5B.2, AI-COST-01/02, W1 y ADMIN-AUTH.
- Lo ya resuelto se lista en el §1 y no se vuelve a auditar.

---

## 0. Veredicto

**NO-GO para el primer cliente.**
- El software del recepcionista está maduro: aislamiento multicomercio, HMAC, takeover, pausa estricta, outbox y privacidad de logs están cerrados.
- Lo que falta es, sobre todo, **poner los sistemas en producción** y **asegurar el acceso a Meta para activos de un tercero**.
- Además hay **4 defectos de código acotados** (P1-1 a P1-4), todos resolubles con mecanismos que ya existen.

| Prioridad | Cantidad | Naturaleza |
|---|---|---|
| P0 | 4 | 2 de despliegue (Mi Rubro y bot), 1 de Meta, 1 de validación real con IA |
| P1 | 8 | 4 de código en el bot, 1 de política de credenciales, 3 operativos o de validación |
| P2 | 15 | Mejoras y riesgos aceptados |

---

## 1. Pendientes conocidos: estado verificado

| Pendiente | Estado | Evidencia |
|---|---|---|
| Persistencia del fallback y correlación de estados | **Abierto (P2)**, por diseño: el fallback no se guarda y sus estados quedan como `unknown wamid`. Se agrega un hallazgo **nuevo** sobre las respuestas normales no entregadas | P1-3 y P2-1 |
| Recuperación de mensajes y handoffs ante fallos de sincronización | Outbox durable con lease, reintentos y *dispatcher slots* (02B.2.2). Recuperación de pendientes **solo al arrancar**: el hallazgo P1-2 es nuevo | `whatsapp.controller.ts:259`, `mirubro-outbox.dispatcher.ts` |
| Carreras entre envío automático, takeover y pausa | **Resuelto**, con ventanas residuales documentadas: guardas 1/2, verificación bajo lock en `addAssistantMessage`, pre-envío estricto (09C2.1) y `fallbackSuppressed` | P2-3 |
| Credenciales con evidencia Meta rechazada o invalidada | **Resuelto.** Si Meta rechaza el token de forma confirmada, la autorización pasa a `INVALID` o vence (`_record_rejection`) y la credencial deja de entregarse (`channel_credential_problem`). Otros rechazos (por ejemplo, un recurso) solo marcan la evidencia, que es informativa | `whatsapp_verification.py:188-220`, `whatsapp_authorizations.py:240` |
| Seguridad HMAC, anti-replay y rate limiting | **Resuelto** en Mi Rubro: ventana de timestamp, `compare_digest`, nonce en Redis (fail-closed para credencial e IA), throttle por instancia. **Resuelto** en el bot: Mi Rubro → bot con HMAC ±300 s y `request_id` único; firma de Meta obligatoria en `production`. Sin rate limit en el webhook público del bot | P2-6 y P2-7 |
| Aislamiento multicomercio y privacidad de logs | **Resuelto**: 05A, 05B, 06C, 07C, `c4075b6`, 02B.2.1 y `phoneRef`. Queda el wamid en los logs | P2-5 |
| Debounce, concurrencia, reinicios e idempotencia | **Resuelto** para un solo proceso: un lote a la vez por conversación, dedup por wamid, `interaction_id` determinístico, outbox y entregas humanas con lease. Requiere **réplica única** (va dentro de P0-2). Sin timeout de OpenAI | P1-4 |
| Autorización comercial y consumo de IA | Metering fail-closed y cupos *hard cap* resueltos. **Defecto nuevo:** las negativas comerciales definitivas generan el fallback en bucle | P1-1, P2-2 y P2-8 |
| Notificaciones y navegación a leads del recepcionista | **Resuelto**: `agent_lead_handoff` visible con `view_leads` (capacidad de `reception`); el deep link `/app/turnos/leads/{id}` redirige a `/app/recepcionista` en un comercio sin Turnos (02G2). No se validó en navegador con un comercio solo de recepción | P1-7 |
| Acceso real del owner | El código existe: el owner nuevo se crea pre-autorizado, con contraseña inutilizable y sin email. Entra con Google o con «olvidé mi contraseña» (requiere email transaccional en producción). **No validado de punta a punta** | P1-7 |
| Regresiones preexistentes | **Ninguna en el camino del piloto** | §5 |
| Requisitos de Meta para recursos de un cliente externo | **Abierto. Es P0:** los supuestos S1 y S4 de 10A nunca se validaron | P0-3 |

**Ya resueltos y fuera de esta auditoría** (no repetir):
- B2 de PROD-00: identidad hardcodeada (07B).
- Interruptor global `BOT_ENABLED` (10E4A.2).
- Separación de claves y harness simulado por defecto (02A y 02B.4A).
- Log de errores de OpenAI (`32e844d`).
- Sesiones de Platform Admin (ADMIN-AUTH-01A–01G).
- Build web productivo (W1).
- Deadlocks de autorización y pausa (10C1.1).
- Rotación, revocación y emergencia (10C3 y 10D3).

---

## 2. P0 — Impiden producción

### P0-1 — La release de Mi Rubro no está en producción

- **Evidencia:**
  - `origin/master` y `origin/develop` son ancestros de `feat/recepcionista`, que les lleva 213 y 189 commits.
  - El diff contra `master` agrega **72 migraciones** (75 archivos).
  - El último control a producción (2026-11-16) dio 404 en `/api/v1/leads/`. No se volvió a consultar: está fuera de alcance.
  - La migración `0023` de webhooks requiere una ventana de mantenimiento.
  - El entrypoint corre `migrate` antes que Gunicorn.
- **Archivos afectados:** `infra/docker-compose.yml`, `services/api/docker-entrypoint.sh`, settings de producción.
- **Mecanismo reutilizable:**
  - El runbook `docs/deploy/RELEASE_2026-11-13_TURNOS_PILOT.md`.
  - El ensayo sobre copia (patrón de PUB-1B §6).
  - Los system checks `leads.E00x` y `accounts.W001`.
- **Corrección mínima:**
  1. Ensayar el deploy sobre una copia de la base productiva.
  2. Cargar los secretos nuevos en el `.env` del servidor: clave Fernet del agente, `MFA_ENCRYPTION_KEY`, `META_APP_ID` / `META_APP_SECRET` / `META_GRAPH_VERSION`, `WHATSAPP_LINK_AGENT_INSTANCE_ID`, credenciales HMAC de la instancia y flags del agente.
  3. Desplegar en ventana.
  4. Crear el superadmin con MFA.
- No requiere código.

### P0-2 — El bot no tiene artefacto ni hosting de producción (B1 de PROD-00, sigue abierto)

- **Evidencia:**
  - El repositorio del bot no tiene `Dockerfile`.
  - Su `docker-compose.yml` solo levanta Postgres de desarrollo.
  - El README de producción se limita a `npm run start:prod`.
  - El compose productivo de Mi Rubro no incluye el bot.
  - El entorno aislado (10E4A/10E4B) corre con un volumen de build, Caddy y ngrok locales: no se puede llevar tal cual a producción.
- **Restricciones del código que el despliegue debe respetar:**
  - **Réplica única.** El debouncer, los temporizadores de relookup y los diferimientos de primer contacto están en memoria. Dos réplicas llamarían dos veces al modelo.
  - `NODE_ENV=production`, que exige app secret, verify token, `WHATSAPP_REPLY_MODE=openai` y `MIRUBRO_BASE_URL` con https.
  - Correr `prisma migrate deploy` antes de arrancar.
  - Egress solo hacia `graph.facebook.com`, `api.openai.com` y Mi Rubro.
  - Webhook público HTTPS limitado a `GET`/`POST /webhooks/whatsapp`.
- **Mecanismo reutilizable:**
  - La receta de build Linux de `ops/dev-eval` (`git archive`, `npm ci`, `prisma generate`, `nest build`).
  - El Caddyfile de 10E4B, que solo expone el webhook.
  - La pasarela de salida SNI de 10E4B.
  - El patrón `docker-entrypoint.sh migrate` de Mi Rubro.
- **Corrección mínima:**
  - Un `Dockerfile` multi-stage, un servicio `bot` y su Postgres en el compose productivo (o en un host aparte).
  - Una ruta de nginx para el webhook.
  - Un runbook con las restricciones anteriores.

### P0-3 — No está comprobado el acceso de nuestra app a la WABA de un cliente externo

- **Evidencia:**
  - En 10A §3, **S1** (que el cliente pueda asignar nuestra app a un system user de su portafolio sin Embedded Signup) y **S4** (App Review y acceso avanzado no obtenidos) siguen como supuestos.
  - 10E1 §3 dice explícitamente que todo lo validado (10E2–10E5) usó **activos propios** con *Standard Access*.
  - Sin acceso avanzado a `whatsapp_business_management` y `whatsapp_business_messaging`, las llamadas sobre activos ajenos fallan con el error 200.
  - Que el cliente use una app propia **no sirve**: los webhooks se firman con el app secret de su app, y el bot valida una sola `WHATSAPP_APP_SECRET`.
- **Otros requisitos de Meta que debe cumplir el cliente** (lo observado en 10E2–10E5):
  - Número registrado en Cloud API (PIN de dos pasos).
  - Nombre visible aprobado.
  - Método de pago en la WABA (141006 bloquea los mensajes iniciados por el negocio).
  - Suscripción de nuestra app a la WABA (10C2).
  - Callback y verify token verificados con éxito y registrados (la observación de 10E4C §4 nunca se cerró con evidencia).
  - **Para verificar, no comprobado:** que la app esté en modo *Live*, con política de privacidad y eliminación de datos, para recibir webhooks de pacientes que no tienen rol en la app.
- **Mecanismo reutilizable:**
  - `link_whatsapp_channel` (10B2/10C1), que valida con `debug_token`, `phone_numbers` y `subscribed_apps`.
  - Las acciones de verify y subscribe (10C2).
  - El procedimiento de registro con PIN de 10E2C.
- **Corrección mínima (decisión del administrador, no de código):** elegir una de dos vías.
  - **A.** Obtener Business Verification, App Review y Advanced Access, y validar S1 con un portafolio de prueba de un tercero.
  - **B.** Para el piloto, alojar el número del cliente en la WABA del portafolio de Mi Rubro (activos propios, *Standard Access*, ya validado). Implica que Mi Rubro paga la mensajería y gestiona el nombre visible.
  - En ambos casos, cerrar la verificación del webhook con un `Webhook verification succeeded` registrado.

### P0-4 — Nunca se observó una respuesta real de IA de punta a punta

- **Evidencia:**
  - 10E5B: la primera respuesta real cayó en el fallback por un 4xx de OpenAI.
  - 02B.4B: el proyecto `mirubro-reception-dev` devolvió `429 insufficient_quota`.
  - 10E5B.2: `GET /v1/models` dio 200, pero no hubo inferencia exitosa.
  - Todo lo demás está validado con tráfico real: recepción, firma, resolución, lead, sincronización, derivación y envío por Graph.
- **Mecanismo reutilizable:**
  - El entorno aislado e4a.
  - La telemetría ya activada en él.
  - El log `providerErrorLogLine`.
  - `dev-eval real --max-calls 1`.
- **Corrección mínima (operativa):**
  1. Crear un proyecto de OpenAI **de producción**, con crédito, *budget* mensual y alerta.
  2. Una corrida real única y autorizada en el entorno aislado: autorización, respuesta del modelo, envío y estado `delivered`.

---

## 3. P1 — Necesarios antes de activar al primer cliente

### P1-1 — Negativa comercial definitiva: el paciente recibe el fallback en bucle

- **Evidencia:** `whatsapp.controller.ts:1186-1236`.
  - Ante un `AIUsageBlockedError`, solo `automatic_attention_disabled` se trata como pausa confirmada.
  - Cualquier otro motivo vuelve a consultar la configuración. Como `agent_receptionist_config` no mira la suscripción ("`ready` es completitud, nunca autorización"), responde `ready`.
  - Resultado: se envía `FALLBACK_REPLY` («tuve un inconveniente… escribime de nuevo en unos minutos») y se registra `agent_error`.
  - Esto pasa con `hard_cap_reached`, `suspended`, `no_ai_entitlement`, `invalid_tier`, `manual_contract_required` y `usage_policy_undefined` (lista en `ai-usage-observability.ts`).
  - Ocurre en **cada lote**: al vencer la bonificación (la tarea de billing pasa `trialing` → `suspended`) o al agotar las 300 sesiones, cada paciente recibe un error y una invitación a reintentar que nunca va a funcionar.
- **Archivo afectado:** `src/modules/whatsapp/whatsapp.controller.ts` (bot).
- **Mecanismo reutilizable:** `withholdAutomaticSend` con `confirmed: true`, el mismo camino de la pausa: `agent_handoff_required`, mensajes `handledBy=system` y nada al paciente.
- **Corrección mínima:** un set `COMMERCIAL_DENIAL` con esos motivos, que en el `catch` se trate igual que `automatic_attention_disabled`. Más tests. Los motivos transitorios (`backend_unavailable`, `authorization_timeout`) mantienen el fallback.

### P1-2 — Lotes varados tras un fallo transitorio: no hay barrido periódico

- **Evidencia:**
  - Cuando el fallo es transitorio, el lote queda pendiente "hasta el próximo mensaje o un reinicio":
    - la propiedad del canal no es `owned` (`whatsapp.controller.ts:716`);
    - la configuración no está disponible (`configUnavailable`, `:1280`);
    - o se agotó el primer contacto sin verificar la atención (`syncUnavailable`, `:1429`).
  - `recoverPendingBatches` solo corre en `onApplicationBootstrap`. No hay ningún `setInterval` que lo repita.
  - Si un paciente escribe un único mensaje durante un corte de segundos de Mi Rubro:
    - **no hay lead en Mi Rubro** (la configuración se consulta antes de crearlo);
    - no hay respuesta;
    - al próximo reinicio, si pasó más de 1 h, el lote se marca `recovery_dropped`.
- **Archivo afectado:** el mismo controller.
- **Mecanismo reutilizable:** el propio `recoverPendingBatches`, que agenda por el debouncer, reverifica todo y descarta por antigüedad. Se puede apoyar en el patrón de intervalo con `unref` de `MirubroHealthMonitor`.
- **Corrección mínima:**
  - Ejecutar `recoverPendingBatches` cada N segundos (configurable, por ejemplo 60 s).
  - Mientras corre una pasada, no lanzar otra.
  - Omitir las conversaciones que ya están en el debouncer.

### P1-3 — Una respuesta automática que no se entrega no genera atención

- **Evidencia:**
  - Envío síncrono fallido: el lote ya quedó marcado como respondido en la transacción de `addAssistantMessage` (`:1166`). Después, `sendReply` falla (Meta 4xx/5xx, timeout de 15 s, credencial no entregable) y solo se loguea `Reply delivery failed` (`:1681`). No queda wamid, no se registra ningún motivo de handoff y el lead no pide atención.
  - Estado `failed` asíncrono de una respuesta del bot: se guarda en `Message.deliveryStatus` y se sincroniza el transcript, pero solo se loguea `PATIENT MESSAGE FAILED` (`delivery-status.service.ts`), sin motivo de handoff.
  - Resultado: el paciente queda sin respuesta y recepción no recibe ninguna señal.
- **Archivos afectados:** `whatsapp.controller.ts` (`sendReply`) y `delivery-status.service.ts` (bot).
- **Mecanismo reutilizable:** `recordBatchSignals(conv, batch, leadIdleMs, ['agent_error'])`, el mismo de `recordAgentError`. Mi Rubro ya rearma `needs_attention_at` y notifica cuando aparece un motivo nuevo (04B.1/04B.3).
- **Corrección mínima:**
  - Si `sendReply` falla con un mensaje guardado, registrar `agent_error` sobre el lote.
  - Ante un `failed` de un mensaje `senderType=bot`, registrar `agent_error` sobre el lead de esa conversación, por medio de `bumpLeadSyncForMessageStatus`, que ya ubica el lead.
  - Sin reintentos automáticos: un timeout puede ser un envío aceptado.

### P1-4 — OpenAI sin timeout ni `max_output_tokens` (P0.3 de AI-COST-01, no implementado)

- **Evidencia:**
  - `openai.service.ts:166-190`: `responses.create` sin `timeout` (el SDK usa 10 min por defecto) y sin `max_output_tokens`.
  - Un request colgado retiene el lote de la conversación (el debouncer serializa por clave) hasta 10 minutos, con la sesión ya autorizada. Recién después sale el fallback.
- **Archivo afectado:** `src/modules/openai/openai.service.ts` (bot).
- **Mecanismo reutilizable:**
  - Las opciones del SDK por request.
  - `classifyProviderError`, que ya mapea el `timeout`.
  - La telemetría, que ya registra la latencia.
- **Corrección mínima:** `{ timeout: 30000 }` y `max_output_tokens` holgado (700, según AI-COST-01), configurables por env. Con tests. Medir el p99 con la telemetría en P0-4.

### P1-5 — Si la credencial deja de entregarse, los mensajes entrantes se descartan en silencio

- **Evidencia:**
  - El webhook resuelve el comercio con la **misma** consulta que entrega el token (`resolveWebhookChannels` → `agent_whatsapp_credential`).
  - Con la autorización vencida, `INVALID` o revocada, Mi Rubro responde 403 y el bot registra `CHANNEL REJECTED` (`whatsapp.controller.ts:446`). El mensaje **no se guarda**, Meta recibe 200 y no hay lead ni notificación.
  - `expires_at` sale de `debug_token`, incluido `data_access_expires_at` (`whatsapp_link.py:157`). Un token con vencimiento (o un usuario no-system) haría que, llegada la fecha, el comercio deje de recibir pacientes sin que nadie se entere.
  - La revocación es intencional (emergencia). El vencimiento no.
- **Archivos afectados:** `apps/leads/services/whatsapp_link.py` y la lectura de Platform Admin (`whatsapp_connection_views.py`, `features/reception`).
- **Mecanismo reutilizable:**
  - `_effective_expiry` y la evidencia de 10B2.
  - El checklist derivado de 09B.
  - El bloque `authorization.expires_at`, que Platform Admin ya muestra.
- **Corrección mínima:**
  - Para el piloto, exigir un token de system user **sin vencimiento** y rechazar la vinculación si `expires_at` no es nulo, o pedir una confirmación explícita.
  - Agregar un ítem al checklist de preparación: «la credencial vence en < N días».
  - Desacoplar la recepción de la entrega del token queda como P2-4.

### P1-6 — Backups y monitoreo mínimo (B5 de PROD-00, sigue abierto)

- **Evidencia:**
  - No hay backups verificados de Postgres (Mi Rubro y bot), que guardan datos personales de pacientes.
  - Las alertas existen solo como líneas de log, sin colector:
    - `MIRUBRO SYNC ALERT`;
    - `CHANNEL REJECTED`;
    - `OpenAI request failed`;
    - `UNKNOWN MESSAGE FAILED`;
    - `AUTO ATTENTION UNVERIFIED`;
    - `RECOVERY … NOT answered`.
- **Mecanismo reutilizable:**
  - El `/health` estricto del bot (10E4A.2).
  - `MirubroHealthMonitor`.
  - La copia por `pg_dump` con resumen por tabla (10E3A.1).
- **Corrección mínima (operativa):**
  - `pg_dump` diario cifrado de las dos bases, con una restauración probada.
  - Un chequeo externo de `/health` del bot y de la API.
  - Alerta por las cadenas de log listadas.

### P1-7 — Validación real de la gestión humana y del acceso del owner

- **Evidencia:** 10E4C/10E5 validaron la recepción y la derivación. **No se ejercitó con tráfico real:**
  - takeover → mensaje humano desde Mi Rubro → estado de entrega → release;
  - notificación → deep link → detalle en `/app/recepcionista` para un comercio **solo de recepción**;
  - el ingreso del owner con Google preautorizado o con «olvidé mi contraseña». El owner nuevo se crea sin email, así que depende del email transaccional en producción.
- **Mecanismo reutilizable:** el entorno aislado e4a, el comercio de prueba de recepción y el recorrido manual documentado (`e383ac5`).
- **Corrección mínima:** un recorrido manual guiado, con evidencia en un informe. No requiere código.

### P1-8 — Runbook de alta del primer cliente

- **Evidencia:**
  - Las piezas están en 09B–09E y 10C–10D.
  - No hay un procedimiento único: alta → owner → configuración `ready` → vinculación → verify/subscribe → checklist → `BOT_ENABLED` → atención del comercio → rollback.
  - PROD-09 tenía previsto el runbook 09D, que no se escribió (se priorizó la extensión de vigencia).
- **Corrección mínima:** `docs/deploy/RUNBOOK_RECEPCIONISTA_PRIMER_CLIENTE.md`. Debe incluir:
  - las restricciones de P0-2;
  - el criterio de vencimiento de la bonificación (P1-1);
  - el corte de emergencia: pausa del comercio → `BOT_ENABLED=false` → revocación.

---

## 4. P2 — Después del piloto

| # | Hallazgo | Evidencia / archivo | Reutilizable | Corrección mínima |
|---|---|---|---|---|
| P2-1 | El fallback no se guarda: Mi Rubro no lo ve en el transcript y sus estados quedan como `unknown wamid` | `whatsapp.controller.ts:1692`; 10E5B §1 | `addAssistantMessage` con un `origin` propio | Guardarlo como mensaje del bot excluido del historial del modelo (`MODEL_HISTORY_WHERE`) |
| P2-2 | La sesión de IA se consume aunque OpenAI falle antes de generar | 10E5B §2; `get_or_create_ai_usage_session` | `AgentAIExecution.status` | Decisión de producto: anular la sesión si todas sus ejecuciones fallaron |
| P2-3 | Ventanas residuales: un takeover o una pausa que confirman después del último chequeo no frenan el envío | `whatsapp.controller.ts:1115-1172` | — | Aceptado y documentado (09C2.1) |
| P2-4 | La recepción depende de que la credencial se pueda entregar (ver P1-5) | `resolveWebhookChannels` | `resolve_channel_by_phone` | Endpoint de solo identidad del canal (sin token) para guardar el mensaje y derivar |
| P2-5 | El wamid (que codifica el número en base64) aparece en los logs de entrada y envío | `whatsapp.controller.ts:425`, `whatsapp.service.ts:344` | `phoneRef` | Loguear un hash del wamid |
| P2-6 | Sin rate limit en el webhook público del bot (`GET` challenge sin costo) | 10E5A §2 | Borde nginx / ngrok traffic policy | `limit_req` en nginx de producción |
| P2-7 | Throttle compartido de 600/min por instancia para todos los comercios (~8 llamadas por mensaje) | `settings.py:740` | `AGENT_LEADS_SYNC_THROTTLE_RATE` | Medir en el piloto y subirlo por env |
| P2-8 | `insufficient_quota` se clasifica como `rate_limited`; no hay `AIProviderRate` verificada, así que el costo sale «Sin datos» | AI-COST-01 §9 | 02E4D | Cargar la tarifa y separar el código |
| P2-9 | F8 de 10A: un 401/190 de Meta en el bot no invalida la autorización en Mi Rubro | `whatsapp.service.ts:319` | Patrón HMAC de 04C | Endpoint de reporte `meta_authorization_rejected` |
| P2-10 | La respuesta humana después de 24 h falla (`outside_service_window`) por falta de plantillas | `HumanDeliveryDeadReason` | — | Plantillas aprobadas (fuera del piloto) |
| P2-11 | Las notificaciones son solo in-app: si nadie mira el panel, el lead espera | `BusinessNotification` | Email transaccional existente | Aviso por email al owner en el handoff |
| P2-12 | El `action_url` de leads apunta a `/app/turnos/...` y depende del redirect del layout | `notifications.py:26` | `receptionLeadsPathFor` | Elegir la ruta por servicio al crear la notificación |
| P2-13 | `K_conv` y los secretos HMAC no tienen rotación dual | PROD-00 §8 | MultiFernet (pendiente de 10A) | Rotación con dos claves |
| P2-14 | Ambigüedad de Turnos IA: el bot exige una configuración `ready` también para comercios de Turnos IA | 09C2 | `admin_reception_business` | Solo relevante si se despliega el bot nuevo a clientes de Turnos IA |
| P2-15 | Un lote fallido transitorio (Mi Rubro caído durante la autorización) recibe el fallback en cada intento | `:1214` | — | Aceptable; revisar después de P1-1 |

---

## 5. Regresiones preexistentes: relevancia para el piloto

| Suite | Estado conocido | ¿Toca el piloto? |
|---|---|---|
| Bot Jest | 1474/1474 (`32e844d`); harness 125/125 simulado | — |
| Bot ESLint | 14 errores en el baseline (09C2) | No funcional |
| `apps.leads` | Verde (634/634 en 01C, más los agregados después). Flakes conocidos: `test_effective_expiry_*` (10C2, 1 s) y `future_timestamp` del receptor | No: son de temporización de tests |
| accounts + billing + leads (01G) | 25 fallas y 59 errores idénticos sobre `bb8e808`, en POS/empleados, MercadoPago V2, cancelaciones, backfills y migraciones | **No**, con una excepción: las de «migraciones» y `test_webhook_delivery_lifecycle` deben identificarse en el ensayo de P0-1, porque el deploy aplica 72 migraciones y la `0023` |
| `apps.billing` (09D1) | 41 idénticas al baseline | No: el piloto usa una bonificación manual, sin MercadoPago |
| Web vitest | 2 fallas en `admin/notificaciones-content` desde `8128fbe` | No: es la página de notificaciones de Platform Admin, no la del comercio |
| Web ESLint | `inbox-poll.test.tsx` (`react/display-name`) | No funcional |

---

## 6. Slices propuestos (solo P0 y P1, en orden)

| Orden | Slice | Tipo | Depende de | Cierre |
|---|---|---|---|---|
| 1 | **PROD-12B — Correcciones del bot**: P1-1 (negativa comercial → handoff), P1-3 (envío fallido → `agent_error`), P1-4 (timeout y `max_output_tokens`) | Código, bot, ~2 archivos más tests | — | Jest completo verde, más un spec por caso |
| 2 | **PROD-12C — Barrido periódico de pendientes** (P1-2) | Código, bot, 1 archivo más tests | 12B (mismo controller) | Spec: un pendiente tras un 5xx transitorio se procesa sin un mensaje nuevo |
| 3 | **PROD-12D — Política de vencimiento de la credencial** (P1-5) | Código, Mi Rubro (vinculación y checklist) | — | Tests de vinculación con `expires_at` y el ítem del checklist |
| 4 | **PROD-12E — Artefacto productivo del bot** (P0-2) | Infra: Dockerfile, servicio y runbook | 12B y 12C | Imagen construida y arranque `production` en el entorno aislado |
| 5 | **PROD-12F — Decisión y validación de Meta** (P0-3) | Administrador más lectura en sandbox | — | Vía A o B elegida, con evidencia de lectura sobre los activos del cliente o propios |
| 6 | **PROD-12G — Respuesta real de IA** (P0-4) | Operativo | 12B, más un proyecto de OpenAI con crédito | 1 respuesta del modelo entregada, con telemetría `succeeded` |
| 7 | **PROD-12H — Validación humana y del owner** (P1-7) | Manual | 12G | Informe con evidencia |
| 8 | **PROD-12I — Deploy productivo** (P0-1, más el bot de 12E y P1-6) | Despliegue, con autorización | Todos los anteriores | Ensayo sobre copia, ventana, backups y alertas activos |
| 9 | **PROD-12J — Runbook del primer cliente** (P1-8) | Documento | 12I | Alta guiada y rollback probado |

**Paralelizables:** 12D y 12F no dependen del bot.

---

## 7. HEAD

- Mi Rubro: el commit de este informe en `origin/feat/recepcionista`.
- Bot: `4dea166`, sin cambios.
