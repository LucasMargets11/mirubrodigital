# PROD-10E4A.1 — TLS interno del entorno aislado (E4B-1)

Fecha: 2026-11-30.
- Mi Rubro: rama `feat/recepcionista` (base `ef0c2d2`), entorno `mirubro-e3a`.
- Bot: worktree en `de7e932`, sin cambios de código (`git status` limpio).

Toda la infraestructura nueva es local y está **fuera del repositorio**, en `D:\Usuario\Desktop\mirubro-local-e3a\bot-e4a\caddy\`.

No hay cambios de código funcional, validación TLS deshabilitada, túneles, webhooks, cambios en Meta ni producción.

## 1. Cambios

| Qué | Detalle |
|---|---|
| Terminador TLS | Contenedor `e4a-caddy` (`caddy:2-alpine`) **solo** en la red interna `e4a-internal` (sin salida a Internet), **sin puertos publicados**. Alias de red `mirubro-api.e4a.internal` |
| Caddyfile | `local_certs` (CA local propia), `tls internal`, `skip_install_trust`, `admin off`, sin redirecciones. `reverse_proxy api:8000` con `Host: api` (permitido por `ALLOWED_HOSTS`). Sin ACME ni llamadas externas |
| CA local | Raíz e intermedia ECC de Caddy en el volumen `e4a-caddy-data`. El certificado de servidor tiene SAN `mirubro-api.e4a.internal`. TLS 1.3 |
| Confianza del bot | `NODE_EXTRA_CA_CERTS=/caddy-data/caddy/pki/authorities/local/root.crt`, con el volumen montado **solo lectura** en el contenedor del bot. `NODE_TLS_REJECT_UNAUTHORIZED` **no** está definido: la validación sigue siendo estricta |
| `.env` del worktree (copia local, ignorada por git) | Única modificación: `MIRUBRO_BASE_URL=https://mirubro-api.e4a.internal`. Se mantiene `NODE_ENV=production` |

El transporte del bot usa el módulo `https` de Node, sin `rejectUnauthorized` ni agentes propios, así que la CA extra aplica sin tocar código.

## 2. Validaciones automáticas

| Validación | Resultado |
|---|---|
| **Arranque en production** | `node dist/main` con `NODE_ENV=production` y la CA local: **«Nest application successfully started»**. Al iniciar: outbox con 0 pendientes y recuperación con 0. Antes (E4B-1) el arranque era rechazado |
| **Certificado válido** | Cliente `https` de Node con la CA: 200, `authorized=true`, SAN coincidente, emisor «Caddy Local Authority - ECC Intermediate», TLSv1.3 |
| **Rechazo de certificados no confiables** | Sin la CA: `UNABLE_TO_GET_ISSUER_CERT_LOCALLY`. Con **otra** CA (generada al momento): `UNABLE_TO_GET_ISSUER_CERT_LOCALLY`. Host no previsto (`e4a-caddy`): `EPROTO`, porque Caddy no tiene certificado para ese nombre |
| **Bot sin la CA** (production) | Las 4 llamadas HMAC fallan cerradas (`reason=network`, causa `UNABLE_TO_GET_ISSUER_CERT_LOCALLY`). Ninguna credencial ni configuración entregada |
| **Credencial HMAC del comercio 7** (bot en production, vía Caddy) | `ok`, `business_id=7`, número coincidente, WABA presente, **token igual al de la vinculación** (sha256) y redactado al inspeccionar |
| **Configuración del comercio 7** | `paused` (v6): la atención automática **sigue pausada** |
| **Aislamiento multicomercio** | Mismo número con el comercio 6: `business_mismatch` (409). Número desconocido: `forbidden` (403) |
| **Tráfico por Caddy** | Las 8 llamadas `/api/v1/integrations/agent/…` de esta validación llegaron a la API desde la IP de Caddy |
| **Sin llamadas a Meta ni OpenAI** | Red `e4a-internal` con `internal=true` (miembros: `bot-e4a-postgres`, `mirubro-e3a-api`, `e4a-caddy`). Un intento hacia `api.openai.com` falla (`internet_egress=bloqueada`). Sin mensajes entrantes y con la configuración pausada |
| **Exposición** | Caddy sin puertos publicados. API y web solo en `127.0.0.1`, como antes |
| **Secretos en logs** | 0 apariciones de token, App Secret, secretos HMAC y de takeover, clave de conversación, clave de OpenAI, verify token y URL de la base en los logs del bot (arranque y validaciones), de Caddy y de la API |

## 3. Decisión

**E4B-1 resuelto.** El bot arranca y opera en `production` con HTTPS interno y validación TLS estricta.

**PROD-10E4B: GO condicionado** a resolver dentro de su propio alcance, con autorización:

| # | Pendiente |
|---|---|
| E4B-2 | Túnel HTTPS **al bot** y callback de Meta apuntando ahí |
| E4B-3 | Salida a Internet del bot, solo para Meta y OpenAI: sacarlo de la red interna o agregarle una segunda red |
| E4B-4 | `BOT_ENABLED` no es un interruptor: la atención se controla solo con `automatic_attention_enabled` en Mi Rubro |
| E4B-5 | Método de pago de la WABA (141006), para la mensajería iniciada por el negocio |

## 4. Operación del entorno (referencia)

- **Caddy:**
  ```
  docker run -d --name e4a-caddy --network e4a-internal --network-alias mirubro-api.e4a.internal -v <Caddyfile>:/etc/caddy/Caddyfile:ro -v e4a-caddy-data:/data -v e4a-caddy-config:/config caddy:2-alpine
  ```
- **Bot** (corregido en 10E4A.2: solo el `root.crt` público, nunca el volumen de Caddy con sus claves privadas):
  ```
  docker run --network e4a-internal --env-file <worktree>/.env -e NODE_EXTRA_CA_CERTS=/etc/mirubro-ca/root.crt -v <mirubro-local-e3a>/bot-e4a/caddy/root.crt:/etc/mirubro-ca/root.crt:ro -v bot-e4a-build:/work:ro -w /work node:20 node dist/main
  ```

## 5. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista` (Mi Rubro). El bot sigue en `de7e932`.
