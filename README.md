# Market Tracker Hub (Chartink Screener)

Streamlit app for Indian-stock screening: live Chartink scan -> Supabase history ->
recurring-signal analysis -> optional allocation -> watchlist.

Entry point: `chartink_screener.py`

See `replit.md` for the full feature and data-model reference.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .streamlit/secrets.toml.example .streamlit/secrets.toml   # then fill in the real URL
streamlit run chartink_screener.py
```

## Configuration

One secret is required: `SUPABASE_DATABASE_URL` (Supabase Transaction-pooler Postgres URL).
Provide it via `.streamlit/secrets.toml` locally, via **App settings -> Secrets** on
Streamlit Community Cloud, or as an environment variable.
**Never commit credentials to the repository.**

## Deploy

Streamlit Community Cloud, Python 3.12, main file `chartink_screener.py`.
Dependencies are pinned in `requirements.txt` (do not add `uv.lock`/`pyproject.toml`;
Community Cloud would prefer them over `requirements.txt`).
