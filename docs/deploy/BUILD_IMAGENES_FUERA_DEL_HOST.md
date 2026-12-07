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

## Despliegue por imágenes (resumen; el procedimiento completo va en el runbook del corte)

```bash
COMPOSE="docker compose -f infra/docker-compose.yml -f infra/docker-compose.images.yml"
export MIRUBRO_API_IMAGE=mirubro-api:<sha12> MIRUBRO_WEB_IMAGE=mirubro-web:<sha12>
$COMPOSE stop celery-beat celery-worker
$COMPOSE --profile migrate run --rm --no-deps migrate        # una sola vez
$COMPOSE up -d --no-build api web celery-worker celery-beat
```

Antes: retaguear las imágenes en servicio, respaldar la base y verificar los IDs cargados.
`api` ya no migra al arrancar ni al reiniciarse.
