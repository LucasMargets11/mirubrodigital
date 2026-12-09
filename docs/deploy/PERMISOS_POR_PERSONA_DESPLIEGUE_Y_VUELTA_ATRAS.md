# Permisos por persona: despliegue y vuelta atrás

Rama `feat/membership-permissions`. Cambios que afectan la operación:

- **Migración `accounts 0037`:** tabla `MembershipPermissionGrant` (coberturas) y
  `choices` nuevas de `AccessAuditLog.action`. No hay migración de datos.
- **Variable `MEMBER_COVERAGE_MAX_HOURS`:** duración máxima de una cobertura de Caja. Sin valor
  (por defecto) **no se pueden otorgar coberturas**; la pantalla lo explica.
- **Comando `member_permissions_rollback_guard`:** resguardo para la vuelta atrás (abajo).

## 1. Orden

1. **Pruebas** de la rama contra la línea de base de `origin/develop`, en un entorno aislado.
2. **Ensayo** con las mismas imágenes sobre una copia del respaldo de producción:
   - migración **explícita y separada**, antes de levantar la API nueva; se espera solo
     `accounts 0037` y `showmigrations --plan` sin pendientes;
   - la API nueva arranca después: su `migrate` de arranque tiene que ser un no-op;
   - prueba de la vuelta atrás completa de la sección 3, incluido el resguardo.
3. **Despliegue** con imágenes construidas fuera del host (`BUILD_IMAGENES_FUERA_DEL_HOST.md`),
   con la migración separada como en el ensayo y sin valor en `MEMBER_COVERAGE_MAX_HOURS`.
4. **Aprovisionamiento:** alta suspendida, permisos, verificación y habilitación de a una persona.

## 2. Qué pasa si se vuelve a imágenes anteriores

Las imágenes anteriores no conocen estos ajustes. Comprobado con el código anterior
(`origin/develop` 217c3ec) en un entorno aislado, con datos ficticios:

| Situación en la versión nueva | Con la imagen anterior | Efecto |
|---|---|---|
| Persona con un permiso **quitado** (`false`) | Se ignora: recupera lo que da su rol (el tablero respondió 200) | **Se amplía** |
| Membresía **suspendida** o inactiva (incluye el alta suspendida) | Se ignora: entra y opera (clientes respondió 200) | **Se amplía** |
| Persona con un permiso **permitido** (`true`) | Se ignora: queda con lo del rol | Se reduce |
| Cobertura de Caja vigente | Se ignora | Se reduce |
| Cuenta con `is_active = False` | Ingreso 400; sesión abierta 401 en `/me`, lectura y escritura; sin escrituras | Bloqueada |

Advertir que «vuelve la falla de suspensión» no alcanza: una vuelta atrás sin resguardo
**amplía** permisos. Lo único que las imágenes anteriores aplican es `is_active`, así que el
resguardo usa eso.

Detalle observado: con la cuenta desactivada, el endpoint de refresh de la imagen anterior
responde 200, pero la petición siguiente sigue en 401. No da acceso.

## 3. Vuelta atrás segura

Se hace **con la versión nueva todavía en servicio**, o con su imagen en un contenedor de un solo
uso contra la misma base.

1. **Plan (no escribe nada):**

   ```sh
   python manage.py member_permissions_rollback_guard plan
   ```

   Lista las cuentas activas, sin dueños, que se ampliarían: las que tienen algún permiso quitado
   o una membresía no activa. También muestra cuántas **otras membresías** tiene cada cuenta: al
   desactivar una cuenta, queda bloqueada en **todos** sus negocios. Si eso no es aceptable para
   alguna, se decide antes de seguir. Por ejemplo, el dueño la quita de ese negocio.

2. **Aplicar, guardando el registro fuera del contenedor:**

   ```sh
   python manage.py member_permissions_rollback_guard apply --record /ruta/persistente/resguardo.json
   ```

   - Pone `is_active = False` solo en esas cuentas y audita `ACCOUNT_DISABLED` con el motivo
     `member_permissions_rollback_guard`.
   - **No** toca membresías, roles, ajustes ni coberturas: todo queda para cuando se vuelva.
   - No sobrescribe un registro existente.

3. **Cambiar a las imágenes anteriores**, con el procedimiento vigente. Nunca se ejecuta `migrate`
   hacia atrás: la tabla nueva queda ignorada.

4. **Verificar con la imagen anterior,** con una cuenta del registro: el ingreso se rechaza y una
   sesión abierta responde 401.

5. **Al volver a la versión nueva:**

   ```sh
   python manage.py member_permissions_rollback_guard restore --record /ruta/persistente/resguardo.json
   ```

   - Reactiva solo las cuentas del registro cuya última desactivación sea la de este resguardo.
   - Si alguien desactivó una a mano después, queda desactivada.
   - Las cuentas que ya estaban desactivadas antes del resguardo no figuran en el registro y no
     se tocan.
   - Las suspensiones y los ajustes vuelven a aplicarse tal como estaban.

### Si la imagen nueva no puede ejecutarse

En PostgreSQL, la misma selección que `plan`. Una prueba de la rama verifica que coincide con el
comando:

```sql
SELECT DISTINCT m.user_id FROM accounts_membership m JOIN auth_user u ON u.id = m.user_id WHERE u.is_active AND m.role <> 'owner' AND (m.status <> 'active' OR (m.permissions->>'v' = '1' AND jsonb_path_exists(m.permissions, '$.services.*.* ? (@ == false)'))) ORDER BY 1;
```

1. Guardar la salida (la lista de `user_id`) como registro.
2. Aplicar `UPDATE auth_user SET is_active = false WHERE id IN (...)` con esa lista.
3. Para restaurar, `UPDATE auth_user SET is_active = true WHERE id IN (...)` con la misma lista,
   ya en la versión nueva.

Por esta vía no queda auditoría en la aplicación: hay que anotarla en el registro de la
operación.

## 4. Límites

- Una cuenta desactivada queda bloqueada en todos los negocios del usuario.
- Los operadores de Caja con PIN no dependen de estos ajustes: se comportan igual en las dos
  versiones.
- Durante la vuelta atrás, las personas del registro no pueden trabajar. La alternativa de
  reasignarles un rol más restrictivo exige decidir persona por persona y no se automatiza.
