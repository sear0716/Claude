# Dexcom CGM puller

`dexcom_pull.py` downloads your Dexcom data (glucose readings, events, alerts,
calibrations, device settings) through the Dexcom API v3 and saves it as JSON
and CSV. It uses only the Python standard library (Python 3.8+).

Run it on your own computer: the sign-in step opens your browser and receives
the redirect on `localhost`.

## 1. Register an app (one time)

1. Create an account at https://developer.dexcom.com and create an app.
2. Add this redirect URI to the app exactly: `http://localhost:8765/callback`
3. Copy the app's **Client ID** and **Client Secret**.

New apps can only use the **sandbox** (test users). To read your real account
you need production access for the app; check the developer portal for how
Dexcom grants it.

## 2. Configure

```bash
export DEXCOM_CLIENT_ID="your-client-id"
export DEXCOM_CLIENT_SECRET="your-client-secret"
export DEXCOM_ENV=sandbox        # or: production
```

## 3. Sign in, then pull

```bash
python dexcom_pull.py login                 # browser sign-in, saves ~/.dexcom_tokens.json
python dexcom_pull.py range                 # which dates have data
python dexcom_pull.py pull --days 14        # last 14 days of egvs + events
python dexcom_pull.py pull --start 2026-11-01 --end 2026-11-27 \
    --endpoints egvs events alerts calibrations --devices
```

Output goes to `./dexcom_data/` (change it with `--out`):
`egvs_<dates>.csv` / `.json`, `events_<dates>.csv` / `.json`, and so on.
Share the `egvs_*.csv` file with Claude to analyze your readings.

## Notes

- Tokens are refreshed automatically. Dexcom issues a new refresh token on
  every refresh, and the script saves it. You only need `login` again if the
  token file is deleted or the refresh token is revoked.
- The token file holds access to your health data. It is created with
  owner-only permissions. Don't commit it or share it.
- `--start` / `--end` are UTC. Long ranges are split into 30-day requests
  (`--window-days` to change it).
- `systemTime` is UTC; `displayTime` is the time shown on your device.
