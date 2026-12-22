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

## Live browser demo (visible window)

`checks.py` sends raw HTTP requests and judges the response. `browser_demo.py` instead
opens a real, visible Chromium window and drives the actual storefront the way a user
would -- fills the login form, clicks "Add to Cart", clicks the cart's `+` button, visits
`/dashboard/cart/clear/` like a bookmark -- so the bug is the thing on screen, not a log line.
Good for showing the teacher/TA the finding directly, in one window, end to end.

```powershell
pip install playwright
python -m playwright install chromium
python red_team/scanner/browser_demo.py
```

Or tick **"Live browser demo"** under Team Test Scripts in the scanner UI and press
Run Scan -- its narration streams into the same Live Log, and a window opens on the
machine running `server.py`. Needs `playwright` installed once (not in `requirements.txt`:
it is a Red Team testing tool, not part of the shipped app, same as Bandit/pip-audit above).
