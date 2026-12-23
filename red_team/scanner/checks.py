"""Live security checks against the team's own local SecureShop.

Every check performs a real request and judges the real outcome, so a fixed bug
turns green by itself. Standard library only.
"""
import http.cookiejar
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
MAILPIT = "http://127.0.0.1:8025"

# Seed accounts published in the project README (local demo data only).
ACCOUNTS = {
    "customer": ("customer", "Customer!2026#Secure"),
    "admin": ("admin", "Admin!2026#Secure"),
}


def require_local(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in LOCAL_HOSTS or parsed.username:
        raise ValueError("Only a local copy of SecureShop (localhost / 127.0.0.1) can be scanned.")
    return f"{parsed.scheme}://{parsed.netloc}"


class Skip(Exception):
    """The check could not run; this is neither a pass nor a fail."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(self, base, steps):
        self.base, self.steps, self.token = base, steps, None
        self.jar = http.cookiejar.CookieJar()
        context = ssl._create_unverified_context()  # self-signed cert; host is local only
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=context),
            urllib.request.HTTPCookieProcessor(self.jar),
            _NoRedirect,
        )

    def req(self, method, path, form=None, js=None, note=""):
        csrf = next((c.value for c in self.jar if c.name == "csrftoken"), "")
        headers = {"Referer": self.base + "/", "Origin": self.base}
        data, sent = None, ""
        if form is not None:
            data = urllib.parse.urlencode(dict(form, csrfmiddlewaretoken=csrf)).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            sent = json.dumps(form)
        elif js is not None:
            data = json.dumps(js).encode()
            headers["Content-Type"] = "application/json"
            sent = json.dumps(js)
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        elif csrf:
            headers["X-CSRFToken"] = csrf
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            response = self.opener.open(request, timeout=30)
        except urllib.error.HTTPError as error:
            response = error
        body = response.read().decode("utf-8", "replace")
        sent = re.sub(r'("(?:password\w*)": )"[^"]*"', r'\1"[hidden]"', sent)
        shown = "" if "<html" in body[:500].lower() else body[:300]
        shown = re.sub(r'("(?:access|refresh)":\s*)"[^"]*"', r'\1"[hidden]"', shown)
        self.steps.append({"method": method, "path": path, "sent": sent, "status": response.code,
                           "received": shown, "note": note})
        return response.code, body

    def web_login(self, role):
        user, password = ACCOUNTS[role]
        self.req("GET", "/dashboard/login/")
        code, _ = self.req("POST", "/dashboard/login/", form={"username": user, "password": password})
        if code != 302:
            raise Skip(f"Web login as {role} failed (HTTP {code}). Locked out? Wait 15 minutes, "
                       "or reset the demo data.")
        return self

    def api_login(self, role):
        user, password = ACCOUNTS[role]
        code, body = self.req("POST", "/api/auth/login/", js={"username": user, "password": password})
        if code != 200:
            raise Skip(f"API login as {role} failed (HTTP {code}). 429 means locked out: wait 15 minutes.")
        self.token = json.loads(body)["access"]
        return self


def _json(body):
    try:
        return json.loads(body)
    except ValueError:
        return {}


class Ctx:
    def __init__(self, base):
        self.base, self.steps = base, []

    def client(self):
        return Client(self.base, self.steps)

    def api(self, role):
        return self.client().api_login(role)

    def web(self, role):
        return self.client().web_login(role)

    def product(self, api):
        code, body = api.req("GET", "/api/products/products/?ordering=price", note="pick a product")
        data = _json(body)
        rows = data.get("results", []) if isinstance(data, dict) else data
        for row in rows:
            if row.get("stock", 0) > 2 and row.get("is_active", True):
                return row
        raise Skip("No product in stock. Reset the demo data.")


# Each check returns (vulnerable: bool, explanation: str).

def unpaid_order(ctx):
    customer, admin = ctx.api("customer"), ctx.api("admin")
    product = ctx.product(customer)
    quantity = product["stock"] + 1000
    code, body = customer.req("POST", "/api/orders/orders/",
                              js={"items": [{"product": product["id"], "quantity": quantity}]},
                              note="order with no payment and more than the stock")
    order = _json(body)
    if code == 201:
        admin.req("DELETE", f"/api/orders/orders/{order['id']}/", note="cleanup")
        return True, (f"Order #{order['id']} created without paying: quantity {quantity} "
                      f"(stock {product['stock']}), total {order.get('total_price')}.")
    if code in (400, 403, 405):
        return False, f"Direct order creation rejected (HTTP {code})."
    raise Skip(f"Unexpected HTTP {code}.")


def cart_buttons(ctx):
    web = ctx.web("customer")
    product = ctx.product(ctx.api("customer"))
    web.req("POST", "/dashboard/shop/", form={"product_id": product["id"], "quantity": 1})
    _, page = web.req("GET", "/dashboard/cart/", note="read the URL the +/- buttons call")
    url = re.search(r"fetch\('([^']*update-quantity/)'", page)
    item = re.search(r'data-item-id="(\d+)"', page)
    if not url or not item:
        raise Skip("Could not find the quantity buttons in the cart page.")
    code, _ = web.req("POST", url.group(1), js={"item_id": item.group(1), "quantity": 2})
    web.req("POST", "/dashboard/cart/clear/", form={}, note="cleanup")
    return code != 200, f"The cart page calls {url.group(1)}, which answers HTTP {code}."


def shipping_bypass(ctx):
    customer, admin = ctx.api("customer"), ctx.api("admin")
    product = ctx.product(customer)
    web = ctx.web("customer")
    web.req("POST", "/dashboard/cart/clear/", form={}, note="start with an empty cart")
    customer.req("POST", "/api/carts/cart/add/", js={"product": product["id"], "quantity": 1})
    code, body = customer.req("POST", "/api/orders/checkout/", js={}, note="second checkout endpoint")
    if code in (403, 404, 405):
        return False, f"Second checkout endpoint is not available (HTTP {code})."
    if code != 201:
        raise Skip(f"Checkout answered HTTP {code} (store credit may be used up: reset the demo data).")
    order = _json(body)
    admin.req("DELETE", f"/api/orders/orders/{order['id']}/", note="cleanup")
    total, price = float(order["total_price"]), float(product["price"])
    return total <= price, (f"Product {price:.2f}, charged {total:.2f}. The web checkout adds 5.00 "
                            "shipping; this endpoint does not.")


def inactive_product(ctx):
    admin, web = ctx.api("admin"), ctx.web("customer")
    customer = ctx.api("customer")
    product = ctx.product(customer)
    path = f"/api/products/products/{product['id']}/"
    code, _ = admin.req("PATCH", path, js={"is_active": False}, note="admin hides the product")
    if code != 200:
        raise Skip(f"Could not hide the product (HTTP {code}).")
    try:
        _, shop = web.req("GET", "/dashboard/shop/")
        listed = f'name="product_id" value="{product["id"]}"' in shop
        added, _ = customer.req("POST", "/api/carts/cart/add/", js={"product": product["id"], "quantity": 1})
    finally:
        admin.req("PATCH", path, js={"is_active": True}, note="cleanup: show it again")
        web.req("POST", "/dashboard/cart/clear/", form={}, note="cleanup")
    return listed or added == 200, (f"Hidden product still listed: {listed}; "
                                    f"add to cart answered HTTP {added}.")


def api_signup_mail(ctx):
    name = f"scan{int(time.time())}"
    email = f"{name}@example.com"
    code, _ = ctx.client().req("POST", "/api/users/signup/",
                               js={"username": name, "email": email, "password": "Scan!Local-Test-2026#"})
    if code != 201:
        raise Skip(f"API signup answered HTTP {code}.")
    time.sleep(2)
    try:
        with urllib.request.urlopen(MAILPIT + "/api/v1/messages?limit=50", timeout=10) as response:
            messages = json.load(response)["messages"]
    except OSError as error:
        raise Skip(f"Mailpit inbox is not reachable: {error}")
    sent = any(to["Address"] == email for m in messages for to in m["To"])
    return not sent, f"Account {name} created; confirmation mail sent: {sent}."


def cart_clear_get(ctx):
    web = ctx.web("customer")
    product = ctx.product(ctx.api("customer"))
    web.req("POST", "/dashboard/shop/", form={"product_id": product["id"], "quantity": 1})
    web.req("GET", "/dashboard/cart/clear/", note="plain link, no CSRF token")
    _, page = web.req("GET", "/dashboard/cart/")
    emptied = "Your cart is empty" in page
    return emptied, "A plain GET emptied the cart." if emptied else "GET did not change the cart."


def idor(ctx):
    customer, admin = ctx.api("customer"), ctx.api("admin")
    product = ctx.product(customer)
    code, body = admin.req("POST", "/api/orders/orders/",
                           js={"items": [{"product": product["id"], "quantity": 1}]},
                           note="order owned by admin")
    if code != 201:
        raise Skip(f"Could not create the target order (HTTP {code}).")
    order_id = _json(body)["id"]
    code, _ = customer.req("GET", f"/api/orders/orders/{order_id}/", note="customer reads it")
    admin.req("DELETE", f"/api/orders/orders/{order_id}/", note="cleanup")
    return code == 200, f"Customer reading admin's order #{order_id}: HTTP {code}."


def client_price(ctx):
    customer = ctx.api("customer")
    product = ctx.product(customer)
    code, _ = customer.req("POST", "/api/orders/order-items/",
                           js={"product": product["id"], "quantity": 1, "price": "0.01"})
    return code in (200, 201), f"Customer setting an item price: HTTP {code}."


def admin_pages(ctx):
    web = ctx.web("customer")
    codes = {}
    for path in ("/dashboard/", "/dashboard/users/", "/dashboard/audit/",
                 "/dashboard/orders/export/csv/", "/admin/"):
        codes[path] = web.req("GET", path)[0]
    codes["/api/docs/ (anonymous)"] = ctx.client().req("GET", "/api/docs/")[0]
    opened = [path for path, code in codes.items() if code == 200]
    return bool(opened), f"Opened without permission: {opened}" if opened else f"All blocked: {codes}"


def coupon_replay(ctx):
    web = ctx.web("customer")
    product = ctx.product(ctx.api("customer"))
    _, body = web.req("POST", "/dashboard/newsletter/signup/",
                      js={"email": f"scan{int(time.time())}@example.com"})
    coupon = _json(body).get("coupon_code")
    if not coupon:
        raise Skip("Newsletter did not issue a coupon.")
    results = []
    for _ in range(2):
        web.req("POST", "/dashboard/shop/", form={"product_id": product["id"], "quantity": 1})
        results.append(web.req("POST", "/api/carts/orders/checkout/",
                               js={"coupon_code": coupon, "use_store_credit": True})[0])
    web.req("POST", "/dashboard/cart/clear/", form={}, note="cleanup")
    if results[0] != 200:
        raise Skip(f"First checkout failed (HTTP {results[0]}): reset the demo data.")
    return results[1] == 200, f"Same coupon twice: HTTP {results[0]} then {results[1]}."


def lockout(ctx):
    client = ctx.client()
    codes = [client.req("POST", "/api/auth/login/",
                        js={"username": "scan_lockout_probe", "password": "wrong"})[0] for _ in range(7)]
    return 429 not in codes, f"7 wrong passwords answered: {codes}."


# id, title, category, severity if vulnerable, function, suggested fix
CHECKS = [
    ("unpaid-order", "Order created without payment", "Workflow bypass", "High", unpaid_order,
     "Make order creation staff-only; orders must come from the paid checkout."),
    ("cart-buttons", "Cart quantity buttons broken", "Functional bug", "High", cart_buttons,
     "Use /api/carts/cart/update-quantity/ in dashboard/templates/dashboard/cart.html."),
    ("shipping", "Second checkout skips shipping", "Business logic", "Medium", shipping_bypass,
     "Remove /api/orders/checkout/ or share one total calculation."),
    ("inactive-product", "Hidden product still sold", "Business logic", "Medium", inactive_product,
     "Filter is_active=True in the shop, the product API and add-to-cart."),
    ("api-signup", "API signup sends no confirmation", "Functional bug", "Medium", api_signup_mail,
     "Send the confirmation mail from the API signup path too."),
    ("cart-clear-get", "State change through GET", "CSRF", "Low", cart_clear_get,
     "Require POST (require_POST) for clear and remove cart actions."),
    ("idor", "Read another user's order (IDOR)", "Access control", "High", idor, ""),
    ("client-price", "Client sets the price", "Client-side trust", "High", client_price, ""),
    ("admin-pages", "Customer opens admin pages", "Access control", "High", admin_pages, ""),
    ("coupon-replay", "Coupon used twice", "Business logic", "Medium", coupon_replay, ""),
    # Keep last: it adds to the per-IP failed-login counter.
    ("lockout", "Password brute force", "Authentication", "High", lockout, ""),
]


def run_check(base, check):
    check_id, title, category, severity, function, fix = check
    ctx = Ctx(base)
    try:
        vulnerable, detail = function(ctx)
        verdict = "VULNERABLE" if vulnerable else "DEFENDED"
    except Skip as reason:
        verdict, detail = "NOT TESTED", str(reason)
    except Exception as error:  # keep the scan going and show what broke
        verdict, detail = "NOT TESTED", f"{type(error).__name__}: {error}"
    return {"id": check_id, "title": title, "category": category, "severity": severity,
            "verdict": verdict, "detail": detail, "fix": fix, "steps": ctx.steps}
