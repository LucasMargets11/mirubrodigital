from __future__ import annotations

from typing import Dict, Iterable, Set

GESTION_PERMISSIONS: Set[str] = {
  'view_dashboard',
  'view_products',
  'manage_products',
  'view_stock',
  # Ajustes, salidas y mermas manuales, e importación de inventario.
  'manage_stock',
  # Permisos operativos de stock (bloque B). Ver STOCK_OPERATION_PERMISSIONS
  # para su valor cuando el negocio no guardó un override explícito.
  'receive_stock',           # entrada física (IN) manual
  'transfer_stock',          # confirmar traslados entre ubicaciones
  'manage_stock_locations',  # crear, renombrar y desactivar ubicaciones
  'view_purchases',
  'manage_purchases',
  'view_sales',
  'create_sales',
  'cancel_sales',
  'view_quotes',
  'create_quotes',
  'manage_quotes',
  'send_quotes',
  'view_invoices',
  'issue_invoices',
  'void_invoices',
  'view_customers',
  'manage_customers',
  # Notas internas del Customer (CUSTOMER 04C.1): separado de
  # `manage_customers` porque cashier/staff editan clientes desde POS/ventas
  # pero no deben escribir notas. Solo owner/admin/manager.
  'manage_customer_notes',
  # Recordatorios internos del Customer (CUSTOMER 07A): mismo criterio que
  # las notas, solo owner/admin/manager.
  'manage_customer_reminders',
  # Preferencias/consentimiento de contacto del Customer (CUSTOMER 07D.1):
  # mismo criterio que notas/recordatorios, solo owner/admin/manager.
  'manage_customer_contact_preferences',
  # Ver los avisos internos `customer_reminder_due` (CUSTOMER 07C.1):
  # owner/admin/manager. Solo habilita ESE kind de BusinessNotification; el
  # resto de las notificaciones sigue siendo owner/admin.
  'view_customer_reminder_notifications',
  'view_cash',
  'manage_cash',
  'view_reports',
  'view_reports_sales',
  'view_reports_cash',
  'view_reports_products',
  'export_reports',
  'manage_users',
  'manage_settings',
  'manage_commercial_settings',
  # Facturación electrónica (fiscal F1): credenciales del proveedor, datos del
  # emisor y alícuotas/unidades por producto. Solo owner/admin.
  'manage_fiscal_settings',
  # Solicitar emisiones SIMULADAS en API DEV (incremento 3). No habilita
  # producción: las rutas exigen ambiente DEV, DEBUG y el interruptor, y además
  # `issue_invoices`. Solo owner/admin por defecto.
  'emit_dev_invoices',
  'view_finance',
  'manage_finance',

  # Orders (Gestión Comercial)
  'view_orders',
  'create_orders',
  'edit_orders',
  'delete_orders',
  'confirm_orders',
  'cancel_orders',
  # Entrega con salida de stock (PR3.3): mismo criterio que `manage_stock`,
  # solo owner/admin/manager. cashier/staff no la reciben por defecto.
  'deliver_orders',
  'change_order_status',
  'close_orders',
}

RESTAURANT_PERMISSIONS: Set[str] = {
  'view_restaurant_dashboard',
  'view_orders',
  'create_orders',
  'edit_orders',
  'change_order_status',
  'close_orders',
  'view_tables',
  'manage_tables',
  'view_menu',
  'manage_menu',
  'import_menu',
  'export_menu',
  'view_kitchen_board',
  'kitchen_update_status',
  'view_cash',
  'manage_cash',
  'view_restaurant_reports',
  'manage_users',
  'manage_settings',
  'manage_whatsapp_bot',
  'manage_menu_branding',
  'view_menu_admin',
  'view_public_menu',
  # QR de Reseñas — incluido en el paquete Restaurante Inteligente.
  # Permite que owner/admin/manager gestionen reseñas sin contratar el
  # servicio standalone (ver service_catalog/features qr_reviews_core).
  'manage_reviews',
}

MENU_QR_PERMISSIONS: Set[str] = {
  'view_menu',
  'manage_menu',
  'import_menu',
  'export_menu',
  'manage_menu_branding',
  'view_menu_admin',
  'view_public_menu',
  'manage_settings',
  'manage_users',
}

QR_REVIEWS_PERMISSIONS: Set[str] = {
  'manage_reviews',     # Standalone reviews permission
  'manage_settings',
  'manage_users',
}

APPOINTMENTS_PERMISSIONS: Set[str] = {
  'view_appointments',    # Read categorías/servicios de Turnos
  'manage_appointments',  # Create/edit/deactivate categorías/servicios de Turnos
  'manage_settings',
  'manage_users',
  # Clientes core compartido (Turnos CUSTOMER 02): mismas keys que Gestión.
  # Solo el padrón/ficha; ventas y presupuestos no forman parte de Turnos.
  'view_customers',
  'manage_customers',
  'manage_customer_notes',  # CUSTOMER 04C.1: owner/admin/manager
  'manage_customer_reminders',  # CUSTOMER 07A: owner/admin/manager
  'manage_customer_contact_preferences',  # CUSTOMER 07D.1: owner/admin/manager
  'view_customer_reminder_notifications',  # CUSTOMER 07C.1: owner/admin/manager
  # Reglas de recordatorios automáticos (CUSTOMER 07B): solo owner/admin.
  # El manager las ve (`manage_settings`) pero no las cambia.
  'manage_reminder_automations',
  # Leads del agente de WhatsApp (AGENT 02A). Todavía sin endpoints:
  # view/manage owner/admin/manager; canales del agente solo owner/admin.
  'view_leads',
  'manage_leads',
  'manage_agent_channels',
  # PROD-02C: consumo de IA (Turnos IA); owner/admin.
  'view_ai_usage',
  'view_own_appointments',
  'manage_own_appointments',
  'manage_own_schedule',
  'view_own_customers',
}

APPOINTMENTS_OWN_PERMISSIONS = {
  'view_own_appointments', 'manage_own_appointments', 'manage_own_schedule', 'view_own_customers',
}

# Recepcionista IA (PROD-02C). Universo cerrado del servicio `reception`: Leads,
# canales del agente, consumo de IA, Clientes core, usuarios y configuración.
# Nunca agenda ni profesionales. Un override fuera de este universo no tiene
# efecto (ver SERVICE_PERMISSION_SCOPE).
RECEPTION_PERMISSIONS: Set[str] = {
  'view_leads',
  'manage_leads',
  'manage_agent_channels',
  'view_ai_usage',
  'view_customers',
  'manage_customers',
  'manage_customer_notes',
  'manage_users',
  'manage_settings',
}

ALL_PERMISSIONS: Set[str] = GESTION_PERMISSIONS.union(RESTAURANT_PERMISSIONS).union(MENU_QR_PERMISSIONS).union(QR_REVIEWS_PERMISSIONS).union(APPOINTMENTS_PERMISSIONS).union(RECEPTION_PERMISSIONS)

SERVICE_ROLE_PERMISSIONS: Dict[str, Dict[str, Set[str]]] = {
  'gestion': {
    'owner': set(GESTION_PERMISSIONS),
    'admin': set(GESTION_PERMISSIONS),
    'manager': GESTION_PERMISSIONS - {'manage_users', 'manage_fiscal_settings', 'emit_dev_invoices'},
    'cashier': {
      'view_dashboard',
      'view_sales',
      'create_sales',
      'view_quotes',
      'create_quotes',
      'send_quotes',
      'view_invoices',
      'issue_invoices',
      'view_customers',
      'manage_customers',
      'view_cash',
      'manage_cash',
      'view_reports_cash',
      'view_finance',
      'view_orders',
      'create_orders',
      'edit_orders',
      'change_order_status',
    },
    'staff': {
      'view_dashboard',
      'view_products',
      'view_stock',
      'view_purchases',
      'view_sales',
      'create_sales',
      'view_quotes',
      'create_quotes',
      'view_orders',
      'create_orders',
      'edit_orders',
      'change_order_status',
      'view_invoices',
      'view_customers',
      'manage_customers',
      'view_reports',
      'view_reports_sales',
      'view_reports_products',
    },
    'viewer': {
      'view_dashboard',
      'view_products',
      'view_stock',
      'view_purchases',
      'view_sales',
      'view_quotes',
      'view_orders',
      'view_invoices',
      'view_customers',
      'view_cash',
      'view_reports',
      'view_reports_sales',
      'view_reports_cash',
      'view_reports_products',
    },
    'analyst': {
      'view_dashboard',
      'view_products',
      'view_stock',
      'view_purchases',
      'view_sales',
      'view_quotes',
      'view_orders',
      'view_invoices',
      'view_customers',
      'view_cash',
      'view_reports',
      'view_reports_sales',
      'view_reports_cash',
      'view_reports_products',
    },
    'contador': {
      'view_dashboard',
      'view_products',
      'view_stock',
      'view_purchases',
      'view_sales',
      'view_quotes',
      'view_orders',
      'view_invoices',
      'view_customers',
      'view_cash',
      'view_finance',
      'view_reports',
      'view_reports_sales',
      'view_reports_cash',
      'view_reports_products',
      'export_reports',
    },
  },
  'restaurante': {
    'owner': set(RESTAURANT_PERMISSIONS) | GESTION_PERMISSIONS,
    'admin': set(RESTAURANT_PERMISSIONS) | GESTION_PERMISSIONS,
    'manager': RESTAURANT_PERMISSIONS - {'manage_users', 'manage_whatsapp_bot'},
    'salon': {
      'view_orders',
      'create_orders',
      'edit_orders',
      'change_order_status',
      'view_tables',
      'manage_tables',
      'view_menu',
    },
    'kitchen': {
      'view_orders',
      'view_kitchen_board',
      'kitchen_update_status',
    },
    'cashier': {
      'view_orders',
      'change_order_status',
      'close_orders',
      'view_cash',
      'manage_cash',
      'view_tables',
    },
    'viewer': {
      'view_orders',
      'view_tables',
      'view_menu',
      'view_kitchen_board',
      'view_restaurant_reports',
    },
  },
  'menu_qr': {
    'owner': set(MENU_QR_PERMISSIONS),
    'manager': MENU_QR_PERMISSIONS - {'manage_users'},
    'staff': {
      'view_menu',
      'manage_menu',
      'view_menu_admin',
      'view_public_menu',
    },
    'viewer': {
      'view_menu',
      'view_menu_admin',
      'view_public_menu',
    },
  },
  'qr_reviews': {
    'owner': set(QR_REVIEWS_PERMISSIONS),
    'admin': set(QR_REVIEWS_PERMISSIONS),
    'manager': QR_REVIEWS_PERMISSIONS - {'manage_users'},
    'viewer': {
      'manage_reviews',  # read-only access to review config
    },
  },
  'appointments': {
    'owner': APPOINTMENTS_PERMISSIONS - APPOINTMENTS_OWN_PERMISSIONS,
    'admin': APPOINTMENTS_PERMISSIONS - APPOINTMENTS_OWN_PERMISSIONS,
    'manager': APPOINTMENTS_PERMISSIONS - APPOINTMENTS_OWN_PERMISSIONS - {'manage_users', 'manage_reminder_automations', 'manage_agent_channels', 'view_ai_usage'},
    'viewer': {
      'view_appointments',
      'view_customers',
    },
    'professional': set(APPOINTMENTS_OWN_PERMISSIONS),
  },
  # Recepcionista IA (PROD-02C). Mismo criterio que Leads en Turnos: manager
  # opera Leads y Clientes y ve la configuración, sin usuarios, canales ni
  # consumo; viewer solo lee Clientes. Sin rol `professional`.
  'reception': {
    'owner': set(RECEPTION_PERMISSIONS),
    'admin': set(RECEPTION_PERMISSIONS),
    'manager': {
      'view_leads',
      'manage_leads',
      'view_customers',
      'manage_customers',
      'manage_customer_notes',
      'manage_settings',
    },
    'viewer': {
      'view_customers',
    },
  },
}

# Servicios con universo de permisos cerrado: sus overrides solo aplican dentro
# de él, así un RolePermissionOverride(enabled=True) nunca agrega permisos de
# otro producto (p. ej. agenda o Gestión) a través de `reception`.
SERVICE_PERMISSION_SCOPE: Dict[str, Set[str]] = {
  'reception': RECEPTION_PERMISSIONS,
}


def _normalize_role(role: str) -> str:
  return role or 'viewer'


def permissions_for_service(service: str, role: str, business=None) -> Dict[str, bool]:
  """
  Get permissions for a role in a service.
  
  Args:
    service: Service name (gestion, restaurante, menu_qr)
    role: Role name (owner, manager, cashier, etc)
    business: Business instance (optional). If provided, applies custom overrides.
  
  Returns:
    Dict mapping permission keys to boolean enabled status
  """
  normalized_role = _normalize_role(role)
  
  # Start with all permissions disabled
  baseline = {perm: False for perm in ALL_PERMISSIONS}
  
  # Get default permissions for this role from hardcoded config
  allowed = SERVICE_ROLE_PERMISSIONS.get(service, {}).get(normalized_role)
  if allowed is None and normalized_role == 'admin':
    allowed = SERVICE_ROLE_PERMISSIONS.get(service, {}).get('owner', set())
  if allowed is None and normalized_role == 'analyst':
    allowed = SERVICE_ROLE_PERMISSIONS.get(service, {}).get('viewer', set())
  if not allowed:
    allowed = set()
  
  # Apply default permissions
  for perm in allowed:
    baseline[perm] = True
  
  # Apply business-specific overrides if business is provided
  explicit: Set[str] = set()
  if business:
    from apps.accounts.models import RolePermissionOverride
    overrides = RolePermissionOverride.objects.filter(
      business=business,
      service=service,
      role=normalized_role
    )
    scope = SERVICE_PERMISSION_SCOPE.get(service)
    for override in overrides:
      if scope is not None and override.permission not in scope:
        continue
      baseline[override.permission] = override.enabled
      explicit.add(override.permission)

  if service == 'gestion':
    _apply_stock_operation_transition(baseline, allowed, explicit)

  return baseline


# Transición de permisos operativos de stock (bloque B).
#
# Antes de B, `manage_stock` habilitaba entradas, salidas, ajustes, mermas,
# importación y traslados. Los permisos nuevos separan esas tareas sin
# cambiar lo que hoy puede hacer cada negocio:
#
#   - Un override explícito del permiso nuevo siempre manda (concede o niega).
#   - Sin override explícito, el permiso nuevo vale lo mismo que el
#     `manage_stock` efectivo (defaults + overrides) del rol:
#       * True  = hereda también la concesión: quien hoy tiene `manage_stock`
#         (por defecto o por un override, p. ej. un staff habilitado)
#         conserva entradas y traslados.
#       * False = solo los roles que lo traen por defecto (owner/admin/
#         manager); un override que niega `manage_stock` también lo quita.
#         Administrar ubicaciones es una capacidad nueva: no se concede por
#         un override de `manage_stock` a roles que antes no la tenían.
STOCK_OPERATION_PERMISSIONS: Dict[str, bool] = {
  'receive_stock': True,
  'transfer_stock': True,
  'manage_stock_locations': False,
}


def _apply_stock_operation_transition(baseline: Dict[str, bool], role_defaults: Set[str], explicit: Set[str]) -> None:
  manage_stock = bool(baseline.get('manage_stock'))
  for permission, inherits_grant in STOCK_OPERATION_PERMISSIONS.items():
    if permission in explicit:
      continue
    baseline[permission] = manage_stock and (inherits_grant or permission in role_defaults)


def list_permissions() -> Iterable[str]:
  return sorted(ALL_PERMISSIONS)
