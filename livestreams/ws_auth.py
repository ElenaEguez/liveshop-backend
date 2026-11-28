"""Autenticación JWT para WebSockets. El token llega como subprotocolo:
new WebSocket(url, ['access_token', <jwt>]). No usa la query string para que
el token no quede en los logs de acceso."""
from channels.db import database_sync_to_async
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError

from vendors.permissions import get_vendor_for_user

SUBPROTOCOL = 'access_token'


def token_from_scope(scope):
    protocols = scope.get('subprotocols') or []
    if len(protocols) == 2 and protocols[0] == SUBPROTOCOL:
        return protocols[1]
    return None


@database_sync_to_async
def vendor_from_scope(scope):
    """Vendor del dueño o miembro activo autenticado; None si no corresponde."""
    raw = token_from_scope(scope)
    if not raw:
        return None
    auth = JWTAuthentication()
    try:
        user = auth.get_user(auth.get_validated_token(raw))
    except (InvalidToken, TokenError, AuthenticationFailed):
        return None
    return get_vendor_for_user(user)
