# PROD-14 · Spike 0: compatibilidad de la configuración de Embedded Signup

**Fecha:** 2026-12-20. **Resultado: compatibilidad PARCIAL.**

La ventana se abre y reconoce la app. Meta bloquea el registro de clientes antes
de emitir el código, así que el canje y todo lo posterior **no se pudo verificar**.

## Qué se probó

- App "Mi Rubro Recepcionista" (Tech Provider independiente), App ID
  `2388667031614146`, acceso estándar.
- Configuración existente `1511215147599636`, "Tech Provider Meta-hosted
  Embedded Signup config" (v4). No se creó ninguna configuración nueva.
- Página estática aislada, servida solo durante la prueba por un túnel HTTPS
  temporal. La política del túnel denegaba todo salvo `GET /`. La página no
  enviaba nada a ningún servidor nuestro. Del `code` mostraba solo si existía,
  su largo y un prefijo de hash, y de los ids solo los últimos 4 dígitos. No
  guardaba ni mostraba códigos ni tokens.
- `FB.login` con `config_id`, `response_type: 'code'`,
  `override_default_response_type: true` y `extras.sessionInfoVersion: '3'`,
  en dos variantes:
  - **A (Coexistence):** `featureType: 'whatsapp_business_app_onboarding'`.
  - **B (Cloud API):** sin `featureType`.

## Resultado (A y B iguales)

1. Se abre Facebook Login for Business y reconoce la app.
2. Al pulsar "Editar configuración", Meta responde que **"Mi Rubro no puede
   registrar clientes en este momento"**.
3. Nadie compartió información, autorizó activos ni vinculó números. No hubo
   `code`, canje, registro ni conexión de cuentas.

## Conclusión

| Aspecto | Estado |
|---|---|
| Apertura del flujo con la configuración existente | Confirmado |
| Reconocimiento de la app | Confirmado |
| Emisión del `code` (A y B) | **No verificable**: Meta lo bloquea |
| Evento `WA_EMBEDDED_SIGNUP` (FINISH, waba_id, phone_number_id) | No verificable |
| Canje, `debug_token`, estado del número, registro, suscripción | No verificable |
| Diferencia real entre A y B | No verificable |

Por decisión del equipo **no se siguieron cambiando configuraciones** para
sortear el bloqueo. La causa probable es el estado de la app y de la cuenta
(acceso estándar, verificación del negocio pendiente), pero **no está confirmada**.

## Consecuencias para el PR 1

- El backend se implementó y validó solo con simulaciones (ver
  `PROD14_PR1_EMBEDDED_SIGNUP_BACKEND.md`), con las banderas apagadas.
- El registro automático de números quedó **deshabilitado**
  (`REGISTRATION_ALLOWED_STATUSES` vacío) hasta tener evidencia real del estado
  previo al registro.
- Limpieza: el servidor y el túnel temporales están cerrados. Si el dominio
  temporal del túnel se cargó en la app de Meta (Allowed Domains o Valid OAuth
  Redirect URIs), conviene quitarlo.
