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
  `migrate` de un solo uso con perfil `migrate`). «Sin montajes» vale solo para código y
  `generated/`: el almacenamiento de datos va en volúmenes con nombre (ver «Almacenamiento»).
- La imagen de API crea `/app/media` y `/app/var/beat` con dueño `appuser`, para que un
  volumen con nombre vacío montado ahí quede escribible.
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

## Almacenamiento

### Qué guarda cada pieza (código de esta rama)

| Dato | Dónde | Quién lo usa |
|---|---|---|
| Imágenes públicas (`menu/items`, `menu/categories`, `menu/branding/logos`, `business/logos`, fondos de carteles) | S3 si `AWS_STORAGE_BUCKET_NAME` está definido; si no, `/app/media` | API |
| Facturas (`invoices/`), tesorería (`treasury/…`), `tax_backup/` y QR de propinas (`menu/tips/qr/`) | **siempre** `/app/media` (`FileSystemStorage`) | API escribe; el worker lee los documentos de tesorería |
| Estado de Celery beat | archivo `celerybeat-schedule` | beat |
| Broker y resultados de Celery, caché | Redis `/data` (RDB) | API, worker, beat |
| Base de datos | volumen de PostgreSQL | todos |

### Producción relevada el 2026-12-07 (solo lectura, versión `master` 4c7ebfe)

| Pieza | Estado |
|---|---|
| Bucket S3 | configurado: las imágenes públicas están en S3 (15 referencias en la base, todas a S3) |
| `/app/media` en api, worker y beat | **no existe**; la capa escribible de la API pesa 0 B; ninguna fila referencia archivos en disco |
| Montajes de api, worker y beat | solo `generated/` en solo lectura; **ningún volumen para `/app/media`** |
| Celery beat | `/app/celerybeat-schedule` en la **capa escribible** del contenedor (32 KB) |
| Redis | volumen **anónimo** en `/data` (116 KB), RDB activo (`save 3600 1 300 100 60 10000`), AOF apagado; cola `celery` vacía al relevar |
| PostgreSQL | volumen con nombre `infra_postgres_data` (76 MB) |
| Otros volúmenes | dos volúmenes anónimos **sin contenedor** (uno de 680 MB, otro de 8 KB): origen sin identificar; no tocar hasta saber qué son |

**Bloqueo de despliegue (vigente en el compose base actual):** cualquier documento que se
suba en producción (facturas, tesorería, `tax_backup`, QR de propinas) queda en la capa
escribible del contenedor de la API, se pierde al recrearlo y el worker no lo ve. Hoy no hay
ninguno, pero puede haberlos el día del corte: hay que volver a contarlos con los escritores
detenidos, inmediatamente antes de reemplazar contenedores.

### Paso a volúmenes con nombre (overlay de imágenes)

El overlay monta `mirubro_media` (api, worker, migrate), `mirubro_beat_state` (beat,
`--schedule /app/var/beat/celerybeat-schedule`) y `mirubro_redis_data` (Redis). Un volumen
nuevo empieza **vacío**: antes de recrear los contenedores hay que copiar lo existente.
Técnica ensayada localmente con datos ficticios (2026-12-07), con escritores detenidos:

1. **Media**: contar y listar con `sha256sum` los archivos de `/app/media` en los
   contenedores actuales de api y worker. Si hay alguno: `docker cp <contenedor>:/app/media/.`
   hacia un contenedor auxiliar sin red que extrae en el volumen nuevo y deja dueño
   `1000:1000`; comparar la lista de hashes de origen y destino (deben ser idénticas).
2. **Redis**: con API, worker y beat detenidos, `SAVE`, detener Redis y copiar `/data` del
   volumen anónimo al volumen nuevo con `cp -a` en un contenedor auxiliar (origen en solo
   lectura); comparar el hash de `dump.rdb` y comprobar una clave tras arrancar.
3. **Beat**: copiar `celerybeat-schedule` al volumen nuevo, o aceptar que beat lo regenere
   (pierde solo la marca de última ejecución de cada tarea; revisar qué tareas correrían
   enseguida).
4. No borrar el contenedor viejo ni el volumen anónimo hasta terminar el corte y la
   ventana de vuelta atrás.

Prueba local (proyecto descartable, red sin salida, datos ficticios): archivo subido por la
API leído por el worker con el mismo hash; tras `up --force-recreate` de redis, api, worker y
beat (contenedores nuevos), el archivo, la clave de Redis y el estado de beat siguen; el
volumen nuevo queda escribible por `appuser`. La copia desde capa escribible y desde volumen
anónimo conservó los hashes.

## Despliegue por imágenes: runbook preparado, NO aprobado ni ejecutado

Desde el 2026-12-08 hay un runbook con comandos exactos, comprobaciones y condiciones de
interrupción, más un manifiesto de entrega. Están **fuera de este repositorio** porque
contienen detalles del servidor de producción. Este documento sigue sin comandos para
producción. El overlay `docker-compose.images.yml` solo resuelve cómo arrancan las
imágenes (API sin migrar, `migrate` de un solo uso).

Lo que el runbook fija y vale en general:
- **Webhooks**: Mercado Pago espera 200/201 en 22 s y, si no lo recibe, reintenta cada 15 min
  (después con intervalos más largos), así que un 503 de mantenimiento es seguro. Mi Rubro
  responde 200 una vez guardada la entrega y reintenta él mismo (`billing.retry_failed_webhooks`).
  Una **redirección no es una respuesta válida**: la URL de notificación tiene que apuntar al
  host que sirve la API sin redirigir. Meta/WhatsApp (bot) reintenta hasta 7 días y puede
  duplicar.
- **Todo `up`/`run` del compose nuevo con `--no-deps` y servicios explícitos**: PostgreSQL
  no se recrea y nada arranca sin pedirlo.
- **Recuperación** = respaldo final + imágenes anteriores + `generated/pricing.json` de la
  versión anterior (las imágenes viejas no lo traen: lo montan del checkout; una imagen vieja
  construida fuera del host necesita ese archivo montado). Nunca `migrate` hacia atrás.
- **Ventana sin pérdida**: termina al habilitar el primer consumidor real (worker, beat o
  bot), aunque nginx siga en mantenimiento (ver el paso 9).
- Antes del corte, `precheck` de la release tiene que pasar: la candidata exige
  `MP_TOKEN_ENCRYPTION_KEY` (`merchant_payments.E001`).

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
4. **Respaldo final y almacenamiento**: con todos los escritores detenidos:
   - `pg_dump` completo, copiado fuera del host, más snapshot EBS.
   - **Ensayo de restauración obligatorio**: restaurar ese mismo archivo en una base
     descartable aislada (no en producción) y comprobar que termina sin errores, que las
     tablas principales tienen los conteos esperados y que `showmigrations` coincide con
     producción. `pg_restore --list` solo prueba que el índice del archivo se puede leer:
     **no** demuestra que restaure. Sin restauración ensayada no se migra.
   - Copia de media, Redis y beat a los volúmenes con nombre (sección «Almacenamiento»),
     con listas de hashes de origen y destino iguales.
5. **Migración, una sola vez**: servicio `migrate` del overlay, con la API y los workers
   detenidos; registrar salida y duración. Si falla: no reintentar a ciegas; decidir entre
   restaurar el respaldo y volver a las imágenes anteriores.
6. **Comprobación de arranque, sin tráfico público y sin procesar tareas reales**:
   - arrancar `api` (no migra) y `web`; comprobar `/api/v1/health/`, `showmigrations` sin
     pendientes y las páginas principales por loopback;
   - **beat sigue detenido**;
   - el worker, si se quiere comprobar, arranca solo contra una cola de verificación que no
     usa la aplicación (no la cola `celery`): `ping` y una tarea inocua; después se detiene.
     Las tareas que hayan quedado en la cola real (paso 3) no se procesan todavía.
7. **Habilitación de tareas** (solo con el paso 6 completo): decidir qué hacer con las
   tareas pendientes en Redis; arrancar `celery-worker` con su cola real y verificar que
   procesa sin errores; recién después arrancar `celery-beat` y revisar qué tareas dispara
   al iniciar.
8. **Reapertura**: retirar el mantenimiento en nginx, verificar webhooks entrantes y vigilar
   memoria y errores.
9. **Vuelta atrás**: lo que decide si se pierde algo no es nginx, sino si ya corrió algún
   escritor o consumidor real después del respaldo del paso 4.
   - **Mientras todos los escritores y consumidores reales sigan detenidos (pasos 5 y 6)**:
     imágenes anteriores retagueadas + restauración del respaldo del paso 4 + volúmenes
     anteriores. Solo en esta ventana no se pierden operaciones, porque nadie escribió
     después del respaldo (la migración y las comprobaciones del paso 6 no cuentan como
     operaciones de negocio; el worker de verificación no toca la cola real). Con 86
     migraciones no hay reversa confiable solo con código.
   - **Desde que se habilitan worker o beat (paso 7), aunque nginx siga en mantenimiento**:
     las tareas pueden haber escrito en la base y producido efectos externos (mensajes,
     correos, llamadas a Mercado Pago u otros proveedores, documentos generados). Restaurar
     el respaldo del paso 4 deshace las escrituras pero **no** los efectos externos. Antes de
     restaurar hay que relevar qué tareas corrieron (logs de worker y beat, resultados en
     Redis) y evaluar sus escrituras y efectos; requiere una decisión explícita.
   - **Después de reabrir (paso 8)**: restaurar el respaldo del paso 4 **borraría todas las
     operaciones nuevas** (ventas, cobros, pagos recibidos por webhook, documentos subidos),
     además de lo anterior. No es una vuelta atrás automática: requiere una decisión
     explícita y un plan de conciliación específico (qué se exporta antes, cómo se
     reingresa, qué se avisa a clientes y proveedores de pago). Preferir corregir hacia
     adelante salvo daño de datos.

Relevado en el servidor (solo lectura, 2026-12-08): nginx y su mantenimiento, cron y
timers, escritores y consumidores, colas y persistencia de Redis, reintentos de webhooks y
origen de los volúmenes anónimos. El detalle está en el material privado. Lo único que queda
para el día del corte es volver a contar los archivos de `/app/media` con los escritores
detenidos.

### Lecciones del 2026-12-08 (ensayos locales, sin tocar producción)

- **Excepción de nginx para el webhook**: va en un `location =` exacto con `proxy_pass`, y
  la redirección del resto va **dentro de `location /`**. Un `return 301` a nivel de `server`
  se ejecuta antes de elegir `location` y anula la excepción. Ensayado con nginx 1.28.3:
  - el POST conserva cuerpo, query y cabeceras;
  - las dos URLs llegan a la misma ruta;
  - en mantenimiento, las dos devuelven 503.
- **`BASE_PUBLIC_URL`** solo arma la `notification_url` de Mercado Pago (suscripciones,
  turnos y propinas), un diagnóstico de billing y un host de `ALLOWED_HOSTS`. Los `back_urls` y
  los enlaces usan `FRONTEND_URL`. Tiene que apuntar al host que sirve la API sin redirigir.
- **Recuperación ensayada de punta a punta** con datos ficticios y red interna. El orden fue:
  1. conciliación si ya corrieron consumidores;
  2. renombrar la base migrada y restaurar el respaldo final;
  3. imágenes anteriores fijadas **por ID** (`docker tag <ID>`), no por etiqueta;
  4. Redis anterior con el volumen elegido explícitamente (override `external`);
  5. api y web verificadas;
  6. estado de beat copiado a su destino, con dueño y hash comprobados, **antes** de arrancarlo;
  7. worker con una tarea controlada verificada en el backend de resultados;
  8. recién entonces beat.
  
  La conciliación compara agregados además de filas por timestamp, porque los borrados no dejan
  timestamp.
- **No reconstruir la versión anterior para un rollback**: con rangos de versión
  (`celery>=5.3,<6.0`), una reconstrucción de hoy resuelve otra versión (celery 5.7.0) y el
  worker no arranca. Solo sirven las imágenes que ya corren, identificadas por ID.
- **Web de producción**: se construye solo con los `NEXT_PUBLIC_*` (públicos por definición),
  verificados en el servidor sin imprimirlos. Durante el build, los hosts de producción se
  resuelven a 127.0.0.1 (`--add-host`), para que `generateStaticParams` no consulte la API real;
  el blog captura el error y no genera páginas estáticas.
  - `--network none` no sirve: `pnpm install` y `next/font/google` necesitan red.
  - La descarga de fuentes de Google falló una vez de forma transitoria; reintentar.
  - Pico medido: unos 2,2 GB por encima de la base de la máquina. Nunca construir en el host.
- **Memoria**: no mezclar consumo observado, límites (techos) y margen del host. La suma de
  techos puede superar la RAM disponible; eso no es consumo, sino riesgo de swap u OOM si todos
  crecen a la vez.
