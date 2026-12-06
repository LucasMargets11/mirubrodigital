# PROD-13D — Gestión segura de secretos y credenciales productivas del recepcionista

Rama `feat/recepcionista` (Mi Rubro y bot). Continúa PROD-13B/13C
([PROD13B](PROD13B_INTEGRACION_RECEPCIONISTA.md),
[PROD13C](PROD13C_WEBHOOK_PUBLICO_RECEPCIONISTA.md)).
**No se tocó producción**: ni DNS, ni el nginx real, ni `.env` reales, ni el
comercio 7, ni bases existentes. No se crearon ni rotaron credenciales
reales. Sin llamadas reales a Meta ni OpenAI (el egress de validación no
tenía Internet). Todo con secretos ficticios generados en el momento.

| Repo | Commit | Contenido |
|---|---|---|
| Bot | `1014d61` (imagen `agenterecep:1014d61f604b`) | Producción rechaza secretos inseguros; verify token en tiempo constante; smoke 27/27 |
| Mi Rubro | este commit | `check-secrets`, egress por SNI, log del verify token, cierre del borde, rotación de credenciales y de la clave Fernet, renovación TLS |

**Veredicto: GO para el siguiente slice**, con los riesgos de §9.

## 1. Mecanismos reutilizados (nada contratado, ningún servicio nuevo de terceros)

| Necesidad | Se reutiliza | Cambio de 13D |
|---|---|---|
| Secretos del bot | `env_file` del compose (13B) + validación de arranque del bot (`env.validation.ts`) | Reglas de producción nuevas (§5) |
| Secretos en reposo de Mi Rubro | Fernet `AGENT_SECRET_ENCRYPTION_KEY` de `AgentCredential` y `WhatsAppAuthorization` | Ventana de rotación `…_PREVIOUS` + `--reencrypt-secrets` |
| Rotación HMAC bot → Mi Rubro | Estados `active / retiring / revoked` de `AgentCredential` (ya aceptaba `retiring`) | `provision_agent --retire-credential / --revoke-credential` (antes no había forma de cambiarlos) |
| Tokens de WhatsApp por comercio | `WhatsAppAuthorization` cifrado + entrega HMAC `no-store` (04B/04C/06A) + rotar/revocar (10C3) | Ninguno: se prohíbe el token global en el `.env` |
| TLS interno | CA privada con `nameConstraints` (13B) | `gen-internal-tls.sh --renew`; `check-secrets` exige CA fuera del servidor |
| Egress | Pasarela nginx stream por SNI de PROD-10E4B / 02B.4A | Servicio `recepcionista-egress` en el compose; el bot pierde su red con salida |
| Borde público | nginx del host (13C) | GET de verificación sin error log; snippet de cierre para `www` |
| Logs de Caddy | Caddy 2.11 (13B) | Filtro de log que reemplaza `hub.verify_token` |

## 2. Inventario de secretos

Alcance: **G** = global del entorno (uno por Development / Staging /
Production), **C** = por autorización de comercio.

| # | Secreto | Alc. | Dónde vive (Production) | Lo usa | Si se filtra | Rotación |
|---|---|---|---|---|---|---|
| 1 | `WHATSAPP_APP_SECRET` (app central de Meta) | G | `recepcionista.env` **y** `services/api/.env` (mismo valor) | Bot: firma `X-Hub-Signature-256`. Mi Rubro: cliente Graph | Webhooks falsificados | §6.4 |
| 2 | `WHATSAPP_VERIFY_TOKEN` | G | `recepcionista.env` | Bot: GET de verificación de Meta | Bajo: solo sirve para el handshake de suscripción | §6.5 |
| 3 | `OPENAI_API_KEY` | G | `recepcionista.env` | Bot | Costo / uso ajeno | §6.6 |
| 4 | `POSTGRES_PASSWORD` (superusuario de la instancia del bot) | G | `recepcionista-postgres.env` | Mantenimiento, backups | Acceso total a la base del bot | §6.7 |
| 5 | `RECEPCIONISTA_DB_PASSWORD` = contraseña de `DATABASE_URL` | G | `recepcionista-postgres.env` + `recepcionista.env` | Bot y migraciones | Lectura/escritura de conversaciones | §6.7 |
| 6 | `MIRUBRO_AGENT_KEY_ID` / `MIRUBRO_AGENT_SECRET` (bot → Mi Rubro) | G | Bot: `recepcionista.env`. Mi Rubro: `AgentCredential` **cifrado** en la base | HMAC del contrato V1 | Escribir leads/telemetría y leer credenciales de canal **como el agente** | §6.1 |
| 7 | `MIRUBRO_INBOUND_KEY_ID/SECRET` = `AGENT_TAKEOVER_KEY_ID/SECRET` (Mi Rubro → bot) | G | `recepcionista.env` + `services/api/.env` | HMAC de takeover / mensajes humanos | Pausar/reanudar el bot o enviar mensajes humanos | §6.2 |
| 8 | `MIRUBRO_CONVERSATION_ID_KEY` (K_conv) | G | `recepcionista.env` | Bot: deriva `external_conversation_id` | Correlacionar conversaciones (no autentica nada) | **No rotable** con leads existentes: solo backup (§7) |
| 9 | `AGENT_SECRET_ENCRYPTION_KEY` (Fernet) | G | `services/api/.env` | Mi Rubro: cifra #6 y #10 en reposo | Junto con un dump de la base: todos los tokens de comercio | §6.3 |
| 10 | Token de acceso de WhatsApp por comercio | **C** | Mi Rubro: `WhatsAppAuthorization.encrypted_access_token`. **Nunca** en un `.env` | Bot: lo pide por HMAC GET `no-store` en cada envío | Enviar como ese número | §6.8 |
| 11 | `ca.key` de la CA interna | G | **Solo bóveda offline** (nunca el servidor) | Emitir/renovar #12 | Emitir certificados `*.mirubro.internal` | Nueva CA = §6.9 |
| 12 | `recepcionista.key`, `mirubro-api.key` (TLS interno) | G | `infra/recepcionista/tls/` (600, uid de Caddy) | Caddy `recepcionista-tls` | Suplantar un extremo del enlace privado (requiere estar en esas redes) | §6.9 (825 días) |
| 13 | Clave del certificado público de `recepcionista.mirubro.com` | G | `/etc/letsencrypt/` del host (certbot, 13C) | nginx del host | Suplantar el webhook | Renovación del host |
| — | `DJANGO_SECRET_KEY`, `MFA_ENCRYPTION_KEY`, `MP_TOKEN_ENCRYPTION_KEY`, `POSTGRES_PASSWORD` de Mi Rubro | G | `services/api/.env` | Mi Rubro | — | Fuera de alcance (no son del recepcionista) |

No son secretos (pero tampoco van a logs públicos): `WHATSAPP_APP_ID`,
`MIRUBRO_AGENT_INSTANCE_ID`, `phone_number_id`, `waba_id`, `ca.crt`, los
`.crt` de servidor.

## 3. Separación Development / Staging / Production

Regla: **ningún valor de la tabla se comparte entre entornos.** Cada entorno
tiene su propio juego completo y nunca se copia un `.env` de un entorno a otro.

| | Development | Staging | Production |
|---|---|---|---|
| Archivos | `.env` local de cada repo | Host propio, `infra/recepcionista/*.env` | Host productivo, `infra/recepcionista/*.env` |
| `NODE_ENV` del bot | `development` (reglas de §5 apagadas: permite fakes) | `production` | `production` |
| Meta | App de desarrollo / número de prueba | App o número de prueba propio | App central productiva |
| OpenAI | Proyecto/clave de desarrollo (`ops/dev-eval`) | Proyecto/clave propia | Proyecto/clave productiva |
| Mi Rubro | `AgentInstance` + `AgentCredential` propias | Ídem | Ídem |
| Fernet `AGENT_SECRET_ENCRYPTION_KEY` | Propia | Propia | Propia |
| CA interna | Caddy local / CA propia | **CA propia** | **CA propia** |
| Base del bot | Contenedor local | Volumen propio | Volumen propio |

Una CA por entorno: todas firman `*.mirubro.internal`, así que un certificado
de Staging sería válido en Production si compartieran CA. Lo mismo con
Fernet: un dump de Staging no debe poder descifrarse con la clave de
Production ni al revés.

## 4. Almacenamiento y permisos

| Archivo (servidor) | Permisos | Dueño | Notas |
|---|---|---|---|
| `infra/recepcionista/recepcionista.env` | `600` (o `400`) | usuario de despliegue o root | LF, sin comillas. Lo lee el daemon de Docker (`env_file`) |
| `infra/recepcionista/recepcionista-postgres.env` | `600` | ídem | Solo se lee al inicializar un volumen vacío (§6.7) |
| `infra/recepcionista/compose.env` | `600/640/644` | ídem | **Sin secretos**: sus valores aparecen en `docker compose config` |
| `infra/recepcionista/tls/` | `700` (o `750/755`) | uid de Caddy | |
| `tls/*.key` | `600` | uid de Caddy (`RECEPCIONISTA_TLS_UID`) | Caddy corre sin root con ese uid |
| `tls/*.crt`, `tls/ca.crt` | `644` | | Públicos |
| `tls/ca.key` | **no existe** | | `check-secrets` aborta si aparece **cualquier** clave privada PEM fuera de los dos `.key` (incluye backups `*.pem`, `.key.tmp`) |
| `services/api/.env` (Mi Rubro) | `600` | | Ya existente; 13D no lo modifica |

- Todos están en `.gitignore` (13B) y `check-secrets` falla si alguno está
  versionado.
- **Bóveda offline** (sin costo): un archivo cifrado (`age` o `gpg
  --symmetric`) con el juego completo de Production — #1–#9, #11 — guardado
  fuera del servidor en dos medios (p. ej. el gestor de contraseñas que el
  equipo ya use y un medio físico). `ca.key` vive **solo** ahí.
- Los secretos nunca van por argumentos de comandos: compose usa
  `env_file`; `provision_agent` lee secretos y tokens por env o stdin
  (`getpass`), nunca por `argv` (13D lo verificó en los contenedores:
  `docker inspect` → `Path/Args` sin secretos).
- Imágenes: el bot se construye desde `git archive` (sin `.env`); smoke
  verifica ENV, historial de capas y filesystem sin secretos. Caddy, nginx y
  PostgreSQL son imágenes públicas por digest con la configuración montada en
  solo lectura.

## 5. Rechazo de configuración incompleta o insegura (dos capas)

**Capa 1 — `deploy.sh check-secrets`** (corre solo y además en cada
`deploy`/`restart`; no usa Docker; nunca imprime un valor, solo archivo,
variable y regla):

1. Archivos presentes; permisos y dueño de §4; ningún enlace simbólico.
2. Ninguna clave privada PEM fuera de `tls/recepcionista.key` y
   `tls/mirubro-api.key`; `tls/ca.key` ausente.
3. Certificados firmados por `tls/ca.crt`, con su clave, vigentes > 30 días;
   `ca.crt` con `nameConstraints`.
4. Sin CRLF ni placeholders `<...>` en los tres env; `compose.env` sin
   variables con forma de secreto.
5. `recepcionista.env`: obligatorios presentes; prohibidos
   `WHATSAPP_ACCESS_TOKEN`, `OPENAI_BASE_URL`, `NODE_OPTIONS`,
   `NODE_TLS_REJECT_UNAUTHORIZED`, `NODE_ENV`, `NODE_EXTRA_CA_CERTS`,
   `BOT_ENABLED`; verify token, secretos HMAC y K_conv ≥ 32; un secreto
   distinto por sentido; `MIRUBRO_BASE_URL` https.
6. `DATABASE_URL` = rol y contraseña de la app en `recepcionista-postgres:5432`;
   el rol de la app no es el superusuario; contraseñas ≥ 24 y distintas.
7. Si `services/api/.env` está en el host (`RECEPCIONISTA_MIRUBRO_ENV`):
   mismo `WHATSAPP_APP_SECRET` y, con takeover encendido, la misma credencial
   Mi Rubro → bot en ambos lados.

En Git Bash/Windows (solo validación local) los permisos POSIX no existen: se
avisa y se omiten; en Linux se verifican.

**Capa 2 — el bot al arrancar con `NODE_ENV=production`** (`1014d61`):
placeholder `<...>` en cualquier secreto, verify token < 32,
`WHATSAPP_ACCESS_TOKEN` presente u `OPENAI_BASE_URL` distinta de
`https://api.openai.com/v1` → no arranca. Se suman a las de 12B/12C (modo
`openai`, `RECOVERY_SWEEP_INTERVAL_MS`, secreto de test, obligatorios). El
mensaje nombra la variable, nunca el valor.

**Mi Rubro**: system checks existentes (`leads.E001–E006`) más `E007` (clave
anterior inválida) y `E008` (anterior igual a la actual).

## 6. Procedimientos

Ninguno se ejecutó contra producción. Todos se probaron en el entorno aislado
de §8 con valores ficticios.

### 6.0 Aprovisionamiento inicial de Production

En la **estación del operador** (no en el servidor):

```bash
# CA + certificados internos; ca.key va a la bóveda y se borra de aquí
bash infra/recepcionista/gen-internal-tls.sh ./prod-tls
# valores aleatorios (uno por secreto, nunca reutilizados)
openssl rand -hex 32   # verify token, K_conv, secretos HMAC
openssl rand -base64 33 | tr -d '/+=' # contraseñas de PostgreSQL
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"  # si Mi Rubro no tiene AGENT_SECRET_ENCRYPTION_KEY
```

En el servidor (usuario de despliegue, `umask 077`):

1. Copiar por `scp` solo `ca.crt`, `recepcionista.{crt,key}`,
   `mirubro-api.{crt,key}` a `infra/recepcionista/tls/`; `chmod 700 tls`,
   `600` las claves, `644` los certificados; dueño = `RECEPCIONISTA_TLS_UID`.
2. `cp *.example` a `compose.env`, `recepcionista.env`,
   `recepcionista-postgres.env`; completar con un editor (nunca `echo VAR=… >>`
   en el shell: queda en el historial); `chmod 600`.
3. Mi Rubro: `AgentCredential` del agente (el secreto por stdin):
   `docker compose run --rm api python manage.py provision_agent --external-id <id> --key-id <k1> --secret-stdin`
4. `bash infra/recepcionista/deploy.sh check-secrets` → `OK`.
5. `bash infra/recepcionista/deploy.sh deploy <sha12>` (vuelve a verificar).
6. Instalar en el nginx del host el snippet de cierre (§6.10) y verificar.
7. Guardar el juego completo cifrado en la bóveda offline.

### 6.1 HMAC bot → Mi Rubro (sin corte)

Mi Rubro acepta `active` y `retiring` a la vez:

```bash
# 1. nueva credencial (k2) en Mi Rubro
docker compose run --rm api python manage.py provision_agent --external-id <id> --key-id k2 --secret-stdin
# 2. el bot pasa a k2: editar MIRUBRO_AGENT_KEY_ID/SECRET en recepcionista.env
bash infra/recepcionista/deploy.sh restart        # stop-first, misma imagen
# 3. k1 en retiro (sigue aceptada por si algo quedó en vuelo), luego revocada
docker compose run --rm api python manage.py provision_agent --retire-credential k1
docker compose run --rm api python manage.py provision_agent --revoke-credential k1
```

`--retire-credential` exige otra credencial `active` (evita quedarse sin
ninguna). **Revocación de emergencia** (filtración): `--revoke-credential k1`
directamente; avisa si la instancia quedó sin credenciales (el agente recibe
401 hasta el paso 1–2).

### 6.2 HMAC Mi Rubro → bot (takeover / mensajes humanos)

Una sola credencial por lado, sin ventana de solapamiento, y Mi Rubro trata
un 401 del bot como **terminal** (el comando no se reintenta). Por eso:

1. Mi Rubro: `AGENT_TAKEOVER_ENABLED=false` y reiniciar `api` y
   `celery-worker` (la acción humana responde 503, nada se envía).
2. Bot: nuevo `MIRUBRO_INBOUND_KEY_ID/SECRET`; `deploy.sh restart`.
3. Mi Rubro: el mismo valor en `AGENT_TAKEOVER_KEY_ID/SECRET`,
   `AGENT_TAKEOVER_ENABLED=true`, reiniciar `api` y `celery-worker` con el
   override de la CA (13B).
4. `check-secrets` compara ambos lados si `services/api/.env` está en el host.

### 6.3 Clave Fernet de Mi Rubro (`AGENT_SECRET_ENCRYPTION_KEY`)

```bash
# services/api/.env:
#   AGENT_SECRET_ENCRYPTION_KEY=<nueva>
#   AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=<anterior>
# reiniciar api y celery-worker (descifran con ambas, cifran con la nueva)
docker compose run --rm api python manage.py provision_agent --reencrypt-secrets
#   AgentCredential: N re-cifrados … · WhatsAppAuthorization: M re-cifrados …
# quitar AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS y reiniciar de nuevo
```

Todo en una transacción: si un solo secreto no se puede descifrar, no cambia
ninguno. Antes de confirmar verifica que la clave nueva **sola** descifre
todo. Idempotente. Solo informa cantidades.

### 6.4 `WHATSAPP_APP_SECRET`

Lo cambia Meta (panel de la app → restablecer clave secreta). Actualizar
`recepcionista.env` y `services/api/.env` con el mismo valor, `deploy.sh
restart` y reiniciar Mi Rubro. Entre el cambio en Meta y el reinicio, los
webhooks dan 401 y Meta los reintenta (hasta 7 días): hacerlo en minutos.

### 6.5 `WHATSAPP_VERIFY_TOKEN`

Nuevo valor en `recepcionista.env` → `deploy.sh restart` → en Meta, editar
la URL de callback con el token nuevo (Meta hace el GET de verificación). Los
webhooks de mensajes no dependen del token.

### 6.6 `OPENAI_API_KEY`

Crear la clave nueva en el proyecto de Production de OpenAI →
`recepcionista.env` → `deploy.sh restart` → revocar la anterior en OpenAI.

### 6.7 Contraseñas de PostgreSQL del bot

`recepcionista-postgres.env` solo se lee al **crear** el volumen: cambiarlo
después no cambia nada en la base. Rotar la de la app:

```bash
docker exec -it mirubro-recepcionista-postgres psql -U recepcionista_admin -d postgres
#   \password recepcionista        (prompt oculto; no queda en historial)
# misma contraseña en RECEPCIONISTA_DB_PASSWORD y en DATABASE_URL
bash infra/recepcionista/deploy.sh restart
```

La del superusuario: `\password recepcionista_admin` y actualizar
`POSTGRES_PASSWORD`. `check-secrets` exige que el archivo y la URL coincidan.

### 6.8 Tokens de WhatsApp por comercio

Sin cambios de 13D: panel de administración (rotar / revocar / emergencia,
10C3/10D3) o `provision_agent --rotate-whatsapp-authorization <uuid>
--whatsapp-token-stdin` / `--revoke-whatsapp-authorization`. Revocar en Mi
Rubro es local: el token también se revoca en Meta Business. El bot no guarda
copia: el siguiente envío ya usa el token nuevo.

### 6.9 TLS interno

- **Renovar certificados** (antes de 825 días; `check-secrets` avisa a 30):
  en la estación del operador,
  `bash infra/recepcionista/gen-internal-tls.sh --renew <bóveda-con-ca.crt+ca.key> <copia-de-tls>`;
  copiar los dos pares al servidor y `docker restart mirubro-recepcionista-tls`.
  La clave de la CA nunca se escribe en el directorio de destino; si algo
  falla no quedan archivos temporales.
- **CA comprometida o vencida (5 años)**: generar todo de nuevo
  (`gen-internal-tls.sh` en un directorio vacío), reemplazar `tls/` completo,
  regenerar el bundle de Mi Rubro (`deploy.sh mirubro-ca-bundle`), `deploy.sh
  restart` y reiniciar `api`/`celery-worker` de Mi Rubro.

### 6.10 Cierre de la API del agente en el dominio principal

El bot llega a Mi Rubro solo por el enlace privado; `/api/v1/integrations/agent/*`
no tiene clientes legítimos desde Internet. En el nginx del host, dentro de
**cada** `server` que reenvíe a Mi Rubro (incluido el `default_server`):

```nginx
include /etc/nginx/snippets/mirubro-agent-integrations-closed.conf;
```

(archivo: `infra/recepcionista/nginx/mirubro-agent-integrations-closed.conf`),
`nginx -t && systemctl reload nginx`, y desde afuera:

```bash
bash infra/recepcionista/verify-edge-closure.sh https://www.mirubro.com
CONTROL_PATH=/webhooks/whatsapp bash infra/recepcionista/verify-edge-closure.sh https://recepcionista.mirubro.com
```

## 7. Recuperación

| Se perdió | Consecuencia | Recuperación |
|---|---|---|
| Servidor completo | — | Restaurar desde la bóveda offline: los tres env, `tls/` (sin `ca.key`), `services/api/.env`; desplegar con §6.0 pasos 4–5 |
| `AGENT_SECRET_ENCRYPTION_KEY` sin backup | Ningún `AgentCredential` ni token de comercio se puede descifrar (falla cerrado) | Nueva clave; credencial HMAC nueva (§6.1 sin la vieja); **cada comercio** vuelve a vincular WhatsApp (tokens nuevos de Meta). Por esto va en la bóveda |
| `MIRUBRO_CONVERSATION_ID_KEY` | Las conversaciones existentes cambian de identidad para Mi Rubro | No tiene reemplazo transparente: backup obligatorio |
| `ca.key` | No se pueden renovar certificados | Nueva CA (§6.9) antes del vencimiento |
| Contraseña de PostgreSQL | El bot no conecta | `docker exec … psql` por socket local como superusuario (o `\password` con el admin) y §6.7 |
| Verify token / app secret / OpenAI | — | Nuevo valor (§6.4–6.6): no hace falta el anterior |

## 8. Validaciones (entorno aislado, secretos ficticios)

Copia de `infra/recepcionista` en el scratchpad, `deploy.sh` real, red de Mi
Rubro simulada con una API stand-in, override de validación que deja **sin
Internet incluso al egress** y volumen propio (`p13d-*`). Imagen
`agenterecep:1014d61f604b`.

| Validación | Resultado |
|---|---|
| Arranque con secretos ficticios | `deploy.sh deploy` completo: `check-secrets` OK, migraciones 29/29, healthy, instancia única, loopback, **bot sin redes con salida** (nueva aserción 5/5) |
| Smoke de la imagen del bot | 27/27: incluye placeholder, verify token corto, `WHATSAPP_ACCESS_TOKEN`, `OPENAI_BASE_URL` → no arranca, sin eco del valor; ningún secreto ficticio en el log |
| `check-secrets`, contenido | 24/24 casos rechazados con el mensaje correcto y sin imprimir valores (Git Bash y Linux) |
| `check-secrets`, permisos (Linux, `node:20`) | 6/6: env 644/640, clave 644, enlace simbólico, dueño ajeno, `tls` 777 |
| Rotación HMAC (Mi Rubro) | `active → retiring → revoked`, retiro sin reemplazo rechazado, revocación de emergencia avisa, idempotente; sin secretos en la salida |
| Rotación Fernet | `--reencrypt-secrets` con `AgentCredential` y `WhatsAppAuthorization`; legible sin la clave anterior; sin ella → falla sin modificar nada; E007/E008 |
| Rotación en el bot | `MIRUBRO_AGENT_KEY_ID` k1 → k2 con `deploy.sh restart` (misma imagen, `check-secrets` antes) |
| TLS y CA | bot → `mirubro-api.mirubro.internal` 200 con TLS estricto; `ca.key` ausente del servidor y de los contenedores; `--renew` emite serial nuevo, rechaza otra CA y no deja temporales; Caddy sirve el nuevo tras `restart` y el enlace sigue OK |
| Verify token por el camino público (nginx 1.28 real + Caddy + bot) | 200 con el correcto, 403 incorrecto/ausente, 429 al exceder (8 de 30), 503 con bot o Caddy caídos, `/__recepcionista_wa_verify` directo → 404. **0** apariciones del token en access/error de nginx, Caddy (`REDACTED`), bot, egress y PostgreSQL |
| Control negativo del verify token | Con el nginx de 13C, las mismas pruebas dejan el token en **23** líneas del error log; con 13D, **0** (el POST sigue registrando sus errores) |
| Egress (bot) | 13/13: Meta/OpenAI resuelven al egress; SNI ajeno, sin SNI, puerto 80, IP directa (1.1.1.1, rango de Meta), DNS público → bloqueados |
| Egress (passthrough) | Con upstreams falsos (mismo `nginx.conf`, solo destino/resolver cambiados): `graph.facebook.com` y `api.openai.com` llegan con el certificado del upstream (TLS no terminado); `evil.example.com`, `GRAPH.FACEBOOK.COM.evil.com` y el nombre del upstream → cortados |
| Cierre del dominio principal | Con el snippet: 15/15 (14 variantes → 404, incluidas `%61gent`, `%2F`, `//`, `/./`, `/../`, PUT/POST; control 200). Sin el snippet: 14 FAIL (alcanzables). Otras rutas `/api/` siguen respondiendo |
| Exposición | `docker inspect` `Path/Args` de los 4 contenedores sin secretos; imagen sin secretos; contenedores `read_only`, `cap_drop ALL`, `no-new-privileges`, sin root |
| Regresiones Mi Rubro | 334/334 (`apps.leads`: crypto, provisión, checks, receiver, credencial 04C, autorizaciones 04B, rotación 10C3A, 12D, modelos, admin, takeover, 13D) |
| Regresiones bot | 411 OK, 92 omitidos (requieren PostgreSQL): config, módulo WhatsApp, guards, takeover, health, body parsing, apagado; tsc OK; lint sin errores nuevos |

## 9. Riesgos residuales

1. **Secretos en el entorno del contenedor.** `env_file` los deja en
   `docker inspect` y `/proc/<pid>/environ`: quien tenga acceso a Docker (≈
   root) los ve. Pasar a archivos montados (`*_FILE`) exige cambiar la carga
   de configuración del bot; no se hizo para no tocar su funcionalidad.
2. **Takeover sin solapamiento** (§6.2): rotar requiere unos minutos con la
   toma humana deshabilitada.
3. **El egress resuelve con DNS público** (1.1.1.1/8.8.8.8, igual que
   10E4B): un DNS falseado solo desvía la conexión, que el bot valida por TLS
   (no hay certificados ni claves en el egress). Requiere UDP/53 saliente
   desde el host. Agregar un destino (p. ej. otra API de Meta) es una línea
   en el `map` y un alias.
4. **Verify token y `default_server`.** Si el vhost del recepcionista no
   estuviera cargado, el GET de Meta caería en el server de Mi Rubro y su
   access log (formato `combined`) guardaría la query. Instalar el vhost
   (13C) **antes** de registrar el callback en Meta; si ocurrió, rotar el
   token (§6.5).
5. **Cierre del borde depende del operador**: el snippet hay que incluirlo en
   cada `server` del host; `verify-edge-closure.sh` lo comprueba desde afuera.
   Django igual exige HMAC, nonce y timestamp en esas rutas.
6. **Permisos solo en Linux.** En Windows `check-secrets` avisa y omite.
7. **`.env` local de desarrollo de Mi Rubro** tiene `ACCESS_TOKEN`,
   `WABA_ID`, `PHONE_NUMBER_ID` (solo se vieron los nombres). El código no los
   lee; conviene borrarlos de ese `.env` local (no se tocó).
8. **K_conv no rotable**: su pérdida o filtración no tiene remedio
   transparente (§7).
9. Pendientes de otros slices: backups verificados de la base del bot,
   monitoreo/alertas (429/503, certificados por vencer), alta del callback en
   Meta.
