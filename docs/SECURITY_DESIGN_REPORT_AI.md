# SecureShop — Security Design Report

> **Course:** CET431 — Software Security (Fall 2026)  
> **Application:** SecureShop E-Commerce Platform  
> **Document date:** 25 November 2026  
> **Target environment:** HTTPS localhost deployment using Docker Compose, Nginx, Django/Gunicorn, and PostgreSQL  
> **Purpose:** Source document for conversion to an 8–12 page PDF. Preserve the section order, tables, and evidence caveats below.

## AI PDF Conversion Instructions

- Produce a polished academic PDF of approximately 8–12 pages.
- Use one consistent title page, table of contents, numbered headings, and landscape layout only for large matrices.
- Use the project facts below; do not invent evidence or claim that untested controls were verified.
- Mark evidence as **Verified**, **Implemented but not independently re-verified**, or **Not tested** according to the report.
- Include the architecture diagram as a text/box diagram and keep code locations as monospaced references.
- Retain the test accounts supplied in this document.
- Do not publish credentials in an external/publicly hosted copy; they are intentionally documented for the course submission.

# 1. Executive Summary

SecureShop is a hardened Django e-commerce application that implements web storefront, cart, checkout, orders, products, newsletters, coupons, profiles, JWT APIs, and staff/admin management. Security is implemented across five main layers:

1. **Transport security:** TLS termination at Nginx, HTTP-to-HTTPS redirection, secure cookie settings, and HTTPS-aware Django configuration.
2. **Authentication:** Django authentication, PBKDF2 password hashing, login lockout, rate limiting, 30-minute sliding sessions, JWT access/refresh separation, and refresh-token blacklisting.
3. **Authorization:** Staff/admin route guards and owner-scoped order queries.
4. **Application integrity:** Server-side prices, atomic checkout, stock locking, store-credit checks, coupon replay prevention, ORM parameterized queries, template escaping, and CSRF middleware.
5. **Accounting:** Audit records for authentication, authorization failures, and privileged model changes.

The implemented controls defend the principal e-commerce assets and have been reviewed through unit tests and an authorized local red-team test process. Automated and live evidence exists for several defenses, while a small number of controls remain source-verified or not yet fully re-tested.

# 2. System Overview and Architecture

## 2.1 Components

| Component | Technology | Responsibility |
|---|---|---|
| Browser/API client | Web browser, HTTP client, or API client | User interaction and request creation |
| Nginx | Nginx reverse proxy | TLS 1.2/1.3 termination, HTTP redirect, reverse proxy, static/media headers |
| Django application | Django 5.2 + Gunicorn | Web UI, REST APIs, authentication, authorization, business logic |
| PostgreSQL | PostgreSQL 16 | Persistent accounts, products, carts, orders, coupons, and audit data |
| Docker network | Docker Compose | Internal service isolation; PostgreSQL and Gunicorn are not directly exposed to the host |

## 2.2 Architecture Diagram

```text
Browser / API Client
        |
        | HTTPS:443 (TLS 1.2 / 1.3)
        v
+-------------------------+
| Nginx                   |
| - TLS termination       |
| - 301 HTTP to HTTPS     |
| - reverse proxy         |
| - security headers      |
+-----------+-------------+
            |
            | Plain HTTP inside private Docker network
            v
+-------------------------+
| Gunicorn + Django 5.2   |
| users / products        |
| carts / orders          |
| dashboard / audit / DRF |
+-----------+-------------+
            |
            | PostgreSQL protocol inside private Docker network
            v
+-------------------------+
| PostgreSQL 16           |
| persistent Docker volume|
+-------------------------+
```

## 2.3 Django Application Modules

- **users:** custom profile, store credit, coupons, coupon usage, newsletter subscriptions, and RBAC helpers.
- **products:** categories and products with search, filtering, pagination, and server-controlled pricing.
- **carts:** cart items and atomic web/API checkout.
- **orders:** orders and order items with owner scoping and server-side prices.
- **dashboard:** storefront, cart/profile UI, account confirmation, newsletter signup, staff dashboard, and audit views.
- **audit:** login-failure tracking, lockout, authentication events, access-denial logging, model-change signals, and audit records.

# 3. Threat Model

## 3.1 Assets

| Asset | Security requirement | Primary storage |
|---|---|---|
| Usernames and password hashes | Confidentiality and integrity | Django authentication database |
| Customer profiles and store credit | Integrity and authorization | `users_userprofile` |
| Orders and order history | Confidentiality and integrity | `orders_order`, `orders_orderitem` |
| Products and prices | Integrity and availability | `products_product` |
| Coupons and coupon usage | Integrity and replay resistance | `users_coupon`, `users_couponusage` |
| Admin/staff control plane | Confidentiality and least privilege | Django admin and dashboard |
| Audit records | Integrity and non-repudiation | `audit_auditlog` |
| TLS private key and application secrets | Confidentiality | Docker cert/secret storage and environment variables |

## 3.2 Actors and Attackers

- **Anonymous visitor:** browses public pages and attempts registration/login abuse.
- **Registered customer:** may interact with their cart, profile, and orders.
- **Staff user:** manages products, users, orders, and operational information.
- **Administrator:** has the highest application privilege.
- **External attacker:** performs network, credential, injection, replay, CSRF, or brute-force attacks.
- **Malicious authenticated customer:** attempts IDOR, role escalation, price tampering, coupon replay, or transaction abuse.
- **Compromised staff account:** represents an insider or credential-theft risk that least-privilege and auditing may reduce but not eliminate.

## 3.3 Entry Points

| Entry point | Potential abuse |
|---|---|
| `/dashboard/login/` and `/api/auth/login/` | Credential brute force, account enumeration, authentication abuse |
| `/dashboard/logout/` and `/api/auth/logout/` | Session or refresh-token replay |
| `/dashboard/register/` and profile routes | Invalid data, account takeover, profile tampering |
| `/dashboard/cart/`, `/api/carts/*`, and `/api/carts/orders/checkout/` | Quantity tampering, unauthorized cart access, payment/workflow bypass |
| `/api/orders/*` | IDOR, status/price tampering, unauthorized order edits |
| `/dashboard/newsletter/signup/` | Coupon discovery/replay, malformed input, stored input abuse |
| `/dashboard/users/`, `/dashboard/audit/`, `/admin/`, `/api/docs/` | Privilege escalation and sensitive information exposure |
| Search and filtering parameters | SQL injection and XSS payload handling |
| Nginx port 80/443 | TLS downgrade, request-header spoofing, proxy misuse |

## 3.4 Trust Boundaries

1. **Browser ↔ Nginx:** the browser may be controlled or malicious; HTTPS and Django CSRF/cookie protections form the boundary.
2. **Nginx ↔ Django:** requests originate outside the private network and must not be trusted for IP address, user identity, price, quantity, or authorization.
3. **Django ↔ PostgreSQL:** SQL and transaction calls must preserve authorization and integrity, use transactions, and avoid raw SQL.
4. **User/role state ↔ application state:** client session, JWT claims, and submitted fields cannot grant privilege or determine server-side price or status.
5. **Audit storage ↔ application:** audit records must not accept user-controlled password values or replace actor/IP metadata.

# 4. STRIDE Threat Analysis

| STRIDE | Threat scenario | Existing control | Residual risk |
|---|---|---|---|
| Spoofing | Attacker uses stolen credentials or forges identity | PBKDF2/Django authentication, lockout, JWT blacklist, secure cookies | MFA is not globally enforced; secrets and reset channels require operational protection |
| Tampering | Client changes price, quantity, status, or coupon data | Read-only/API price fields, server-side DB prices, quantity validation, atomic checkout, coupon usage constraint | Malformed-input coverage should remain under periodic testing |
| Repudiation | User denies an action | Audit model, middleware, signals, actor/IP/user-agent/path capture | Audit database is editable by a database administrator; external immutable log shipping is recommended |
| Information disclosure | Unauthorized order, admin, docs, or error data is read | Owner-scoped queries, staff/admin guards, generic errors, admin-only Swagger | Production database backups and logs need strict access controls |
| Denial of service | Excessive login or API traffic | Login lockout, 15-minute lockout window, DRF anonymous/user throttling | Local-memory throttle counters are per worker; Redis would provide distributed exact limits |
| Elevation of privilege | Customer accesses staff/admin operations | `is_staff`, `is_superuser`, staff decorators, DRF permission classes | Compromised staff/admin account remains a high-impact scenario |

# 5. Security Controls

## 5.1 Transport Security

Nginx terminates TLS and redirects port 80 to HTTPS. TLS 1.2 and 1.3 are enabled with forward-secret and AEAD cipher configuration. Django marks session and CSRF cookies `Secure`, sets the session cookie `HttpOnly`, applies `SameSite=Lax`, and denies frame embedding with `X-Frame-Options: DENY`. `TRUST_PROXY_HEADERS` is enabled only behind Nginx, which overwrites `X-Forwarded-For`.

HSTS is configurable. The submission environment defaults to HSTS 0 for safe testing; production should enable a gradually increased HSTS max-age after trusted certificates are established.

## 5.2 Authentication and Session Security

- Django password hasher: PBKDF2 by default.
- Minimum password length: 10 characters, with Django similarity, common-password, and numeric-password validators.
- Login lockout: five failures for a username/IP combination trigger a 429 response for 15 minutes; broader IP spraying is also limited.
- Session timeout: 30-minute sliding timeout.
- JWT access lifetime: 15 minutes.
- JWT refresh lifetime: one day with refresh-token rotation and blacklist.
- Logout revokes/blacklists refresh tokens.
- Confirmation links use signed tokens and console/email delivery rather than embedding a permanent code in the page.

## 5.3 Authorization and Least Privilege

Orders are owner-scoped for regular users and staff-only for broader access. Staff and admin routes use decorators or DRF permissions. API documentation requires an admin session. Admin actions require Django admin authentication and appropriate role permissions. Self-role escalation is prevented for administrators changing their own role.

## 5.4 Business and Data Integrity

Checkout is transactionally guarded with `transaction.atomic()` and `select_for_update()`. Store credit must cover the database-calculated total, stock must be available, and quantities are validated. Coupon redemption creates a `CouponUsage` record constrained to one redemption per `(user, coupon)` pair. Newsletter codes use `secrets.token_hex(6)` rather than predictable sequential numbering.

## 5.5 Input Handling

Django forms and serializers validate submitted fields. Database queries use Django ORM parameterization. Templates rely on auto-escaping. Dynamic DOM output uses `textContent` rather than `innerHTML`. CSRF middleware protects state-changing requests, and API authentication uses JWT rather than a CSRF-exempt session-only design.

## 5.6 Accounting and Auditability

`AuditLog` records login success/failure/lockout, logout, access denial, and create/update/delete events for security-relevant models. Records include actor, IP address, user-agent, path, action, old/new values, and timestamps. Password values are represented only as a changed marker, not stored as plaintext or as the old/new password.

# 6. Complete Security Coverage Matrix

| Course topic | SecureShop feature/entry point | Implemented defense | Verification status | Evidence/limitation |
|---|---|---|---|---|
| Excessive client-side trust (Lab 1) | Order items and checkout | Server reads product price/status and rejects client-controlled status/price | Verified for sampled live test | `orders/serializers.py`; live H6 regression |
| Business-rule coupons (Lab 2.1) | Newsletter coupon and checkout | Cryptographically random coupon; unique coupon usage per user | Implemented; coupon replay requires final live rerun | `users/models.py`; `dashboard/views.py`; `carts/views.py` |
| Exceptional input (Lab 2.2) | Cart, registration, profile | Django form/serializer validation and quantity checks | Not fully live-tested | Malformed-data browser/API pass remains open |
| Workflow validation (Lab 2.3) | Checkout and order state | Atomic transaction, store-credit and stock checks | Implemented; source and DB logic checked | Live happy-path/insufficient-credit rerun recommended |
| Authentication/identity (Lab 3) | Login and JWT | Server-side Django authentication, signed sessions, JWT separation | Implemented and sampled | Seeded accounts and browser/API login verified |
| Brute force and enumeration | Login endpoints | Per-user/IP lockout, 429 response, DRF throttle | Verified by automated test/live result reported | Re-run on final build |
| Authorization/IDOR | Orders and dashboard | `get_queryset()` owner scoping and staff guards | Verified in regression | Non-owner order returns 404; staff route denied |
| Least privilege | Customer/staff/admin operations | `is_staff`, `is_superuser`, DRF and route guards | Verified for representative pages | Customer/unauthenticated staff operations denied |
| Password storage | Account database | Django PBKDF2 password hasher and Django validators | Implemented; no offline hash test performed | Exporting hashes for cracking was outside the authorized scope |
| Session security | Browser session/JWT | HttpOnly/Secure/SameSite cookies, sliding 30-minute timeout, refresh blacklist | Implemented; final browser replay rerun recommended | Settings and logout implementation source reviewed |
| JWT replay | `/api/auth/logout/` | Refresh token blacklist after logout | Verified by live/API regression | Follow-up refresh request receives 401 |
| Information leakage | API docs and errors | Admin-only Swagger; generic error responses | Verified for API docs sampled area | Final run should cover all error bodies |
| Fail secure | Checkout and authorization | Transactions, permission checks, stock/credit rejection | Implemented/partially verified | Exception-path UI testing still recommended |
| Accounting/non-repudiation | Authentication and model changes | Audit log, middleware, signals, and console logging | Implemented and unit-tested | External immutable log shipping not configured |
| Behavioral anomaly detection (Lab 4) | Login/usage monitoring | No dedicated feature identified | Not applicable/not implemented | Audit logging may support later analysis, but no ML/risk engine exists |
| Location/time/passkeys (Lab 5) | Login/MFA | TOTP groundwork exists in models/views | Partial/not enforced | MFA is not required for seeded accounts |
| SQL injection | Search/API/database reads | Django ORM and parameterized query use | Implemented/not independently final-live-tested | Existing tests/documentation should be rerun after final build |
| Reflected/stored/DOM XSS | Search, profile, newsletter UI | Django auto-escaping; `textContent` for dynamic DOM | Implemented/not independently final-live-tested | Browser payload pass recommended |
| CSRF | Session-based state changes | Django CSRF middleware and secure SameSite cookie configuration | Implemented; not fully forged-browser-tested | Run same-origin/forged POST test on final build |
| TLS/transport | All application traffic | Nginx TLS, HTTPS redirect, secure cookies | Verified | Production certificate and HSTS remain deployment controls |
| Security misconfiguration | Debug, hosts, Swagger/admin | `DEBUG=False` outside development, host allowlist, admin-only docs | Verified for representative exposure checks | HSTS and trusted CA require production settings |

# 7. Test Accounts

| Role | Username | Password | Store credit |
|---|---|---:|---:|
| Admin/superuser | `admin` | `Admin!2026#Secure` | $500 |
| Customer | `customer` | `Customer!2026#Secure` | $500 |
| Staff | `staff` | `Staff!2026#Secure` | $0 |

These seeded accounts are for the local course demonstration. Passwords are not intended for public/production use.

# 8. Verification Evidence

## 8.1 Automated verification

The project test suite has previously reported 16 Django tests passing for authentication lockout, JWT logout, IDOR prevention, staff-only access, price/status tampering, and audit behavior. The final submission should rerun:

```bash
make check
make test
```

## 8.2 Live regression evidence

The authorized red-team regression covers H5 IDOR, H6 client price tampering, H9 unauthenticated cart access, H13 login lockout, H19 refresh replay, and H22 API documentation exposure. Evidence is in:

- `red_team/evidence/live/regression_results.md`
- `red_team/evidence/live/H5_idor_proof.md`
- `docs/ATTACK_EVIDENCE_AND_PENTEST_REPORT.md`
- `red_team/reports/coverage_matrix.md`

## 8.3 Static evidence

- Bandit reports low-severity static findings that were manually reviewed as non-exploitable for the submission context.
- `pip-audit` identified outdated dependencies with security advisories. Dependency patching is a residual operational requirement.
- Naive implementation attacks demonstrate vulnerable behavior, while SecureShop regression tests demonstrate applicable defenses.

# 9. Residual Risks and Recommendations

1. **Dependency maintenance:** upgrade outdated packages, pin tested versions, and run `pip-audit` plus Django checks in CI.
2. **MFA policy:** decide whether TOTP is mandatory; if so, enforce it for staff/admin and require it for sensitive operations.
3. **Audit immutability:** ship audit events to append-only or external log storage to protect against database-administrator tampering.
4. **Distributed throttling:** use Redis for login and API throttle state across multiple application workers.
5. **TLS operations:** use a trusted certificate and rotate HSTS gradually from low max-age to a production value only after HTTPS is stable.
6. **Database TLS:** require TLS in hosted PostgreSQL connections.
7. **Final retest:** rerun coupon replay, malformed input, XSS, CSRF, SQL injection, JWT replay, and TOTP coverage against the exact submission build.
8. **Secret management:** keep production `SECRET_KEY`, database credentials, SMTP credentials, and TLS private keys outside source control.

# 10. Conclusion

SecureShop applies defense-in-depth across transport, authentication, authorization, e-commerce workflow integrity, input handling, and accounting. The strongest verified controls protect order ownership, client-side price tampering, staff/admin access, login lockout, API docs exposure, refresh-token replay, and HTTPS transport. The documented gaps are primarily final verification tasks or operational improvements, not evidence that the implemented controls are absent. They should be clearly disclosed rather than overstated in the final security report.

# Appendix A — Primary Source Locations

| Area | Code/document location |
|---|---|
| Architecture and setup | `README.md` |
| TLS/AAA | `docs/TLS_AAA.md` |
| Settings/cookie/JWT/throttle configuration | `config/settings.py` |
| Authentication lockout | `audit/backends.py`, `audit/utils.py`, `audit/views.py` |
| Authorization | `users/permissions.py`, `orders/views.py` |
| Checkout integrity | `carts/views.py`, `orders/views.py`, `users/models.py` |
| Audit | `audit/models.py`, `audit/middleware.py`, `audit/signals.py` |
| Coverage matrix | `red_team/reports/coverage_matrix.md` |
| Threat model | `red_team/reports/threat_model.md` |
| Attack evidence | `docs/ATTACK_EVIDENCE_AND_PENTEST_REPORT.md` |
