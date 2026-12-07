# Ensayo local: imagen API autocontenida (6666d42)

Fecha: 2026-12-07. Máquina de build local (x86_64, Docker Desktop/WSL2, Docker 29.8.2,
buildx 0.37.2). Sin contacto con producción, sin push ni despliegue.

## Imagen

| | |
|---|---|
| Commit | `6666d42dd2fe3dc72fcc0836dfaac518d84a9c33` (rama local `fix/api-image-pricing-json`, sobre `6a46649`) |
| Etiqueta | `mirubro-api:6666d42dd2fe` (nueva; la de `6a46649` no se reutilizó) |
| ID | `sha256:05e51c8c9e3ff65aea938b996f931888f9dd7f90bef94ca720d163da3436e1c6` |
| Plataforma | linux/amd64 |
| Tamaño | 470 MB |
| Comando | `bash infra/build-images.sh 6666d42dd2fe3dc72fcc0836dfaac518d84a9c33 api` |
| Duración | 42 s, con caché de capas (apt y pip idénticos a la imagen de `6a46649`, medida sin caché: 110 s y +455 MB) |
| Memoria | +130 MB sobre la base de la VM (muestreo de `/proc/meminfo` cada 2 s; no comparable con un build sin caché) |

## Comprobaciones

| Prueba | Resultado |
|---|---|
| sha256 de `generated/pricing.json` en el commit | `4557d381f0151bfe9f37a97b8bdd4e2afe0fdcebbb2c608a985346c8c1a954c7` |
| sha256 de `/app/generated/pricing.json` en la imagen | igual |
| label `mirubro.pricing_json_sha256` | igual |
| Montajes en api, worker y beat | **0** (ni `generated/` ni código del host) |
| Red | `--internal`, sin salida a internet (comprobado) |
| Configuración | ficticia; email, Mercado Pago, agente e IA desactivados |
| `manage.py check` | sin errores |
| `check --deploy --fail-level ERROR` | 0 errores (avisos esperables por cookies no seguras del ensayo) |
| Migraciones al arrancar | ninguna: no existe `django_migrations`, 286 pendientes, 0 aplicadas, sin «Applying migrations» en el log |
| `GET /api/v1/health/` | 200, base y Redis ok |
| `canonical_pricing._PRICING_JSON_PATH` | `/app/generated/pricing.json` |
| Celery worker `inspect ping` | 1 nodo |
| Celery beat | en marcha, 0 reinicios (con `6a46649` sin montaje fallaba con `FileNotFoundError: pricing.json`) |
| Memoria en reposo | api 315 MB (4 workers), worker 232 MB, beat 109 MB |

`docker compose config` del compose base y del overlay `docker-compose.images.yml` se validó
con archivos `.env` ficticios: el overlay no tiene `build:` ni montajes de `generated/`, usa
una sola imagen de API y deja `migrate` detrás del perfil `migrate`.

## Pendiente: no es una validación del recepcionista

Esta prueba cubre solo Mi Rubro (API, worker, beat). **No** valida el recepcionista:
- Faltan las imágenes `agenterecep:<sha12>` (runtime) y `agenterecep-migrate:<sha12>`
  del repositorio `agenterecep` (commit validado `14903292502599932ac498ebdcb308b3b9b4e25f`,
  `ops/prod-image/build.sh`), no construidas en este ensayo.
- Falta la prueba conjunta del bot con Mi Rubro (red, TLS interno, credencial del agente,
  migración prisma, webhook).
- Falta la imagen web con los `NEXT_PUBLIC_*` reales (la del ensayo es `-ensayo-no-desplegar`).
- Falta el ensayo de migración sobre una copia restaurada de la base de producción.
