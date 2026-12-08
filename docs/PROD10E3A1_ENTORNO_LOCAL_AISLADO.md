# PROD-10E3A.1 — Entorno local aislado de Mi Rubro (E1, E2, E3)

Fecha: 2026-11-30. Rama `feat/recepcionista` (base `287e3c8`).
Sin cambios de código funcional ni de Meta:
- no se creó superadmin, no se activó atención, no se vinculó WhatsApp;
- nada se expuso públicamente: todos los puertos están en `127.0.0.1`.

## 1. Cambios

| Qué | Dónde | Detalle |
|---|---|---|
| Copia de `.env` | `mirubrodigital-release/services/api/.env`, `apps/web/.env` | Copiados del checkout principal por script, sin imprimir valores. Los originales siguen intactos (sha256 sin cambios). Los dos están ignorados por git (`**/.env`) |
| `WHATSAPP_LINK_AGENT_INSTANCE_ID` (E3) | Copia de la rama | Se toma de `MIRUBRO_AGENT_INSTANCE_ID` del bot; igualdad verificada |
| `MFA_ENCRYPTION_KEY` | Copia de la rama | Clave Fernet nueva (32 bytes aleatorios), generada sin imprimirse |
| Override de Compose (E1) | `D:\Usuario\Desktop\mirubro-local-e3a\docker-compose.isolated.yml`, fuera del repo | Reutiliza `infra/docker-compose.yml` de la rama. Cambia solo nombres de contenedor (`mirubro-e3a-*`), puertos (`127.0.0.1:8010` API, `127.0.0.1:3010` web) y orígenes (`FRONTEND_URL`, `ADMIN_FRONTEND_URL`, CORS, CSRF) |
| Variables de interpolación | `D:\Usuario\Desktop\mirubro-local-e3a\compose.env` | Solo `NEXT_PUBLIC_API_URL` y `NEXT_PUBLIC_BASE_URL`, sin secretos |
| Proyecto aislado | `-p mirubro-e3a` | Red `mirubro-e3a_default` y volumen `mirubro-e3a_postgres_data`, propios; no se comparten con el proyecto `infra` |
| Respaldo | `D:\Usuario\Desktop\mirubro-local-e3a\backups\mirubro_infra_20261130.dump` (`-Fc`) y `.sha256` | 1.500 entradas en el TOC; sha256 verificado antes de restaurar |
| Migraciones (E2) | Base aislada | Con el entrypoint existente: `docker compose … run --rm --no-deps api migrate`. Aplicó las 38 pendientes y pasaron los post-checks. Log en `mirubro-local-e3a\migrate_20261130.log` |

Comando base, que se reutiliza para operar el entorno, desde `mirubrodigital-release/infra`:

```
docker compose -p mirubro-e3a --env-file D:/Usuario/Desktop/mirubro-local-e3a/compose.env -f docker-compose.yml -f D:/Usuario/Desktop/mirubro-local-e3a/docker-compose.isolated.yml <subcomando>
```

## 2. Validaciones automáticas

| Validación | Resultado |
|---|---|
| Restauración fiel | 143 tablas y 1.152 filas. **Digest de contenido por tabla idéntico** entre la base original y la restaurada (antes de migrar) |
| Migraciones | `migrate --check` = 0, plan sin pendientes y `makemigrations --check` = 0 |
| `manage.py check` | Sin problemas |
| Servicios | `api` (healthy en `/api/v1/health/`: 200), `celery-worker`, `celery-beat`, `postgres` (healthy), `redis` (healthy) y web. `/admin` redirige a `/admin/login` (200). 0 errores en los logs de API y Celery |
| Instancia del agente | Se conserva: 1 instancia habilitada, igual a la del bot e igual a `WHATSAPP_LINK_AGENT_INSTANCE_ID` |
| Credencial HMAC | Se conserva: 2 activas, y la `key_id` y el secreto del bot coinciden con una (comparación booleana tras descifrar) |
| `MFA_ENCRYPTION_KEY` | Configurada; bootstrap habilitado |
| Historia del número de prueba | 0 canales con ese Phone Number ID o esa WABA. Hay 2 canales antiguos de otras pruebas y 0 autorizaciones |
| **Base original intacta** | Esquema idéntico al respaldo tomado antes de cualquier cambio (sha256 de `pg_dump -s` contra `pg_restore -s` del respaldo), digest de contenido sin cambios y `django_migrations` sin cambios (234). Contenedor original detenido, como estaba |
| `.env` fuera de git | `git check-ignore` positivo en los dos; `git status` limpio para ambos |
| Contenedores del proyecto original | Ninguno en ejecución |

**Nota de método:** el `pg_dump` en texto plano de PostgreSQL 16.15 incluye un token aleatorio (`\restrict`), y al restaurar se reescribe el texto de los índices parciales. Por eso la igualdad de datos se valida con un digest de contenido por tabla, y la del esquema contra el propio respaldo.

## 3. Hallazgo: la imagen de producción de la web no compila

- **El build de `web` (Dockerfile) falla en el type-check de `next build`:**
  - `src/components/admin/admin-whatsapp-channel-actions.tsx(159,46)`, TS2322;
  - en la llamada `run(kind, () => kind === 'revoke' ? revoke…() : deactivate…())`, la unión de promesas no se infiere.
- **Con las dependencias bloqueadas por `pnpm-lock.yaml`, `tsc --noEmit` da 0 errores.** El Dockerfile hace `npm install` sin lockfile (solo hay `pnpm-lock.yaml`), así que resuelve otras versiones de dependencias. Es el mismo TypeScript 5.9.3, pero otras librerías y otra inferencia.
- **Impacto:**
  - el código de 10D3 rompe el build de la imagen de producción de la web;
  - el Dockerfile tampoco es reproducible.
  - En local no bloquea: la web se levantó con el método existente (`next dev` en `node:20-alpine` con el `node_modules` del lockfile, contenedor `mirubro-e3a-web-dev`, `127.0.0.1:3010`).
- **Corrección propuesta, fuera de este slice (código funcional):**
  - tipar explícitamente el genérico de `run` en esa llamada;
  - y/o que el Dockerfile instale con el lockfile.

## 4. Bloqueantes restantes

| # | Bloqueante | Estado |
|---|---|---|
| E1 | Entorno de la rama | **Resuelto** (aislado, puertos 8010/3010) |
| E2 | Migraciones | **Resuelto** (0 pendientes) |
| E3 | `WHATSAPP_LINK_AGENT_INSTANCE_ID` | **Resuelto** |
| E4 | Superadmin y enrolamiento MFA | **Pendiente**: la clave MFA ya está; falta crear el superadmin (fuera de alcance) |
| E5 | Comercio con Recepcionista vigente y configuración | **Pendiente** (requiere superadmin) |
| W1 | Build de producción de la web (sección 3) | **Pendiente**: no bloquea en local; sí bloquea un despliegue |
| B-1…B-6 | Bot, túnel, pago (10E3A) | Sin cambios |

**Observaciones:**
- `celery-beat` corre contra la base aislada. Las tareas que llaman al bot (`host.docker.internal`) fallan en silencio mientras el bot no esté levantado.
- Con este entorno, la URL local de Platform Admin es `http://localhost:3010/admin`.

## 5. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
