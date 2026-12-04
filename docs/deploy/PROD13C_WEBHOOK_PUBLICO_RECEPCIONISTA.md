# PROD-13C — Webhook público de WhatsApp: nginx del host, HTTPS y protección HTTP

Rama `feat/recepcionista` (Mi Rubro y bot). Continúa PROD-13B
([PROD13B_INTEGRACION_RECEPCIONISTA.md](PROD13B_INTEGRACION_RECEPCIONISTA.md)).
**No se tocó producción**: ni DNS, ni certificados reales, ni el nginx del
servidor, ni `.env` reales. Sin llamadas reales a Meta ni OpenAI.
`BOT_ENABLED=false`.

**Veredicto: GO para PROD-13D**, con los riesgos de §7.

## 1. Qué se revisó

| Pieza | Estado | Decisión |
|---|---|---|
| Proxy público | nginx **1.28** del host (fuera del repo y de compose), TLS de `www.mirubro.com` → `127.0.0.1:8000/3000` | **Se reutiliza**: un archivo de configuración más, sin tocar los server existentes ni el `default_server` |
| Certificados públicos | No hay rastro en el repo (ni certbot ni rutas). El host los gestiona por fuera | El vhost usa la ruta estándar de Let's Encrypt; §5 explica cómo detectar y reutilizar el mecanismo real antes de instalar |
| TLS interno (13B) | Caddy `recepcionista-tls`, sin puertos publicados | **Se reutiliza** como segundo filtro: un sitio más en `:8480`, publicado **solo en 127.0.0.1** |
| Parser del bot | body-parser JSON 100 KiB por defecto; Meta envía hasta **3 MB** por webhook (lotes) | Bot `990b338`: JSON a 3 MiB (§4). Sin él, un lote grande recibía 413 en cada reintento y Meta lo descarta a los 7 días |

No se agregó ningún proxy público, ni contenedor nuevo, ni base, ni red.

## 2. Arquitectura

```
Meta ──HTTPS──► nginx del host :443  server_name recepcionista.mirubro.com
                 │  TLS público · solo GET/POST exactos a /webhooks/whatsapp
                 │  tamaño, tiempos, conexiones, rate limit, métodos, codificación
                 │  cuerpo completo en nginx antes de abrir el upstream
                 ▼
               127.0.0.1:8480   (publicado solo en loopback, host_ip fijo)
                 ▼
               Caddy recepcionista-tls  http://:8480   (2.º filtro: mismo
                 │                                       método/ruta/tamaño)
                 ▼  red interna recepcionista-link
               bot :3000  → firma X-Hub-Signature-256 sobre el cuerpo exacto
```

- **Subdominio sugerido: `recepcionista.mirubro.com`** → callback de Meta
  `https://recepcionista.mirubro.com/webhooks/whatsapp`. Nombre propio (no una
  ruta bajo `www`) para que el vhost, sus límites y sus logs estén aislados de
  Mi Rubro. Alternativa neutra si no se quiere revelar el producto:
  `wa.mirubro.com` (cambiar `server_name` y las rutas del certificado).
- El tramo nginx → Caddy es HTTP plano en loopback: no sale del host.
- Mi Rubro ↔ bot sigue igual que en 13B (HTTPS con CA interna + HMAC en `:8443`),
  sin pasar por el nginx público.
- El bot sigue **sin** `trust proxy`. nginx reemplaza `X-Forwarded-For`/`X-Real-IP`
  por la IP real, fija `X-Forwarded-Proto: https` y vacía `X-Forwarded-Host`,
  `X-Forwarded-Port` y `Forwarded`. Caddy tampoco confía en ningún proxy.
- Públicos: **solo** `GET` y `POST` a `/webhooks/whatsapp`. Health, integración
  con Mi Rubro (`/integrations/*`), `/dev/*`, la API de Mi Rubro y cualquier otra
  ruta → 404 en nginx y, además, en Caddy.

## 3. Archivos

| Archivo | Cambio |
|---|---|
| `infra/recepcionista/nginx/recepcionista-webhook.conf` | **Nuevo.** Zonas, maps, upstream y los dos `server` (`:80` solo ACME, `:443` webhook) para el nginx del host |
| `infra/recepcionista/Caddyfile` | Sitio `http://:8480` (webhook) y timeouts del listener |
| `infra/recepcionista/docker-compose.yml` | `recepcionista-tls`: `ports` 127.0.0.1:`${RECEPCIONISTA_WEBHOOK_PORT:-8480}`→8480 |
| `infra/recepcionista/deploy.sh` | Paso 5 verifica que nada del proyecto se publique fuera de 127.0.0.1; `status` lista lo publicado |
| `infra/recepcionista/compose.env.example` | `RECEPCIONISTA_WEBHOOK_PORT=8480` |
| Bot `src/common/http/body-parsing.ts`, `src/main.ts`, spec | JSON 3 MiB vía `app.useBodyParser` (conserva `rawBody`); urlencoded sigue en 100 KiB |

Imagen validada: **`agenterecep:990b33839a6a`** / `agenterecep-migrate:990b33839a6a`
(commit `990b338`, Node 24.23). Reemplaza a `149032925025` para producción.

## 4. Límites elegidos y por qué

| Límite | Valor | Justificación |
|---|---|---|
| Tamaño del cuerpo | `client_max_body_size 3m` = Caddy `3MiB` = parser JSON del bot 3 MiB | Meta: webhooks de hasta 3 MB. Los tres niveles iguales: lo que nginx deja pasar, el bot lo parsea; nada más grande llega al proceso |
| Buffer del cuerpo | `client_body_buffer_size 256k` | Los payloads reales (1–10 KB) quedan en memoria; los lotes grandes van a archivo temporal |
| Cuerpo completo antes del upstream | `proxy_request_buffering on` | Un cliente lento nunca ocupa al bot (riesgo residual de 13A.2: body-parser drenaba cuerpos lentos). El cuerpo no se modifica (validado por sha256) |
| Tiempos del cliente | `client_header_timeout`, `client_body_timeout` y `send_timeout` en 10 s, todos entre lecturas o escrituras sucesivas | Meta envía requests completos desde sus datacenters; 10 s sin un byte es un cliente lento o abusivo. Ver §7.1 sobre el temporizador de cabeceras |
| Keep-alive | `keepalive_timeout 30s`, `keepalive_requests 1000` | Meta reutiliza conexiones; no se penaliza la entrega en ráfaga |
| Conexiones | 32 por IP, 256 en total (`limit_conn`, → 429) | Una sola réplica del bot con 5 conexiones Prisma; el total protege al bot y a Mi Rubro. 32 simultáneas desde una IP de Meta es holgado para el piloto |
| Rate limit POST | 10 r/s por IP, `burst=100 nodelay` (→ 429) | Mi Rubro limita al agente a 600/min (10/s) por instancia: más que eso termina en 429 de Mi Rubro y 500 del bot de todos modos. La ráfaga de 100 absorbe la puesta al día de Meta tras una caída. Un 429 no pierde nada: Meta reintenta hasta 7 días y el bot deduplica por `wamid` |
| Rate limit GET | 1 r/s por IP, `burst=10` | El GET solo se usa al configurar el callback. Limita el ruido y la fuerza bruta del `verify_token`, aunque es largo y aleatorio. Zona separada: no consume cupo de los POST |
| Upstream | `proxy_connect_timeout 3s` (loopback), `proxy_send_timeout 10s`, `proxy_read_timeout 30s` | Caddy corta antes, a los 25 s (`response_header_timeout`). Bot colgado o caído → **503** JSON uniforme, y Meta reintenta. Sin `proxy_next_upstream`: el POST no es idempotente |
| Métodos | Solo GET y POST, el resto → 405 | HEAD y OPTIONS incluidos; el CORS del bot no queda expuesto |
| Codificación | Solo `identity` (→ 415); `Content-Type: application/json` con charset utf-8 opcional (→ 415) | Meta envía JSON plano. Cierra la superficie de gzip/inflate de body-parser (CVE de 13A.2) en el borde |
| Cabeceras | Default `4×8k` (→ 414) | El GET de verificación ocupa menos de 1 KB |
| TLS | 1.2 y 1.3, HSTS 1 año | — |
| Logs | Formato propio **sin query string** | El GET de verificación lleva `hub.verify_token` |

## 5. Instalación futura (no ejecutada)

Requisitos:
- PROD-13B desplegado con `deploy.sh` y la imagen `990b33839a6a`; el compose de esta rama ya publica `127.0.0.1:8480`.
- Acceso SSH al host.

```bash
# 0. El webhook responde en loopback (sin firma → 401 del bot)
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H 'Content-Type: application/json' \
  -d '{}' http://127.0.0.1:8480/webhooks/whatsapp            # 401
bash infra/recepcionista/deploy.sh status                     # publicado: ...127.0.0.1:8480->8480/tcp
docker version --format '{{.Server.Version}}'                 # ver §7.4

# 1. DNS (fuera de este slice): A recepcionista.mirubro.com → IP pública del host

# 2. Identificar el mecanismo de certificados existente y reutilizarlo
sudo nginx -V 2>&1 | grep -o 'conf-path=[^ ]*'
sudo grep -rn 'ssl_certificate \|include ' /etc/nginx/ | head
sudo ls /etc/letsencrypt/live/ 2>/dev/null
systemctl list-timers 2>/dev/null | grep -i certbot; ls /etc/letsencrypt/renewal-hooks/deploy/ 2>/dev/null

# 3a. Si el host usa certbot con el plugin nginx: certonly no edita archivos
sudo certbot certonly --nginx -d recepcionista.mirubro.com
# 3b. Si usa webroot: instalar primero solo el server :80 y emitir
awk '/^# --- HTTPS :443/{exit} {print}' infra/recepcionista/nginx/recepcionista-webhook.conf \
  | sudo tee /etc/nginx/conf.d/recepcionista-webhook.conf >/dev/null
sudo mkdir -p /var/www/certbot && sudo nginx -t && sudo systemctl reload nginx
sudo certbot certonly --webroot -w /var/www/certbot -d recepcionista.mirubro.com
#   (si el webroot existente es otro, cambiar `root` del bloque :80 antes)

# 4. Configuración completa
sudo install -m 644 infra/recepcionista/nginx/recepcionista-webhook.conf \
  /etc/nginx/conf.d/recepcionista-webhook.conf
sudo nginx -t && sudo systemctl reload nginx
#   Si el kernel no tiene IPv6, `nginx -t` falla en `listen [::]:...`: quitar esas dos líneas

# 5. Verificación externa (desde fuera del servidor)
curl -sS "https://recepcionista.mirubro.com/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=MAL&hub.challenge=1" -o /dev/null -w '%{http_code}\n'  # 403
curl -sS -X POST -H 'Content-Type: application/json' -d '{}' https://recepcionista.mirubro.com/webhooks/whatsapp -o /dev/null -w '%{http_code}\n' # 401
curl -sS https://recepcionista.mirubro.com/health -o /dev/null -w '%{http_code}\n'  # 404
curl -sS https://www.mirubro.com/ -o /dev/null -w '%{http_code}\n'                  # igual que antes

# Renovación: el timer o cron existente de certbot ya cubre el certificado nuevo. El
# reload de nginx tras renovar debe estar en el deploy hook que use el host.

# Reversión: retirar el vhost (el bot queda solo en loopback)
sudo rm /etc/nginx/conf.d/recepcionista-webhook.conf && sudo nginx -t && sudo systemctl reload nginx
```

Configurar el callback en Meta (URL + `WHATSAPP_VERIFY_TOKEN`) y encender el bot
corresponden a los slices siguientes.

## 6. Validaciones

Corrieron en un entorno descartable, de forma secuencial:
- **Borde:** nginx **1.28.3** oficial con este archivo sin cambios, en el namespace de red del host Docker.
- **Mi Rubro simulado:** un server stand-in de `www.mirubro.com` como `default_server`.
- **TLS público:** una CA de prueba de 2 días.
- **Stack 13B:** levantado con `deploy.sh`, credenciales falsas y el bot **sin salida a Internet**; se verificó `internal=true` antes de cualquier prueba.

Todo se limpió al terminar.

| Prueba | Resultado |
|---|---|
| Estática | `nginx -t` OK (1.28.3), `caddy validate` OK, `compose config` publica solo `host_ip: 127.0.0.1`; el check de `deploy.sh` detecta `0.0.0.0`/`[::]` |
| GET de verificación | Token correcto → 200 con el challenge; token incorrecto → 403 |
| POST con firma | Válida sobre bytes no canónicos (espacios, `é`, UTF-8) → 200; firma de la re-serialización → 401; inválida → 401; sin firma → 401 |
| Cuerpo original | Eco detrás del mismo `server`: sha256 y longitud idénticos, aun enviado en trozos |
| Tamaño | Exactamente 3 MiB firmado → 200 (procesado por el bot); 3 MiB + 1 B → 413 en nginx; 4 MiB chunked → 413 |
| Codificación y tipo | gzip/br → 415; `text/plain` y urlencoded → 415; query de 12 KB → 414 |
| Métodos | PUT, DELETE, PATCH, OPTIONS y HEAD → 405 |
| Rutas | `/health`, `/`, `/webhooks/whatsapp/`, subrutas, `../`, `%2e%2e`, `%2F`, `/integrations/mirubro/*` (PUT/POST), `/dev/openai/agent-test`, `/api/v1/*` → 404/400 de nginx, nunca del bot. `:80` sirve solo el challenge ACME; el webhook por `:80` → 404 |
| Cabeceras del cliente | `X-Forwarded-For: 6.6.6.6`, `Proto http`, `Host`, `Port`, `Forwarded`, `X-Real-IP` falsos → el upstream recibe la IP real y `https`; el resto no llega |
| Rate limit | 300 POST por 16 conexiones keep-alive → 102 pasan, 198 → 429; a los 11 s pasan de nuevo. 20 GET seguidos → 11 pasan, 9 → 429, los POST no se afectan y a los 3 s se recupera |
| Conexiones | 40 subidas simultáneas trabadas desde una IP → 8 rechazadas con 429 (límite 32); al liberarlas, se recupera |
| Clientes lentos | Cuerpo trabado → cerrado a los 10,0 s, nunca reenviado. Cabeceras incompletas → cerrado a los **60 s** (§7.1) |
| Upstream caído | Bot detenido → 503 JSON; bot colgado (`docker pause`) → 503 a los 25 s (Caddy 504); Caddy detenido → 503; recuperación inmediata al volver |
| Despliegue stop-first | 990b → 1490 → 990b con sondeo cada 250 ms: ~3 s de 503 por corte (Meta reintenta), nunca 2 bots, puerto siempre en loopback |
| Exposición | Desde una red bridge, `gateway:8480`, `:3000` y `:5432` → ECONNREFUSED; `recepcionista` y `recepcionista-postgres` no resuelven desde la red de Mi Rubro; `PortBindings` solo `127.0.0.1:8480` en `recepcionista-tls` y vacío en bot y PostgreSQL |
| Mi Rubro | `www.mirubro.com` (`/`, `/api/`, `/webhooks/whatsapp`), un Host desconocido e incluso SNI del recepcionista con Host `www` → siempre el server de Mi Rubro. Enlace 13B intacto: bot → API stand-in por TLS interno → 200; otras rutas → 404; Mi Rubro → bot por `:8443` → 403 `takeover_disabled` del bot; webhook y health por `:8443` → 404 |
| TLS | TLS 1.1 → alerta `protocol_version` del servidor; TLS 1.2 y 1.3 aceptados; sin la CA → rechazado; HSTS presente; sin `X-Powered-By` ni `Access-Control-Allow-Origin`; `Server: nginx` sin versión |
| Logs | Access log sin query string; `verify_token` ausente de access y error log en las pruebas |
| Regresiones del bot | 54/54: `http-body-parsing` (16, con control negativo: sin el cambio, el lote de 3 MiB da 413), guards de Meta y Mi Rubro, health, graceful shutdown. tsc, lint y build OK |
| Recursos | En reposo: bot 58 MiB, Caddy 16 MiB, PostgreSQL 58 MiB, nginx de prueba 12 MiB. Imágenes 990b: 559 + 847 MB |

## 7. Riesgos residuales

1. **Cabeceras lentas: 60 s, no 10 s.**
   - El primer temporizador de la conexión lo fija el `default_server` del puerto 443 (Mi Rubro, 60 s por defecto) antes de conocer el Host. `limit_conn` tampoco cuenta conexiones sin request completo.
   - No es una exposición nueva: hoy ocurre igual con `www.mirubro.com`, y el techo es `worker_connections`.
   - Para cerrarlo hay que fijar `client_header_timeout 10s` en el contexto `http` del host. Afecta a todo Mi Rubro (solo a la lectura de cabeceras), así que queda como decisión del operador.
2. **Rate limit por IP.**
   - Meta entrega desde muchas IPs, y un atacante distribuido también puede hacerlo.
   - Cada POST sin firma válida obliga al bot a parsear hasta 3 MiB y calcular un HMAC antes del 401, acotado por 1 CPU / 512 MB del contenedor.
   - No se recomienda una lista de IPs de Meta (cambian sin aviso).
3. **Lotes muy grandes.** El handler espera a Mi Rubro por número antes del 200. Si un lote tarda más de 25 s → 503 y Meta reintenta; la deduplicación por `wamid` lo hace idempotente. Conviene medirlo en el piloto.
4. **Publicación en 127.0.0.1.** Versiones viejas de Docker permitían alcanzar puertos publicados en loopback desde equipos de la misma red L2. En AWS la VPC no enruta ese tráfico, pero conviene confirmar `docker version` ≥ 28 en el host.
5. **`recepcionista-tls:8480` desde la red de Mi Rubro.** Es alcanzable desde `infra_default`, pero solo expone el webhook, que ya es público y está firmado.
6. **Error log en `warn`.** Incluye la línea del request (con `hub.verify_token`) cuando un GET choca con el rate limit o falla el upstream. Se recomienda log con permisos 640 y rotación; el token solo sirve para el handshake de Meta.
7. **Producción sin verificar.** No hay acceso al servidor, así que el mecanismo real de certificados y renovación, el `include` del nginx y el soporte IPv6 se resuelven con los pasos de §5.
8. **Cortes durante el despliegue.** Cada despliegue stop-first deja unos 3 s de 503 (Meta reintenta).
9. **Build de imágenes.** En la primera corrida, `build.sh` dejó etiquetada solo la imagen de migrate. Al reconstruir quedó bien y la causa no se reprodujo. El preflight de `deploy.sh` rechaza un tag sin imagen.
10. Siguen pendientes de sus slices: gestión definitiva de secretos, backups, monitoreo y alertas (por ejemplo, de 429/503 sostenidos), y el alta del callback en Meta.
