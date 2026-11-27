# dubizzle Cars Assistant

A conversational assistant for exploring 100 used-car listings, saving favourites and booking a demo viewing.

## Run locally

Install Python 3.12 or 3.13 and [uv](https://docs.astral.sh/uv/). From the project root, install the dependencies and copy the example configuration.

```powershell
uv sync --locked
Copy-Item .env.example .env
```

For Gemini, set `GEMINI_API_KEY` in `.env` to your [Google AI Studio key](https://aistudio.google.com/apikey). Leaving it empty runs the local interpreter. Start FastAPI in the first terminal.

```shell
uv run uvicorn main:app --host 127.0.0.1 --port 8000
```

In a second terminal, start Streamlit and open [the assistant](http://127.0.0.1:8501).

```shell
uv run streamlit run app.py --server.address 127.0.0.1
```

## Why this stack

Streamlit puts chat, listing cards and a booking calendar in one interactive client. A small typed controller gives FastAPI explicit control over which tools Gemini can call. SQL handles hard limits such as price and year, while text ranking over seller descriptions handles preferences such as parking assistance. SQLite fits both the small inventory and persistent buyer profiles, so the reviewer can run the project locally with a single database file.

## Implementation and scope

FastAPI imports the workbook and retains seller excerpts for facts extracted from free text. Listings with unknown prices are excluded from budget searches. The backend keeps the displayed listing IDs and the selected car in session state to resolve follow-ups such as “the second one.” A browser token connects new chats to the buyer’s saved preferences and shortlist.

Listings #4, #12 and #80 simulate managed cars. Chat and calendar bookings share availability checks for half-hour viewings Monday through Saturday, 08:00–20:00 Dubai time. A buyer’s stated maximum budget and needs qualify a lead for `runtime/leads.csv`. A production version could connect to live seller calendars and support authenticated profiles across devices.

## Terminal evidence

**Session 1 — inventory exploration.** Excerpts from a local run with the supplied workbook.

```text
Buyer: My budget is under AED 40,000. I need parking sensors. Show me Mazda cars.
Assistant: I found 1 Mazda listing under AED 40,000. Best matches are ranked by the seller’s listing text.
Listings: #12 2019 mazda 3
Buyer: What is its price?
Assistant: 2019 Mazda 3 (#12) lists AED 35,000 as its asking price. The source says “PRICE REDUCED 35000 AED Mazda 3 2019 Model Scratch less”.
Buyer: Save the first one
Assistant: Saved 2019 Mazda 3 (#12) to your shortlist.
```

**Session 2 — returning buyer.** The backend restarted and opened a new chat with the same buyer token.

```text
Buyer: What was my budget?
Assistant: Your saved name is Noor. Your saved budget is under AED 40,000. You told me you need parking sensors. Saved cars: #12. Last search: mercedes-benz.
```
