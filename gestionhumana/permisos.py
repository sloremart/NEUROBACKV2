"""Acceso a Gestión Humana: datos personales de colaboradores, solo para cargos autorizados."""
from rest_framework.permissions import BasePermission

# `cargo` del usuario de GE (puede traer varios separados por coma).
CARGOS_PERMITIDOS = {'talentohumano', 'auxiliar talento humano', 'administrativo', 'administrativogerencia', 'sistemas'}


class EsGestionHumana(BasePermission):
    message = 'No tiene permiso para ver la información de Gestión Humana.'

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        cargos = {c.strip().lower() for c in (getattr(user, 'cargo', '') or '').split(',')}
        return bool(cargos & CARGOS_PERMITIDOS)
