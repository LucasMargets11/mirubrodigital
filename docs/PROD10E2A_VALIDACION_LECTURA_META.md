# PROD-10E2A — Validación real de lectura contra Meta (Graph v23.0)

Fecha: 2026-11-30. Rama `feat/recepcionista`. Bot sin cambios (`de7e932`).
Solo documentación: no hay cambios de código funcional, modelos, migraciones ni dependencias. No se hizo ninguna escritura en Meta ni en la base de datos, no se configuraron webhooks, no se registraron números y no hubo despliegue.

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

## 2. Ejecuciones

| # | Token | Resultado |
|---|---|---|
| 1 | `USER` de corta duración, solo `public_profile` | NO-GO: sin permisos de WhatsApp; WABA no legible (100/33). Se corrigió en Meta. |
| 2 | `SYSTEM_USER` del usuario del sistema, con la app central y la WABA de prueba asignadas | **Resultado vigente**, secciones 3 a 6 |

Entre las dos ejecuciones se hicieron estos cambios en Meta:
- La app central se renombró, conservando el App ID.
- Se le asignaron al usuario del sistema la app central y la WABA de prueba, con acceso total.
- Se generó un token nuevo para ese usuario.

## 3. Resultado normalizado de la ejecución 2 (anonimizado)

`.env`: las seis claves presentes, sin duplicados, y `WHATSAPP_GRAPH_VERSION` igual a `v23.0`.

```json
{
  "graph_version": "v23.0",
  "debug_token": {
    "ok": true, "is_valid": true, "app_id_matches": true, "type": "SYSTEM_USER",
    "expires_at": "0 (Meta no informa fecha; NO prueba duración ilimitada)",
    "data_access_expires_at": "0 (Meta no informa fecha; NO prueba duración ilimitada)",
    "scopes": ["manage_app_solution","public_profile","whatsapp_business_manage_events",
               "whatsapp_business_management","whatsapp_business_messaging"],
    "granular_scopes": [
      {"scope": "whatsapp_business_management", "target_ids": "omitido", "waba_in_targets": null},
      {"scope": "whatsapp_business_messaging", "target_ids": "omitido", "waba_in_targets": null},
      {"scope": "manage_app_solution", "target_ids": "omitido", "waba_in_targets": null},
      {"scope": "whatsapp_business_manage_events", "target_ids": "omitido", "waba_in_targets": null}
    ],
    "fields_returned": ["app_id","application","data_access_expires_at","expires_at","granular_scopes",
                        "is_valid","issued_at","scopes","type","user_id"]
  },
  "inspect_token_10b1": {
    "ok": true,
    "scope_coverage": {"whatsapp_business_management": "all_assets", "whatsapp_business_messaging": "all_assets"},
    "expires_at": "None", "data_access_expires_at": "None"
  },
  "phone_numbers": {
    "base": {"ok": true, "rows": 1, "phone_in_waba": true,
             "fields_returned": ["code_verification_status","display_phone_number","id","quality_rating","verified_name"],
             "values": {"display_phone_number": "presente", "verified_name": "presente",
                        "code_verification_status": "VERIFIED", "quality_rating": "UNKNOWN"}},
    "host_platform": {"ok": true, "rows": 1, "phone_in_waba": true,
                      "fields_returned": ["host_platform","id"], "value": "NOT_APPLICABLE"},
    "platform_type": {"ok": true, "rows": 1, "phone_in_waba": true,
                      "fields_returned": ["id","platform_type"], "value": "NOT_APPLICABLE"}
  },
  "subscribed_apps": {"ok": true, "rows": 1, "entries": [
    {"keys": ["whatsapp_business_api_data"], "api_data_keys": ["category","id","link","name"],
     "is_our_app": false, "override_callback_uri": "ausente"}
  ]},
  "verify_whatsapp_resources_10b1": {
    "ok": true, "platform_type_parsed": "NOT_APPLICABLE", "link_rule_10c1_passes": false,
    "app_subscribed": false, "override_callback_configured": null
  }
}
```

## 4. Interpretación

| Verificación | Resultado |
|---|---|
| Tipo de token | **`SYSTEM_USER`** |
| Validez | **Válido** (`is_valid: true`) |
| Correspondencia con la app central | **Confirmada** (`app_id_matches: true`; el renombre conservó el App ID) |
| Vencimientos | `expires_at = 0` y `data_access_expires_at = 0`. 10B1 los interpreta como «sin fecha» (`None`). **No se toma como prueba de duración ilimitada** |
| Permisos | Están `whatsapp_business_management` y `whatsapp_business_messaging`. También `whatsapp_business_manage_events` y `manage_app_solution`, que Mi Rubro no usa |
| `granular_scopes` | Meta **omite `target_ids`** en todos los permisos. 10B1 lo interpreta como cobertura `all_assets`, coherente con un usuario del sistema con activos asignados. No se puede comprobar por esta vía que la WABA esté en `target_ids`; la cobertura real la demuestra la lectura exitosa de la WABA |
| Pertenencia del número a la WABA | **Confirmada.** Una fila, el número coincide y `code_verification_status` es `VERIFIED`. `quality_rating` es `UNKNOWN`, lo esperable sin tráfico |
| **B1: `host_platform` frente a `platform_type`** | **Resuelto.** En v23.0 Meta acepta **los dos** campos y devuelve el mismo valor. El `PHONE_FIELDS` actual de 10B1 (`platform_type`) funciona. **No hace falta PROD-10E1.1** |
| Valor de la plataforma | **`NOT_APPLICABLE`**: el número **no está registrado en WhatsApp Cloud API** |
| `subscribed_apps` | La estructura coincide con la que parsea 10B1: `whatsapp_business_api_data` con `id`, `name`, `link` y `category`. Hay **una app suscrita que no es la central** y no hay `override_callback_uri` |
| S-7: autosuscripción del panel | **La app central no quedó suscrita.** Hace falta la suscripción explícita de 10C2 después de vincular |
| Compatibilidad con la vinculación actual | `verify_whatsapp_resources` completa todas las lecturas sin errores. La regla de 10C1 (`platform_type == CLOUD_API`) **rechazaría** la vinculación con `phone_platform_not_supported`. Es el comportamiento correcto: un número no registrado en Cloud API no puede operar |

Sobre la app suscrita que no es la central:
- 10C2 la tolera, porque no hay callback alternativo configurado.
- Antes de suscribir conviene saber cuál es, para descartar que otra integración reciba los mismos eventos. Esta lectura no muestra nombres a propósito.

## 5. Decisión

**NO-GO** para la vinculación real, solo por el estado del número en Meta.

- **Credenciales y permisos: GO.** Token de usuario del sistema, válido, de la app central, con los dos permisos de WhatsApp y acceso de lectura a la WABA y al número.
- **Contrato de Mi Rubro: GO.** No hacen falta correcciones de código.
  - `debug_token` acepta el app token por Bearer (S-1).
  - Se confirmaron `platform_type` (B1) y la estructura de `subscribed_apps`.
- **Número: NO-GO.** Su plataforma es `NOT_APPLICABLE`. Vincularlo hoy terminaría en `phone_platform_not_supported`, sin escribir nada.

## 6. Pendientes para pasar a GO (fuera de Mi Rubro y fuera de este slice)

1. **Registrar el número de prueba en Cloud API.** Lo hace el administrador desde Meta, por WhatsApp Manager o con el registro del número y su PIN de dos pasos. Mi Rubro no registra números, por diseño.
2. **Repetir este mismo diagnóstico** y confirmar que `platform_type` pasa a `CLOUD_API` y que `link_rule_10c1_passes` vale `true`.
3. **Identificar la app ya suscrita a la WABA** desde Meta y decidir si corresponde mantenerla.
4. **Después de vincular, suscribir la app central** con el flujo explícito de 10C2. El panel no la suscribe solo.
5. **Pendiente del supuesto S-2:** confirmar el vencimiento elegido al generar el token, porque Meta informa 0.

## 7. Supuestos de 10E1 tras la revalidación

| Supuesto | Estado |
|---|---|
| S-1: `debug_token` acepta el app token en Bearer | **Confirmado** |
| S-2: significado de `expires_at = 0` | Observado en un token `SYSTEM_USER`; **no concluyente** por sí solo |
| S-7: autosuscripción del panel | **Descartada:** la app central no está suscrita |
| B1: `host_platform` frente a `platform_type` | **Resuelto:** v23.0 acepta los dos campos con el mismo valor y no hace falta cambiar código |
| `granular_scopes` sin `target_ids` | Observado y cubierto por la interpretación `all_assets` de 10B1 |
| Modo de la app (Development o Live) | Pendiente; no se observa por estas lecturas |

## 8. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
