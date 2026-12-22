# Entorno descartable PROD-14 (`prod14-qa`)

Este entorno es para la QA integral del PR 4.3; los resultados están en `docs/PROD14_PR4_3_QA_INTEGRAL_RELEASE_CANDIDATE.md`. Usa solo datos ficticios y secretos de prueba, con Meta y OpenAI simulados. No tiene salida a Internet ni conexión con producción, y el correo va a mailpit.

**Reglas**

- Las banderas PROD-14 se encienden **solo** acá (`qa.sh flags`).
- No hay que copiar valores de `.runtime/` a otro lado. Esa carpeta tiene secretos de prueba, CA, backups, el registro de eliminaciones y la evidencia, y está en `.gitignore`.
- No detiene contenedores ajenos al proyecto `prod14-qa`.

## Requisitos

- Docker con Compose v2 y Git Bash, o Linux.
- Imágenes locales de los commits candidatos, construidas con:
  - `bash infra/build-images.sh ef1cd6a api` → `mirubro-api:ef1cd6ab9032`;
  - en el repo agenterecep: `agenterecep:501b0aa43198` y `agenterecep-migrate:501b0aa43198`.
- Para `upgrade-check.sh`, además: `mirubro-api:11bbcfe1dd63` y `agenterecep[-migrate]:562c03808456`.

## Secuencia reproducible

```bash
Q="bash infra/qa-prod14/qa.sh"
$Q images                     # capa QA con el parche fiscal (bloqueante B-01; no es producto)
$Q up                         # gen-runtime.sh (secretos, CA de prueba) + migraciones + servicios
$Q fresh                      # opcional: bases limpias + semilla + agente + C vinculado (plataforma)
$Q driver net_check.py        # aislamiento de red
$Q flags whatsapp
$Q driver e2e_smoke.py
$Q driver e2e_whatsapp.py
$Q driver e2e_reconnect.py; $Q driver e2e_reconnect2.py
$Q driver openai_payload.py
# privacidad, etapa 1 (consulta)
$Q flags consulta
$Q driver privacy.py prep; $Q driver privacy.py consulta; $Q driver privacy.py meta_b
# privacidad, etapa 2 (ejecución sobre datos ficticios)
$Q flags ejecucion
$Q driver privacy.py ejecucion; $Q driver privacy.py ejecucion_d
$Q driver privacy_replay.py
$Q dc stop bot; $Q driver privacy.py parcial_exec
QA_MON_STAGE=parcial $Q shell-script monitoring.py
$Q dc start bot; $Q driver privacy.py parcial_retry
# backup / restauración / reaplicación con el corte original
bash infra/qa-prod14/backup-rehearsal.sh
# monitoreo
QA_MON_STAGE=base $Q shell-script monitoring.py
$Q driver revoke_c.py; QA_MON_STAGE=credencial $Q shell-script monitoring.py
# violación controlada: ver docs §4.5 (INSERT con session_replication_role=replica como superusuario)
QA_MON_STAGE=violacion $Q shell-script monitoring.py
QA_MON_STAGE=recuperacion $Q shell-script monitoring.py
$Q driver escalate.py; $Q dc stop mr-worker mr-beat; $Q shell-script escalate_shell.py; $Q dc start mr-worker mr-beat
$Q dc stop bot; $Q driver webhook_down.py down; $Q dc start bot; $Q driver webhook_down.py up
# migraciones y roles (servidores y redes propios, descartables)
bash infra/qa-prod14/upgrade-check.sh
bash infra/qa-prod14/roles-rehearsal.sh
$Q down                       # baja y borra los volúmenes del proyecto
```

Los resultados quedan en `.runtime/evidence/` (`*.log` con líneas `OK`/`FALLA` y un JSON por etapa).

## Piezas

| Archivo | Qué hace |
|---|---|
| `docker-compose.yml` | MR (api, worker, beat), bot, dos PostgreSQL, Redis, mailpit, edge, mock y driver; red `qa-internal` sin salida |
| `gen-runtime.sh` | Secretos HMAC, app secret y claves de prueba; CA y certificados del borde; `.env` de ambos sistemas |
| `edge/nginx.conf` | TLS de prueba para `graph.facebook.com`, `api.openai.com`, `recepcionista.qa.test` y `api.qa.test` |
| `mock/mock_meta_openai.py` | Graph API y Responses API simuladas; control en :8081 (`/captured`, `/revoke`, `/fail`, `/reset`) |
| `patches/` | Capa QA de las migraciones fiscales (B-01) y la corrección propuesta como parche independiente |
| `driver/` | Pruebas (Python, `qa_lib.py`) y scripts que corren dentro de `manage.py shell` |
| `driver/restore_reapply.py` | **Solo QA**: reaplicación con el corte original desde el registro firmado (base para B-02) |
| `upgrade-check.sh` | Upgrade prod → candidato y revert, MR y bot |
| `roles-rehearsal.sh` | Roles PR 4.1 §6.3 en un servidor `roles-pg` propio |
| `backup-rehearsal.sh` | Backup → eliminación → registro → restauración → reaplicación → verificación |

Frontend real: la configuración `qa-prod14-web` de `.claude/launch.json` corre `next dev --webpack -p 13000` contra `http://localhost:18000`. El botón de Embedded Signup no funciona sin el SDK real de Facebook, y no se simula.
