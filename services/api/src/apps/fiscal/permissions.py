"""Permisos de la API fiscal."""
from __future__ import annotations

from rest_framework.permissions import BasePermission

from apps.accounts.permissions import request_has_permission


class HasAllPermissions(BasePermission):
    """Exige TODOS los permisos de `required_permissions_all`, evaluados con
    los permisos efectivos del servidor (rol, cambios del rol en el negocio y
    permisos individuales). `HasPermission` con una tupla exige solo uno."""

    message = 'No tenes permisos para operar este recurso.'

    def has_permission(self, request, view) -> bool:
        required = getattr(view, 'required_permissions_all', ())
        return bool(required) and all(request_has_permission(request, code) for code in required)
