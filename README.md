# dubizzle Cars Assistant

A conversational assistant for exploring 100 used-car listings, saving favourites and booking a demo viewing.

## Run locally

Install Python 3.12 or 3.13 and [uv](https://docs.astral.sh/uv/). From the project root, install the dependencies and copy the example configuration.

```powershell
uv sync --locked
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

To use Gemini, paste your Google AI Studio key after `GEMINI_API_KEY=` in `.env` and save the file. With the default configuration and no key, the assistant uses built-in rules to handle common requests such as finding a Mazda under AED 40,000 or booking a viewing. [Get a Google AI Studio key](https://aistudio.google.com/apikey)

In the same terminal, start the FastAPI backend and leave it running.

```shell
uv run uvicorn main:app --host 127.0.0.1 --port 8000
```

Open a second terminal in the project folder and start the Streamlit interface.

```shell
uv run streamlit run app.py --server.address 127.0.0.1
```

Keep both terminals open while using [the assistant](http://127.0.0.1:8501).

## Why this stack

Streamlit puts chat, listing cards and a booking calendar in one interactive client. A small typed controller gives FastAPI explicit control over which tools Gemini can call. SQL handles hard limits such as price and year, while text ranking over seller descriptions handles preferences such as parking assistance. SQLite fits both the small inventory and persistent buyer profiles, so the reviewer can run the project locally with a single database file.

## Implementation and scope

FastAPI imports the workbook and retains seller excerpts for facts extracted from free text. Listings with unknown prices are excluded from budget searches. The backend keeps the displayed listing IDs and the selected car in session state to resolve follow-ups such as “the second one.” A browser token connects new chats to the buyer’s saved preferences and shortlist.

Listings #4, #12 and #80 simulate managed cars. Chat and calendar bookings share availability checks for half-hour viewings Monday through Saturday, 08:00–20:00 Dubai time. A buyer’s stated maximum budget and needs qualify a lead for `runtime/leads.csv`. A production version could connect to live seller calendars and support authenticated profiles across devices.

## Screenshots

**Session 1 — inventory exploration.** The buyer finds a Mazda under AED 40,000, asks its price and saves it.

![The assistant quotes the Mazda’s AED 35,000 asking price and saves listing 12.](assets/inventory-conversation.png)

**Session 2 — returning buyer.** After selecting **New chat**, the buyer asks about their budget. The assistant recalls the budget, parking sensors and saved car from the previous conversation.

![A new chat recalls the AED 40,000 budget, parking sensors and saved listing 12. Both chats appear in the sidebar.](assets/returning-buyer.png)
