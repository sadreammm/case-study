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

Streamlit provides a lightweight browser chat with streamed replies, car cards and a viewing calendar. FastAPI owns search, scheduling and state and streams chat events to the client. A small Python agent uses Pydantic tool definitions so the model can translate natural language into validated calls. SQLite applies hard filters such as make, year and price before keyword ranking over listing text. It also persists profiles, chats, shortlists and bookings in one local database.

## Design and scope

The model reads listing facts through tools and uses seller wording as evidence. Missing facts stay unknown. Chat history and listing IDs resolve references like “the first Mazda” and “it.” The browser retains a profile token so **New chat** can recall the buyer’s name, preferences, recent searches and saved cars. The assistant handles small talk and steers non-automotive and competitor requests back to the inventory. The server checks demo availability for managed cars Monday–Saturday, 08:00–20:00 Dubai time, and requires confirmation before a chat booking. A buyer’s budget and needs qualify a lead for export to `runtime/leads.csv`.

A production version could connect the demo calendar to real seller availability, deliver seller callbacks and alerts, and add account sign-in across devices. This prototype keeps those records and the inventory local.

## Demo transcripts and tests

- [Multi-turn inventory search](assets/demo-transcripts.md#follow-a-listing-across-turns) shows the returned Mazda and follow-up questions about mileage and warranty.
- [Recall in a new chat](assets/demo-transcripts.md#recall-a-search-and-saved-car-in-a-new-chat) shows **New chat** with the same buyer profile, followed by recall of a white SUV search and saved Mazda.

The transcripts were captured with Claude Haiku 5.5 through OpenRouter. Run the offline suite with `uv run pytest -m "not live"`. The suite includes Gemini adapter tests, booking and lead tests, and Streamlit interaction tests.
