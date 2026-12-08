# PROD-13B — Integración productiva del recepcionista con la infraestructura de Mi Rubro

Rama `feat/recepcionista` (Mi Rubro y bot). Imagen validada del bot:
`agenterecep:149032925025` (PROD-13A.2, Node 24). **Sin despliegue real**: todo
se validó en un entorno local descartable con credenciales ficticias, ya
eliminado. Sin cambios en producción, comercio 7, bases existentes ni `.env`
reales. Ninguna llamada a OpenAI ni Meta del bot (ver §8, incidente de
validación).

## 1. Infraestructura existente (revisada)

| Pieza | Estado en producción (según repo y runbook 2026-11-13) | Uso en 13B |
|---|---|---|
| Host | Uno solo, `18.230.251.156` (AWS sa-east-1), Docker + compose | **Reutilizado**: mismo host y motor |
| Reverse proxy público | nginx 1.28 del **host** (fuera de compose y del repo), TLS de `www.mirubro.com` → `127.0.0.1:8000/3000` | **No se toca** en 13B. El webhook público de Meta entra por aquí en 13C |
| Compose de Mi Rubro | `infra/docker-compose.yml`: postgres:16-alpine, redis:7-alpine, api (gunicorn), web, celery-worker, celery-beat. Imágenes construidas en el servidor (`build:`). Red única `infra_default` | **Reutilizado**: red `infra_default` (solo el TLS interno se une) y la API como destino del bot. **Sin modificaciones** al archivo |
| PostgreSQL de Mi Rubro | Contenedor `mirubro-postgres`, volumen `postgres_data`, sin puertos. La app se conecta con `POSTGRES_USER`, el mismo que la imagen oficial crea como **superusuario** (o RDS si `POSTGRES_HOST` apunta afuera: no verificable desde aquí) | **No reutilizado** (§3) |
| Redis / Celery | Broker y caché de Mi Rubro | El bot no usa Redis ni colas: nada que reutilizar |
| Despliegue | Manual por SSH: `git checkout <tag>`, `compose build`, `run --rm api migrate`, `up`. Sin CI/CD | compose + script. **Las imágenes del bot se construyen fuera del EC2** (§6): el host (t3.small, 2 GB) se quedó sin memoria en builds anteriores |
| Recursos | Tipo de instancia y RAM libre del host **desconocidos** (sin acceso) | Verificar antes del corte (§6) |

## 2. Arquitectura elegida

```
                  Internet ── nginx del host (TLS público) ── 127.0.0.1:8000/3000 ── Mi Rubro
                                                          (13C: + ruta del webhook, solo GET/POST /webhooks/whatsapp)

 red infra_default (Mi Rubro, existente)            proyecto compose "mirubro-recepcionista"
 ┌───────────────────────────────────┐   ┌─────────────────────────────────────────────────────┐
 │ api:8000   celery-worker   ...    │   │ recepcionista-tls (Caddy 2.11.9, sin root, :8443)   │
 │   │  https://recepcionista.        │◄──┼── alias recepcionista.mirubro.internal (en infra_default)
 │   │  mirubro.internal:8443  ──────►│   │   alias mirubro-api.mirubro.internal (en link) ──► api:8000
 │ mirubro-postgres   redis          │   │              │ recepcionista-link (internal, 172.31.213.0/28)
 └───────────────────────────────────┘   │ recepcionista (bot, única instancia) ── egress ─► Meta / OpenAI
                                          │              │ recepcionista-db (internal)
                                          │ recepcionista-postgres (instancia propia) ◄─ migrate (one-shot)
                                          └─────────────────────────────────────────────────────┘
```

- **Proyecto compose separado** en `infra/recepcionista/`, en el repo de Mi Rubro
  junto a su compose: ciclo de vida propio (stop-first, réplica única) sin
  tocar el de Mi Rubro. Mi Rubro arranca igual exista o no este proyecto.
- **Ningún puerto publicado** (bot, PostgreSQL, TLS interno).
- **El bot no está en la red de Mi Rubro**: no ve `mirubro-postgres`, `redis`
  ni `api:8000` directo. Solo el TLS interno une ambas redes.
- **HTTPS + HMAC en ambos sentidos** sin desactivar validación TLS:
  - bot → Mi Rubro: `https://mirubro-api.mirubro.internal:8443` → solo
    `/api/v1/integrations/agent/*`, solo desde la subred del bot → `api:8000`.
  - Mi Rubro → bot: `https://recepcionista.mirubro.internal:8443` → solo
    `/integrations/mirubro/conversations/*`, nunca desde la subred del bot →
    `recepcionista:3000`.
  - Todo lo demás: 404. Límite de cuerpo 1 MB / 256 KB.
- **CA interna propia** (`gen-internal-tls.sh`): ECDSA P-256 con
  `nameConstraints` críticos `DNS:mirubro.internal` (no puede firmar dominios
  públicos). El bot confía con `NODE_EXTRA_CA_CERTS` (solo `ca.crt`). Mi
  Rubro con `REQUESTS_CA_BUNDLE` = certifi de su imagen + `ca.crt`
  (override opcional, solo al encender takeover).
- **`trust proxy` del bot: sin habilitar** (PROD-13A.2). Caddy fija
  `X-Forwarded-Proto: https` y no reenvía los `X-Forwarded-*` del cliente; el
  guard de Mi Rubro → bot lo usa para su chequeo de TLS.

### Por qué un terminador TLS interno (y no el nginx del host)

Es el único componente nuevo de red y es el mismo patrón validado en
PROD-10E4A.1. Los dos extremos exigen https fuera de desarrollo
(`MIRUBRO_BASE_URL` en el bot, `AGENT_TAKEOVER_BASE_URL` en Mi Rubro, system
check `leads.E004`). Sus alternativas:

- **nginx del host:** está fuera del repo y de compose. Los nombres privados
  no pueden tener certificado público (y los certificados públicos son
  13C). Además, publicar `/integrations/mirubro/*` en el borde público
  expondría endpoints internos.
- **TLS dentro de cada app:** cambiaría código de los dos sistemas.

Usar un camino interno también permite que 13C **cierre en el borde
público** `/api/v1/integrations/agent/*`, hoy alcanzable por
`www.mirubro.com` (con HMAC), sin cortar al bot.

## 3. PostgreSQL: instancia dedicada (decisión)

| Criterio | Base + usuario en la instancia de Mi Rubro | **Instancia dedicada (elegida)** |
|---|---|---|
| Acceso cruzado | **No garantizable**: la app de Mi Rubro se conecta como superusuario de esa instancia (§1) y leería las conversaciones del bot. Corregirlo exige cambiar roles de la base productiva (fuera de alcance) | Ninguno: otra instancia, otra red (`internal`), otras credenciales |
| Mínimo privilegio | Posible para el rol del bot, no para el de Mi Rubro | Rol `recepcionista`: LOGIN, sin superusuario/CREATEDB/CREATEROLE/BYPASSRLS, límite 20 conexiones, dueño solo de su base; `PUBLIC` sin CONNECT a ninguna base |
| Migraciones | Independientes (otra base) | Independientes; corren con el rol sin privilegios |
| Backups / restore | `pg_dump` por base; restore y upgrades de versión acoplados | `pg_dump`/volumen propios; upgrade de PostgreSQL independiente |
| Mantenimiento / fallos | Un reinicio o upgrade de la base de Mi Rubro corta al bot y viceversa | Aislados |
| Costo | ~0 | ~20 MB RAM en reposo (medido), ≤ 256 MB límite; misma familia de imagen (`postgres:16-alpine`, fijada a 16.15 por digest) |

Con un costo de ~20–100 MB de RAM, la instancia dedicada es la única opción
que cumple «sin acceso cruzado» sin modificar la base productiva.

## 4. Archivos

Mi Rubro (`mirubrodigital-release`):

| Archivo | Qué |
|---|---|
| `infra/recepcionista/docker-compose.yml` | 4 servicios, redes, volumen, límites, hardening |
| `infra/recepcionista/Caddyfile` | TLS interno, rutas y orígenes permitidos |
| `infra/recepcionista/deploy.sh` | `deploy <sha12>` stop-first, `status`, `mirubro-ca-bundle` |
| `infra/recepcionista/gen-internal-tls.sh` | CA interna con nameConstraints y 2 certificados |
| `infra/recepcionista/postgres-init/10-recepcionista-app.sh` | Rol/base de la app con mínimo privilegio (solo volumen vacío) |
| `infra/recepcionista/mirubro-ca.override.yml` | Override de Mi Rubro: CA interna para api/celery-worker |
| `infra/recepcionista/*.env.example` | `recepcionista.env`, `recepcionista-postgres.env`, `compose.env` sin credenciales |
| `infra/recepcionista/.gitignore` | `tls/`, `*.env` reales, lock y registro de despliegues |
| `docs/deploy/PROD13B_INTEGRACION_RECEPCIONISTA.md` | Este documento |

Bot (`agenterecep-lead-handoff`): `docs/PROD13B_INTEGRACION_PRODUCTIVA.md`
(contrato del bot con este despliegue). **Ningún archivo de Mi Rubro ni del
bot fue modificado**: solo archivos nuevos.

## 5. Servicios y límites

| Servicio | Imagen | Restart | Límites | Endurecimiento |
|---|---|---|---|---|
| `recepcionista` | `agenterecep:<sha12>` (`pull_policy: never`) | unless-stopped | 1 CPU, 512 MB, 256 pids | read-only, tmpfs /tmp, uid 1000, `cap_drop ALL`, no-new-privileges, healthcheck de la imagen, SIGTERM + `stop_grace_period 40s` (drenaje ≤ 30 s), `container_name` fijo |
| `recepcionista-migrate` | `agenterecep-migrate:<sha12>` | no | 1 CPU, 512 MB | read-only, uid 1000, `cap_drop ALL` |
| `recepcionista-postgres` | `postgres:16.15-alpine@sha256:7218…` | unless-stopped | 0.5 CPU, 256 MB | sin puertos, red `internal`, scram-sha-256, `shared_buffers=64MB`, `max_connections=30` |
| `recepcionista-tls` | `caddy:2.11.9-alpine@sha256:003a…` | unless-stopped | 0.25 CPU, 64 MB | sin root (uid dueño de las claves), read-only, `cap_drop ALL`, admin off, sin ACME |

Logs: json-file 10 MB × 5 por contenedor. `BOT_ENABLED` lo fija el compose
(`RECEPCIONISTA_BOT_ENABLED`, default **false**).

### Recursos estimados

| | En reposo (medido) | Reservar |
|---|---|---|
| RAM | bot 58 MB, PostgreSQL 20 MB, TLS 14 MB ≈ **92 MB** | ~300 MB en uso normal; límites suman 832 MB (+512 MB del migrate, que solo corre con el bot detenido) |
| CPU | ~0 % | Picos del bot al procesar lotes; límites 1.75 vCPU |
| Disco | Imágenes: runtime 559 MB + migrate 847 MB + caddy 92 MB + postgres 419 MB (si no coincide con la de Mi Rubro) ≈ **1.9 GB**; datos 47 MB iniciales; logs ≤ 200 MB | ~3.5 GB con la versión anterior guardada para volver atrás, más el crecimiento de conversaciones |

## 6. Comandos de despliegue (servidor, desde la raíz del checkout de Mi Rubro)

**Imágenes: se construyen FUERA del EC2, nunca en el servidor.** El EC2 (t3.small,
2 GB) quedó sin memoria en cada build hecho en el host; el build del bot suma
~700 MB a lo que ya ocupa Mi Rubro (medido 2026-12-07). Ver también
`docs/deploy/BUILD_IMAGENES_FUERA_DEL_HOST.md`.

1. En la máquina de build (cualquier arquitectura), checkout del bot con el
   commit elegido: `bash ops/prod-image/build.sh <sha>`. El script fija
   `linux/amd64` (la del EC2), toma el contexto de `git archive` del commit,
   etiqueta `agenterecep[-migrate]:<sha12>` con el label de revisión, se niega a
   sobrescribir una etiqueta existente y comprueba la plataforma resultante.
   Registrar los dos IDs (`docker image inspect -f '{{.Id}}'`).
2. Exportar las dos imágenes juntas (`docker save`), copiar el archivo al host y
   verificar su hash; en el host, `docker load` y comprobar que los IDs y el label
   `org.opencontainers.image.revision` coinciden con lo registrado. Nada se
   descarga ni compila en el host (`pull_policy: never`).
3. Las imágenes anteriores no se borran: son la vuelta atrás (`.deployed`).

Commit candidato a la fecha: `562c038` (2026-12-08, ensayo local en
`docs/deploy/ENSAYO_RECEPCIONISTA_562c038.md`). `1490329` y sus imágenes quedan
como referencia. Ningún tag de este documento está aprobado para producción.

**Antes del primer despliegue** (una vez):

```bash
free -m; df -h /var/lib/docker              # ≥ 1 GB RAM libre y ≥ 5 GB disco
docker network ls | grep infra_default      # red de Mi Rubro (ajustar MIRUBRO_NETWORK si difiere)
# Imágenes del bot: cargadas con docker load (pasos 1–3 de arriba), nunca construidas aquí
docker image inspect -f '{{.Id}} {{.Os}}/{{.Architecture}} {{index .Config.Labels "org.opencontainers.image.revision"}}' \
  agenterecep:<sha12> agenterecep-migrate:<sha12>
cd infra/recepcionista
bash gen-internal-tls.sh                    # tls/; luego mover tls/ca.key fuera del servidor
cp compose.env.example compose.env                      # TLS_UID/GID los imprime el paso anterior
cp recepcionista-postgres.env.example recepcionista-postgres.env
cp recepcionista.env.example recepcionista.env          # secretos reales (gestión definitiva: slice posterior)
chmod 600 *.env
# Mi Rubro: instancia y credencial del agente (secreto por stdin, nunca en la línea de comandos)
docker compose -f ../docker-compose.yml exec -T api python manage.py provision_agent \
  --external-id <MIRUBRO_AGENT_INSTANCE_ID> --key-id <MIRUBRO_AGENT_KEY_ID> --secret-stdin
```

**Despliegue / actualización** (stop-first, el bot queda ~15–20 s sin atender;
Meta reintenta los webhooks):

```bash
bash infra/recepcionista/deploy.sh deploy <sha12>        # verifica commit y linux/amd64 de ambas imágenes
bash infra/recepcionista/deploy.sh status
```

**Al encender takeover en Mi Rubro** (no en 13B):

```bash
bash infra/recepcionista/deploy.sh mirubro-ca-bundle infra-api:latest
test -f infra/recepcionista/tls/mirubro-ca-bundle.pem      # archivo, no directorio
# services/api/.env: AGENT_TAKEOVER_BASE_URL=https://recepcionista.mirubro.internal:8443 (+ KEY_ID/SECRET)
docker compose -f infra/docker-compose.yml -f infra/recepcionista/mirubro-ca.override.yml up -d api celery-worker
# Desde entonces, TODOS los comandos compose de Mi Rubro llevan los dos -f
```

**Reversión:** `deploy.sh deploy <sha12-anterior>` (queda en
`infra/recepcionista/.deployed`). Si fallaron las migraciones, el bot queda
detenido. Prisma marca la migración fallida y bloquea las siguientes: antes de
reintentar, restaurar el backup previo o resolver con `prisma migrate resolve`
(con la imagen migrate). Nunca se borra el volumen.

**Mi Rubro:** no usar `docker compose down` sobre `infra/` mientras el TLS
interno esté conectado (no puede borrar `infra_default`). El runbook de Mi
Rubro ya usa `stop`/`up`.

## 7. Validaciones (entorno descartable, secuenciales)

Entorno: Mi Rubro de la rama (`r13b-mirubro-api` construida desde
`e88bf51`, `DEBUG=False`, PostgreSQL/Redis propios, sin puertos) + este
compose copiado tal cual + credenciales ficticias + `provision_agent` de
prueba. El bot sin salida a Internet (override de validación; ver §8).

| Validación | Resultado |
|---|---|
| Estática: `compose config` (con y sin tag), `caddy validate`, override de Mi Rubro | OK. Sin tag → error explícito. Detectó y se corrigió `pids_limit` duplicado |
| Imágenes inmutables | Bot y migrate por sha12 con `pull_policy: never`; Caddy y PostgreSQL por versión + digest; `deploy.sh` rechaza `latest`, tags inexistentes e imágenes de commits distintos |
| CA interna | `nameConstraints` crítico `DNS:mirubro.internal`, SAN y `serverAuth` correctos; no sobrescribe una CA existente |
| Arranque + migraciones explícitas | `deploy.sh deploy e1d441b3337a`: init de la base, 29/29 migraciones con el rol sin privilegios, bot healthy |
| Mínimo privilegio en la base | `recepcionista`: no superuser/createdb/createrole/bypassrls, límite 20; `PUBLIC` sin CONNECT a `postgres`/`template1`/`recepcionista`; esquema `public` del rol de la app; scram exige contraseña también por socket local |
| bot → Mi Rubro (HTTPS + HMAC) | Transporte real del bot: firma correcta → autenticado (403 `channel_disabled`, sin canal de prueba); firma incorrecta → 401 `invalid_signature`; sin firma → 401; ruta fuera de `/api/v1/integrations/agent/` → 404; TLS 1.3 verificado. Sin la CA → `UNABLE_TO_VERIFY_LEAF_SIGNATURE`; SNI ajeno → `EPROTO`. La API ve a Caddy como origen |
| Mi Rubro → bot (HTTPS + HMAC) | `takeover_client.send_command` real desde celery-worker: firma correcta → el bot la acepta (404 `conversation_not_found`, en modo production); incorrecta → 401 `invalid_signature`; solo raíces públicas → `SSLError`. `/webhooks/whatsapp`, `/dev/openai/agent-test`, `/health` por el TLS interno → 404 |
| Aislamiento de redes y bases | Desde Mi Rubro: `recepcionista:3000`, `recepcionista-postgres:5432` y `mirubro-api.mirubro.internal` no resuelven. Desde el bot: `recepcionista.mirubro.internal` no resuelve; por IP + Host correcto → 404 por origen; `api:8000` no alcanzable |
| Exposición | `PortBindings` vacíos en los 4 servicios (y en el Mi Rubro de prueba); el bot solo en `db`/`link`/`egress`; PostgreSQL solo en `db` (internal) |
| Stop-first | `e1d441b` → `1490329`: muestreo cada 0,3 s = 1 → **0** (≈ 7 s: parada + migraciones) → 1; nunca 2. Eventos: un solo SIGTERM, salida en 1,3 s, sin SIGKILL; creación de la nueva 13 s después |
| Migración fallida | Contraseña errónea solo para migrate → P1000, `deploy` sale 1, **0 bots corriendo**, sin lock residual; el siguiente `deploy` recupera |
| Una sola instancia | `--scale recepcionista=2` rechazado (nombre fijo); segundo proyecto compose rechazado (subred fija); `docker run --name mirubro-recepcionista` rechazado; lock contra despliegues concurrentes |
| Persistencia | Fila marcador tras `docker restart` de base y bot, y tras `compose down` + `deploy`: intacta, 29 migraciones, sin reinicializar |
| Healthchecks | Los 3 servicios healthy, 0 reinicios, 0 errores en el log del bot |
| Regresiones | Sin cambios de código en ninguno de los dos repos. `manage.py check` de Mi Rubro sin problemas en modo producción con la URL `https://…:8443` (system checks de takeover); imagen del bot = la de 13A.2 (1642/1642, smoke 22/22) |
| Recursos | Ver §5. Migrate entra en 128 MB |

## 8. Riesgos residuales

1. **Incidente de validación:** durante la primera prueba, una copia
   desactualizada de `deploy.sh` no aplicó el override sin salida a Internet,
   y una sonda de conectividad hizo **un GET sin credenciales** a
   `api.openai.com/v1/models` (401). El bot no hizo ninguna llamada (logs sin
   actividad saliente, `BOT_ENABLED=false`). Se desconectó de la red, se
   recreó como interna y se verificó `internal=true` antes de las demás
   pruebas.
2. **Egress del bot sin restringir por destino:** `recepcionista-egress` sale a
   cualquier host. La pasarela SNI de 10E4B (solo Meta, OpenAI y Mi Rubro)
   queda para un slice posterior.
3. **Mi Rubro sigue usando un superusuario** en su propia base: no afecta al
   bot (instancia separada), pero queda registrado.
4. **El TLS interno está en `infra_default`:** alcanza por red a
   `mirubro-postgres` y `redis` (sin credenciales). `compose down` de Mi
   Rubro no podrá borrar esa red mientras el TLS esté conectado.
5. **Override de la CA en Mi Rubro:** debe acompañar todos los comandos de
   Mi Rubro una vez encendido el takeover. El bundle congela el certifi de esa
   imagen: hay que regenerarlo cuando se actualice. En Linux, el bundle
   faltante hace fallar el arranque (probado: «bind source path does not
   exist»). Docker Desktop para Windows, en cambio, crea un directorio.
6. **Certificados internos:** 825 días los de servidor y 5 años la CA, sin
   rotación automática. `ca.key` debe vivir fuera del servidor.
7. **Corte en cada despliegue** (~15–20 s): es el costo de stop-first con
   réplica única. Meta reintenta. Los cambios de compose del TLS o de la
   base los recrea `up` y cortan la integración unos segundos.
8. Caddy responde **200 vacío** a un `Host` que no coincide con ningún sitio:
   no reenvía nada, pero no es un 404.
9. **Desconocido sin acceso al host:** RAM libre, si `POSTGRES_HOST` de Mi
   Rubro es el contenedor o RDS, el nombre real de la red compose y el
   `DJANGO_ALLOWED_HOSTS`. Cubierto por la verificación previa de §6.
10. **Fuera de alcance (siguientes slices):** certificado público y ruta de
    nginx del webhook (13C; cerrar ahí `/api/v1/integrations/agent/*` en el
    borde), rate limiting y límites de cuerpo en el borde (13A.2 R1), gestión
    definitiva de secretos, backups verificados de la base del bot, monitoreo
    y alertas.

## 9. Veredicto

**GO para PROD-13C.** La integración está definida y versionada, y se probó
de punta a punta: HTTPS y HMAC en ambos sentidos, aislamiento de redes y
bases, despliegue stop-first con instancia única, migraciones que bloquean el
arranque si fallan, persistencia y cero exposición. Todo con `BOT_ENABLED=false`.
El despliegue real queda condicionado a la verificación previa del host (§6)
y a los slices de §8.10.
