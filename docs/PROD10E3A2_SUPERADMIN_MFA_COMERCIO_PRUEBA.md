# PROD-10E3A.2 — Superadmin, MFA y comercio de prueba (E4, E5)

Fecha: 2026-11-30. Rama `feat/recepcionista` (base `5a56661`). Solo el entorno aislado `mirubro-e3a`.

**Estado: preparación técnica completa; faltan los pasos personales del administrador (sección 3) y la verificación final (sección 4).**

Fuera de alcance, sin cambios:
- código, endpoints, componentes, herramientas nuevas y W1;
- la base original;
- WhatsApp, Meta y la exposición pública.

## 1. Cambios realizados (solo base y contenedores aislados)

| Qué | Detalle |
|---|---|
| `celery-beat` detenido | Evita tareas programadas hacia integraciones: outbox de takeover al bot, recordatorios, vencimientos. `celery-worker` sigue activo para tareas que dispare la UI |
| Integraciones salientes del clon | Email por backend **console** (nada sale del contenedor), `MP_ACCESS_TOKEN` vacío, proveedor de entregas `fake`. Sin túnel |
| Catálogo de Recepcionista | `seed_reception_catalog` (comando existente; no estaba en la base). Plan `reception`, inactivo, precio 0 y 4 tiers de uso: no vendible, solo aprovisionable internamente |
| Superadmin local | **Usuario nuevo y dedicado**, `e3a-superadmin@example.com`: dominio reservado, no recibe correo. Contraseña **inutilizable**, `AccountProfile.is_platform_staff=True`, `internal_role='superadmin'`, sin membresías comerciales. No se elevó ninguna cuenta existente. Es el único staff de plataforma |
| MFA | `MFA_ENCRYPTION_KEY` configurada (10E3A.1) y bootstrap habilitado **solo** hasta que se confirme el enrolamiento |

## 2. Validaciones automáticas

| Validación | Resultado |
|---|---|
| Servicios | `api`, `celery-worker`, `postgres` (healthy), `redis` (healthy) y web (`mirubro-e3a-web-dev`) activos. `celery-beat` detenido (Exited 0) |
| `/admin/login` | 200 en `http://localhost:3010/admin/login` (solo `127.0.0.1`) |
| `check_mfa_bootstrap` | 1 staff, sin enrolar: el bootstrap sigue siendo necesario |
| Superadmin | Sin contraseña utilizable; flags correctos |
| Catálogo | Plan `reception` presente, inactivo, con 4 tiers |
| Proyecto original | Sin contenedores en ejecución |
| Canal de contraseña | Probado el pipeline de la sección 3.1 con un usuario inexistente: el valor llega por stdin y se quitan los saltos de línea, sin argumentos ni logs |

## 3. Pasos que completa el administrador

### 3.1 Contraseña del superadmin

Se hace en PowerShell, con entrada oculta. La contraseña viaja solo por stdin: no queda en argumentos, archivos ni historial. Se valida con las reglas de Django.

```powershell
python -c "import getpass,sys;p=getpass.getpass('Nueva contraseña: ');q=getpass.getpass('Repetir: ');sys.exit('No coinciden') if p!=q else sys.stdout.write(p)" | docker exec -i mirubro-e3a-api python manage.py shell -c "import sys,logging;logging.disable(50);from django.contrib.auth import get_user_model as g;from django.contrib.auth.password_validation import validate_password as v;p=sys.stdin.read().rstrip('\r\n');u=g().objects.get(username='e3a-superadmin@example.com');v(p,u);u.set_password(p);u.save(update_fields=['password']);print('Contraseña establecida')"
```

Notas:
- Usá **solo caracteres ASCII**: PowerShell 5.1 recodifica las tuberías entre programas.
- Si la contraseña no cumple las reglas, el comando falla y no cambia nada.

### 3.2 Enrolamiento MFA (personal)

1. Abrir `http://localhost:3010/admin/login` e ingresar con `e3a-superadmin@example.com` y la contraseña.
2. Con el bootstrap, la plataforma pide **configurar MFA**: escanear el QR con la app autenticadora y confirmar con el código de 6 dígitos.
3. Guardar los **códigos de recuperación** en el gestor de contraseñas.
4. Avisar para que yo verifique el enrolamiento y deshabilite el bootstrap (sección 4).

### 3.3 Alta del comercio de prueba (después de la sección 4.1)

En Platform Admin, **Clientes → alta de cliente**, con el formulario existente:
- **Producto:** solo **Recepcionista IA**, sin contratar Turnos.
- **Plan:** un **tier interno fijo** (cualquiera de los tres habilitados), que tiene cuota incluida.
- **Comercio:** un nombre exclusivo de prueba, por ejemplo «Recepcionista Prueba E3A».
- **Propietario:** un email **nuevo** de dominio reservado, por ejemplo `e3a-owner@example.com`. Nunca una cuenta existente, y con el email en consola no sale ningún correo.

Después, en la ficha del cliente:
1. Completar **«Configuración del agente»** (formulario existente) y guardarla.
2. En **«Preparación del agente»**, dejar la **atención automática desactivada**. No tocar el interruptor.
3. **No** usar «Vincular número»: eso queda para PROD-10E3B.
4. Avisar para la verificación final (sección 4.2).

## 4. Verificación final (la ejecuta el agente cuando se le avise)

### 4.1 Después del MFA

- `check_mfa_bootstrap --json`: superadmin enrolado (`mfa_enabled=true`).
- `MFA_BOOTSTRAP_ENABLED=false` en `services/api/.env` de la rama (la copia local), y luego `up -d --no-build api` en el proyecto aislado.
- Comprobar que el login exige MFA.

### 4.2 Después del alta

Con la auditoría de solo lectura de 10E3A (`db_audit_10e3a.py`) sobre la red aislada:
- el comercio es HQ, con Recepcionista vigente y plan interno;
- cuota disponible (`read_ai_usage_admission`);
- sin suscripción de Turnos;
- `ReceptionistConfig` lista;
- `automatic_attention_enabled=false`;
- **0 canales y 0 autorizaciones**.

## 5. Bloqueantes restantes

| # | Estado |
|---|---|
| E4 | **Parcial**: el superadmin está creado; faltan la contraseña, el enrolamiento MFA y deshabilitar el bootstrap |
| E5 | **Pendiente**: el catálogo está listo; falta el alta y la configuración desde Platform Admin |
| W1, B-1…B-6 | Sin cambios (fuera de alcance) |

## 6. Seguimiento del enrolamiento MFA

### 6.1 Estado encontrado

Los access logs de la API registran, en orden:
1. 2 logins;
2. **1 único** `mfa-enroll` (21:34:07);
3. 1 `mfa-confirm` (21:38:55, 200).

`AccountProfile.mfa_enabled=true`.

- Como hubo **un solo** enroll, el secreto TOTP y los códigos de recuperación que mostró la pantalla de enrolamiento **eran los activos**: no habían sido invalidados.
- Ni el secreto, ni la URI `otpauth`, ni los códigos aparecen en los logs de la API, la web o Celery (búsqueda por patrón; solo conteos).

### 6.2 Regeneración (entorno aislado)

Se aplicó **el mismo cambio de estado que el endpoint existente `mfa-disable`**:
- `mfa_enabled=false`;
- secreto cifrado, códigos de recuperación y `mfa_enrolled_at` en `null`.

Se hizo por shell porque no hay UI para ese endpoint. Se registró en `AccessAuditLog` como `ADMIN_MFA_DISABLED`, con `actor_type=SYSTEM` y el motivo en los detalles.

- **Con esto, el secreto y los códigos anteriores quedan invalidados.**
- El bootstrap **sigue habilitado** solo para permitir el nuevo enrolamiento.

### 6.3 Negocio «e3a-superadmin@example.com HQ»

| Dato | Valor |
|---|---|
| Creado | 21:39:19, 24 s después del `mfa-confirm`, durante la primera carga de Platform Admin |
| Origen | `GET /api/v1/auth/me/` (endpoint del panel comercial), llamado por la web con la sesión del superadmin. `MeView` ejecuta `_ensure_membership`, que crea `"<email> HQ"` (`status=onboarding`) y una **membresía `owner`** para **cualquier** usuario autenticado sin membresía, **sin excluir al staff de plataforma** |
| Estado | Negocio id 6, HQ, `onboarding`, **sin suscripciones**: sin acceso comercial |

- **Es un comportamiento preexistente del código, no de la preparación:** el superadmin se creó sin membresías y la membresía la generó la web al iniciar sesión.
- Se repetirá con cualquier staff nuevo que abra Platform Admin.
- **No se eliminó nada.**
- **Corrección propuesta (código funcional, otro slice):** excluir a `is_platform_staff` en `_ensure_membership`/`MeView`, o evitar que la web de Platform Admin llame a `/api/v1/auth/me/`. Decidir aparte si se archiva o elimina el negocio 6 del entorno aislado.

### 6.4 Pasos del administrador

1. En la app autenticadora, **borrar la entrada anterior** de Mi Rubro (e3a).
2. Cerrar sesión e ingresar de nuevo en `http://localhost:3010/admin/login`. El bootstrap pide **configurar MFA otra vez**, con un secreto y códigos nuevos.
3. Escanear el QR nuevo, confirmar el código y guardar los **códigos nuevos** solo en el gestor de contraseñas, sin capturas ni copias.
4. Avisar. Después:
   - se verifica `mfa_enabled=true` y que haya **un solo** enroll nuevo;
   - se pone `MFA_BOOTSTRAP_ENABLED=false` y se recrea la API;
   - se comprueba que el login exija MFA;
   - recién entonces se cierra E4 y se habilita E5.

### 6.5 Cierre de E4

| Verificación | Resultado |
|---|---|
| Nuevo enrolamiento | 1 solo `mfa-enroll` después del reset (21:55:44) y 1 `mfa-confirm` (21:56:41). `mfa_enabled=true`, `mfa_enrolled_at` posterior al reset, secreto nuevo y 10 códigos nuevos (hasheados). Auditoría posterior al reset: `ADMIN_LOGIN_SUCCESS`, `ADMIN_MFA_ENABLED` |
| Sesiones anteriores al reset | JWT con `token_blacklist`: access 15 min, refresh 7 días, con rotación y blacklist al rotar. Había **2 refresh tokens emitidos antes del reset y todavía vigentes**: se pusieron en la blacklist con el mecanismo de simplejwt (`BlacklistedToken`). La sesión nueva, posterior al reset, se conserva. Los access tokens previos ya vencieron (más de 15 min desde el reset) |
| Bootstrap | `MFA_BOOTSTRAP_ENABLED=false` en `services/api/.env` de la rama (copia local), `api` y `celery-worker` recreados con `up -d --no-build --no-deps` (beat sigue detenido). Valor efectivo en el contenedor: `False` |
| `check_mfa_bootstrap --json` | 1 admin, 1 enrolado, 0 pendientes, `bootstrap_enabled=false` |
| El acceso exige MFA | Con `mfa_enabled=true`, el login responde siempre `mfa_required` con un token de desafío (`platform_auth_views.py`). Con el bootstrap apagado, un staff sin MFA no puede entrar. La prueba de punta a punta queda para el próximo login del administrador, que debe pedir el código TOTP |
| API | Healthy (200) |

**E4 cerrado.** Pendiente de otro slice: el negocio auto-creado (6.3).

## 7. Cierre de E5

### 7.1 Cambio de entorno

- `AI_USAGE_METERING_ENABLED=true` **solo** en `services/api/.env` de la rama (la copia local del entorno aislado). El `.env` del checkout principal no cambió (sha256).
- `api` y `celery-worker` recreados con `up -d --no-build --no-deps`. El entrypoint aplicó el migrate seguro (sin pendientes) y pasaron los post-checks.
- La API responde 200. `celery-beat` **sigue detenido**.

### 7.2 Auditoría del comercio (solo lectura, servicios de dominio reutilizados)

Se ejecutó dentro del contenedor `api` del proyecto aislado, que tiene `generated/pricing.json`, en una transacción `READ ONLY`. También se volvió a correr la auditoría de 10E3A.

| Verificación | Resultado |
|---|---|
| Comercio | id 7, «Recepcionista Prueba E3A», HQ, `status=trialing`. `admin_reception_business` lo resuelve |
| Suscripción | 1 `reception`, `usage_tier=reception_300`, `status=trialing` (bonificada, vigente), período del 2026-11-30 al 2026-12-31 |
| Turnos | **0** suscripciones `appointments` |
| Fuente de consumo (`resolve_ai_source`) | `source=reception`, la suscripción anterior, `eligible=True`, `policy_configured=True`, sin motivo de bloqueo y con un único candidato (sin ambigüedad) |
| Cuota (`read_ai_usage_admission`, con metering activo) | `included=300`, `used=0`, `remaining=300`, `can_start_new_session=true`, `blocked_reason=null`, sin excedente (`max_total_sessions=300`). El panel ya no debería mostrar `metering_disabled` |
| Owner y membresía | 1 membresía, rol `owner`, email de dominio `example.com`, usuario activo, sin otras membresías, **no** es staff de plataforma. Todavía sin contraseña propia: alta con vinculación de propietario (02F4); no afecta la vinculación |
| Configuración del agente | `ReceptionistConfig` existe, `status=ready`, versión 6 |
| Atención automática | `automatic_attention_enabled=false` |
| WhatsApp | **0 canales y 0 autorizaciones** del comercio. Número y WABA de prueba sin historia en Mi Rubro |
| Superadmin | 1, con MFA, bootstrap `false`, **no** es miembro del comercio de prueba |
| Plataforma | 0 migraciones pendientes. Instancia del agente y HMAC del bot coherentes con `WHATSAPP_LINK_AGENT_INSTANCE_ID` |

**E5 cerrado.**

## 8. Decisión: PROD-10E3B (vincular desde Platform Admin)

**GO.** Se cumplen todas las condiciones de 10C1 y 10E3A en el entorno aislado:
- rama `feat/recepcionista` sin migraciones pendientes;
- superadmin con MFA;
- cliente HQ con Recepcionista vigente, configuración lista y atención pausada;
- número sin historia;
- instancia compartida configurada;
- recursos de Meta verificados en 10E2C (`CONNECTED`/`CLOUD_API`).

Pendiente fuera de 10E3B, sin bloquear la vinculación:
- el negocio auto-creado del superadmin (6.3);
- W1;
- B-1…B-6: bot, túnel y pago de la WABA. Son necesarios para la suscripción de 10C2 y la mensajería.

## 9. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
