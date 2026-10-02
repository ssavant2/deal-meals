# Dependency and image maintenance

Application releases use `ghcr.io/ssavant2/deal-meals:<version>` and
`ghcr.io/ssavant2/deal-meals-db:<version>`. The `v<version>` Git tag triggers
GitHub Actions to build and publish both images. Release 1.0.13 retains these
existing package names.

Development builds include Git and use a separate local `<version>-dev` app
tag to avoid replacing the production app image. These development images
are not published by the release workflow. Set `DEAL_MEALS_VERSION=1.0.13`
in the local dev `.env` before building that version.

Direct Python dependencies are pinned in `app/requirements.txt`. Docker installs
`app/requirements.lock`, which also pins transitive dependencies and verifies
package hashes. After changing requirements, regenerate the lock inside the
development container:

```bash
docker compose exec -T -u appuser -w /app web uv pip compile requirements.txt --python-version 3.14 --generate-hashes --no-strip-extras -o requirements.lock
docker compose build --pull web db
```

Update the Python, PostgreSQL and uv versions in the Dockerfiles as needed.
The application build applies available Debian package upgrades. The database
build applies Alpine package upgrades and rebuilds the upstream gosu 1.19
source at a pinned commit with Go 1.26.8 to patch its embedded runtime. It uses uv
and removes the unused pip installation and its vendored packages.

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
