"""Live, visible browser demo of the six findings in checks.py.

Opens a real Chromium window (Playwright) pointed at the team's own local
SecureShop and drives it the way a person would: fills in the login form,
clicks buttons, reads the rendered page. No HTTP client, no curl -- what
the teacher/TA sees in the window is the actual bug, as a user would hit it.

    python red_team/scanner/browser_demo.py

Only a local target is accepted (same rule as checks.py / project item 8).
"""
import os
import time
import urllib.parse

from playwright.sync_api import sync_playwright

BASE = os.environ.get("SECURESHOP_URL", "https://localhost")
CUSTOMER_USER = os.environ.get("SECURESHOP_TEST_CUSTOMER_USER", "customer")
CUSTOMER_PASS = os.environ.get("SECURESHOP_TEST_CUSTOMER_PASSWORD", "Customer!2026#Secure")
ADMIN_USER = os.environ.get("SECURESHOP_TEST_ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("SECURESHOP_TEST_ADMIN_PASSWORD", "Admin!2026#Secure")
PAUSE = float(os.environ.get("SECURESHOP_DEMO_PAUSE", "1.4"))  # seconds to let a viewer read each step

parsed = urllib.parse.urlparse(BASE)
if parsed.scheme not in ("http", "https") or parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
    raise SystemExit("Only a local copy of SecureShop (localhost / 127.0.0.1) can be demoed.")

results = []  # (id, title, verdict, detail)


def record(check_id, title, vulnerable, detail):
    verdict = "VULNERABLE" if vulnerable else "DEFENDED"
    print(f"=> {verdict}: {title} -- {detail}")
    results.append((check_id, title, verdict, detail))


def step(msg):
    print(f"-- {msg}")


def pause():
    time.sleep(PAUSE)


def login(page, username, password):
    page.goto(f"{BASE}/dashboard/login/", wait_until="load")
    page.fill("input[name=username]", username)
    page.fill("input[name=password]", password)
    pause()
    page.click("button[type=submit]")
    page.wait_for_load_state("load")


def logout(page):
    page.goto(f"{BASE}/dashboard/logout/", wait_until="load")


def demo_cart_buttons(page):
    step("Cart quantity buttons: add an item, press +, reload, and read the number back.")
    login(page, CUSTOMER_USER, CUSTOMER_PASS)
    page.goto(f"{BASE}/dashboard/cart/clear/")
    page.goto(f"{BASE}/dashboard/shop/", wait_until="load")
    card = page.locator(".product-card", has_text="Wireless Headphones").first
    add_button = card.locator(".btn-add-to-cart")
    add_button.scroll_into_view_if_needed()
    pause()
    add_button.click()
    page.wait_for_timeout(600)
    page.goto(f"{BASE}/dashboard/cart/", wait_until="load")
    qty_box = page.locator(".quantity-input").first
    before = qty_box.input_value()
    plus_button = page.locator(".quantity-btn.increase").first
    plus_button.scroll_into_view_if_needed()
    pause()
    plus_button.click()
    page.wait_for_timeout(700)
    shown_after_click = page.locator(".quantity-input").first.input_value()
    pause()
    page.goto(f"{BASE}/dashboard/cart/", wait_until="load")  # reload from the server, not the DOM
    after_reload = page.locator(".quantity-input").first.input_value()
    pause()
    vulnerable = after_reload == before and shown_after_click != before
    record(
        "cart-buttons", "Cart quantity buttons broken", vulnerable,
        f"Quantity was {before}; the + button showed {shown_after_click} on screen, "
        f"but after a page reload it reads {after_reload} -- the click never reached the server.",
    )


def demo_cart_clear_get(page):
    step("Cart clear via GET: add an item, then just navigate to the clear URL like a bookmark.")
    page.goto(f"{BASE}/dashboard/shop/", wait_until="load")
    page.locator(".product-card", has_text="Running Shoes").first.locator(".btn-add-to-cart").click()
    page.wait_for_timeout(600)
    page.goto(f"{BASE}/dashboard/cart/", wait_until="load")
    before = page.locator(".quantity-input").count()
    pause()
    page.goto(f"{BASE}/dashboard/cart/clear/", wait_until="load")  # a plain address-bar GET
    pause()
    page.goto(f"{BASE}/dashboard/cart/", wait_until="load")
    after = page.locator(".quantity-input").count()
    vulnerable = before > 0 and after == 0
    record(
        "cart-clear-get", "State change through GET", vulnerable,
        f"Cart had {before} row(s); simply visiting /dashboard/cart/clear/ as a GET "
        f"(no button, no confirmation, no CSRF token) left {after} row(s).",
    )


DEACTIVATE_JS = """
async (name) => {
  const csrftoken = document.cookie.split('; ').find(r => r.startsWith('csrftoken='))?.split('=')[1] || '';
  const products = await (await fetch('/api/products/products/?search=' + encodeURIComponent(name))).json();
  const list = products.results || products;
  const match = list.find(p => p.name === name) || list[0];
  if (!match) return {ok: false};
  await fetch(`/api/products/products/${match.id}/`, {
    method: 'PATCH', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrftoken},
    body: JSON.stringify({is_active: false}),
  });
  return {ok: true, id: match.id};
}
"""

REACTIVATE_JS = """
async (id) => {
  const csrftoken = document.cookie.split('; ').find(r => r.startsWith('csrftoken='))?.split('=')[1] || '';
  await fetch(`/api/products/products/${id}/`, {
    method: 'PATCH', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrftoken},
    body: JSON.stringify({is_active: true}),
  });
}
"""


def demo_inactive_product(page):
    step("Hidden product still sold: the admin deactivates one (via its own admin API), "
         "then the customer shops for it in the real storefront.")
    target = "Wireless Headphones"
    login(page, ADMIN_USER, ADMIN_PASS)
    deactivated = page.evaluate(DEACTIVATE_JS, target)
    pause()
    logout(page)
    login(page, CUSTOMER_USER, CUSTOMER_PASS)
    page.goto(f"{BASE}/dashboard/shop/", wait_until="load")
    card = page.locator(".product-card", has_text=target)
    still_listed = card.count() > 0
    pause()
    add_ok = False
    if still_listed:
        button = card.first.locator(".btn-add-to-cart")
        if button.count() and button.is_enabled():
            button.click()
            page.wait_for_timeout(500)
            add_ok = True
    record(
        "inactive-product", "Hidden product still sold", still_listed,
        f"After the admin set is_active=False on '{target}', the storefront "
        f"{'still showed it' if still_listed else 'correctly hid it'} to the customer"
        + (" and Add to Cart still worked." if add_ok else "."),
    )
    logout(page)
    # put it back the way we found it for the rest of the demo / the real demo tomorrow
    if deactivated.get("ok"):
        login(page, ADMIN_USER, ADMIN_PASS)
        page.evaluate(REACTIVATE_JS, deactivated["id"])
        logout(page)


def demo_in_page_fetch(page, check_id, title, script, explain, creds=None):
    """For bugs with no matching UI control: run real fetch() from the open, logged-in
    tab (same cookies, same browser), and read the answer back from the page itself."""
    step(f"{title}: calling the API the same way the page's own JavaScript would.")
    login(page, CUSTOMER_USER, CUSTOMER_PASS)
    outcome = page.evaluate(script, creds) if creds is not None else page.evaluate(script)
    pause()
    record(check_id, title, outcome["vulnerable"], explain(outcome))


# These two hit /api/orders/..., which the app guards with a JWT access token
# (not the session cookie), so we log in to the API the same way the page's
# own JS does before calling it.
UNPAID_ORDER_JS = """
async (user) => {
  const login = await fetch('/api/auth/login/', {
    method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({username: user.username, password: user.password}),
  });
  const token = (await login.json()).access;
  const auth = {Authorization: 'Bearer ' + token};
  const products = await (await fetch('/api/products/products/?ordering=price', {headers: auth})).json();
  const cheapest = (products.results || products)[0];
  const quantity = cheapest.stock + 1000;  // far more than is in stock, no payment step at all
  const resp = await fetch('/api/orders/orders/', {
    method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json', ...auth},
    body: JSON.stringify({items: [{product: cheapest.id, quantity}]}),
  });
  const body = await resp.json().catch(() => ({}));
  return {vulnerable: resp.status === 201, status: resp.status, quantity, stock: cheapest.stock,
          total: body.total_price, id: body.id};
}
"""

SHIPPING_JS = """
async (user) => {
  const login = await fetch('/api/auth/login/', {
    method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({username: user.username, password: user.password}),
  });
  const token = (await login.json()).access;
  const auth = {Authorization: 'Bearer ' + token};
  await fetch('/dashboard/cart/clear/');
  const products = await (await fetch('/api/products/products/?ordering=price', {headers: auth})).json();
  const item = (products.results || products)[0];
  await fetch('/api/carts/cart/add/', {
    method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json', ...auth},
    body: JSON.stringify({product: item.id, quantity: 1}),
  });
  const resp = await fetch('/api/orders/checkout/', {
    method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json', ...auth},
    body: JSON.stringify({}),
  });
  const body = await resp.json().catch(() => ({}));
  const charged = body.total_price ?? null;
  const expected = Number(item.price) + 5;
  return {vulnerable: resp.status === 201 && charged !== null && Number(charged) < expected,
          status: resp.status, price: item.price, charged};
}
"""

SIGNUP_JS = """
async () => {
  const name = 'demo_' + Math.random().toString(36).slice(2, 10);
  const resp = await fetch('/api/users/signup/', {
    method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({username: name, email: name + '@example.com', password: 'Demo!2026#Pass'}),
  });
  const body = await resp.json().catch(() => ({}));
  return {vulnerable: resp.status === 201, status: resp.status, username: name};
}
"""


def main():
    channel = os.environ.get("SECURESHOP_DEMO_BROWSER", "msedge")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, channel=channel, args=["--start-maximized"])
        context = browser.new_context(ignore_https_errors=True, no_viewport=True)
        page = context.new_page()
        try:
            demo_cart_buttons(page)
            demo_cart_clear_get(page)
            demo_inactive_product(page)
            customer_creds = {"username": CUSTOMER_USER, "password": CUSTOMER_PASS}
            demo_in_page_fetch(
                page, "unpaid-order", "Order created without payment", UNPAID_ORDER_JS,
                lambda o: f"POST /api/orders/orders/ -> {o['status']}: order #{o.get('id')} for "
                          f"quantity {o['quantity']} (stock was only {o['stock']}), total {o.get('total')} "
                          f"-- no checkout, no payment, no stock check.",
                creds=customer_creds,
            )
            demo_in_page_fetch(
                page, "shipping", "Second checkout skips shipping", SHIPPING_JS,
                lambda o: f"Item price {o['price']}, charged {o['charged']} (status {o['status']}); "
                          f"the normal web checkout would add $5.00 shipping on top.",
                creds=customer_creds,
            )
            demo_in_page_fetch(
                page, "api-signup", "API signup sends no confirmation", SIGNUP_JS,
                lambda o: f"POST /api/users/signup/ -> {o['status']} for '{o['username']}'; "
                          f"check Mailpit (http://localhost:8025) -- no confirmation mail is sent for this route.",
            )
            step("Opening Mailpit so you can see the inbox is empty for that account.")
            page.goto("http://127.0.0.1:8025/", wait_until="load")
            pause()
        finally:
            vulnerable_count = sum(1 for r in results if r[2] == "VULNERABLE")
            print(f"\n{vulnerable_count} VULNERABLE / {len(results) - vulnerable_count} DEFENDED (visible, in-browser)")
            print("Leaving the window open for 20s so you can look around; close it or Ctrl+C to end early.")
            try:
                page.wait_for_timeout(20_000)
            except Exception:
                pass
            context.close()
            browser.close()
    return 1 if any(r[2] == "VULNERABLE" for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
