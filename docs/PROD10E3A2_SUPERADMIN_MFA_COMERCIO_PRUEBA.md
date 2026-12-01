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

## 6. HEAD

HEAD final: el commit de este reporte en `origin/feat/recepcionista`.
