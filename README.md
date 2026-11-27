# dubizzle Cars Assistant

A FastAPI backend and Streamlit chat client for the 100 listings in the supplied workbook. Buyers can search the inventory, ask follow-up questions about a car, save favourites and book demo viewings. Returning buyers can open a new chat and pick up where they left off.

## Run locally

Install Python 3.12 or 3.13 and [uv](https://docs.astral.sh/uv/). Run these commands from the directory containing `main.py` and `app.py`.

```sh
uv sync --locked
```

Copy `.env.example` to `.env`. Create a Gemini API key in a Google AI Studio project with free-tier access, then set these values in `.env`. Gemini 3.5 Flash-Lite offers free input and output within the available quota. [Create a Gemini API key](https://aistudio.google.com/apikey) · [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing/#gemini-3.5-flash-lite)

```dotenv
GEMINI_API_KEY=your_key_here
GEMINI_MODEL=gemini-3.5-flash-lite
AI_MODE=auto
FORCE_PROVIDER=gemini
EMBEDDINGS=off
```

Start FastAPI in one terminal. It imports the bundled workbook on startup and serves interactive API docs at [localhost:8000/docs](http://127.0.0.1:8000/docs).

```sh
uv run uvicorn main:app --host 127.0.0.1 --port 8000
```

Start the client in a second terminal, then open [localhost:8501](http://127.0.0.1:8501).

```sh
uv run streamlit run app.py --server.address 127.0.0.1
```

For a limited demo without a key, set `AI_MODE=local`. If you already use OpenRouter, `OPENROUTER_API_KEY` and `FORCE_PROVIDER=openrouter` select that optional route. Keep `.env` out of the submission.

## Why this stack

I chose Streamlit for a browser-based chat with streaming replies, car cards and a viewing calendar. FastAPI owns the inventory, booking and state APIs. A small Python agent uses Pydantic tools so the backend can validate model-generated arguments. SQL filters structured fields such as make, year and price, then Python ranks the remaining listings by matching terms in the listing text. SQLite also keeps chats, buyer profiles, searches and bookings across restarts in one local database.

## Design and scope

**Design decisions.** The assistant grounds listing answers in seller evidence and treats missing facts as unknown. Listing IDs resolve follow-ups within a chat. The browser reuses a profile token to recall the buyer’s name, preferences, searches and saved cars across chats. The assistant handles small talk and declines unrelated or competitor requests. The backend enforces confirmation and availability for managed viewings Monday–Saturday, 08:00–20:00 Dubai time, and exports qualified leads with a budget and needs to `runtime/leads.csv`.

**Out of scope.** A production version could sync the demo calendar with real seller availability, deliver seller callbacks and alerts, and recognize buyers across devices through account sign-in.

## Screenshots

These screenshots show the two required flows in an earlier Streamlit build. The linked transcripts show the same capabilities in the current tool-calling build.

### Multi-turn inventory conversation

The buyer filters for a Mazda, asks the price of the same car, and saves it to the shortlist. [Current inventory transcript](assets/demo-transcripts.md#follow-a-listing-across-turns)

![Streamlit chat showing a Mazda search under AED 40,000, a follow-up price question and the car saved to the shortlist.](assets/inventory-conversation.png)

### Recall in a new chat

The buyer selects **New chat** in the same profile. The new conversation recalls the previous budget, parking-sensor requirement, search and shortlisted Mazda. [Current recall transcript](assets/demo-transcripts.md#recall-a-search-and-saved-car-in-a-new-chat)

![A separate Streamlit chat recalling a budget under AED 40,000, parking sensors, the previous Mazda search and saved listing #12.](assets/returning-buyer.png)

## Tests

Run the offline suite with `uv run pytest -m "not live"`. The current transcripts were captured with Claude Haiku 5.5 through OpenRouter.
