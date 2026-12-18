# SAMER OODA PRO

Mobile-first Persian market-intelligence and paper-trading platform.

## Current safety state
- Paper mode only.
- Live trading disabled.
- No exchange credentials are stored in the repository.
- Market, news and whale feeds are marked pending until their adapters are implemented and tested.

## Run locally

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open `/` for the responsive Persian dashboard and `/health` for service health.
