# Ensayo local: imágenes del recepcionista + Mi Rubro (2026-12-07)

Ensayo en una PC de desarrollo (x86_64, Docker Desktop 29.8.2), **sin producción**:
sin push, merge ni despliegue, sin respaldo de producción y sin cambios en EC2. Todo
corrió en redes Docker internas (sin salida a Internet), con bases descartables y
valores ficticios generados al azar. Entorno, contenedores, redes y volúmenes del
ensayo eliminados al terminar.

## Versiones

| Pieza | Versión |
|---|---|
| Bot (repo privado `agenterecep`) | commit validado `14903292502599932ac498ebdcb308b3b9b4e25f` (rama `feat/recepcionista`), worktree limpio |
| Mi Rubro | imagen `mirubro-api:8a8deda0c1fc` (pricing.json en la imagen + volúmenes de datos) y `infra/` de esta rama |
| Compose del recepcionista | `infra/recepcionista/` de esta rama, con un override de ensayo (abajo) |

El bot tiene 9 commits posteriores en `feat/recepcionista` (hasta `562c038`): rechazo de
secretos productivos inseguros y comparación del verify token en tiempo constante
(`1014d61`, PROD-13D), webhooks de Meta en lote de hasta 3 MiB (`990b338`, PROD-13C) y
documentación (13A.2, 13B, 13E, 13F). Son relevantes para producción, pero **no se
sustituyó la versión validada**: este ensayo usa `1490329`. Adoptar `1014d61` o
posterior requiere decisión y su propio ensayo.

## Imágenes (construidas en serie, `linux/amd64`)

Contexto: `git -c core.autocrlf=false archive <commit>` (como `ops/prod-image/build.sh`,
con la plataforma fija). El `.dockerignore` del bot es lista blanca (`package*.json`,
`tsconfig*`, `nest-cli.json`, `src/`, `prisma/`) y excluye `.env*`, claves, logs y
tests: el contexto no incluye secretos, datos ni archivos locales.

| Imagen | ID | Tamaño (Docker 29.8) | Build | Memoria de la VM de build |
|---|---|---|---|---|
| `agenterecep:149032925025` | `sha256:ad6b3e68851a…` | 377 MB | 400 s | +693 MB (pico 1358 MB) |
| `agenterecep-migrate:149032925025` | `sha256:c1420a6d27be…` | 580 MB | 120 s (reutiliza capas) | +454 MB |

Label `org.opencontainers.image.revision=1490329…` en ambas. Memoria: muestreo de
`/proc/meminfo` de la VM de Docker cada 2 s (no es la RSS exacta del build). Los
tamaños documentados en PROD-13B (559/847 MB) se midieron con otro motor; no son
directamente comparables.

`ops/prod-image/smoke.sh` del bot: **22/22 OK** (usuario no root, sin secretos en
ENV/capas/filesystem, 29/29 migraciones e idempotencia, rechazos de configuración no
productiva, healthcheck, apagado por SIGTERM sin SIGKILL).

## Ensayo conjunto

Topología de `infra/recepcionista/docker-compose.yml` (TLS interno con Caddy, base propia
del bot, bot sin red con salida) unida al compose de Mi Rubro con el overlay de imágenes y
`mirubro-ca.override.yml`. Migraciones explícitas, una vez, solo sobre las bases del
ensayo: Mi Rubro con el servicio `migrate` del overlay (298 s, checks OK) y el bot con
`recepcionista-migrate` (29 migraciones, 8 s). `celery-beat` no se arrancó.

Diferencias del override de ensayo con el compose real:
- `recepcionista-egress` no sale a Internet: lo reemplaza un servidor HTTPS ficticio con
  los alias `graph.facebook.com` y `api.openai.com`, con certificado de una CA de ensayo.
- El bot confía en la CA interna **más** esa CA de ensayo (bundle en `NODE_EXTRA_CA_CERTS`).
- Todas las redes internas; sin puertos publicados.

Datos: dos negocios ficticios (A y B) con Turnos IA bonificado (`ai_300`),
configuración de recepcionista lista y atención automática habilitada; una instancia de
agente con su credencial, un canal y una autorización de WhatsApp (token ficticio) por
negocio, todo con `provision_agent`.

### Resultados

| Caso | Resultado |
|---|---|
| Bot → Mi Rubro (HTTPS + HMAC) | Sync `lead.sync`, credencial de WhatsApp y configuración por canal: 200/201. Firma con secreto incorrecto, `key_id` desconocido o timestamp vencido: 401. Ruta fuera de la integración: 404 (Caddy) |
| Mi Rubro → bot (HTTPS + HMAC) | Toma, devolución y mensaje humano entregados por el worker: `applied`/`queued`. Firma inventada o ausente: 401. `/health`, `/webhooks/whatsapp`, `/dev/openai/agent-test` por el sitio interno: 404. Sin la CA interna: `SSLError` |
| Webhook de Meta | Firma válida: 200. Firma de otra app: 401 |
| Aislamiento de redes | Mi Rubro no resuelve `recepcionista`, su base ni `mirubro-api.mirubro.internal`; el bot no resuelve `api`, `redis`, la base de Mi Rubro ni `recepcionista.mirubro.internal` |
| Aislamiento por negocio | El mismo teléfono escribe a A y a B: dos conversaciones (`wac1_` distintos) y dos leads, cada uno en su negocio; el prompt solo lleva la configuración del negocio del canal; cada envío usa el token de su negocio (hash igual al de su autorización). Lead firmado bien con el canal de A y `business_id` de B (y viceversa): 409 `business_mismatch`; canal inexistente: 403 `channel_disabled`. Recepción de B sobre el lead de A (detalle, toma, mensaje): 404; su bandeja: 0 leads |
| Derivación a recepción | Primer mensaje: sync antes del modelo, autorización de IA permitida, respuesta. Motivo + horario: despedida fija, bot pausado, sync con `handoff_paused_at`, aviso en Mi Rubro. Pedido explícito de persona en el primer mensaje: derivación inmediata |
| Toma y mensaje humano | Toma (202 → worker → bot `applied`, `state=paused`); mensaje de recepción enviado una vez a Graph; el paciente vuelve a escribir: queda para el humano, sin modelo ni respuesta |
| Devolución al bot | Release `applied`; el siguiente mensaje lo atiende el bot (1 modelo, 1 envío). El mismo `wamid` reenviado 2 veces: ignorado |
| Falla del proveedor de IA (500) | `agent_error` en el lead, un único mensaje de inconveniente, sin reintentos en cascada |
| Uso de IA | A: 2/300, B: 3/300 (una unidad por conversación autorizada; la que falló con 500 también consumió su unidad, porque se autoriza antes de llamar al modelo) |
| Datos personales en logs | 0 apariciones de teléfonos, textos de mensajes, token de Meta o clave de OpenAI en los logs de bot, TLS, API y worker |
| Recursos en reposo | bot 64 MB, base del bot 42 MB, TLS 11 MB |

### Hallazgo corregido: el TLS interno bloqueaba la autorización de IA

Con `AI_USAGE_METERING_ENABLED=true` el bot pide permiso a
`POST /api/internal/appointments/ai-usage/authorize/` antes de cada llamada al modelo.
El `Caddyfile` solo dejaba pasar `/api/v1/integrations/agent/*` desde el bot, así que esa
ruta recibía **404 de Caddy** sin llegar a Mi Rubro: el bot registraba
`invalid_authorization_response`, no llamaba al modelo y respondía el mensaje de
inconveniente a cada persona. La validación de PROD-13B no lo detectó porque corrió con
la medición apagada. Corrección: el sitio `mirubro-api.mirubro.internal` permite además
esa ruta exacta (sigue limitado a la subred del bot y a la firma HMAC; desde Mi Rubro hacia
el sitio del bot sigue en 404). Probado: después de la corrección, todo el circuito anterior.

## Real, simulado y pendiente

| | |
|---|---|
| **Real (servicios locales)** | Imágenes del bot (runtime y migrate) en modo production; Mi Rubro API y worker de la imagen 8a8deda; PostgreSQL de ambos; Redis; Caddy del TLS interno; firmas HMAC en ambos sentidos; sync, autorización y consumo de IA, credenciales y configuración por canal; toma, devolución y mensajes humanos; deduplicación; logs |
| **Simulado** | Webhook entrante de Meta (POST firmado con el app secret ficticio); Graph API de envío (200 + wamid, sin estados sent/delivered/read); modelo de OpenAI (respuesta determinista por palabras clave, mismo criterio que `scripts/qa-fake-externals.js` del bot); el certificado de esos dos destinos (CA de ensayo) |
| **Pendiente con proveedores reales** | Entrega real de Meta (incluida la normalización `549…`→`54…`), estados de mensaje, ventana de 24 h y reintentos de Meta, verificación del webhook público (`hub.verify_token`) por nginx, egress real por SNI hacia Meta y OpenAI, latencia y respuestas reales del modelo, tokens permanentes de WhatsApp |
| **Pendiente de este lado** | Decidir si se adopta un commit del bot posterior a `1490329`; PROD-13B (§6) todavía indica construir las imágenes del bot en el host, lo que choca con la falta de memoria del EC2 (construir afuera, como Mi Rubro); `build.sh` del bot no fija la plataforma; Caddy avisa que no puede escribir su `tmpfs` `/data` con uid 1000 (sin efecto en las rutas probadas); ensayo de migración sobre una copia restaurada de producción |
