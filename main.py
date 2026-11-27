import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated
from uuid import UUID

from dotenv import load_dotenv
from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from httpx import HTTPError
from pydantic import BaseModel, ConfigDict, Field

from cars.agent import Agent
from cars.agents.local import LocalAgent
from cars.embeddings import GeminiEmbedder
from cars.inventory import import_inventory, public_text
from cars.providers import configured_providers
from cars.search import Filters, LocalEmbedder, Search
from cars.store import Problem, Store

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("uvicorn.error")
Token = Annotated[str, Header(alias="X-Profile-Token", min_length=24, max_length=80)]
OptionalToken = Annotated[str | None, Header(alias="X-Profile-Token", min_length=24, max_length=80)]


class ChatInput(BaseModel):
    request_id: UUID
    message: Annotated[str, Field(min_length=1, max_length=1500)]
    model_config = ConfigDict(str_strip_whitespace=True)


class BookingInput(BaseModel):
    request_id: UUID
    listing_id: int
    slot: str = Field(max_length=40)


class CancelBookingInput(BaseModel):
    expected_slot: str = Field(max_length=40)


class MoveBookingInput(CancelBookingInput):
    slot: str = Field(max_length=40)


class PreferencesInput(BaseModel):
    budget_min: int | None = Field(default=None, ge=0, le=1_000_000_000)
    budget_max: int | None = Field(default=None, ge=0, le=1_000_000_000)
    needs: str = Field(default="", max_length=250)
    display_name: str = Field(default="", max_length=60)


class ChatTitleInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=70)


def event(kind, payload):
    return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


def providers_for(transport=None):
    if os.getenv("AI_MODE", "auto").casefold() == "local":
        return []
    return configured_providers(transport)


def create_app(*, workbook=None, runtime=None, transport=None, answer_transport=None, now=None):
    @asynccontextmanager
    async def lifespan(api):
        load_dotenv(ROOT / ".env")
        directory = Path(runtime or os.getenv("CARS_RUNTIME") or ROOT / "runtime")
        database = directory / "cars.sqlite3"
        source = Path(workbook or os.getenv("CARS_WORKBOOK") or ROOT / "Copy_of_sample_cars_dataset.xlsx")
        ids = frozenset(int(value) for value in os.getenv("DEMO_MANAGED_IDS", "4,12,80").split(",") if value.strip())
        version = await asyncio.to_thread(import_inventory, source, database, ids)
        embedder = None
        try:
            embedding_mode = os.getenv("EMBEDDINGS", "off")
            if embedding_mode == "local":
                embedder = LocalEmbedder(directory / "models")
            elif embedding_mode == "gemini":
                embedder = GeminiEmbedder(os.getenv("GEMINI_API_KEY"), transport=transport)
            search = Search(database, version, embedder)
        except (HTTPError, ImportError, OSError, RuntimeError, ValueError) as error:
            LOG.warning("Semantic index unavailable (%s); using lexical search", type(error).__name__)
            search = Search(database, version)
        store = Store(database, directory / "leads.csv", **({"now": now} if now else {}))
        store.refresh_leads_csv()
        providers = providers_for(transport or answer_transport)
        agent = Agent(search, store, providers) if providers else LocalAgent(search, store)
        api.state.search, api.state.store, api.state.agent = search, store, agent
        api.state.providers = [provider.name for provider in providers]
        yield

    api = FastAPI(title="Car search API", lifespan=lifespan)

    @api.exception_handler(Problem)
    async def problem_handler(request, exc):
        return JSONResponse({"detail": str(exc), "code": exc.code}, status_code=exc.status)

    @api.get("/health")
    def health():
        return {"status": "ready", "listings": len(api.state.search.terms), "semantic": bool(api.state.search.vectors),
                "embedding_model": getattr(api.state.search.embedder, "name", None),
                "providers": api.state.providers or ["local"],
                "answer_provider": api.state.providers[0] if api.state.providers else "local"}

    @api.post("/sessions")
    def start(x_profile_token: OptionalToken = None):
        return api.state.store.start(x_profile_token)

    @api.get("/sessions")
    def sessions(x_profile_token: Token, q: Annotated[str, Query(max_length=150)] = "",
                 limit: Annotated[int, Query(ge=1, le=100)] = 30):
        return api.state.store.sessions(x_profile_token, q.strip(), limit)

    @api.get("/sessions/{session_id}")
    def conversation(session_id: str, x_profile_token: Token):
        return api.state.store.conversation(x_profile_token, session_id)

    @api.put("/sessions/{session_id}/title")
    def rename(session_id: str, payload: ChatTitleInput, x_profile_token: Token):
        return api.state.store.rename(x_profile_token, session_id, payload.title)

    @api.get("/profile")
    def profile(x_profile_token: Token):
        return api.state.store.profile(x_profile_token)

    @api.put("/profile/preferences")
    def preferences(payload: PreferencesInput, x_profile_token: Token):
        changes = payload.model_dump(exclude_unset=True)
        if "needs" in changes:
            changes["needs"] = public_text(changes["needs"]).strip()
        if "display_name" in changes:
            changes["display_name"] = " ".join(public_text(changes["display_name"]).split())
        if "budget_max" in changes:
            changes["budget_exclusive"] = False
        return api.state.store.update_profile(x_profile_token, changes)

    @api.get("/profile/saved")
    def saved_cars(x_profile_token: Token):
        profile = api.state.store.profile(x_profile_token)
        return [row for identity in reversed(profile["saved"]) if (row := api.state.search.get(identity))]

    @api.put("/profile/saved/{listing_id}")
    def save_car(listing_id: int, x_profile_token: Token):
        if api.state.search.get(listing_id) is None:
            raise Problem("Listing not found.", 404)
        return api.state.store.set_saved(x_profile_token, listing_id, True)

    @api.delete("/profile/saved/{listing_id}")
    def unsave_car(listing_id: int, x_profile_token: Token):
        return api.state.store.set_saved(x_profile_token, listing_id, False)

    @api.get("/inventory/{listing_id}")
    def listing(listing_id: int):
        car = api.state.search.get(listing_id)
        if car is None:
            raise Problem("Listing not found.", 404)
        return car

    @api.post("/inventory/search")
    def inventory(filters: Filters, limit: Annotated[int, Query(ge=1, le=20)] = 3,
                  offset: Annotated[int, Query(ge=0)] = 0):
        return api.state.search.run(filters, limit=limit, offset=offset)

    @api.get("/inventory/{listing_id}/slots")
    def slots(listing_id: int, day: date, x_profile_token: OptionalToken = None, booking_id: str | None = None):
        store = api.state.store
        return {"slots": store.slots(api.state.search.get(listing_id), day, x_profile_token, booking_id), "today": store.now().date()}

    @api.post("/bookings", status_code=201)
    def book(payload: BookingInput, x_profile_token: Token):
        return api.state.store.book(x_profile_token, api.state.search.get(payload.listing_id), payload.slot, str(payload.request_id))

    @api.put("/bookings/{booking_id}/slot")
    def move_booking(booking_id: str, payload: MoveBookingInput, x_profile_token: Token):
        store = api.state.store
        return store.change_booking(x_profile_token, booking_id, payload.expected_slot, store.parse_slot(payload.slot))

    @api.post("/bookings/{booking_id}/cancel")
    def cancel_booking(booking_id: str, payload: CancelBookingInput, x_profile_token: Token):
        return api.state.store.change_booking(x_profile_token, booking_id, payload.expected_slot)

    @api.get("/viewings/inventory")
    def bookable_inventory():
        return [row for row in api.state.search.candidates(Filters()) if row["managed"]]

    @api.get("/bookings")
    def bookings(x_profile_token: Token, include_cancelled: bool = False):
        return [{**booking, "listing": api.state.search.get(booking["listing_id"])}
                for booking in api.state.store.bookings(x_profile_token, include_cancelled)]

    @api.get("/sessions/{session_id}/turns/{request_id}")
    def completed_turn(session_id: str, request_id: UUID, x_profile_token: Token):
        result = api.state.store.get_turn(x_profile_token, session_id, str(request_id))
        if result is None:
            raise Problem("This turn has not completed.", 404)
        return result

    @api.post("/sessions/{session_id}/chat")
    async def chat(session_id: str, payload: ChatInput, request: Request, x_profile_token: Token):
        store = api.state.store
        store.get_turn(x_profile_token, session_id, str(payload.request_id), payload.message)

        async def stream():
            yield event("status", {"message": "Checking your request…", "request_id": str(payload.request_id)})
            queue: asyncio.Queue = asyncio.Queue()

            async def produce():
                try:
                    async for item in api.state.agent.stream(x_profile_token, session_id, str(payload.request_id),
                                                             payload.message):
                        await queue.put(item)
                except Exception:
                    LOG.exception("Chat processing failed for request %s", payload.request_id)
                    await queue.put({"type": "error",
                                     "message": "The assistant couldn’t complete that request. Please retry the same message.",
                                     "status": 503, "code": "temporarily_unavailable"})
                finally:
                    await queue.put(None)

            task = asyncio.create_task(produce())
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=5)
                    except TimeoutError:
                        yield ": keep-alive\n\n"
                        continue
                    if item is None:
                        break
                    if await request.is_disconnected():
                        task.cancel()
                        return
                    kind = item.get("type")
                    if kind == "text":
                        yield event("text", {"delta": item.get("text") or item.get("delta", "")})
                    elif kind == "text_reset":
                        yield event("text_reset", {})
                    elif kind == "status":
                        yield event("status", {"message": item.get("message", ""), "request_id": str(payload.request_id)})
                    elif kind == "tool":
                        yield event("tool", {key: item.get(key) for key in ("name", "phase", "duration_ms", "error")})
                    elif kind == "listings":
                        yield event("listings", {"listings": item.get("listings", []),
                                                 "layout": item.get("layout", "cards")})
                    elif kind == "choices":
                        yield event("choices", {"choices": item.get("choices", [])})
                    elif kind == "error":
                        yield event("error", {"message": item.get("message", "The assistant is unavailable."),
                                              "code": item.get("code"), "status": item.get("status", 503)})
                        return
                    elif kind == "done":
                        yield event("done", item["turn"])
            finally:
                if not task.done():
                    task.cancel()

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return api


app = create_app()
