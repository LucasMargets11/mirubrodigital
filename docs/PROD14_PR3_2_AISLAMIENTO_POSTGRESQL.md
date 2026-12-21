# PROD-14 PR 3.2: aislamiento por WABA y número en PostgreSQL

- **Estado:** implementado, con las verificaciones finales hechas. Commit local sobre `94dea76`.
- **Rama:** `feat/whatsapp-embedded-signup-pr3` (Mi Rubro). Sin push, merge ni deploy.
- **Flags:** apagadas. El bot no tiene cambios.
- **Alternativa aprobada:** A, triggers de restricción más chequeo periódico. La tabla de titularidad explícita queda fuera de esta etapa.

## 1. Regla protegida

Es la misma que aplican las vías de servicio:

- `require_waba_isolation`, estricta para Embedded Signup;
- `embedded_signup_claim`;
- `AgentChannel.save()`, como red.

Una **titularidad** es una de estas dos cosas:

- **Canal activo** (`leads_agentchannel` con `is_active`). Es **ES** en dos casos:
  - `meta_verification->>'source' = 'embedded_signup'`;
  - lo apunta un alta `linked` o `completed` (`channel_id`).
- **Reserva de alta:** un `leads_whatsappembeddedsignup` en `exchanged`, `registering`, `registered` o `linked`.
  - Siempre es ES.
  - Ocupa su `verified_waba_id` y su `verified_phone_number_id`.

**Invariante:** dos titularidades de **comercios distintos** que comparten una WABA no vacía o un número no pueden coexistir si **alguna** es ES.

| Caso | Resultado |
|---|---|
| Canales asistidos de varios comercios en una WABA de plataforma | Permitido |
| Mismo comercio con canales ES y asistidos en su WABA | Permitido |
| Canal ES de A y cualquier canal de B en la misma WABA o número | Violación |
| Reserva de A y canal o reserva de B en la misma WABA o número | Violación |
| Canal inactivo o alta terminada (`completed` con canal inactivo, `expired`, `failed`, `canceled`) | No es titularidad: no bloquea |

**No hay una regla global de «una WABA por comercio».**

**Fuente única de la regla en SQL:** `apps/leads/waba_isolation_sql.py`.

- Define la clasificación ES y la consulta de detección por pares (`VIOLATIONS_QUERY`).
- La usan la migración (clasificación de los triggers y validación previa) y la detección (comando, tarea y `waba_isolation_violations()`).
- El chequeo por fila de los triggers (`leads_waba_isolation_conflict`) expresa la misma regla desde el punto de vista de una sola fila.
- Cambiar la regla exige una migración nueva que redefina las funciones, porque las bases existentes conservan lo que instaló 0022.
- Una prueba compara la función instalada con el módulo.

## 2. Mecanismo (migración `leads/0022_waba_isolation_triggers.py`)

### Triggers

| Trigger | Tabla | Eventos | Momento |
|---|---|---|---|
| `leads_agentchannel_waba_isolation` | `leads_agentchannel` | `INSERT`, `UPDATE OF is_active, business_id, waba_id, phone_number_id, meta_verification` | `CONSTRAINT ... DEFERRABLE INITIALLY DEFERRED`, por fila |
| `leads_whatsappembeddedsignup_waba_isolation` | `leads_whatsappembeddedsignup` | `INSERT`, `UPDATE OF status, business_id, verified_waba_id, verified_phone_number_id, channel_id` | Ídem |

- No hace falta `DELETE`: borrar solo afloja la restricción.
- Las actualizaciones de otras columnas (lease, tokens, contadores) no generan eventos.

### Funciones

| Función | Qué hace |
|---|---|
| `leads_channel_is_es(uuid, jsonb)` | Clasificación ES |
| `leads_waba_isolation_lock(waba, phone)` | Locks consultivos de transacción |
| `leads_waba_isolation_require_level()` | Exige READ COMMITTED |
| `leads_waba_isolation_conflict(...)` | Busca la titularidad en conflicto |
| `leads_waba_isolation_raise(...)` | Lanza `23P01` con `CONSTRAINT = 'leads_waba_isolation'`; Django lo recibe como `IntegrityError` |

La detección no depende de ninguna de estas funciones (ver la sección 3).

### A. Orden de evaluación y bloqueos

Al confirmar, cada evento sigue estos pasos:

1. **Relee su propia fila** (`SELECT ... WHERE id = NEW.id`), o sea, el estado final de la transacción.
   - La fila está bloqueada por la transacción que la escribió, así que nadie puede cambiarla hasta el commit.
2. **Si es un alta que clasifica un canal** (`linked`/`completed` con `channel_id`):
   - bloquea ese canal con `SELECT ... FOR SHARE` **antes** de leerlo;
   - si otra transacción está activando ese canal o cambiándole la WABA, el número, el comercio o la evidencia, espera a que termine y usa la versión vigente.
3. **Toma los locks consultivos**, en orden fijo:
   1. `(1463894593 'WABA', hashtext(waba))`, el **mismo** lock que `lock_waba()`, reentrante para las vías de servicio;
   2. `(1346915909 'PHNE', hashtext(número))`.
4. **Con los locks tomados**, clasifica y busca conflictos con sentencias nuevas.
   - En READ COMMITTED cada sentencia toma un snapshot nuevo.
   - PostgreSQL libera los locks después de hacer visible el commit, así que quien obtiene el lock ve lo que confirmó quien lo tenía antes.

Dos titularidades en conflicto siempre comparten la WABA o el número. Por lo tanto comparten al menos un lock y sus evaluaciones quedan serializadas.

| Concurrencia | Cómo se serializa |
|---|---|
| Mismo número, WABA diferentes | Lock por número |
| Mismo número, WABA ausente | Lock por número |
| Canal por SQL directo | Los triggers corren igual y toman los mismos locks al commit |
| Activación de un canal mientras un alta lo clasifica como ES | `FOR SHARE` del canal en el trigger del alta (paso 2) |
| Cambio de WABA, número, comercio, evidencia o `channel_id` | Lock de la WABA o del número **nuevos**; los viejos solo aflojan |
| Dos reservas | Además, los índices únicos existentes `wa_signup_one_open_per_phone` y `_per_waba` |
| Dos canales activos con el mismo número | Además, el índice único existente `agent_channel_active_phone_number_unique` |

**Ciclos de bloqueo (deadlocks):**

- Pueden formarse, por ejemplo:
  - con dos transacciones que escriben varias filas con claves en orden inverso;
  - con una vía de servicio que toma `lock_waba` y después actualiza un canal, mientras el trigger de un alta ya bloqueó ese canal y espera el lock de la WABA.
- PostgreSQL detecta el ciclo y aborta una de las dos transacciones: **falla cerrada, nunca confirman las dos**.
- Las vías de servicio escriben una sola WABA por transacción y toman `lock_waba` al principio, así que este caso no debería ser habitual. No está medido con tráfico real.

### B. Estado final de la transacción

| Caso | Resultado |
|---|---|
| Varios `UPDATE` de una fila | Cada evento evalúa el estado final (evaluaciones repetidas e idempotentes) |
| Activación y después desactivación | Final inactivo: no se evalúa |
| Cambio de WABA dentro de la transacción | Se evalúa solo la WABA final |
| Fila borrada antes del commit | No se encuentra: no se evalúa |
| Marca ES puesta y quitada | Se evalúa sin la marca |
| Transferencia válida (desactivar el canal de A y crear el de B en la misma transacción) | Permitida |
| Alta `completed` histórica de un canal inactivo | No bloquea una vinculación nueva legítima |

**Reservas viejas:**

- Un alta en `exchanged`, `registering`, `registered` o `linked` sí bloquea, pero solo mientras dura.
- `purge_expired_signups` (cada hora) la vence al pasar `resume_deadline` (24 h).
- La desconexión cancela las altas abiertas de su canal.

### C. Compatibilidad

No cambia el comportamiento de lo que ya era válido:

- WABA de plataforma compartidas;
- vinculación asistida;
- canales existentes;
- `provision_agent`;
- admin de Django (pasa por `AgentChannel.save()`, que valida antes en Python);
- desconexión y reconexión;
- reservas activas.

El trigger cubre las vías que no pasan por `save()`: `update()`, `bulk_update`, `bulk_create`, fixtures, migraciones y SQL directo.

### D. Niveles de aislamiento

| Nivel | Escribir titularidades activas |
|---|---|
| READ COMMITTED (el de Django; la aplicación no configura otro) | **Sí** |
| READ UNCOMMITTED | Sí (en PostgreSQL se comporta igual que READ COMMITTED) |
| REPEATABLE READ | **Rechazado** |
| SERIALIZABLE | **Rechazado** |

- **Por qué se rechazan REPEATABLE READ y SERIALIZABLE:** leen con el snapshot del inicio de la transacción, anterior al lock. SSI solo detecta conflictos entre transacciones SERIALIZABLE. Contra una escritora READ COMMITTED, una SERIALIZABLE podría no ver una titularidad recién confirmada y confirmarse también.
- **Cómo se rechazan:** la transacción termina con `waba_isolation_unsupported_isolation_level` (`0A000`), es decir, falla cerrada.
- **Qué sigue permitido en esos niveles:** desactivar canales y cualquier escritura que no deje una titularidad activa.
- **Pruebas:** READ COMMITTED contra SERIALIZABLE en los dos órdenes de confirmación y en carrera.

## 3. Migración y reversión

**Aplicación**, en una sola transacción (`atomic = True`):

1. `SET LOCAL lock_timeout = '5s'`.
2. `LOCK TABLE leads_agentchannel, leads_whatsappembeddedsignup IN SHARE ROW EXCLUSIVE MODE`.
   - Bloquea `INSERT`/`UPDATE`/`DELETE` concurrentes. Permite `SELECT` y `SELECT ... FOR UPDATE/SHARE`.
   - Evita la carrera entre la validación y la instalación.
3. **Validación:** `SELECT count(*)` de `VIOLATIONS_QUERY`. Con violaciones **aborta** y **no modifica datos**.
4. `CREATE FUNCTION`.
5. `CREATE CONSTRAINT TRIGGER` × 2, bajo el mismo lock.

**Bloqueo e impacto (sin medir sobre los datos de producción):**

- **Espera inicial:** para obtener el lock, la migración espera que terminen las transacciones que ya están escribiendo esas tablas, como máximo 5 s.
  - Durante esa espera, las escrituras nuevas sobre esas tablas también quedan en cola detrás de ella.
  - Si se cumplen los 5 s, la migración aborta sin cambios y se reintenta el despliegue.
- **Con el lock tomado:** las escrituras quedan bloqueadas mientras corren la validación y la creación de funciones y triggers.
  - La validación es una autounión de cada tabla y su costo crece con la cantidad de canales y altas.
  - Para estimarla antes de migrar, se mide el tiempo del chequeo detectivo en producción.
- **No modifica datos:** no reescribe tablas, no agrega columnas ni índices y no desactiva ni borra canales.

**Chequeo antes de aplicar:**

```
manage.py check_whatsapp_waba_isolation
```

- Ejecuta la consulta de `waba_isolation_sql` directamente, sin funciones de 0022. Funciona antes de aplicar 0022, después de aplicarla y con 0022 revertida (probado).
- Es solo lectura y no toma locks de tabla.
- Si informa violaciones, se resuelven a mano antes de migrar (ver la sección 5).

**Reversión:**

```
manage.py migrate leads 0021
```

- Ejecuta `DROP TRIGGER` × 2 y `DROP FUNCTION` × 7. No toca datos.
- Las vías de servicio y `AgentChannel.save()` siguen protegiendo como antes.
- El chequeo detectivo sigue funcionando.

## 4. Lo que NO garantiza

- **Roles con privilegios sobre las tablas:** el dueño de las tablas o un superusuario puede saltear o quitar la protección. Por ejemplo:
  - `ALTER TABLE ... DISABLE TRIGGER`;
  - `DROP` o `CREATE OR REPLACE` de las funciones;
  - `SET session_replication_role = replica` (superusuario o privilegio otorgado);
  - revertir la migración.
- **El rol de la aplicación:** en la configuración del repositorio, la aplicación y el paso `migrate` del entrypoint usan el mismo rol (`POSTGRES_USER`). Entonces **ese rol es el dueño de las tablas** y tiene esas capacidades. No verifiqué la configuración real de producción.
  - La protección cubre los errores y las vías normales de escritura, no a quien opera la base con esos permisos.
  - **No hay garantía absoluta frente a ellos.** El chequeo diario lo detecta después, siempre que no se lo haya deshabilitado también.
  - Separar los roles queda pendiente para revisión (no se toca en este PR).
- **`TRUNCATE`:** no dispara triggers de fila (solo borra, no crea conflictos).
- **Números de la WABA no verificados:**
  - El servicio de ES compara además todos los números de la WABA que lista Meta.
  - La base solo conoce el número y la WABA verificados de cada alta.
  - Un canal con otra WABA o sin WABA, con un número de la WABA que no es el verificado, no se detecta en la base: lo protege solo la vía de servicio.
- **Colisiones de `hashtext`:** solo agregan serialización innecesaria, no afectan la corrección.
- **Deadlocks:** son una falla cerrada, pero hacen fallar una operación legítima, que debe reintentarse (sección 2.A).
- **Pruebas dentro de `TestCase`:** el trigger es diferido y se evalúa recién al confirmar, o en el chequeo de restricciones del teardown. Las pruebas de 0022 usan `TransactionTestCase`.

## 5. Monitoreo (solo detectivo)

- **Ejecución:** tarea `leads.check_whatsapp_waba_isolation`, en Celery beat todos los días a las 06:40. Lo mismo hace `manage.py check_whatsapp_waba_isolation`, que sale con 1 si hay violaciones.
- **Regla:** la consulta única de `waba_isolation_sql`.
- **Sin violaciones:** log `INFO waba_isolation ok violations=0`.
- **Con violaciones:**
  - log `ERROR waba_isolation violations=N` (logger `apps.leads.waba_isolation`), que es la señal para la alerta;
  - auditoría de sistema `WHATSAPP_WABA_ISOLATION_VIOLATION` con los pares: motivo, ids de canal, alta y comercio, cantidad y si se truncó. Se genera una por corrida mientras la violación persista.
- **Sin efectos sobre los canales ni las altas.**
- **Datos que no registra:** tokens, números de teléfono, nombres ni datos de contacto. Las claves de la auditoría están fijadas en una prueba.

**Notificación:** hoy la alerta es solo el log de error del worker. Conectarla al canal de alertas del equipo es tarea de infraestructura pendiente.

**Resolución (manual, por el equipo de plataforma):**

1. Identificar el par con `check_whatsapp_waba_isolation`.
2. Verificar en Meta, sin modificar nada, qué comercio es el titular real de la WABA o el número.
3. Desconectar el canal que sobra con las herramientas existentes (desconexión del comercio o vía interna). Nunca con SQL.
4. Volver a correr el chequeo y registrar la decisión en el ticket del incidente.

## 6. Desconexiones escaladas con la credencial eliminada (cierre de 3.1)

El reintento (manual con `whatsapp_disconnection_escalations retry`, o automático) usa **solo la credencial propia** de esa desconexión: la autorización que usaba el canal desconectado, de ese mismo comercio y que no sea de plataforma.

| Situación | Reintento manual | Trabajador automático |
|---|---|---|
| Credencial descartada (marca) o ilegible | Rechazado: `whatsapp_credential_unreadable` | No llama a Meta; queda `action_required`, sin reintento automático |
| Autorización de plataforma o de otro comercio | Rechazado: `whatsapp_credential_not_owned` | Ídem |
| Credencial propia vigente | Permitido (auditado, con nota) | Llama a Meta |

**Lo que un reintento nunca hace:**

- recuperar una credencial eliminada;
- buscar otra autorización (de otro comercio, de plataforma ni una nueva del mismo comercio);
- interrumpir una vinculación nueva: si hay un canal activo o un alta en curso sobre la WABA, la desuscripción no ocurre;
- marcar la desuscripción como completada sin la confirmación de Meta.

**Cómo se resuelve sin credencial:**

- Se cierra con `whatsapp_disconnection_escalations close`, que deja `webhook=unconfirmed` y no afirma que Meta haya dejado de enviar avisos.
- Retirar la suscripción en Meta queda a cargo del comercio: **dejar de compartir la cuenta con la app** desde la configuración de su negocio en Meta, o otorgar una **autorización nueva**.

**Plazo de 7 días (`CREDENTIAL_MAX_PENDING`):**

- Es un tope técnico, sin cambios en este PR.
- Queda registrado para revisión operativa en el PR 4.

## 7. Pruebas (PostgreSQL real, `test_waba_isolation_pr3_2.py`)

| Grupo | Cobertura |
|---|---|
| Vías de escritura | ORM (validación previa en Python), `bulk_create`, `update`, `bulk_update`, SQL directo, reactivación, desactivación, conversión a ES (marca o alta completada) |
| Compatibilidad | WABA de plataforma compartida (`bulk` y ORM), mismo comercio ES + asistido, `provision_agent`, alta histórica con canal inactivo, reconexión, reserva terminada |
| Estado final | Activar y desactivar, varios `UPDATE` (final válido y final inválido), transferencia, fila borrada, marca ES puesta y quitada |
| Reservas | Canal sobre la WABA reservada, sobre el número con otra WABA, sobre el número sin WABA, reserva sobre un canal asistido ajeno |
| Concurrencia (2 conexiones) | Dos comercios activando ES en la misma WABA; ES contra asistido; mismo número con WABA distintas; mismo número sin WABA; SQL directo contra ORM |
| Canales contra altas (2 conexiones) | Activación mientras un alta clasifica el canal; evidencia ES contra canal ajeno nuevo; cambio de `channel_id`; cambio de WABA; cambio de número contra reserva; cambio de comercio |
| Niveles mixtos | READ COMMITTED confirma antes que SERIALIZABLE; SERIALIZABLE antes que READ COMMITTED; carrera; SERIALIZABLE rechazada al escribir; SERIALIZABLE puede desactivar; REPEATABLE READ rechazada |
| Detección | Violación preexistente (triggers deshabilitados): detectada, auditada solo con ids y sin cambios en canales; datos limpios: 0 |
| Migración | Aplicar y revertir (triggers y funciones); chequeo con 0022 aplicada, ausente y reaplicada; violaciones preexistentes abortan sin tocar datos y, resueltas, la migración aplica; deriva entre la función instalada y la fuente única |

Las pruebas de concurrencia verifican que **exactamente una** de las dos transacciones confirma y que la base queda sin violaciones.
