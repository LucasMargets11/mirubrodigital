# PROD-13E — Backups y recuperación ante desastres del recepcionista

Rama `feat/recepcionista` (Mi Rubro y bot). Continúa PROD-13B/13C/13D
([13B](PROD13B_INTEGRACION_RECEPCIONISTA.md),
[13C](PROD13C_WEBHOOK_PUBLICO_RECEPCIONISTA.md),
[13D](PROD13D_GESTION_SECRETOS_RECEPCIONISTA.md)).
**No se tocó producción**: ni backups productivos, ni bases existentes, ni
`.env` reales, ni el comercio 7. Sin almacenamiento contratado ni recursos AWS.
Sin llamadas a Meta ni OpenAI (egress del ensayo sin Internet). Todo con datos
y secretos ficticios generados en el momento.

| Repo | Contenido |
|---|---|
| Mi Rubro | `infra/recepcionista/backup.sh` (nuevo), `backup.env.example`, `restore-quarantine.override.yml`, `deploy.sh` (backup pre-deploy + `stop`), `provision_agent --verify-secrets`, este runbook |
| Bot | `docs/PROD13E_BACKUPS_RESTAURACION_BOT.md` (invariantes de cada proceso del bot sobre una base restaurada). Sin cambios de código; imagen validada `agenterecep:1014d61f604b` |

**Veredicto: GO** para operar backups/restauración en el piloto, con los
riesgos de §11. Antes de producción el operador debe hacer §3 (claves) y §5
(primer juego de secretos) y programar §4.

## 1. Auditoría de lo existente y qué se reutilizó

| Existente | Estado | Decisión |
|---|---|---|
| `pg_dump -Fc` manual en `RELEASE_2026-11-13_TURNOS_PILOT.md` §3 (`docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" …'`) | Único backup de Mi Rubro; sin cifrado, checksum, retención ni restauración probada | **Reutilizado** el mismo mecanismo (pg_dump dentro del contenedor con las credenciales de su propio entorno), ampliado |
| `infra/terraform/core/rds.tf` (`backup_retention_period = 7`) | No es lo que sirve producción (host único + compose) | No aplica |
| `apps.tax_backup` | Respaldo de documentos fiscales del comercio, otro dominio | No aplica |
| `infra/docker-compose.dev-backup.yml` | Compose de desarrollo, no hace backups | No aplica |
| 13B: PostgreSQL propio del bot, superusuario `recepcionista_admin` "para mantenimiento y backups" | Previsto, sin herramienta | **Reutilizado**: el dump del bot corre con ese rol dentro de su contenedor |
| 13D: bóveda offline (`age`/`gpg`) para Fernet, K_conv, HMAC, `ca.key` | Procedimiento, sin herramienta | **Implementado** con OpenSSL (ya requerido por `deploy.sh`/`gen-internal-tls.sh`): §5 |
| `deploy.sh` stop-first, lock, `check-secrets` | Sin backup previo | **Extendido**: backup pre-deploy con el bot detenido, antes de migrar |
| Crypto Fernet de `apps.leads.crypto` y `provision_agent` | Rotación (13D) | **Extendido**: `--verify-secrets` (solo lectura) |
| Defensas del bot ante una base restaurada (outbox `version_regression`, Mi Rubro `stale/duplicate`, `BOT_ENABLED` efectivo 10E4A.2) | Existentes | **Reutilizadas**; lo que no cubren lo propone `reconcile` |

Nuevo y por qué: un único script (`backup.sh`), porque no había ninguna
herramienta; ninguna plataforma de backup adicional (pgBackRest/WAL-G/restic
necesitarían almacenamiento de objetos y operación propia; para dos bases
chicas `pg_dump` + OpenSSL alcanza). Sin dependencias nuevas en el servidor:
bash, coreutils, OpenSSL y Docker (los que ya usan 13B–13D).
Duplicaciones evitadas: no hay un segundo mecanismo de despliegue, ni de
cifrado de secretos, ni un modelo nuevo en Mi Rubro.

## 2. Arquitectura

```
            servidor (host único)                              fuera del servidor
 ┌─────────────────────────────────────────────┐
 │ mirubro-postgres ──┐                        │  pull (rsync por ssh, solo lectura)
 │                    ├─ backup.sh data ──► BACKUP_DIR/<set>/ ───────────► copia externa
 │ recepcionista-pg ──┘   (cert de DATOS)     │   *.dump.cms + manifest     (+ prune propio)
 │                                            │
 │ .env, tls/, backup.env ─ backup.sh secrets ─► SECRETS_OUT_DIR ─ scp ───► bóveda offline
 │                          (cert de SECRETOS) │   (se borra del servidor)   (+ ca.key, claves
 └─────────────────────────────────────────────┘                             privadas, passphrases)
```

**Set de datos** (`BACKUP_DIR/<AAAAMMDDTHHMMSSZ>-<etiqueta>/`, publicado con
un `mv` atómico desde `.partial-*`; un backup interrumpido nunca aparece como
set):

| Archivo | Contenido |
|---|---|
| `mirubro.dump.cms` | `pg_dump -Fc -Z6` de **toda** la base de Mi Rubro (leads, `AgentInstance/Credential/Channel`, `WhatsAppAuthorization` cifradas, `ReceptionistConfig`, consumo IA, `AgentAIExecution`, suscripciones, negocios, usuarios…): una base parcial rompería claves foráneas y la recuperación parcial se hace desde la restauración descartable (§7.2) |
| `recepcionista.dump.cms` | `pg_dump` de la base del bot completa: conversaciones e identidades (`externalConversationId`), mensajes, leads, outbox, entregas humanas, telemetría, `_prisma_migrations` |
| `manifest.txt` | Sin secretos ni datos personales: versiones de servidor y `pg_dump`, inicio/fin de cada dump, SHA-256 y bytes del dump en claro, bytes cifrados, **conteo exacto de filas por tabla**, migraciones (cantidad + SHA-256 de la lista, última, fallidas), marcas de agua (último mensaje, último lead, última sync), imagen del bot y de la API, huella del destinatario |
| `mirubro.migrations`, `recepcionista.migrations` | Lista exacta de migraciones aplicadas (13E.1: la compatibilidad se decide contra esta lista firmada) |
| `SHA256SUMS` | 5 líneas en orden fijo: manifiesto, dos `.cms`, dos listas de migraciones |
| `SHA256SUMS.sig` | Firma ECDSA P-256 del servidor sobre contexto + `set_id` + `SHA256SUMS` (13E.1, §12) |

- **Consistencia**: cada base se vuelca dentro de su contenedor con una
  transacción `REPEATABLE READ READ ONLY` que exporta la instantánea; conteos,
  metadatos y `pg_dump --snapshot` leen **la misma** instantánea (el conteo
  del manifiesto es exacto aunque haya escrituras).
- **Entre bases**: no hay atomicidad posible (instancias separadas, 13B).
  Orden deliberado **Mi Rubro primero, bot después**: si difieren, el bot
  queda adelante (revisiones que Mi Rubro no tiene, que el outbox reenvía o
  `reconcile` re-encola). El caso inverso exige ajustar revisiones (§6).
  El backup pre-deploy se toma con el bot **detenido** (sin escrituras del bot).
- **Compresión**: `pg_dump -Fc -Z6` (el formato custom ya comprime).
- **Cifrado**: CMS `AuthEnvelopedData` AES-256-GCM con RSA-4096 del
  certificado destinatario (`openssl cms -encrypt -stream`). El servidor tiene
  **solo el certificado**: no puede descifrar sus propios backups (quien
  roba el servidor o la copia externa no lee los datos). El texto plano nunca
  toca el disco (pipe pg_dump → tee(sha256) → cifrado).
- **Verificación al restaurar**: OpenSSL entrega el texto descifrado **antes**
  de validar el tag GCM (medido: un byte alterado da exit 4 pero igual
  escribe 5 MB). Por eso `verify`/`restore` hacen una primera pasada a un
  hash (nada a disco) y exigen exit 0 **y** SHA-256 igual al manifiesto antes
  de que un byte llegue a `pg_restore`.
- **Datos ≠ secretos**: otro par de claves, otro destino, otro comando; el
  juego de secretos no puede escribirse dentro de `BACKUP_DIR` (el script lo
  rechaza). Un dump + la clave Fernet = todos los tokens de comercio: nunca
  deben viajar ni guardarse juntos.

## 3. Claves de backup (una vez, en la estación del operador)

```bash
bash infra/recepcionista/backup.sh keygen ./mirubro-backup-keys   # pide 2 passphrases (≥ 20)
# → data-recipient.{key,crt}  secrets-recipient.{key,crt}  (claves privadas cifradas, 600)
```

- Al servidor: **solo** `data-recipient.crt` y `secrets-recipient.crt` en
  `infra/recepcionista/backup-keys/` (en `.gitignore`).
- Bóveda offline (13D §4, gestor de contraseñas del equipo + medio físico):
  las dos `.key`, sus passphrases, `ca.key` de la CA interna y el último
  juego de secretos (§5). La clave de datos y la de secretos se guardan en
  entradas distintas.
- Certificados de 10 años; `check`/`data` avisan 30 días antes de vencer.
- **Firma (13E.1)**, una vez **en el servidor**: `backup.sh signer-init` →
  `backup-keys/signer.key` (EC P-256, 600, sin passphrase: la usa el cron;
  solo firma, no descifra nada) y `signer.pub`. Copiar `signer.pub` (y su
  sha256, que imprime el comando) a la bóveda y a **cada** copia externa: es
  el ancla de confianza (§12.1). Rotación: nueva clave → sets nuevos con la
  nueva pública; conservar la pública vieja en la bóveda mientras existan sets
  firmados con ella.

## 4. Backups de datos

```bash
cp infra/recepcionista/backup.env.example infra/recepcionista/backup.env   # completar rutas
bash infra/recepcionista/backup.sh check
bash infra/recepcionista/backup.sh data manual          # → ruta del set (stdout)
bash infra/recepcionista/backup.sh verify <set>         # integridad sin clave
bash infra/recepcionista/backup.sh list
bash infra/recepcionista/backup.sh prune [--dry-run]
```

**Programado**: desde PROD-13F, `backup.sh scheduled` (data + verify + prune,
cede ante deploy/backup/restauración en curso y deja `.scheduled-status`) con
el timer systemd `mirubro-recepcionista-backup.timer` (00/06/12/18:17 UTC) y la
copia externa diaria con `mirubro-recepcionista-pull.timer` en el equipo
independiente. Instalación, supervisión y alertas:
[PROD13F_MONITOREO_ALERTAS_RECEPCIONISTA.md](PROD13F_MONITOREO_ALERTAS_RECEPCIONISTA.md).

**Pre-deploy (automático)**: `deploy.sh deploy <sha12>` valida `backup.sh
check` antes de detener nada y, ya con el bot detenido, corre `backup.sh data
pre-deploy-<sha12>` + `verify` **antes de migrar**. Si falla, el bot queda
detenido y nada migra (igual que una migración fallida). Solo se omite con
`RECEPCIONISTA_PREDEPLOY_BACKUP=skip` (queda `backup=skipped` en `.deployed`).
**Migraciones de Mi Rubro**: antes de `docker compose run --rm --no-deps api
migrate`, `backup.sh data pre-migrate-<sha>` (mismo set, ambas bases).

**Retención** (`backup.env`): `BACKUP_RETENTION_DAYS=14`, `BACKUP_KEEP_MIN=7`
(los 7 más nuevos nunca se borran, aunque el cron se haya detenido semanas);
`pre-deploy*/pre-migrate*/pre-restore*`: 30 días, mínimo 3. Solo borra
directorios con nombre de set y manifiesto completo dentro de `BACKUP_DIR`
(nunca sigue enlaces) y `.partial-*` de más de un día. Los sets son solo
texto cifrado: borrar = `rm`; no hay temporales en claro que limpiar.

**Copia externa sin servicios pagos** (modelo *pull*: el servidor no tiene
credenciales del destino y no puede borrar copias externas):

```bash
# en la máquina externa (PC de oficina / NAS / segundo host), con rsync y ssh
bash infra/recepcionista/backup.sh pull backup-ro@servidor:/var/backups/mirubro-recepcionista /srv/mirubro-backups \
  --signer-pub /boveda/signer.pub
```

Desde 13E.1 (§12.5): staging reanudable en `.incoming/`, verificación
completa (firma contra la pública **local**, estructura, checksums) y `mv`
atómico; un set local válido nunca se sobrescribe; uno corrupto se repara y
el dañado va a `.quarantine/`; exit 1 si algo quedó sin publicar. En el servidor, la clave ssh de esa máquina restringida
a lectura: `command="rrsync -ro /var/backups/mirubro-recepcionista",restrict
ssh-ed25519 …` en `authorized_keys` de un usuario `backup-ro` con acceso solo
a ese directorio. Retención externa: `prune` con su propio `backup.env`
(p. ej. 90 días, mínimo 14). Si más adelante se quiere almacenamiento de
objetos, `pull` se reemplaza por un `aws s3 sync` desde la máquina externa:
fuera de este slice (sin recursos pagos).

## 5. Backup de secretos

```bash
bash infra/recepcionista/backup.sh secrets
# → SECRETS_OUT_DIR/mirubro-secrets-<ts>.tar.cms (+ .sha256 + .sig)
scp servidor:'<archivo>*' ./ && ssh servidor rm <archivo> <archivo>.sha256 <archivo>.sig   # a la bóveda, YA
```

Contiene `recepcionista.env` (K_conv, HMAC, verify token, OpenAI, app secret
de Meta), `recepcionista-postgres.env`, `compose.env`, `backup.env`, `tls/`
(certificados + claves de servidor; **nunca `ca.key`**, que si aparece aborta
el comando), `backup-keys/*.crt` y el `.env` de Mi Rubro como
`services-api.env` (Fernet `AGENT_SECRET_ENCRYPTION_KEY`, HMAC de takeover,
`DJANGO_SECRET_KEY`, `MP_TOKEN_ENCRYPTION_KEY`, `MFA_ENCRYPTION_KEY`…). Se
repite después de **cada** rotación de 13D §6 (si no, el juego de la bóveda
no descifra los backups de datos posteriores a la rotación).

```bash
bash infra/recepcionista/backup.sh secrets-restore <archivo> --key secrets-recipient.key \
  --signer-pub /boveda/signer.pub <dir-nuevo>
```

Verifica la firma (contexto propio: un set de datos no vale como juego de
secretos) sobre una copia privada, descifra completo (tag GCM) antes de
extraer y solo extrae archivos y directorios bajo `mirubro-secrets-<ts>/`
(enlaces, hardlinks, rutas absolutas o con `..` → no se extrae nada); sin
dueños del tar; nunca sobrescribe; modo 700.

## 6. Restauración segura y reconciliación

Reglas que el script impone (no dependen del operador):

- **Nunca sobre una base con datos.** Por defecto restaura en una instancia
  **descartable nueva** (`mirubro-restore-<ts>`, imagen fijada por digest,
  `--network none`, etiquetada). En producción (`--into-empty-production`)
  solo si la base destino no tiene tablas, el bot no corre y la API/Celery de
  Mi Rubro están detenidas.
- `verify` completo (checksums, tamaño, huella de la clave, descifrado + SHA-256)
  antes de crear nada; `pg_restore --single-transaction --exit-on-error`: un
  error deja la base vacía.
- Después: **conteo de filas idéntico** al manifiesto tabla por tabla,
  migraciones idénticas, y con `--bot-image`/`--mirubro-image`
  **compatibilidad** (toda migración del backup existe en la imagen que va a
  correr: datos nunca más nuevos que el código).
- Dueño de las tablas del bot = rol de la app (`--role`), como en 13B.
- `restore-cleanup` solo borra contenedor **y** volumen con la etiqueta de
  restauración.

**Qué podría duplicarse y cómo se evita** (detalle por proceso en el doc del
bot):

| Riesgo | Defensa |
|---|---|
| Respuestas/inferencias a mensajes que ya se respondieron después del backup | Cuarentena: `BOT_ENABLED=false` → los entrantes pendientes pasan a humano, sin OpenAI; los de más de 1 h se descartan. Nunca se responden luego |
| Cargos de IA duplicados | Sin inferencia en cuarentena; `AI_USAGE_METERING_ENABLED=false`. La telemetría (`AgentAIExecution`) es idempotente por `event_id` |
| Reenvío de mensajes humanos (Meta no deduplica) | `reconcile` pone las entregas pendientes en `dead/time_expired` (`lastError=restore_quarantine`); el equipo verifica en el CRM y reescribe si hace falta |
| Leads: Mi Rubro y bot de momentos distintos | Mi Rubro nunca retrocede (`stale`/`duplicate`). `reconcile`: bot adelante con ACK → re-encola desde la versión de Mi Rubro; Mi Rubro adelante → adelanta `syncRevision` para no generar revisiones ya usadas (evita `version_conflict` y pérdidas silenciosas por `stale`) |
| Bot respondiendo un chat que Mi Rubro tiene tomado | `reconcile` pausa la conversación en el bot (dirección segura); las versiones de takeover se corrigen solas (Mi Rubro usa `max(command, agent_applied)+1`) |
| Takeover / mensajes humanos entrantes durante la reconciliación | Cuarentena del bot (`MIRUBRO_TAKEOVER_ENABLED`/`HUMAN_MESSAGES` = false) **y** Mi Rubro con `AGENT_TAKEOVER_ENABLED=false` |

`restore-quarantine.override.yml` fija por `environment` (pisa al `.env`
restaurado) `BOT_ENABLED`, `MIRUBRO_SYNC_ENABLED`, `MIRUBRO_AI_TELEMETRY_ENABLED`,
`AI_USAGE_METERING_ENABLED`, `MIRUBRO_TAKEOVER_ENABLED`,
`MIRUBRO_HUMAN_MESSAGES_ENABLED` en `false`.

```bash
bash infra/recepcionista/backup.sh reconcile [--container <restore>] [--agent-instance <id>] --plan plan.txt
#   informe por categoría (ids y versiones, sin textos ni teléfonos) + plan de OPERACIONES
#   (datos tabulados, no SQL) atado a destino, restauración y estado de ambas bases
bash infra/recepcionista/backup.sh reconcile-apply plan.txt --confirm <sha256> [--container <restore>]
#   re-deriva el plan del estado actual: si no es idéntico, nada se aplica (§12.3)
```

Los casos `manual` (lead solo en Mi Rubro o de pertenencia no verificable;
conversación tomada en otro comercio; mensaje humano que Mi Rubro cree
encolado y el bot no tiene) quedan para el operador y nunca generan escrituras.
Desde 13E.1 el cruce es por instancia, comercio y canal (§12.2).

## 7. Procedimientos

### 7.1 Ensayo periódico (mensual) — restauración completa descartable

```bash
B=$(ls -d /var/backups/mirubro-recepcionista/*-scheduled | tail -1)   # o en la copia externa
bash infra/recepcionista/backup.sh restore "$B" --key data-recipient.key \
  --bot-image agenterecep:<sha12 desplegado> --mirubro-image <imagen api desplegada>
bash infra/recepcionista/backup.sh verify-credentials mirubro-restore-<ts> \
  --mirubro-image <imagen api> --env-file <services-api.env del juego de secretos>
bash infra/recepcionista/backup.sh reconcile --container mirubro-restore-<ts>
bash infra/recepcionista/backup.sh restore-cleanup mirubro-restore-<ts>
```

Correrlo en la estación del operador o en un host de pruebas (las claves
privadas no van al servidor). `verify-credentials` corre la imagen de Mi
Rubro **dentro del espacio de red de la instancia descartable** (sigue sin
red) con el `.env` recuperado y `provision_agent --verify-secrets` (solo
lectura, cuenta cifrados descifrables por modelo; falla si alguno no).

### 7.2 Recuperación parcial (filas borradas por error, un comercio)

1. Restaurar el set en descartable (7.1, sin `restore-cleanup`).
2. Extraer las filas con `docker exec mirubro-restore-<ts> psql … -c "\copy (SELECT …) TO STDOUT CSV"` (por `business_id` / `external_lead_id`).
3. Ventana: `deploy.sh stop` (bot) y/o `AGENT_TAKEOVER_ENABLED=false` en Mi Rubro.
4. Insertar revisando claves y versiones (nunca `pg_restore` sobre la base viva).
5. `backup.sh reconcile` (producción) y aplicar su plan si hace falta; reactivar.

### 7.3 Base perdida o corrupta en el mismo servidor (una o ambas)

```bash
bash infra/recepcionista/deploy.sh stop                       # bot detenido
docker compose -f infra/docker-compose.yml stop api celery-worker celery-beat   # si se restaura Mi Rubro
# Mi Rubro: AGENT_TAKEOVER_ENABLED=false en services/api/.env
bash infra/recepcionista/backup.sh data pre-restore           # lo que haya, por las dudas
# Volumen NUEVO. El script nunca borra ni sobrescribe: el operador conserva el
# dañado copiándolo aparte ANTES de liberar el nombre (ej. bot):
#   docker compose -p mirubro-recepcionista … stop recepcionista-postgres
#   docker volume create mirubro-recepcionista_postgres_data-danado-<fecha>
#   docker run --rm --network none -v mirubro-recepcionista_postgres_data:/from:ro \
#     -v mirubro-recepcionista_postgres_data-danado-<fecha>:/to postgres:16.15-alpine@sha256:7218… cp -a /from/. /to/
#   (comparar tamaños) docker volume rm mirubro-recepcionista_postgres_data
#   … up -d recepcionista-postgres        → base vacía (init 13B)
# Mi Rubro igual con su volumen (infra_postgres_data) y solo el servicio postgres
bash infra/recepcionista/backup.sh restore <set> --key k --into-empty-production [--only bot|mirubro] \
  --bot-image agenterecep:<sha12> --mirubro-image <imagen api>
bash infra/recepcionista/backup.sh reconcile --plan plan.txt      # revisar
bash infra/recepcionista/backup.sh reconcile-apply plan.txt --confirm <sha256>   # marca → reconciled
RECEPCIONISTA_COMPOSE_OVERRIDES=$PWD/infra/recepcionista/restore-quarantine.override.yml \
  bash infra/recepcionista/deploy.sh deploy <sha12>             # cuarentena (y backup pre-deploy)
# … reactivación por pasos (abajo) y, al terminar:
bash infra/recepcionista/backup.sh restore-release --confirm <restore_id>   # marca → released
```

`deploy.sh` lee la marca de restauración (§12.4): con `restored` (sin
reconciliar) no arranca; con `reconciled` solo arranca con el override de
cuarentena renderizado y comprobado en el contenedor (los 6 interruptores en
`false`); con `released` o sin marca, deploy normal.

Salida de cuarentena, de a un interruptor y verificando logs: Mi Rubro API +
worker arriba → `MIRUBRO_SYNC_ENABLED` (outbox: `stale/duplicate` esperables)
→ telemetría → takeover/mensajes humanos (bot y `AGENT_TAKEOVER_ENABLED` de
Mi Rubro) → `deploy.sh deploy <sha12>` sin el override → recién entonces
`RECEPCIONISTA_BOT_ENABLED=true` si estaba así antes.

### 7.4 Pérdida del servidor

1. Host nuevo con Docker; clonar el repositorio en el tag desplegado; construir
   las imágenes (`ops/prod-image/build.sh <sha>` del bot; Mi Rubro según su runbook).
2. Bóveda: `secrets-restore` del último juego → colocar `.env`, `tls/`,
   `backup.env`, `backup-keys/`, `services/api/.env`; `deploy.sh check-secrets`.
3. Traer el último set de la copia externa; `verify`.
4. Mi Rubro: levantar **solo** `postgres` (volumen nuevo); bot: `docker compose …
   up -d recepcionista-postgres` (volumen nuevo, base vacía).
5. 7.3 desde `restore … --into-empty-production` (ambas bases).
6. `verify-credentials` no aplica sobre producción; en su lugar
   `docker compose run --rm api python manage.py provision_agent --verify-secrets`.
7. Mi Rubro arriba; borde (13C §5: nginx, certificado, DNS a la IP nueva);
   reactivar por pasos (7.3). Meta reentrega los webhooks no entregados
   durante hasta 7 días: con el bot en cuarentena pasan a humano.

## 8. RPO / RTO iniciales para el piloto

| Escenario | RPO | RTO | Base |
|---|---|---|---|
| Error lógico / base dañada, servidor sano | ≤ 6 h (cron) — **0** respecto del último deploy (pre-deploy con el bot detenido) | ≤ 1 h | Restauración medida en minutos (§9) + reconciliación y reactivación por pasos |
| Pérdida del servidor | ≤ 24 h con `pull` diario (≤ 6 h si `pull` corre tras cada backup) | ≤ 8 h hábiles | Host nuevo + imágenes + bóveda + restauración + borde/DNS; depende de tener acceso a AWS y a la bóveda |
| Pérdida de secretos sin bóveda | — | días | 13D §7: K_conv irrecuperable (identidades nuevas); Fernet perdido = cada comercio re-vincula WhatsApp |

Mensajes entrantes durante una caída: Meta los reintenta hasta 7 días; los
del intervalo entre el último backup y el desastre se pierden en el bot (los
leads ya sincronizados siguen en Mi Rubro si su base es más nueva).

## 9. Validaciones (ensayo aislado, datos y secretos ficticios)

Entorno: copia de `infra/recepcionista` en el scratchpad con **`deploy.sh`
real**, el compose real (egress forzado a red interna: sin Internet), imagen
`agenterecep:1014d61f604b`, Mi Rubro de prueba en `postgres:16.15-alpine`
(mismo digest) migrado con las 272 migraciones reales de esta rama.
Datos: 1 505 conversaciones/leads, 18 067 mensajes, un caso por categoría de
reconcile, credencial HMAC + `WhatsAppAuthorization` cifradas con una Fernet
K1. Host Windows/Git Bash (bash 5.2, OpenSSL 3.2) y verificación cruzada en
Debian (bash 5.2, OpenSSL 3.0, el de Ubuntu 22.04/24.04).

| Validación | Resultado |
|---|---|
| Primer deploy con backup pre-deploy obligatorio (bot sin tablas aún) | `deploy` completo: `check` antes de detener, set `pre-deploy-1014d61f604b` + `verify`, migraciones 29/29, healthy; `.deployed` registra el set |
| Backup con datos | 10 s, Mi Rubro 1,0 MB + bot 0,9 MB cifrados; manifiesto con conteos exactos de 161 + 12 tablas |
| `verify` sin clave / con clave | OK / OK (1 s) |
| Corrupción e incompletos (11 casos) | Todos rechazados: byte alterado; byte alterado con `SHA256SUMS` recalculado (falla el tag GCM); truncado; dump faltante; `complete=yes` ausente; manifiesto alterado; **dump sustituido** cifrado con el certificado público (SHA-256 ≠ manifiesto); `.partial-*`; clave del otro par; passphrase incorrecta; clave ajena |
| Backup interrumpido (PostgreSQL del bot detenido a mitad) | Error, sin set publicado, sin `.partial`, lock liberado; un segundo backup concurrente es rechazado |
| Restauración completa descartable | 161 + 12 tablas, conteos y migraciones idénticos; compatibilidad OK con `agenterecep-migrate:1014d61f604b` y la imagen de Mi Rubro de la rama; instancia `--network none` |
| Compatibilidad negativa | Backup con una migración de Prisma "futura" → rechaza la imagen; imagen vieja de Mi Rubro (`release-candidate`) → rechaza listando las migraciones que no conoce |
| Conversaciones, mensajes, leads, configuraciones | Conteo por tabla idéntico (incluye `Conversation`, `Message`, `Lead`, `IntegrationOutbox`, `HumanMessageDelivery`, `AIExecutionTelemetry`, `leads_*`, `ReceptionistConfig`, suscripciones); dueño de las 12 tablas del bot = rol de la app |
| Credenciales cifradas | `verify-credentials` con la Fernet del juego de secretos: 1/1 `AgentCredential`, 1/1 `WhatsAppAuthorization`; con otra Fernet: 0 descifrables, exit ≠ 0, nada modificado, sin valores en la salida |
| Juego de secretos | Ida y vuelta byte a byte idéntico (env, claves TLS, `.env` de Mi Rubro); sin `ca.key`; clave de datos → no descifra y no crea el directorio; destino dentro de `BACKUP_DIR` → rechazado; no sobrescribe |
| Reconcile | Clasificó cada caso sembrado (bot adelante con/sin ACK, solo en bot, Mi Rubro adelante, solo en Mi Rubro, entrega humana pendiente/aceptada/faltante, takeover desincronizado, telemetría); plan de 6 `UPDATE` + 2 manuales; tras aplicarlo, solo quedan los manuales y los que se corrigen solos. Plan alterado, `--confirm` incorrecto o destino no autorizado → rechazados |
| Pérdida del servidor (ensayo completo) | `down -v` del stack y del Mi Rubro de prueba; secretos solo desde el juego cifrado; restauración `--into-empty-production` de ambas bases (rechazada con la API de Mi Rubro corriendo; rechazada una segunda vez por base no vacía); reconcile + plan; **deploy en cuarentena** con backup pre-deploy |
| Sin mensajes, inferencias ni cargos duplicados (cuarentena, 85 s: arranque + barrido) | Conexiones salientes por el egress: **0**; requests a Mi Rubro: **0**; 5 entrantes pendientes → `handledBy=human`, ninguno respondido; `HumanMessageDelivery` y `AIExecutionTelemetry` sin cambios (hash idéntico, 0 intentos); outbox: solo 2 revisiones **locales** nuevas (handoff de los 5 mensajes), `attempts=0` |
| Retención | 13 programados + 5 pre-deploy sintéticos: borra los 4 programados > 14 días fuera de los 7 más nuevos y 2 pre-deploy > 30 días fuera de los 3 más nuevos, el `.partial` de 2 días; conserva `.partial` reciente y directorios ajenos; `--dry-run` no borra |
| Limpieza de restauraciones | `restore-cleanup` borra contenedor + volumen etiquetados; rechaza `p13e-mr-pg`, `mirubro-recepcionista-postgres` y un contenedor `mirubro-restore-*` sin etiqueta |
| Linux (Debian, OpenSSL 3.0) | `verify --key` de un set creado en Windows, `prune`, `keygen` (claves 600, directorio 700) |
| Regresiones Mi Rubro | `apps.leads.tests.test_secret_rotation_13d` 19/19 (15 previos + 4 de `--verify-secrets`) |

**Tamaños y tiempos** (Docker Desktop sobre Windows; en Linux nativo se
esperan menores, sobre todo en restauración):

| Volumen | Base | Dump cifrado | Backup (ambas) | `verify --key` | Restauración |
|---|---|---|---|---|---|
| 18 067 mensajes | bot 18 MB | bot 0,9 MB / Mi Rubro 1,0 MB | 10 s | 1 s | bot 7–9 s; Mi Rubro 143–151 s (161 tablas e índices en una transacción, dominado por el disco de Docker Desktop) |
| 183 617 mensajes (10×) | bot 87 MB | bot 9,3 MB | 22 s | 1,7 s | bot 13 s |

## 10. No validado / pendiente

- ~~`pull`~~: validado en 13E.1 (Linux descartable, §12.6).
- Permisos de los sets en un host Linux real (`umask 077`, `chmod 700/600`):
  el script los fija; en el ensayo `pull` el destino quedó 700.
- `backup.sh data` en Linux nativo (se ejecutó en Git Bash; `verify`,
  `pull` y `secrets-restore` sí en Linux).
- Reactivación de sync/takeover contra una API de Mi Rubro real después de
  una restauración (cubierto por los tests existentes de idempotencia del
  receptor y del outbox, no por un ensayo de punta a punta).
- Ningún backup de producción (prohibido en este slice).

## 11. Riesgos residuales

1. **Sin PITR**: RPO de horas (no hay archivo de WAL). Aceptable para el
   piloto; pgBackRest/WAL-G cuando haya almacenamiento externo.
2. **Copia externa depende de una máquina del equipo** (pull): si nadie la
   enciende, el RPO ante pérdida del servidor crece. Monitorear la edad del
   último set externo (slice de monitoreo).
3. **Autenticidad del set**: resuelta en 13E.1 para el almacenamiento
   (firma del servidor, ancla fuera del set). Queda: quien **controla el
   servidor** tiene `signer.key` y puede firmar sets falsos desde ese momento;
   los sets ya copiados afuera no se pueden reemplazar (pull nunca sobrescribe
   uno válido). Ante compromiso del servidor: rotar la firma y restaurar desde
   un set externo anterior al incidente.
4. `openssl cms -decrypt` carga el archivo completo en memoria: bien para
   decenas de MB; con bases de GB pasar a descifrado por streaming.
5. Inconsistencia entre bases (instancias separadas): resuelta por
   `reconcile`, pero los casos `*_MANUAL` requieren criterio humano.
6. El backup **no** cubre `media/` de Mi Rubro (logos), ni el nginx/certbot
   del host, ni las imágenes Docker (se reconstruyen desde el tag).
7. Claves privadas y passphrases solo en la bóveda: perderlas = backups
   ilegibles. Probar `verify --key` en cada ensayo mensual.
8. La restauración de Mi Rubro detiene también POS/Gestión/Turnos (misma
   base): ventana coordinada; `--only bot` evita tocar Mi Rubro cuando solo
   falla el bot.

## 12. PROD-13E.1 — Integridad, restauración y reconciliación

Mismo `backup.sh` y `deploy.sh` (sin herramientas nuevas: OpenSSL, rsync y
PostgreSQL ya presentes). Los sets de formato 1 (13E, sin firma) se rechazan:
tomar un backup nuevo después de actualizar.

### 12.1 Autenticidad

- **Cifrado ≠ firma.** Cifrado: certificados RSA de datos/secretos (privadas
  solo en la bóveda, igual que 13E). Firma: `signer.key` EC P-256 en el
  servidor, que **no** puede descifrar nada.
- **Ancla de confianza fuera del set**: `--signer-pub` o
  `BACKUP_TRUSTED_SIGNER_PUB`; nunca se toma del set. En copias externas y en
  la bóveda, la pública **local**. El manifiesto registra
  `signer_pubkey_sha256` y debe coincidir.
- **Firma separada por dominio**: `mirubro-recepcionista-backup-set v2` +
  `set_id` + `SHA256SUMS` (un set renombrado o un juego de secretos no
  validan como otro); firma DER canónica (sin bytes sobrantes).
- **Verificación estricta** (`verify`, `restore`, `pull`): exactamente los 7
  archivos regulares (sin enlaces, ocultos ni extras); `SHA256SUMS` de 5
  líneas en orden fijo; manifiesto con conjunto exacto de claves, sin
  duplicados ni CR, `complete=yes` al final, `set_id` = nombre del
  directorio; listas de migraciones contra cantidad + SHA-256 del manifiesto.
- **Publicación atómica**: el set se autoverifica (firma incluida) en
  `.partial-*` antes del `mv`.

### 12.2 Reconciliación multicomercio

Auditoría de unicidad (modelos/migraciones):

| Identificador | Mi Rubro | Bot (una base por instancia) |
|---|---|---|
| `external_lead_id` | único por `(agent_instance, external_lead_id)` | — (es `Lead.id`) |
| `external_conversation_id` | `ConversationControl` único por `(business, external_conversation_id)` | único en la base |
| `client_message_id` | único global (`LeadStaffMessage`) | único en la base |
| `event_id` (telemetría) | `AgentAIExecution` único por `(agent_instance, event_id)` | único en la base |
| `interaction_id` (consumo) | único por `(business, interaction_id)` | determinístico (sha256 de conversación + `waMessageId`) |

Reglas de `reconcile`: Mi Rubro se filtra por la instancia del bot
(`--agent-instance` o `MIRUBRO_AGENT_INSTANCE_ID` de `recepcionista.env`);
un lead solo se cruza si comercio, `phone_number_id` y conversación
coinciden (si no → `manual`, sin escrituras); takeover por
`(comercio, conversación)`; telemetría por `(instancia, event_id)`; recibos
de consumo posteriores al watermark del bot: solo informe (el reintento del
bot es idempotente por `interaction_id`). Outbox: una revisión del bot aún
**pendiente** (no confirmada por Mi Rubro) no se toca; `outbox_resend` solo
baja `ackedVersion` a la versión que Mi Rubro tiene, para reenviar el
snapshot local completo (nunca borra contenido); `lead_adopt` solo cuando
Mi Rubro está adelante (snapshots acumulativos del mismo lead, posteriores a
todo lo que el bot tiene).

Operaciones posibles (las únicas que `reconcile-apply` sabe ejecutar):
`outbox_resend`, `lead_adopt`, `hmd_quarantine`, `conv_pause`,
`telemetry_resend`.

### 12.3 Aplicación segura del plan

El plan es un archivo de datos con cabecera atada a: destino, identidad física
de ambas bases (`system_identifier:oid:datname`), `set`/`restore_id` de la
marca, instancia y `state_sha256` (hash de las exportaciones ordenadas de
ambas bases). `reconcile-apply`:

1. `--confirm` = SHA-256 del plan revisado (solo prueba de que el operador
   revisó **ese** archivo; no autoriza nada por sí).
2. Formato estricto; revalida destino, identidad, marca (`restored` o
   `reconciled`) y que el bot no corra ni se esté reiniciando.
3. Re-exporta: `state_sha256` igual y operaciones regeneradas **idénticas**
   (plan alterado, obsoleto o de otra restauración → nada se aplica).
4. SQL constante del script; los datos entran por `COPY` a tabla temporal.
   Una transacción por base con `LOCK … EXCLUSIVE`, rechazo si hay otras
   sesiones conectadas, clasificación previa de cada fila (cualquier fila en
   un estado inesperado aborta), `UPDATE` con conteos afirmados y marca →
   `reconciled`. Repetirlo: el nuevo plan tiene 0 operaciones; el viejo es
   obsoleto.

### 12.4 Restauración segura

- Antes de escribir: verificación completa, **compatibilidad** de imágenes
  contra las listas firmadas (obligatoria con `--into-empty-production`) y
  versiones de PostgreSQL; producción solo con bases vacías y apps detenidas.
- Los archivos chicos se copian a un directorio privado y se re-verifican;
  todo se lee de esa copia. Cada dump se descifra **dentro del contenedor
  destino** (umask 077) y se verifica su SHA-256 contra el manifiesto firmado
  antes de cualquier `pg_restore`: un dump reemplazado durante la restauración
  o un descifrado fallido → nada se restaura. Temporales borrados en el trap.
- `--only bot|mirubro` exige `--confirm-partial <set>`.
- Marca `COMMENT ON DATABASE` en ambas bases:
  `mirubro-restore v1 set=… restore_id=… scope=… state=restored|reconciled|released`.
  Nada arranca solo; `deploy.sh` aplica el gate de §7.3;
  `restore-release --confirm <restore_id>` cierra la cuarentena.

### 12.5 Copia externa (`pull`)

`rsync -a --checksum --delete --partial-dir` a `<dst>/.incoming/` (staging
reanudable; los sets locales válidos se excluyen), verificación completa de
cada set con la pública local y `mv` atómico. Copia local inválida → se
reintenta desde el origen y la dañada pasa a `.quarantine/` solo si la nueva
verifica. Un set del origen distinto de uno local válido: se conserva el
local. Lock `.pull.lock`; exit 1 si quedó algo sin publicar (para alertas de
13F).

### 12.6 Validaciones 13E.1 (datos y claves ficticios)

| Validación | Resultado |
|---|---|
| Backup legítimo (incluye primer deploy con base del bot vacía) | 12–15 s, 2,0 MB; firmado; `verify` sin y con clave OK |
| 19 negativos de `verify` | Rechazados: dump sustituido con checksums recalculados; firmado con clave atacante; manifiesto editado; set legítimo renombrado; archivo extra; directorio oculto; faltante; clave duplicada / desconocida / CR (firmados); `SHA256SUMS` con línea extra, desordenado o con `../` (firmados); lista de migraciones alterada; byte extra; sin firma; `.partial-`; formato 1; clave incorrecta. Control intacto OK. Firma con un byte sobrante → rechazada |
| Restauración descartable | Mi Rubro 217 s, bot 11 s; conteos idénticos; sin dumps en claro en `/tmp` del contenedor ni del host |
| Dump reemplazado durante la restauración (otro ciphertext válido) | "no coincide con el manifiesto firmado: nada se restauró"; ambas bases con 0 tablas |
| Imágenes incompatibles | Mi Rubro `release-candidate` y bot frente a migración futura: rechazadas **antes de crear contenedores**; producción sin imágenes o `--only` sin confirmar: rechazados |
| Dos comercios / instancias con identificadores coincidentes | Lead de otra instancia con la misma versión → no se cruza; `event_id` repetido en otra instancia → reenvío propio; lead de pertenencia dudosa → `manual`; takeover de otro comercio → `manual`; 1 501 casos iguales sin operaciones |
| Ataques al plan (9) | Operación alterada con confirm nuevo, plan alterado, SQL agregado, operación inventada, otro destino, plan obsoleto, otra restauración, bot corriendo, otra sesión conectada → rechazados; huella de las tablas sin cambios |
| Aplicación e idempotencia | 6 operaciones en 16 s; reconcile repetido: 0; plan viejo: obsoleto; plan de 0 operaciones: sin cambios |
| Pérdida del servidor + cuarentena | Restauración en producción 4 min; deploy antes de reconciliar → rechazado; segunda restauración → rechazada; tras apply, deploy sin override → rechazado; cuarentena 85 s: 0 conexiones salientes, 0 requests a Mi Rubro, 5 pendientes → humano, entregas y telemetría con hash idéntico, outbox `attempts=0`; `restore-release` con id incorrecto rechazado; luego deploy normal |
| `pull` en Linux (Alpine, rsync 3.5, enlace limitado a 150 KB/s) | Corte a los 8 s: nada publicado, parcial en staging, lock liberado; reintento: 4 sets publicados (37 s); sin novedades: 0; set local corrupto → reparado, el dañado en `.quarantine/`; set copiado con otro nombre y set con enlace simbólico en el origen → quedan en staging, exit 1; origen modificado de un set ya copiado → la copia local no cambia; el origen corrige → publicado |
| Juego de secretos | Ida y vuelta idéntico; `.sig` adulterada, firma ajena, firma con byte extra → rechazados; tar **firmado** con symlink, hardlink, `..`, ruta absoluta o fuera del prefijo → nada extraído (Linux); destino existente → rechazado |
| Regresiones | `apps.leads.tests.test_secret_rotation_13d` 19/19; sintaxis `bash -n` de ambos scripts |

RPO/RTO: sin cambios respecto de §8.

### 12.7 Riesgos residuales 13E.1

1. Compromiso del servidor = puede firmar sets nuevos (ver §11.3).
2. `pull` confía en la pública que el operador instaló: si se pierde o se
   reemplaza en la máquina externa, la verificación pierde sentido. Mantener
   su sha256 en la bóveda.
3. La marca de restauración vive en la base: un operador con `psql` puede
   cambiarla a mano; es un freno contra errores, no contra un administrador.
4. Recibos de consumo posteriores al backup solo se informan; si Mi Rubro
   perdió la autorización, el reintento del bot la vuelve a crear (idempotente
   por `interaction_id`).
5. Programación (cron/timers), monitoreo de la edad del último set externo y
   alertas por exit ≠ 0: PROD-13F.
