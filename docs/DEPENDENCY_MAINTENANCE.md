# Dependency and image maintenance

Application releases use `ghcr.io/ssavant2/deal-meals:<version>` and
`ghcr.io/ssavant2/deal-meals-db:<version>`. The `v<version>` Git tag triggers
GitHub Actions to build and publish both images. Release 1.0.14 retains these
existing package names.

Development builds include Git and use a separate local `<version>-dev` app
tag to avoid replacing the production app image. These development images
are not published by the release workflow. Set `DEAL_MEALS_VERSION=1.0.14`
in the local dev `.env` before building that version.

Direct Python dependencies are pinned in `app/requirements.txt`. Docker installs
`app/requirements.lock`, which also pins transitive dependencies and verifies
package hashes. After changing requirements, regenerate the lock inside the
development container:

```bash
docker compose exec -T -u appuser -w /app web uv pip compile requirements.txt --python-version 3.14 --generate-hashes --no-strip-extras --upgrade -o requirements.lock
docker compose build --pull web db
```

`--upgrade` matters: without it, uv keeps the transitive versions already in
the lock file, so packages such as `certifi` would stay on old releases.

SQLAlchemy 2.1 defaults plain `postgresql://` URLs to psycopg 3. The app uses
psycopg2, so `with_psycopg2_driver()` in `app/config.py` selects it explicitly.
Create new database engines through that helper.

PostgreSQL major upgrades (for example 18 to 19) need a dump and restore of the
data volume. Do not change the major version as part of a routine refresh.

Update the Python, PostgreSQL and uv versions in the Dockerfiles as needed.
The application build applies available Debian package upgrades. The database
build applies Alpine package upgrades and rebuilds the upstream gosu 1.20
source at a pinned commit with Go 1.27.5 to patch its embedded runtime. It uses uv
and removes the unused pip installation and its vendored packages.

The `web` and `browser` containers must run the same image, since Playwright
requires the same version on both sides. After a Playwright update, recreate both
with `docker compose up -d`.

Before releasing, back up the dev database, verify the built images, run the
app support checks in dev, and run a vulnerability scan. The schema contract
check requires the repository's `database/init.sql`; the dev `/repo` mount
provides it. A standalone production-image test must mount that file separately.

```bash
docker compose exec -T web python support_checks/run_app_support_checks.py
git diff --check
```

Keep `.env`, database dumps and scan reports out of Git. Only publish the release
after the development environment passes its checks.
