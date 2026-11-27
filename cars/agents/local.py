"""Keyless deterministic demo agent.

This is intentionally a separate interface from the LLM agent. It keeps the
original regex router alive for environments without API keys but is never
imported by the streaming agent path.
"""

from __future__ import annotations


from cars.chat import Chat
from cars.intent import RECALL, local_decision, scope_decision, search_action
from cars.search import ALIASES


class LocalRouter:
    """Only the deterministic catalog shortcuts the keyless demo still needs."""

    def __init__(self, search):
        self.search = search

    async def decide(self, message, context):
        if decision := scope_decision(message):
            return decision, "catalog"
        if RECALL.search(message):
            return local_decision(message, context, self.search), "catalog"
        if decision := search_action(message, context, self.search):
            return decision, "catalog"
        make = ALIASES.get(message.strip().casefold().rstrip(".!?"), message.strip().casefold().rstrip(".!?"))
        if make in self.search.makes:
            return local_decision(message, context, self.search), "catalog"
        return local_decision(message, context, self.search), "local"


class LocalAgent:
    def __init__(self, search, store):
        self.store = store
        self.chat = Chat(search, store, LocalRouter(search))
        self.provider_names = ["local"]

    async def stream(self, token, session, request_id, message):
        replay = self.store.get_turn(token, session, request_id, message)
        if replay:
            yield {"type": "status", "message": "Loading the saved reply…"}
            if replay.get("listings"):
                yield {"type": "listings", "listings": replay["listings"],
                       "layout": replay.get("presentation", "cards")}
            if replay.get("text"):
                yield {"type": "text", "delta": replay["text"]}
            yield {"type": "done", "turn": replay, "replay": True}
            return
        yield {"type": "status", "message": "Checking the built-in demo rules…"}
        try:
            result = await self.chat.process(token, session, request_id, message)
        except Exception as error:
            yield {"type": "error", "message": str(error), "status": getattr(error, "status", 503),
                   "code": "temporarily_unavailable"}
            return
        if result.get("listings"):
            yield {"type": "listings", "listings": result["listings"],
                   "layout": result.get("presentation", "none")}
        text = result.get("text", "")
        for start in range(0, len(text), 36):
            yield {"type": "text", "delta": text[start:start + 36]}
        yield {"type": "done", "turn": result}
