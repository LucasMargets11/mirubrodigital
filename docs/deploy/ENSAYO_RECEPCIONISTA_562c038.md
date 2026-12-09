# Ensayo local: candidata del recepcionista `562c038` + Mi Rubro (2026-12-08)

Ensayo en una PC de desarrollo (x86_64, Docker Desktop 29.8.2), **sin producción**:
sin push, merge ni despliegue, sin cambios en EC2 y sin respaldo productivo. Redes
Docker internas (sin salida a Internet), bases descartables, credenciales ficticias
generadas al azar. Entorno eliminado al terminar; quedan solo las imágenes.

## Versión candidata

Entre el commit validado `1490329` y `562c038` hay 9 commits lineales (sin merges):

| Commit | Tipo | Contenido |
|---|---|---|
| `ab42108`, `9b2bc2e` | docs | PROD-13A.2, PROD-13B |
| `990b338` | **funcional** | JSON del webhook hasta 3 MiB (`app.useBodyParser`, conserva `rawBody` para la firma); urlencoded sigue en 100 KiB |
| `e7c23c3` | docs | PROD-13C |
| `1014d61` | **funcional** | Producción rechaza secretos inseguros (placeholder `<...>`, verify token < 32, `WHATSAPP_ACCESS_TOKEN` global, `OPENAI_BASE_URL` ajena), sin eco de valores; verify token comparado en tiempo constante. Tests y smoke actualizados |
| `360e4a7`, `c30707b`, `c807b26`, `562c038` | docs | PROD-13D, 13E, 13E.1, 13F |

`1014d61` incluye `990b338` (es su ancestro). No hay otros cambios funcionales
(`.env.example` solo cambia comentarios). Candidata: **`562c03808456f6e09f57870151ed373df3867e2c`**.
`1490329` y sus imágenes (`agenterecep:149032925025` `sha256:ad6b3e68…`,
`agenterecep-migrate:149032925025` `sha256:c1420a6d…`) se conservan como referencia.

## Imágenes

Construidas con `ops/prod-image/build.sh` de la rama local del bot `ops/build-amd64`
(`b063642`, sobre `562c038`: fija `linux/amd64`, `git archive` sin conversión de fin de
línea, no sobrescribe una etiqueta existente y comprueba la plataforma). El contenido de
las imágenes es el de `562c038`.

| Imagen | ID | Plataforma | Revisión |
|---|---|---|---|
| `agenterecep:562c03808456` | `sha256:2f06bac681671c773ba5dcaffd311a07e97f0f22343671878c1be101c79737b8` | linux/amd64 | `562c038…` |
| `agenterecep-migrate:562c03808456` | `sha256:c3fa44b29ec09b42dd997522b5cff78d9fce44d73af15e98307ab90c310550e9` | linux/amd64 | `562c038…` |

Build en serie: 113 s en total y +547 MB en la VM de Docker (pico 1296 MB). Reutilizó la
caché de dependencias del build de `1490329` (mismo `package-lock.json` y `prisma/`); un
build sin caché tomó 400 s y +693 MB el 2026-12-07.

## Infraestructura usada

Mi Rubro: imagen `mirubro-api:8a8deda0c1fc` e `infra/` de la rama
`fix/api-image-pricing-json` en **`a3650e491b872dddb24fac55d456aac52607740c`**, que
incluye la ruta exacta de autorización de IA en el Caddyfile (`199161d`), el `/data`
de Caddy corregido, la verificación de plataforma en `deploy.sh` y PROD-13B con el build
fuera del EC2. Medición de IA **encendida** en Mi Rubro y en el bot. Override de ensayo
igual al del 2026-12-07 (simulador HTTPS de Meta y OpenAI en lugar del egress; CA de
ensayo agregada al bundle del bot; todas las redes internas).

## Aviso de Caddy sobre `/data`

Caddy corre con el uid dueño de las claves (1000) y `/data` era un `tmpfs` de root con
modo 755. Con `auto_https off` igual usa su almacenamiento: al arrancar intenta crear
`/data/caddy/instance.uuid`, `last_clean.json` y `locks/` (limpieza del almacenamiento
TLS). Fallaba con `mkdir /data/caddy: permission denied` y un error
`could not clean default/global storage`. No afectaba las rutas, pero era un error en
cada arranque. `/config` no se escribe (`persist_config off`).

Corrección: `/data` como `tmpfs` de 1 MB, dueño `RECEPCIONISTA_TLS_UID:GID`, modo 0700.
Caddy sigue sin root, con `cap_drop ALL` y filesystem de solo lectura. Resultado: sin
avisos ni errores de almacenamiento (queda solo `admin endpoint disabled`, esperado).

## Resultados

| Prueba | Resultado |
|---|---|
| `smoke.sh 562c03808456` | **27/27** (incluye rechazo de placeholder, verify token corto, `WHATSAPP_ACCESS_TOKEN` global, `OPENAI_BASE_URL` ajena y ningún secreto ficticio en el log) |
| Tests unitarios de las correcciones (`env.validation`, `http-body-parsing`, `mirubro-config.util`) y `tsc` | 67/67, OK con Node 22 local; repetidos el 2026-12-08 con Node 24.23.0 (etapa `build` de la imagen, mismo commit, sin red): 67/67 |
| Verificación del webhook (GET por Caddy :8480) | Token exacto: 200 con el challenge. Mismo largo distinto, un carácter de más, prefijo o sin token: 403. El token no aparece en logs de Caddy ni del bot |
| Lote de Meta | 3 mensajes de 3 personas + 2 estados en un POST: `processedMessages 3, processedStatuses 2`, 3 primeros contactos, 3 respuestas |
| Límite de tamaño (3 MiB = 3 145 728 bytes) | Por Caddy y directo al bot: 3 145 000 bytes → 200; 3 146 000 y 3 300 000 → 413. Referencia `1490329` directo: 200 KB → 413 |
| Derivación | Sync antes del modelo, autorización de IA permitida/reutilizada, despedida fija, bot pausado, aviso en Mi Rubro |
| Toma, respuesta humana, devolución | Toma `applied`; mensaje de recepción enviado una vez; mensaje del paciente con el chat tomado: sin modelo ni respuesta; devolución `applied` y el bot vuelve a responder |
| Duplicados | El mismo `wamid` reenviado 2 veces: ignorado (1 modelo, 1 envío) |
| Aislamiento entre negocios | Mismo teléfono a A y a B: conversaciones y leads distintos; prompt solo del negocio del canal; cada envío con el token de su negocio. Negocio cruzado: 409; canal inexistente: 403; firmas inválidas en ambos sentidos: 401; recepción de B sobre lead de A: 404 |
| Error del proveedor (OpenAI 500) | `agent_error`, un único mensaje de inconveniente, sin reintentos en cascada |
| Datos personales y secretos en logs | 0 teléfonos, textos, token de Meta, clave de OpenAI o verify token en bot, TLS, API y worker |
| Recursos en reposo | bot 73 MB, base del bot 48 MB, TLS 12 MB |

## Comportamiento actual: cupo consumido aunque falle el modelo

El bot pide la autorización de uso a Mi Rubro **antes** de llamar al modelo, y Mi Rubro
cuenta la conversación al autorizarla. Si después el modelo falla (en el ensayo, un 500
de OpenAI), esa conversación ya consumió su unidad del cupo mensual (en el ensayo, el
negocio B quedó en 2/300 con una de las dos conversaciones fallida). Se registra como
**comportamiento actual y decisión de producto pendiente** (por ejemplo: no contar una
conversación sin ninguna respuesta del modelo, o devolver la unidad). No se cambió la
política en este bloque.

## Pendiente con proveedores reales

- Meta: entrega real de mensajes (incluida la normalización `549…`→`54…`), estados
  sent/delivered/read, ventana de 24 h, reintentos y lotes reales, verificación del
  webhook público a través del nginx del host con certificado público.
- OpenAI: respuestas, latencia y errores reales del modelo.
- Egress real por SNI hacia Meta y OpenAI (en el ensayo lo reemplaza el simulador).
- Tokens permanentes de WhatsApp por comercio y alta real de canales.

Pendiente de este lado: decidir la política de cupo ante fallas del modelo; publicar la
rama del bot con el cambio de `build.sh` (hoy solo local); ensayo de migración de Mi Rubro
sobre una copia restaurada de producción.
