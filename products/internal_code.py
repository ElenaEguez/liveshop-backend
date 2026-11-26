"""Código interno por vendor: normalización y duplicados.

No hay UniqueConstraint (eso es una fase posterior). Los códigos ya
guardados no se reescriben si el valor, ignorando mayúsculas y espacios,
no cambió.
"""


class DuplicateInternalCode(Exception):
    def __init__(self, code, product):
        self.code = code
        self.product = product
        super().__init__(
            f"El código {code} ya existe en el producto #{product.pk} "
            f"'{product.name}'. Si está reponiendo mercadería, elija ese "
            f"producto en lugar de crear uno nuevo."
        )


def normalize_internal_code(value) -> str:
    if value is None:
        return ''
    return str(value).strip().upper()


def resolve_internal_code(*, vendor_id, raw, previous=None, exclude_pk=None, is_create=False):
    """
    Devuelve el código que debe persistirse.

    En un alta siempre se normaliza (espacios y mayúsculas).
    En una edición, si el código normalizado no cambió, se devuelve el
    texto que ya está en la base, sin reescribirlo.
    """
    from .models import Product

    incoming = normalize_internal_code(raw)
    if not is_create:
        current = normalize_internal_code(previous)
        if incoming == current:
            return previous if previous is not None else ''

    if incoming and vendor_id:
        qs = Product.objects.filter(vendor_id=vendor_id, internal_code__iexact=incoming)
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        owner = qs.order_by('id').first()
        if owner is not None:
            raise DuplicateInternalCode(incoming, owner)

    return incoming
