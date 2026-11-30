import json
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async
from livestreams.models import LiveSession
from livestreams.ws_auth import SUBPROTOCOL, vendor_from_scope


class LiveSessionConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.session_id = self.scope['url_route']['kwargs']['session_id']
        self.session_group_name = f'session_{self.session_id}'

        vendor = await vendor_from_scope(self.scope)
        if vendor is None or not await self._session_belongs_to(vendor):
            await self.close()
            return

        # Agregar conexión al grupo
        await self.channel_layer.group_add(
            self.session_group_name,
            self.channel_name
        )

        await self.accept(SUBPROTOCOL)

    @database_sync_to_async
    def _session_belongs_to(self, vendor):
        return self.session_id.isdigit() and LiveSession.objects.filter(
            id=self.session_id, vendor=vendor,
        ).exists()

    async def disconnect(self, close_code):
        # Remover conexión del grupo
        await self.channel_layer.group_discard(
            self.session_group_name,
            self.channel_name
        )

    async def receive(self, text_data=None, bytes_data=None):
        pass  # solo lectura: las reservas se crean por la API HTTP

    async def reservation_update(self, event):
        """Envía la actualización de reserva al WebSocket"""
        await self.send(text_data=json.dumps({
            'type': 'new_reservation',
            'data': {
                'reservation_id': event['reservation_id'],
                'customer_name': event['customer_name'],
                'product_id': event['product_id'],
                'product_name': event['product_name'],
                'quantity': event['quantity'],
                'total_price': event['total_price'],
                'status': event['status'],
                'created_at': event['created_at'],
            }
        }))

    async def payment_confirmed_update(self, event):
        """Envía la actualización de pago confirmado al WebSocket"""
        await self.send(text_data=json.dumps({
            'type': 'payment_confirmed',
            'data': {
                'payment_id': event['payment_id'],
                'reservation_id': event['reservation_id'],
                'customer_name': event['customer_name'],
                'amount': event['amount'],
                'payment_method': event['payment_method'],
                'confirmed_at': event['confirmed_at'],
            }
        }))


class VendorConsumer(AsyncWebsocketConsumer):
    """WebSocket scoped to a vendor — receives payment events for dashboard refresh."""

    async def connect(self):
        self.vendor_id = self.scope['url_route']['kwargs']['vendor_id']
        self.group_name = f'vendor_{self.vendor_id}'
        vendor = await vendor_from_scope(self.scope)
        if vendor is None or str(vendor.id) != self.vendor_id:
            await self.close()
            return
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept(SUBPROTOCOL)

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def receive(self, text_data):
        pass  # read-only channel — no client messages processed

    async def vendor_update(self, event):
        """Forward any vendor-level event to connected clients."""
        await self.send(text_data=json.dumps({
            'type': event['event_type'],
            'data': event.get('data', {}),
        }))
