# Emisión simulada en TusFacturasAPP API DEV: cómo reproducir la prueba

Resultado **simulado, sin validez fiscal**. Una sola solicitud por comprobante, sin reintentos.
Nada de esto toca producción ni enlaza ARCA. Comandos en PowerShell, desde
`services\api` del worktree fiscal.

Prueba realizada: 2026-12-11. Primer envío rechazado (`TFC-8002`, `TFC-6001`, ver
`DIAGNOSTICO_ENVIO_DEV_2026-12-11.md`). Segundo envío `queued` → webhooks `encolado` y `emitido` →
conciliado `issued`, número 1, `fiscal_validity = simulated`.

## 0. Requisitos

- **Archivo privado** `$env:USERPROFILE\Secretos\tusfacturas-dev\credenciales.env`, completado
  por el operador. Claves: `TUSFACTURAS_DEV_APIKEY`, `TUSFACTURAS_DEV_APITOKEN`,
  `TUSFACTURAS_DEV_USERTOKEN`, `TUSFACTURAS_DEV_PUNTO_VENTA`, `TUSFACTURAS_DEV_EMISOR_CUIT` y
  `TUSFACTURAS_DEV_WEBHOOK_TOKEN`. Comprobar sin ver valores:
  `python scripts/check_tusfacturas_dev.py`.
- **Base local** `fiscaldev-db` (Docker, `127.0.0.1:55433`): `docker start fiscaldev-db`, y
  `python manage.py migrate` con las variables del paso 1.
- **ngrok** instalado y con cuenta configurada.
- **Panel del proveedor** (lo verifica el operador; Mi Rubro no puede comprobarlo):
  - plan API DEV activo y sin enlace ARCA;
  - PDV 1 Responsable Inscripto, configurado como **«Productos y servicios»**;
  - URL de webhook guardada en **ese** CUIT + PDV.

## 1. Variables de la sesión (terminal A)

```powershell
$env:DJANGO_DEBUG='True'; $env:DJANGO_SECRET_KEY='solo-dev-local'; $env:POSTGRES_HOST='127.0.0.1'; $env:POSTGRES_PORT='55433'; $env:POSTGRES_DB='mirubro_fiscaldev'; $env:POSTGRES_PASSWORD='solo-dev-local'; $env:FISCAL_DEV_CREDENTIALS_FILE="$env:USERPROFILE\Secretos\tusfacturas-dev\credenciales.env"; $env:FISCAL_DEV_CASH_SAME_DAY_DUE_DATE='true'; $env:FISCAL_DEV_BILLING_PERIOD_ISSUE_DATE='true'
```

Las dos últimas son **reglas de prueba DEV**:
- vencimiento de pago = fecha de emisión (contado);
- período facturado = fecha de emisión.

No son reglas de producción ni sirven para servicios reales. `FISCAL_DEV_EMISSION_ENABLED` **no**
se define aquí: se enciende solo en el comando del envío (paso 5).

## 2. Receptor y túnel (solo el webhook)

Terminal B, el túnel:

```powershell
ngrok http 127.0.0.1:8766 --inspect=false --traffic-policy-file scripts\ngrok-webhook-dev-policy.yml --log=false
```

- `--inspect=false`: ngrok no guarda pedidos, cuerpos ni cabeceras.
- La política corta en ngrok todo lo que no sea `POST /api/v1/fiscal/dev/webhooks/tusfacturas/`.
- La URL pública vigente se lee en `http://127.0.0.1:4040/api/tunnels`. No supongas que la
  anterior sigue funcionando.

Terminal C, el receptor dedicado. Corre con DEBUG=False, una sola ruta, sin admin ni el resto de
la API, y solo contra una base local. No hereda las variables de la terminal A:

```powershell
$env:DJANGO_SECRET_KEY='solo-dev-local'; $env:POSTGRES_HOST='127.0.0.1'; $env:POSTGRES_PORT='55433'; $env:POSTGRES_DB='mirubro_fiscaldev'; $env:POSTGRES_PASSWORD='solo-dev-local'; $env:FISCAL_DEV_CREDENTIALS_FILE="$env:USERPROFILE\Secretos\tusfacturas-dev\credenciales.env"; $env:FISCAL_DEV_WEBHOOK_PUBLIC_HOST='<host de ngrok>'
python manage.py runserver 127.0.0.1:8766 --noreload --settings=config.settings_webhook_dev
```

Comprobaciones:
- desde afuera, `GET /` da 404 y un `POST` a la ruta sin token da 401;
- la URL `https://<host>/api/v1/fiscal/dev/webhooks/tusfacturas/` va en el PDV, con la barra
  final;
- la prueba del panel debe aparecer en `python scripts/tusfacturas_dev_emission.py eventos`.

## 3. Preparar y revisar (sin red)

```powershell
python scripts/tusfacturas_dev_emission.py preparar                      # venta ficticia nueva
python scripts/tusfacturas_dev_emission.py preparar --reemplaza <id>     # misma venta
```

Con `--reemplaza`:
- un **borrador** anterior queda descartado, con motivo y vínculo al nuevo;
- un **rechazado** se conserva intacto y solo se reutiliza su venta.

Revisar en el paquete:
- `fecha_emision_argentina` es la de hoy;
- `emisor_coincide_con_archivo_privado: true`;
- `configuracion_pdv: products_services` y período = fecha;
- `comprobacion_previa: ["ok"]`;
- importe, referencia y `pedido_sha256`.

## 4. Autorizar (sin red; vence a las 2 h, el mismo día argentino)

```powershell
python scripts/tusfacturas_dev_emission.py autorizar --comprobante <id> --sha256 <pedido_sha256> --plan-api-dev-confirmado --arca-no-enlazado --responsable-inscripto --configuracion-pdv-confirmada
```

Las cuatro confirmaciones las da el operador después de verificar el panel; no se infieren. Se
rechaza si el pedido cambió desde la revisión.

## 5. Un solo envío

```powershell
$env:FISCAL_DEV_EMISSION_ENABLED='true'; python scripts/tusfacturas_dev_emission.py emitir --autorizacion <autorizacion_id>; python scripts/tusfacturas_dev_emission.py emitir --autorizacion <autorizacion_id> --ejecutar; Remove-Item Env:FISCAL_DEV_EMISSION_ENABLED
```

El primer `emitir` es un ensayo sin red. El segundo hace una sola solicitud. La autorización queda
consumida.

| Estado | Qué hacer |
|---|---|
| `queued` | Esperar `encolado` / `emitido` (`eventos`) y conciliar. |
| `rejected` | Fin. Leer los errores del intento. Corregir es preparar **otro** comprobante. |
| `uncertain` / `review` | **No reenviar.** Conciliar y resolver con una persona. |

## 6. Conciliar (no consume cupo)

```powershell
python scripts/tusfacturas_dev_emission.py conciliar --comprobante <id> --ejecutar
```

Esperado: `issued`, `fiscal_validity = simulated`, CAE vacío. Un CAE presente, una diferencia en
referencia, tipo, PDV, importe o receptor, o más de un resultado → `review`.

## 7. Cierre

Ctrl+C en las terminales B y C. Los registros saneados quedan en la base local y en
`registro-pruebas.jsonl`, junto al archivo privado.

Un registro exportado del panel («API Request») trae las credenciales en texto plano. No se
guarda: se lee y se borra.
