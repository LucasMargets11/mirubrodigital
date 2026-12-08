# Imágenes construidas fuera del host de producción

El EC2 de producción (t3.small, 2 GB) se quedó sin memoria cada vez que se construyeron
imágenes en el propio host: el `next build` de la web necesita ~2,4 GB por encima de lo que
ya ocupa el sistema (medido en un ensayo local de 6a46649). Este procedimiento construye
afuera y despliega imágenes identificadas por commit e ID.

## Qué cambió

- `services/api/Dockerfile` (target `runtime`): incluye `generated/pricing.json` en
  `/app/generated/pricing.json`. Llega por el contexto de build con nombre `generated`
  (solo ese directorio, no el repositorio entero). Si falta el contexto, el build falla.
- `infra/docker-compose.yml`: api, celery-worker y celery-beat pasan
  `additional_contexts: generated: ../generated` y **ya no montan** `../generated`
  (el montaje tapaba el contenido de la imagen). El flujo de build en el host sigue funcionando.
- `infra/docker-compose.dev-backup.yml` (desarrollo, código montado): **sin cambios**; sigue
  montando `../generated` porque monta `services/api` entero sobre `/app`.
- `infra/docker-compose.images.yml`: overlay para desplegar por imágenes (sin `build:`,
  `pull_policy: never`, una sola imagen de API, API sin migrar al arrancar, servicio
  `migrate` de un solo uso con perfil `migrate`).
- `infra/build-images.sh`: build desde `git archive` del commit, de a una imagen.

`pricing.json` se genera a mano con `npx tsx apps/web/src/lib/pricing/export-json.ts` y se
versiona; el build no lo regenera ni descarga precios: usa el archivo del commit. Ningún
otro archivo de `generated/` se usa en tiempo de ejecución.

## Construcción (máquina de build, x86_64)

```bash
bash infra/build-images.sh <commit> api
bash infra/build-images.sh <commit> web <archivo-next-public>   # o --ensayo para pruebas
```

- `mirubro-api:<sha12>`: labels `org.opencontainers.image.revision=<sha completo>` y
  `mirubro.pricing_json_sha256=<sha256 del blob del commit>`.
- `mirubro-web:<sha12>`: los `NEXT_PUBLIC_*` quedan fijos en el build. El archivo tiene líneas
  `CLAVE=valor` y solo acepta las claves del Dockerfile. `NEXT_PUBLIC_SITE_URL` no es un
  argumento del Dockerfile: cae a `https://www.mirubro.com`.
- Con `--ensayo` la web sale como `mirubro-web:<sha12>-ensayo-no-desplegar`
  (`mirubro.desplegable=false`): no se despliega.
- Registrar el ID (`docker image inspect -f '{{.Id}}'`) de cada imagen.

## Comprobación de pricing.json en la imagen

```bash
git cat-file blob <commit>:generated/pricing.json | sha256sum
docker run --rm --network none --entrypoint sha256sum mirubro-api:<sha12> /app/generated/pricing.json
```

Ambos valores, y el label `mirubro.pricing_json_sha256`, deben coincidir.

## Despliegue por imágenes: RUNBOOK PENDIENTE

**No hay todavía un procedimiento de corte aprobado. Este documento no contiene comandos
para producción.** El overlay `docker-compose.images.yml` solo resuelve cómo se arrancan
las imágenes (API sin migrar, `migrate` de un solo uso); no define el corte.

El runbook del corte tiene que cubrir, en este orden, y cada punto con su verificación:

1. **Preparación sin corte**: imágenes cargadas con `docker load` y sus IDs verificados;
   imágenes en servicio retagueadas (no se borra ninguna); ensayo previo de migración sobre
   una copia restaurada de la base, con duración y memoria medidas.
2. **Mantenimiento y cierre de escrituras**: la aplicación **no tiene modo mantenimiento**.
   Hay que definir cómo se corta el tráfico en el nginx del host (fuera del repositorio):
   página de mantenimiento para la web y respuesta 503 para `/api/`, incluidos los webhooks
   entrantes. Mercado Pago reintenta las notificaciones rechazadas; confirmar su ventana de
   reintentos antes de fijar la duración máxima del corte.
3. **Drenaje y detención de todos los escritores**:
   - `api` (gunicorn: esperar las solicitudes en curso, `--timeout 120`), incluido
     `POST /api/v1/billing/mercadopago/webhook`, los callbacks OAuth de Mercado Pago del
     negocio y los endpoints del agente (`/api/v1/integrations/agent/`, `/api/internal/…`);
   - `celery-beat` primero (deja de encolar) y `celery-worker` después, sin tareas en curso;
     decidir qué hacer con las tareas que queden en Redis;
   - `web` (no escribe en la base, pero sus acciones pasan por la API);
   - si el recepcionista está desplegado: el bot y su webhook de Meta, y los timers
     `mirubro-recepcionista-*` (backup, monitor, pull);
   - cualquier `cron`, timer o script del host que hoy no está documentado: **relevarlo en el
     servidor antes de escribir el runbook**.
4. **Respaldo final**: con todos los escritores detenidos, `pg_dump` completo, copiado fuera
   del host y verificado (restauración de prueba o `pg_restore --list` y tamaño), más snapshot
   EBS. Sin respaldo verificado no se migra.
5. **Migración, una sola vez**: servicio `migrate` del overlay, con la API y los workers
   detenidos; registrar salida y duración. Si falla: no reintentar a ciegas; decidir entre
   restaurar el respaldo y volver a las imágenes anteriores.
6. **Arranque y comprobación sin tráfico público**: `api` (sin migrar), `celery-worker`,
   `celery-beat`, `web`; `/api/v1/health/`, `showmigrations` sin pendientes, `ping` de Celery,
   páginas principales vía loopback.
7. **Reapertura**: retirar el mantenimiento en nginx, verificar webhooks y tareas programadas,
   y vigilar memoria y errores.
8. **Vuelta atrás**: imágenes anteriores retagueadas + restauración del respaldo del paso 4
   (con 86 migraciones no hay reversa confiable solo con código).

Pendiente de relevar en el servidor (solo lectura) para completar el runbook: configuración
de nginx y cómo poner mantenimiento, crontab y timers del host, colas de Redis, ventana de
reintentos de los webhooks.
