# Security

Deal Meals is a single-user hobby/LAN app. It does not include built-in login or
multi-user access control, and it should not be exposed directly to the public
internet. For remote access, put it behind a VPN or a reverse proxy with
authentication.

Within that model, the app still has several hardening measures in place.

## Application Layer

- **Origin validation for mutating HTTP requests.** `POST`, `PUT`, `PATCH` and
  `DELETE` requests must include an `Origin` matching `ALLOWED_HOSTS`.
- **WebSocket origin validation.** Store and recipe scrape WebSockets reject
  missing or unapproved origins before accepting the connection.
- **Rate limiting.** Global and endpoint-specific limits are enabled with
  `slowapi`; trusted reverse proxy support is explicit through `TRUSTED_PROXY`.
- **Security headers.** Responses include `X-Content-Type-Options`,
  `X-Frame-Options`, `Referrer-Policy` and a nonce-based
  `Content-Security-Policy`.
- **Safer URL rendering.** UI helpers escape text/attributes, sanitize external
  URLs and add `rel="noopener noreferrer"` for new-tab links.
- **SSL certificate validation.** Uploaded certificates and private keys are
  checked for PEM format and key/certificate match, and test-loaded the same way
  as the web server does, before they replace the current files. If the saved
  certificate still cannot be used at startup, the app logs an error and starts
  with HTTP so that it can be replaced.
- **Schedule validation.** Recipe schedules can only be created for installed
  recipe sources.
- **SSL upload size guard.** Certificate upload requests that declare a payload
  over 100 KB are rejected.

## Outgoing Requests

- **SSRF guard for `httpx`.** Shared helpers reject non-HTTP(S) URLs and hosts
  that resolve to private, loopback, link-local, multicast or otherwise
  non-global IP addresses.
- **Redirect protection for `httpx`.** Built-in scrapers and image download
  paths use the same SSRF-safe request hook so redirects are checked too.
- **Custom recipe URL checks.** "My Recipes" validates user-provided recipe URLs
  before fetching them, and validates final URLs after redirects.
- **Isolated browser.** Chromium runs in the separate `browser` container, which
  has no network, credentials, app data or published ports. Its only way out is a
  proxy in `web` that looks up each address itself, refuses everything except
  public IPv4 addresses on ports 80 and 443, and connects to exactly the address
  it checked. A website that breaks out of Chromium therefore cannot reach the
  app, the database, the server or the home network.
- **Image download checks.** Recipe image downloads validate URLs before fetching
  remote images.
- **Isolated image processing.** Each downloaded image is converted in its own
  short-lived process with memory and time limits and without credentials in its
  environment. Only JPEG, PNG, WebP and GIF are accepted, with a pixel limit.
  Only the converted WebP version is saved, never the original file.
- **Image storage limit.** Recipe images may use at most 2048 MB in total by
  default (`RECIPE_IMAGE_STORAGE_MAX_MB`).

## Container / Deployment Hardening

The standalone production compose file uses:

- non-root application runtime user
- `no-new-privileges:true`
- `cap_drop: ALL` with only the capabilities needed for startup/runtime
- `read_only: true` for `web`
- tmpfs mounts for `/tmp` and `/run`
- explicit writable volumes for logs, data, recipe images and certificates
- memory, PID and log-size limits
- an explicit backend Docker network
- no published database port

The app and access logs each keep at most 10 rotated files of 10 MB and nothing
older than 7 days, checked at each rotation.

The `browser` container is stricter: no network, no capabilities, a read-only
file system and a non-root user. It shares one 1 MB in-memory folder with `web`,
which only holds the two sockets they use to talk to each other.

The database image also runs with dropped capabilities and an unpublished
PostgreSQL port.

## Database

- The app connects as `deal_meals_app`, not the PostgreSQL admin user.
- The app role has no superuser or database-creation privileges.
- The admin password is only passed to the database and to the short-lived
  `migrate` container, which updates the schema and exits before `web` starts.
  It publishes no ports. The `web` container never receives the password.
- In development, the whole repository including `.env` is mounted in `web`, so
  this separation only applies fully to the production setup.
- The database initialization script grants table/sequence privileges required
  for normal app operation plus `TRUNCATE` for cache rebuilds.

## Operational Boundaries

- Origin validation is not access control; it mainly protects normal browser
  flows from cross-site requests.
- Treat network reachability as authorization: anyone who can reach the app can
  use it.
- Store and recipe scrapers depend on third-party websites and APIs, so scraping
  behavior can change when those sites change.

## Known Accepted Tradeoffs

- The app does not check the `Host` header, so a DNS rebinding attack could in
  theory let a malicious website read data from the app through a visitor's
  browser. This is unlikely for a home network app, HTTPS normally prevents it,
  and the origin validation still blocks changes.
- The SSRF protection for `httpx` requests is appropriate for the app's current
  threat model, but it does not pin the final TCP connection to a previously
  resolved IP. The browser proxy does.
- With a compose file from before 1.0.14 there is no `browser` container.
  Chromium then runs inside `web` as before, and the app logs a warning.
- Custom scrapers that call `p.chromium.launch()` directly also run Chromium
  inside `web`. Use `launch_chromium()` instead, see `docs/HOW_TO_ADD_SCRAPERS.md`.
