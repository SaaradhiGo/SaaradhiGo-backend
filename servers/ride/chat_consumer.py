"""In-trip chat WebSocket consumer.

Both rider and driver join the same trip-specific chat group. The
consumer persists every message to ChatMessage and broadcasts to the
peer in real time. System messages can be emitted by other services
(e.g. notifications.py emitting "Driver arrived") -- they land in the
same stream with `is_system=True`.

Connect: ws://host/ws/ride/trip/<trip_id>/chat/?token=<jwt>

Send:
    {"action": "send", "body": "Where are you?", "client_id": "r-1734-7"}
    {"action": "read_all"}     -- mark all peer messages read
    {"action": "ping"}         -- "I am on the chat screen" (send every 30-60 s while it is visible)
    {"action": "away"}         -- the chat screen went to the background

Receive:
    {"type": "message", "id": int, "sender_role": "driver|rider|system",
     "body": "...", "created_at": iso, "is_system": bool, "client_id": str|null}
    {"type": "error", "reason": "CHAT_CLOSED", "client_id": str|null}   -- send refused (trip ended)

`client_id` (22 Dec, device feedback): the sender's own id for its optimistic bubble, echoed on
the broadcast so the sender replaces that bubble instead of adding the message a second time.
    {"type": "connection_established"}
"""
from __future__ import annotations

import json
import logging

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.contrib.auth.models import AnonymousUser

logger = logging.getLogger(__name__)


class TripChatConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.user = self.scope.get('user', AnonymousUser())
        if isinstance(self.user, AnonymousUser) or not self.user.is_authenticated:
            await self.close(code=4001)
            return

        self.trip_id = self.scope['url_route']['kwargs']['trip_id']
        self.chat_group = f'trip_chat_{self.trip_id}'

        ok, role = await self._participant_role()
        if not ok:
            await self.close(code=4003)
            return
        self.role = role

        await self.channel_layer.group_add(self.chat_group, self.channel_name)
        await self.accept()
        await self._present(True)
        await self.send(text_data=json.dumps({
            'type': 'connection_established',
            'trip_id': self.trip_id,
            'role': self.role,
        }))

    async def disconnect(self, close_code):
        if hasattr(self, 'chat_group'):
            await self.channel_layer.group_discard(self.chat_group, self.channel_name)
        if getattr(self, 'role', None):
            await self._present(False)

    async def receive(self, text_data):
        try:
            data = json.loads(text_data)
        except (ValueError, TypeError):
            await self.send(text_data=json.dumps({'type': 'error', 'reason': 'BAD_JSON'}))
            return

        action = data.get('action', 'send')
        if action == 'away':
            await self._present(False)
            return
        await self._present(True)
        if action == 'send':
            body = (data.get('body') or '').strip()
            client_id = data.get('client_id')
            client_id = str(client_id)[:64] if client_id not in (None, '') else None
            if not body:
                return
            if len(body) > 2000:
                body = body[:2000]
            msg = await self._persist(body)
            if msg is None:
                await self.send(text_data=json.dumps(
                    {'type': 'error', 'reason': 'CHAT_CLOSED', 'client_id': client_id}))
                return
            await self.channel_layer.group_send(
                self.chat_group,
                {
                    'type': 'chat.message',
                    'payload': {
                        'type': 'message',
                        'id': msg['id'],
                        'sender_role': msg['sender_role'],
                        'body': msg['body'],
                        'created_at': msg['created_at'],
                        'is_system': msg['is_system'],
                        'client_id': client_id,
                    },
                },
            )
            await self._notify_peer_if_away(msg)
        elif action == 'read_all':
            await self._mark_read_all()
        # other actions reserved

    async def chat_message(self, event):
        await self.send(text_data=json.dumps(event['payload']))

    # ---- Presence and the away notice (round 19) ------------------------
    # A chat message reaches a person who is not on the chat screen as an in-app notification and
    # a push (event trip.chat_message), at most one per trip and recipient every 30 s.

    @database_sync_to_async
    def _present(self, on_screen):
        mark_presence(self.trip_id, self.role, on_screen)

    @database_sync_to_async
    def _notify_peer_if_away(self, msg):
        try:
            notify_peer_if_away(int(self.trip_id), self.role, msg['body'])
        except Exception:  # noqa: BLE001 - a notice must never break the chat
            logger.exception('chat_away_notice_failed trip_id=%s', self.trip_id)

    # ---- DB helpers ---------------------------------------------------

    @database_sync_to_async
    def _participant_role(self):
        from servers.ride.models import Trip
        try:
            trip = Trip.objects.select_related('driver_id', 'driver_id__user_id').get(id=self.trip_id)
        except Trip.DoesNotExist:
            return False, None
        if trip.user_id_id == self.user.id:
            return True, 'rider'
        if trip.driver_id and trip.driver_id.user_id_id == self.user.id:
            return True, 'driver'
        return False, None

    @database_sync_to_async
    def _persist(self, body):
        from servers.ride.models import ChatMessage, Trip
        try:
            trip = Trip.objects.get(id=self.trip_id)
        except Trip.DoesNotExist:
            return None
        # Refuse chat after the trip ended -- existing messages stay
        # readable via the REST history endpoint.
        status_code = (trip.status_id.status_code if trip.status_id else '').lower()
        if status_code in ('completed', 'cancelled'):
            return None
        msg = ChatMessage.objects.create(
            trip=trip,
            sender=self.user,
            sender_role=self.role,
            body=body,
        )
        return {
            'id': msg.id,
            'sender_role': msg.sender_role,
            'body': msg.body,
            'created_at': msg.created_at.isoformat(),
            'is_system': msg.is_system,
        }

    @database_sync_to_async
    def _mark_read_all(self):
        from servers.ride.models import ChatMessage
        from django.utils import timezone
        ChatMessage.objects.filter(
            trip_id=self.trip_id,
        ).exclude(sender_role=self.role).filter(read_at__isnull=True).update(
            read_at=timezone.now(),
        )


# Presence is "seen on the chat screen in the last 90 s", not a count of open sockets: a socket
# that dies without a disconnect (deploy, killed app) or stays open in the background stops
# counting by itself once its side goes quiet. Any frame from that side refreshes it; "away" and
# disconnect clear it at once. Worst case is an extra notice, never a missed one.
PRESENCE_TTL = 90
AWAY_NOTICE_GAP = 30


def _presence_key(trip_id, role):
    return f'chat_presence:{trip_id}:{role}'


def mark_presence(trip_id, role, on_screen):
    from django.core.cache import cache

    if on_screen:
        cache.set(_presence_key(trip_id, role), 1, PRESENCE_TTL)
    else:
        cache.delete(_presence_key(trip_id, role))


def peer_on_chat(trip_id, role):
    from django.core.cache import cache

    return bool(cache.get(_presence_key(trip_id, role)))


def notify_peer_if_away(trip_id, sender_role, body):
    """In-app row + push for the other side when they are not on the chat screen."""
    from django.core.cache import cache

    from servers.notifications.direct.push import send_push_notification
    from servers.notifications.i18n_copy import language_of, text
    from servers.ride.models import Trip
    from servers.rider.notifications import create_notification

    peer_role = 'driver' if sender_role == 'rider' else 'rider'
    if peer_on_chat(trip_id, peer_role):
        return False
    trip = Trip.objects.select_related('user_id', 'driver_id__user_id').get(id=trip_id)
    peer = trip.user_id if peer_role == 'rider' else (trip.driver_id.user_id if trip.driver_id else None)
    if peer is None:
        return False
    if not cache.add(f'chat_away_notice:{trip_id}:{peer_role}', 1, AWAY_NOTICE_GAP):
        return False
    # The text stays in the chat: a lock screen or the notifications table never carries it.
    lang = language_of(peer)
    title = text('chat.from_driver' if sender_role == 'driver' else 'chat.from_rider', lang)
    preview = text('chat.preview', lang)
    data = {'event': 'trip.chat_message', 'trip_id': str(trip_id), 'sender_role': sender_role}
    create_notification(peer, title, preview, category='transactional', trip=trip, data=data)
    send_push_notification(peer, title, preview, data)
    return True
