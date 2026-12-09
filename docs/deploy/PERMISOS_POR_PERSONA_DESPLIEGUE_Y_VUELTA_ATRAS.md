# Permisos por persona: despliegue y vuelta atrás

Rama `feat/membership-permissions`. Cambios que afectan la operación:

- **Migración `accounts 0037`:** tabla `MembershipPermissionGrant` (coberturas) y
  `choices` nuevas de `AccessAuditLog.action`. No hay migración de datos.
- **Variable `MEMBER_COVERAGE_MAX_HOURS`:** duración máxima de una cobertura de Caja. Sin valor
  (por defecto) **no se pueden otorgar coberturas**; la pantalla lo explica.
- **Comando `member_permissions_rollback_guard`:** resguardo para la vuelta atrás (sección 3).

## 0. Configuración de compose

Se usa la configuración vigente del corte: compose base, overlay de imágenes y overlay de
límites de memoria (`docker-compose.limits.yml`, instalado en `$REL/infra` junto al de imágenes).

```sh
NEWL="docker compose -p $PROYECTO --project-directory $REL/infra \
  -f $REL/infra/docker-compose.yml -f $REL/infra/docker-compose.images.yml \
  -f $REL/infra/docker-compose.limits.yml"
```

Archivos requeridos y su huella (sha256 del contenido, fin de línea LF). Antes de desplegar se
compara cada uno con el instalado en `$REL/infra` (`sha256sum`); si alguno difiere, no se sigue.

| Archivo | Origen | sha256 |
|---|---|---|
| `docker-compose.yml` | repositorio (sin cambios desde `4c9716f`) | `93e38f1f64b63f2c19a2214a124de3e9f290db1757a850f0c756def4f6f7bbeb` |
| `docker-compose.images.yml` | repositorio (sin cambios desde `4c9716f`) | `53c1c8a8cbaf0e83f1e235d6946258d4f02e0616914e57980c330bbe04a837e3` |
| `docker-compose.limits.yml` | paquete del corte `4c9716f` (Fase K); **no está en el repositorio** | `f47680b1fb56e1c777c1804bcb68b0235a8cbed80c7e16cfacb7c21776a0947b` (1359 bytes) |

Techos de `docker-compose.limits.yml` (`mem_limit` = `memswap_limit`, sin swap por contenedor):
api 1g · celery-worker 512m · celery-beat 256m · web 256m · postgres 512m · redis 256m ·
migrate 768m. No cambia procesos (gunicorn 4 workers, celery concurrency 2).

- Con el overlay de imágenes, la API arranca **solo gunicorn**: un arranque o reinicio **no
  migra**. No se usa `RUN_MIGRATIONS`.
- Las migraciones van **únicamente** en el servicio `migrate` (perfil `migrate`, un solo uso,
  techo de memoria 768 MiB), con la API y los demás escritores detenidos y respaldo verificado:

  ```sh
  $NEWL --profile migrate run --rm --no-deps migrate
  ```

- Para el comando de resguardo se usa la imagen de la API en un contenedor de un solo uso, con
  el directorio del registro montado. El contenedor corre como uid 1000: el directorio tiene que
  ser suyo.

  ```sh
  install -d -m 700 -o 1000 -g 1000 "$BK/resguardo-permisos"
  GUARD="$NEWL run --rm --no-deps -v $BK/resguardo-permisos:/resguardo api \
    python manage.py member_permissions_rollback_guard"
  ```

## 1. Orden

1. **Pruebas** de la rama contra la línea de base de `origin/develop`, en un entorno aislado.
2. **Ensayo** con las mismas imágenes sobre una copia del respaldo de producción:
   - escritores detenidos y luego `$NEWL --profile migrate run --rm --no-deps migrate`; se espera
     solo `accounts 0037` y `showmigrations --plan` sin pendientes;
   - después `$NEWL up -d --no-build`; la API no migra al arrancar;
   - la vuelta atrás completa de la sección 3, incluidos `review` y `restore`.
3. **Despliegue** con imágenes construidas fuera del host (`BUILD_IMAGENES_FUERA_DEL_HOST.md`),
   igual que en el ensayo y sin valor en `MEMBER_COVERAGE_MAX_HOURS`.
4. **Aprovisionamiento:** alta suspendida, permisos, verificación y habilitación de a una persona.

## 2. Qué pasa si se vuelve a imágenes anteriores

Las imágenes anteriores no conocen estos ajustes. Comprobado con el código anterior
(`origin/develop` 217c3ec) y con la imagen `4c9716f`, con datos ficticios:

| Situación en la versión nueva | Con la imagen anterior | Efecto |
|---|---|---|
| Persona con un permiso **quitado** (`false`) | Se ignora: recupera lo que da su rol | **Se amplía** |
| Membresía **suspendida** o inactiva (incluye el alta suspendida) | Se ignora: entra y opera | **Se amplía** |
| Persona con un permiso **permitido** (`true`) | Se ignora: queda con lo del rol | Se reduce |
| Cobertura de Caja vigente | Se ignora | Se reduce |
| Cuenta con `is_active = False` | Ingreso rechazado; sesión abierta 401; sin escrituras | Bloqueada |

Advertir que «vuelve la falla de suspensión» no alcanza: una vuelta atrás sin resguardo
**amplía** permisos. Lo único que las imágenes anteriores aplican es `is_active`, así que el
resguardo usa eso.

Además, en las imágenes anteriores «Habilitar» de Usuarios pone `is_active = True` **y** la
membresía en `active`. Si el dueño habilita durante la vuelta atrás a una cuenta del resguardo,
esa persona entra con todo lo de su rol y pierde la suspensión. El resguardo no puede impedirlo:
se avisa al dueño y queda auditado (`ACCOUNT_ENABLED`), y `restore` la manda a revisión manual.

## 3. Vuelta atrás segura

Se hace **antes** de cambiar de imágenes, con la imagen nueva (`$GUARD`).

1. **Plan (no escribe nada):** `$GUARD plan`.
   Lista las cuentas activas, sin dueños, con algún permiso quitado o una membresía no activa, y
   cuántas **otras membresías** tiene cada una: al desactivarla queda bloqueada en **todos** sus
   negocios. Se decide antes de seguir.
   - **Dueñas de otros negocios:** si una cuenta afectada es `owner` de algún negocio, el plan la
     marca `DUEÑA_DE_OTROS_NEGOCIOS=<negocios>` y termina con una línea `ATENCIÓN` que indica la
     confirmación exacta. Desactivarla la deja afuera **también de su propio negocio** durante la
     vuelta atrás: hay que acordarlo con esa persona antes.

2. **Aplicar:** `$GUARD apply --record /resguardo/resguardo.json`, y si el plan marcó dueñas,
   `--confirmar-duenas=<ids>` con **exactamente** esas cuentas. Sin esa confirmación, o con una
   lista que no coincide, `apply` no desactiva nada.
   - En una transacción: pone `is_active = False` solo en esas cuentas y escribe una auditoría
     `ACCOUNT_DISABLED` por membresía con `details.reason = member_permissions_rollback_guard` y
     el `run_id` de la corrida.
   - El registro guarda `run_id`, las cuentas, las membresías y los motivos, los ids de esas
     auditorías y, para las dueñas confirmadas, `owner_of` (la auditoría lleva `owner_confirmed`).
   - **No** toca membresías, roles, ajustes ni coberturas. No sobrescribe un registro existente.

3. **Cambiar a las imágenes anteriores** con el procedimiento vigente. Nunca se ejecuta `migrate`
   hacia atrás: la tabla nueva queda ignorada.

4. **Verificar con la imagen anterior,** con una cuenta del registro: el ingreso se rechaza y una
   sesión abierta responde 401.

5. **Al volver a la versión nueva,** primero `$GUARD review --record /resguardo/resguardo.json`
   (solo lectura) y después `$GUARD restore --record /resguardo/resguardo.json`.

### Qué reactiva `restore`

Solo una cuenta que cumple **todo** esto:

- tiene una auditoría `ACCOUNT_DISABLED` de esta corrida (`run_id`);
- hoy está desactivada;
- no tiene ningún `ACCOUNT_DISABLED` ni `ACCOUNT_ENABLED` posterior al resguardo;
- su última auditoría de estado es la del resguardo.

Cualquier otro caso queda en **revisión manual** y no se toca, con el motivo y los cambios
auditados posteriores (fecha, acción y quién la hizo):

| Motivo | Qué pasó |
|---|---|
| `sin_evidencia_de_esta_corrida` | No hay auditoría de la corrida para la cuenta |
| `estado_cambiado_despues_del_resguardo` | Alguien la habilitó o deshabilitó después |
| `reactivada_durante_la_vuelta_atras` | Está activa y alguien la habilitó después del resguardo |
| `activa_sin_auditoria_que_lo_explique` | Está activa sin cambio auditado (por ejemplo, desde el admin de Django) |
| `ultima_auditoria_no_es_del_resguardo` | La última auditoría de estado es de otro origen |

En revisión manual, por cada cuenta, el dueño confirma qué corresponde. La reactivación se hace
desde Usuarios de la versión nueva, que audita la acción. Si en la vuelta atrás alguien la
habilitó, la membresía pudo quedar `active`: hay que volver a suspenderla si correspondía.

Repetir `restore` no cambia nada: las cuentas ya restauradas salen como `ya_restaurada`.

### Si la imagen nueva no puede ejecutarse

La alternativa en PostgreSQL deja **la misma evidencia** que `apply`. Es una sola sentencia: o
desactiva y audita todo, o no hace nada.

1. Correr primero la selección (al final de esta sección): la columna `duena_de` no vacía marca
   las cuentas dueñas de otros negocios.
2. Elegir un `run_id` único y anotarlo, por ejemplo `sql-AAAAMMDD-HHMM`, y poner en
   `confirmar_duenas` los ids de esas dueñas separados por coma (vacío si no hay).
3. Guardar la salida como registro de la operación: una fila por cuenta con `estado`, `user_id`
   y cantidad de auditorías. Si alguna dueña afectada falta en `confirmar_duenas`, **no se
   desactiva nada** y la salida solo lista esas cuentas con estado `sin_confirmar_duena`.

```sh
psql -v ON_ERROR_STOP=1 -v run_id=sql-AAAAMMDD-HHMM -v confirmar_duenas= -At -F, <<'SQL' | tee "$BK/resguardo-permisos/resguardo-sql.csv"
WITH objetivo AS (SELECT m.user_id, m.business_id FROM accounts_membership m JOIN auth_user u ON u.id = m.user_id WHERE u.is_active AND m.role <> 'owner' AND (m.status <> 'active' OR (m.permissions->>'v' = '1' AND jsonb_path_exists(m.permissions, '$.services.*.* ? (@ == false)')))), sin_confirmar AS (SELECT DISTINCT o.user_id FROM objetivo o WHERE EXISTS (SELECT 1 FROM accounts_membership d WHERE d.user_id = o.user_id AND d.role = 'owner') AND NOT (o.user_id = ANY (COALESCE(string_to_array(NULLIF(:'confirmar_duenas', ''), ',')::int[], '{}'::int[])))), desactivadas AS (UPDATE auth_user SET is_active = false WHERE id IN (SELECT user_id FROM objetivo) AND is_active AND NOT EXISTS (SELECT 1 FROM sin_confirmar) RETURNING id), auditadas AS (INSERT INTO accounts_accessauditlog (action, actor_id, target_user_id, business_id, details, ip_address, user_agent, created_at, actor_type, actor_employee_id, entity_type, entity_id, before_json, after_json) SELECT 'ACCOUNT_DISABLED', NULL, o.user_id, o.business_id, jsonb_build_object('reason', 'member_permissions_rollback_guard', 'run_id', :'run_id', 'via', 'sql', 'at', now()), NULL, '', now(), 'SYSTEM', NULL, 'user', o.user_id::text, NULL, NULL FROM objetivo o WHERE o.user_id IN (SELECT id FROM desactivadas) RETURNING target_user_id) SELECT 'desactivada' AS estado, d.id AS user_id, (SELECT count(*) FROM auditadas a WHERE a.target_user_id = d.id) AS auditorias FROM desactivadas d UNION ALL SELECT 'sin_confirmar_duena', s.user_id, 0 FROM sin_confirmar s ORDER BY 1, 2;
SQL
```

4. Para volver: ya con la versión nueva, `$GUARD review --run-id <run_id>` y después
   `$GUARD restore --run-id <run_id>`, con las mismas reglas.
5. **No** se reactiva con un `UPDATE auth_user SET is_active = true …` sobre la lista: eso
   reactivaría también las cuentas deshabilitadas después.
6. Si la auditoría no existe o no se puede comprobar (por ejemplo, alguien desactivó cuentas a
   mano sin auditoría), `restore` no reactiva nada. Esas cuentas van a revisión manual una por
   una, cruzando el CSV del paso 2 con el historial de auditoría.

La selección sola, sin escribir, es la misma que `plan` (con `duena_de`):

```sql
SELECT DISTINCT m.user_id, ARRAY(SELECT o.business_id FROM accounts_membership o WHERE o.user_id = m.user_id AND o.role = 'owner' ORDER BY 1) AS duena_de FROM accounts_membership m JOIN auth_user u ON u.id = m.user_id WHERE u.is_active AND m.role <> 'owner' AND (m.status <> 'active' OR (m.permissions->>'v' = '1' AND jsonb_path_exists(m.permissions, '$.services.*.* ? (@ == false)'))) ORDER BY 1;
```

Las pruebas de la rama ejecutan estas sentencias del código y verifican que coinciden con el
comando, que sin confirmar a una dueña no se desactiva nada y que `restore --run-id` reconoce la
auditoría SQL.

## 4. Límites

- Una cuenta desactivada queda bloqueada en todos los negocios del usuario.
- Los cambios de `is_active` sin auditoría (por ejemplo, desde el admin de Django) no se pueden
  distinguir. Por eso, ante cualquier duda, `restore` deriva a revisión manual en vez de
  reactivar.
- Los operadores de Caja con PIN no dependen de estos ajustes: se comportan igual en las dos
  versiones.
- Cambiar el rol **conserva** los ajustes individuales y las coberturas: la pantalla muestra el
  efecto previsto con el rol nuevo y exige confirmarlo. Para quitarlos se editan desde
  «Permisos» o «Caja».
- Un administrador conserva por su rol facultades que el mapa no controla y «Quitar» no revoca:
  operadores de Caja con PIN, entrada a las sucursales (donde rigen sus mismos permisos) y el
  asistente de configuración inicial. La pantalla de permisos las lista aparte.
- La marca «Personalizado» se muestra si hay algún valor individual guardado, aunque no tenga
  efecto (por ejemplo, de un servicio que el negocio no usa). Es solo visual.
- Durante la vuelta atrás, las personas del registro no pueden trabajar. La alternativa de
  reasignarles un rol más restrictivo exige decidir persona por persona y no se automatiza.
