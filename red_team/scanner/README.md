# Red Team Scanner

One-page UI that runs live checks and the team's test scripts against our **own local** SecureShop.

```powershell
docker compose up -d --build --wait
python red_team/scanner/server.py
```

Open http://127.0.0.1:8787 and press **Scan website**. Reports are saved in `red_team/evidence/scanner/`.

- `checks.py` — live checks; each sends real requests and judges the outcome.
- `server.py` — local web server; also runs the scripts in `red_team/live_tests/`.
- Only `localhost` targets are accepted (project rules, item 8). Python standard library only.

Checks place orders, spend the demo customer's store credit and create throwaway accounts.
Restore the demo data with:

```powershell
docker compose exec web python manage.py seed_data --clear
```

The lockout check adds 7 failed logins to your IP; after about 3 scans in 15 minutes, logins are blocked until the lockout expires.
