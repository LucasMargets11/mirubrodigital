# PROD-10E4B — Exposición segura del webhook

Fecha: 2026-11-30.
- Bot `1f4b2d6` y Mi Rubro `c98554c`, sin cambios de código.
- Entorno aislado `mirubro-e3a` / `agenterecep-e4a`.
- Toda la infraestructura nueva es local y está **fuera del repositorio** (`D:\Usuario\Desktop\mirubro-local-e3a\bot-e4a\`).
- Se mantienen `NODE_ENV=production`, TLS interno estricto, HMAC, `BOT_ENABLED=false` y la atención del comercio 7 pausada.
- **El callback de Meta no se modificó.** No se suscribió la WABA ni se tocó producción.

## 1. Topología

```
Internet ──HTTPS──> ngrok (e4a-ngrok, red e4a-edge)
                       │ http
                       ▼
                 e4a-caddy :8080 ── solo GET/POST /webhooks/whatsapp ──> bot-e4a-run:3001
                 (e4a-edge + e4a-internal)      todo lo demás: 404, cuerpo máximo 1 MB
                 e4a-caddy :443 (mirubro-api.e4a.internal, CA local) ── solo desde e4a-internal ──> api:8000
                                                                     desde e4a-edge: 403

bot-e4a-run (SOLO e4a-internal, internal=true, sin salida directa)
   ├─ https://mirubro-api.e4a.internal  -> Caddy -> Mi Rubro aislado (HMAC)
   └─ graph.facebook.com / api.openai.com  -> alias de red de e4a-egress (passthrough TLS por SNI)
                                              -> Internet solo para esos dos nombres
```

| Componente | Reutilización |
|---|---|
| ngrok | Imagen `ngrok/ngrok` del compose de Mi Rubro, con la configuración local existente del administrador (`ngrok.yml`, montada en solo lectura; el token nunca se leyó ni se imprimió). `--inspect=false`, sin puertos publicados |
| Caddy | El mismo `e4a-caddy` de 10E4A.1, con un sitio adicional `http://:8080` solo para el webhook. El sitio interno de la API ahora acepta **solo** el rango de `e4a-internal` (172.25.0.0/16) |
| Salida controlada | `e4a-egress` (`nginx:alpine`, módulo `stream` con `ssl_preread`) es el único componente nuevo. Es necesario porque una red Docker con salida **no restringe destinos**, y el bot (Node `https` y SDK de OpenAI) no admite proxy sin cambiar código |

**Cómo funciona la salida controlada:**
- El bot sigue en una red `internal` (sin ruta a Internet).
- En esa red, `graph.facebook.com` y `api.openai.com` **resuelven a `e4a-egress`**, que reenvía TCP 443 solo si el SNI es uno de esos dos y corta el resto.
- **No termina TLS:** el bot valida el certificado real del destino.

## 2. Callback de Meta

- **Actual** (GET `/{APP_ID}/subscriptions`): `https://hopeless-janean-impuissant.ngrok-free.dev/webhooks/whatsapp`, objeto `whatsapp_business_account`, activo, con `messages`.
- **Se puede reutilizar:** es el dominio estático de desarrollo de la **misma cuenta de ngrok**. El túnel se levantó con `--url` sobre ese dominio y quedó asignado. La ruta coincide con la del bot.
- **URL definitiva:** `https://hopeless-janean-impuissant.ngrok-free.dev/webhooks/whatsapp`.

## 3. Validaciones automáticas

| Validación | Resultado |
|---|---|
| HTTPS público | La URL anterior responde por HTTPS (certificado de ngrok) |
| Challenge válido | 200 y devuelve el `hub.challenge` |
| Challenge inválido | Token incorrecto: 403. Modo `unsubscribe`: 403. En ningún caso devuelve el challenge |
| Firmas | Sin `X-Hub-Signature-256`: 401. Firma incorrecta: 401. Firma válida de otro cuerpo: 401. Firma válida con `entry: []`: 200 (sin efectos) |
| Rutas restringidas (públicas) | `GET /health`, `GET /`, `POST /dev/openai/agent-test`, `POST /integrations/mirubro/…/messages`, `…/takeover`, `/api/v1/…`, `/webhooks/whatsapp/extra`, `…/../health` y `PUT /webhooks/whatsapp`: **404**. Cuerpo de 2 MiB: rechazado (conexión cortada al superar 1 MB) |
| Bases e internos desde la red pública (`e4a-edge`) | `bot-e4a-postgres`, `mirubro-e3a-postgres`, `mirubro-e3a-redis`, `mirubro-e3a-api`, `api` y `bot-e4a-run`: **no alcanzables**. Solo se alcanza Caddy; su sitio interno responde **403** desde ahí (200 desde la red interna). Puertos publicados: solo `127.0.0.1` (API 8010, web 3010, base del bot 5434) |
| Salida controlada (solo handshake TLS, sin peticiones HTTP) | `api.openai.com` y `graph.facebook.com`: handshake OK con certificado válido (`api.openai.com`, `*.facebook.com`). SNI `example.com` o `evil.example` por la pasarela: **rechazado**. `example.com` directo: sin ruta. `1.1.1.1:443` directo: red inalcanzable |
| Conectividad interna y multicomercio | Bot en production con `root.crt`: credencial del comercio 7 OK (token igual por sha256, redactado), configuración `paused` v6, mismo número con otro comercio `business_mismatch`, número desconocido `forbidden` |
| Sin OpenAI ni envíos de WhatsApp | El log de la pasarela registra **7 conexiones**, todas de las comprobaciones de handshake de arriba. **Ninguna del bot**: sin llamadas al modelo ni envíos a Graph. `BOT_ENABLED=false` y configuración pausada |
| Secretos en logs | 0 apariciones (token de WhatsApp, App Secret, authtoken de ngrok, secretos HMAC y de takeover, clave de conversación, clave de OpenAI, verify token y URL de la base) en los logs del bot, ngrok, Caddy, la pasarela y la API |

## 4. Pasos para el administrador (configurar el callback personalmente)

El túnel `e4a-ngrok` y el bot `bot-e4a-run` quedan **en ejecución** para que Meta pueda verificar.

1. En **developers.facebook.com → la app central → WhatsApp → Configuración**, sección **Webhook**:
   - **URL de devolución de llamada:** `https://hopeless-janean-impuissant.ngrok-free.dev/webhooks/whatsapp` (es la actual; no hace falta cambiarla).
   - **Token de verificación:** el valor de `WHATSAPP_VERIFY_TOKEN` del `.env` del bot (el del worktree `agenterecep-lead-handoff`). Copialo vos desde el archivo, sin pegarlo en el chat.
   - Pulsá **«Verificar y guardar»**. Meta hace el GET de challenge contra el túnel y debe responder OK. Si falla, el token de Meta no coincide con el del bot.
2. En **Campos del webhook**, confirmá que `messages` esté suscripto (ya lo está).
3. **No** suscribas la WABA desde el panel: eso es 10E4C, con el flujo 10C2 de Platform Admin.
4. Avisá el resultado (OK o error) para revisar los logs del bot y del túnel.

**Notas:**
- El dominio `ngrok-free.dev` muestra un aviso a navegadores, pero no afecta a Meta.
- Si se detiene el túnel, Meta no podrá entregar eventos. Para levantarlo de nuevo:
  ```
  docker start e4a-caddy e4a-egress bot-e4a-run e4a-ngrok
  ```

## 5. Decisión: PROD-10E4C

**GO condicionado** a:
1. **Verificación del callback por el administrador** (sección 4), con el resultado confirmado.
2. En 10E4C, con autorización explícita:
   - suscribir la app central a la WABA (flujo 10C2 desde Platform Admin);
   - después, decidir la activación controlada (`BOT_ENABLED=true` y atención del comercio 7).
3. **Método de pago de la WABA (141006):** sigue bloqueando la mensajería iniciada por el negocio. Las respuestas dentro de la ventana de 24 horas no dependen de él, según Meta.

Hasta entonces, cualquier mensaje entrante queda **registrado y derivado al equipo**, sin IA ni respuestas automáticas.

## 6. HEAD

- Mi Rubro: el commit de este reporte en `origin/feat/recepcionista`.
- Bot: `1f4b2d6`, sin cambios.
