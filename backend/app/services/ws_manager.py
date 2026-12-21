"""In-process WebSocket fan-out for real-time support chat.

Deliberately a plain in-memory dict/set, not Redis-backed - correct ONLY
because esim-backend/esim-backend-beta run as a single container each
today (confirmed in docker-compose*.yml, see D:\\eSim\\docs\\Architecture.md
and D:\\eSim\\CLAUDE.md's Hard Constraints). If this backend is ever scaled
past one instance, a message sent while the recipient's socket is attached
to a different instance silently won't reach them - that is a known,
accepted gap (D:\\eSim\\docs\\Rules.md), not something to paper over here.

Two independent channels:
- one set of sockets per ticket_id (customer + any staff viewing that thread)
- one flat set for the staff-only queue channel (ticket_updated events)

A socket that raises on send (closed/dying connection) is dropped from
future broadcasts rather than allowed to break delivery to everyone else
on the same channel - best-effort delivery, per Rules.md.
"""
from typing import Any, Dict, Set

import structlog

logger = structlog.get_logger(__name__)


class ConnectionManager:
    def __init__(self) -> None:
        self._ticket_sockets: Dict[str, Set[Any]] = {}
        self._queue_sockets: Set[Any] = set()
        # The ticket sockets that belong to customers (not staff), so a push
        # for a reply can be skipped while the customer is watching live.
        self._customer_sockets: Set[Any] = set()
        logger.info("ws_manager_instance_created", manager_id=id(self))

    # --- per-ticket channel ---------------------------------------------

    def connect_ticket(self, ticket_id: str, websocket: Any, *, staff: bool = False) -> None:
        self._ticket_sockets.setdefault(ticket_id, set()).add(websocket)
        if not staff:
            self._customer_sockets.add(websocket)
        logger.info(
            "ws_ticket_connected",
            manager_id=id(self),
            ticket_id=ticket_id,
            ticket_id_type=type(ticket_id).__name__,
            socket_count=len(self._ticket_sockets[ticket_id]),
        )

    def disconnect_ticket(self, ticket_id: str, websocket: Any) -> None:
        self._customer_sockets.discard(websocket)
        sockets = self._ticket_sockets.get(ticket_id)
        if sockets is None:
            return
        sockets.discard(websocket)
        logger.info("ws_ticket_disconnected", manager_id=id(self), ticket_id=ticket_id)
        if not sockets:
            self._ticket_sockets.pop(ticket_id, None)

    async def broadcast_to_ticket(self, ticket_id: str, payload: dict) -> None:
        sockets = list(self._ticket_sockets.get(ticket_id, ()))
        logger.info(
            "ws_broadcast_to_ticket",
            manager_id=id(self),
            ticket_id=ticket_id,
            ticket_id_type=type(ticket_id).__name__,
            known_ticket_ids=list(self._ticket_sockets.keys()),
            matched_socket_count=len(sockets),
        )
        for websocket in sockets:
            try:
                await websocket.send_json(payload)
                logger.info("ws_send_ok", ticket_id=ticket_id)
            except Exception as exc:
                logger.warning("ws_send_failed", ticket_id=ticket_id, error=str(exc))
                self.disconnect_ticket(ticket_id, websocket)

    async def broadcast_to_ticket_except(self, ticket_id: str, sender: Any, payload: dict) -> None:
        """Same as broadcast_to_ticket, minus the socket that triggered it -
        used for the typing indicator, where a sender doesn't need their
        own event echoed back (FR-C103)."""
        for websocket in list(self._ticket_sockets.get(ticket_id, ())):
            if websocket is sender:
                continue
            try:
                await websocket.send_json(payload)
            except Exception:
                self.disconnect_ticket(ticket_id, websocket)

    def ticket_connection_count(self, ticket_id: str) -> int:
        return len(self._ticket_sockets.get(ticket_id, ()))

    def customer_watching(self, ticket_id: str) -> bool:
        """True while the ticket's customer has its chat open (FR-N04)."""
        return any(ws in self._customer_sockets for ws in self._ticket_sockets.get(ticket_id, ()))

    # --- staff queue channel ---------------------------------------------

    def connect_queue(self, websocket: Any) -> None:
        self._queue_sockets.add(websocket)

    def disconnect_queue(self, websocket: Any) -> None:
        self._queue_sockets.discard(websocket)

    async def broadcast_to_queue(self, payload: dict) -> None:
        for websocket in list(self._queue_sockets):
            try:
                await websocket.send_json(payload)
            except Exception:
                self.disconnect_queue(websocket)

    def queue_connection_count(self) -> int:
        return len(self._queue_sockets)


# One manager per process - exactly matches the single-instance assumption
# this module's docstring depends on. Imported by app/api/v1/ws_support.py
# (the endpoints, FR-C103/C104) and app/services/support_svc.py (the
# broadcast-on-write hook, FR-C105).
manager = ConnectionManager()
