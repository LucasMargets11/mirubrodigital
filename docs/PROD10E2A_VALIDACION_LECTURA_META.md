# PROD-10E2A — Validación real de lectura contra Meta (Graph v23.0)

Fecha: 2026-11-30. Rama `feat/recepcionista`, base `7770a0b`. Bot sin cambios (`de7e932`).
Solo documentación: no hay cambios de código funcional, modelos, migraciones ni dependencias. No se hizo ninguna escritura en Meta ni en la base de datos, no se configuraron webhooks y no hubo despliegue.

## 1. Cómo se ejecutó

- **Script temporal de diagnóstico**, fuera del repositorio y sin versionar.
  - Reutiliza el `MetaGraphClient` de 10B1 y `verify_whatsapp_resources`.
  - Hace solo GET a Graph v23.0: `debug_token`, `/{WABA}/phone_numbers` y `/{WABA}/subscribed_apps`.
  - En `phone_numbers` consulta los campos base, `host_platform` y `platform_type` por separado.
- **Credenciales:** se leyeron programáticamente solo seis claves del `.env` local del administrador, montado en solo lectura.
  - El resto de las claves se ignora.
  - Nada se pasa a variables de entorno ni a argumentos.
  - No se volcó el `.env` ni se copió.
- **Contenedor efímero:** sistema de archivos de solo lectura, sin capacidades, `no-new-privileges` y sin base de datos.
- **Protecciones del script:**
  - No lee ningún otro `.env`: `load_dotenv` está neutralizado.
  - El App Secret viaja solo en el header `Authorization`, sin fallback por query.
  - El logging está deshabilitado, porque el log de 10B1 incluye la WABA y el número.
  - Las excepciones se informan solo por su tipo.
  - Las entradas se validan antes de llamar a Meta.
  - El texto que devuelve Meta se filtra.
  - Antes de imprimir, la salida se compara con los valores leídos y se bloquea si aparece alguno.
- **Pruebas simuladas previas, sin red:** 6/6.
  - Solo `host_platform`.
  - `platform_type` soportado.
  - Bearer rechazado.
  - Excepción con el token en el mensaje.
  - Entrada inválida.
  - Parser del `.env`, que lee solo las seis claves y no toca el entorno.

## 2. Resultado normalizado (anonimizado)

`.env`: las seis claves presentes, sin duplicados, y `WHATSAPP_GRAPH_VERSION` igual a `v23.0`.

```json
{
  "graph_version": "v23.0",
  "debug_token": {
    "ok": true, "is_valid": true, "app_id_matches": true, "type": "USER",
    "expires_at": "fecha informada (futura, ~0 días)",
    "data_access_expires_at": "fecha informada (futura, ~89 días)",
    "scopes": ["public_profile"], "granular_scopes": null,
    "fields_returned": ["app_id","application","data_access_expires_at","expires_at","is_valid","scopes","type","user_id"]
  },
  "inspect_token_10b1": {"ok": false, "code": "permissions_missing"},
  "phone_numbers": {
    "base":          {"ok": false, "code": "resource_not_found", "http_status": 400, "meta_code": 100, "meta_subcode": 33},
    "host_platform": {"ok": false, "code": "resource_not_found", "http_status": 400, "meta_code": 100, "meta_subcode": 33},
    "platform_type": {"ok": false, "code": "resource_not_found", "http_status": 400, "meta_code": 100, "meta_subcode": 33}
  },
  "subscribed_apps": {"ok": false, "code": "resource_not_found", "http_status": 400, "meta_code": 100, "meta_subcode": 33},
  "verify_whatsapp_resources_10b1": {"ok": false, "code": "permissions_missing"}
}
```

## 3. Interpretación

| Verificación | Resultado |
|---|---|
| `debug_token` con el app token en Bearer (S-1 de 10E1) | **Confirmado**: Meta aceptó el header y devolvió el detalle del token |
| Correspondencia con la app central | **Confirmada** (`app_id_matches: true`) |
| Validez del token | Válido ahora, pero **no es apto**: ver la fila siguiente |
| Tipo del token | **`USER`, no `SYSTEM_USER`.** Vence en menos de un día (token de usuario de corta duración) |
| Permisos | **Solo `public_profile`.** Faltan `whatsapp_business_management` y `whatsapp_business_messaging`. Sin `granular_scopes` |
| Pertenencia del número a la WABA | **No evaluable.** Meta responde 100/33 sobre la WABA |
| `host_platform` frente a `platform_type` (B1) | **No evaluable**, por el mismo 100/33 |
| Estructura de `subscribed_apps` | **No evaluable**, por el mismo 100/33 |
| Vencimiento en 0 (S-2) | No se observó: el token informa una fecha concreta |
| Compatibilidad con la vinculación actual | Mi Rubro lo rechazaría correctamente: `verify_whatsapp_resources` falla cerrado con `permissions_missing` antes de tocar la WABA |

El 100/33 significa que el objeto no existe, que no se puede cargar por falta de permisos o que no admite la operación. Con un token sin permisos de WhatsApp es la respuesta esperada, así que **no prueba** que el WABA ID esté mal. Esa duda queda pendiente.

## 4. Decisión

**NO-GO** para la vinculación real.

- No es un defecto de Mi Rubro: el token cargado no es el que requiere el diseño.
- B1 (`host_platform` frente a `platform_type`) sigue abierto. Todavía **no** se justifica PROD-10E1.1.

## 5. Correcciones necesarias (fuera del código)

1. **Generar un token de system user para la app central.** Se hace en Meta Business Suite, en Configuración del negocio › Usuarios del sistema.
   - Asignar al system user la **WABA de prueba** como activo, con control total o al menos administración de WhatsApp.
   - Asignarle también la **app central** como activo.
   - «Generar token» para la app central, con los permisos `whatsapp_business_management` y `whatsapp_business_messaging`. Elegir el vencimiento deseado: nunca o 60 días.
2. **Reemplazar `ACCESS_TOKEN`** en el `.env` local por ese token. Lo hace el administrador; el agente no modifica el `.env`.
3. **Confirmar que `WABA_ID` y `PHONE_NUMBER_ID` son los de WhatsApp Manager**, y no el ID del portfolio comercial ni el número visible.
4. **Volver a ejecutar el mismo diagnóstico.** Con el token correcto se espera:
   - `type: SYSTEM_USER` y los dos permisos de WhatsApp.
   - `granular_scopes` con la WABA en `target_ids`.
   - Las tres consultas de `phone_numbers` respondidas, con lo que B1 queda resuelto.
   - `subscribed_apps` con su estructura real.

## 6. Supuestos de 10E1 tras esta ejecución

| Supuesto | Estado |
|---|---|
| S-1: `debug_token` acepta el app token en Bearer | **Confirmado** |
| S-2: significado de `expires_at = 0` | Pendiente: el token observado no es de system user |
| S-7: autosuscripción del panel | Pendiente, sin lectura de `subscribed_apps` |
| B1: `host_platform` frente a `platform_type` | Pendiente, bloqueante para el GO |
| Modo de la app (Development o Live) | Pendiente; no se observa por estas lecturas |

## 7. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
