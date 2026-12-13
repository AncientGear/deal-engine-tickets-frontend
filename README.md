# Ticket admin UI

## Local development with Docker Compose

From the parent directory containing `compose.yaml`, export the required values in the shell where you will run Compose (or place them in a local, ignored `.env`). Use a URL-safe (letters/digits) PostgreSQL password and a random token secret of at least 32 characters. Do not commit credentials. Compose enables one-time administrator registration only for local development; its web port is bound to loopback. Never expose this setup flow to the public Internet.

```sh
export POSTGRES_PASSWORD='your-url-safe-password'
export TOKEN_SECRET='paste-random-secret-of-at-least-32-characters-here'
docker compose up
```

Open http://localhost:5173 and create the first administrator with a password of 12–72 characters. Registration closes after the first account is saved. Compose waits for PostgreSQL's healthcheck before starting the Go API, then starts Vite after the API container starts. Container startup does not guarantee API readiness; check `/readyz` for readiness, and retry the UI if the API is still starting. The UI's `/api` requests are proxied internally to `api:8080`. The database is not exposed to the host. Stop with `docker compose down` (data remains in the named PostgreSQL volume). The `backend/001_tickets.sql` and `backend/002_admin.sql` initialization scripts run only when the database volume is first created. For an existing local volume, apply the second migration without deleting data: `docker compose exec -T db psql -U de -d de < backend/002_admin.sql`. Changing init scripts does not migrate an existing volume. Removing the volume with `docker compose down -v` permanently destroys local data; back up anything needed first.

## Without Compose

Requires Node.js 18+. Run `npm install`, then `npm run dev`; Vite proxies `/api` to `http://127.0.0.1:8080` by default. Start the backend separately. Set `VITE_API_PROXY_TARGET` to override the development proxy target. Run `npm run build` to produce `dist/`. Serve `dist/` as static assets and proxy `/api` to the backend on the same origin; use HTTPS in production. The login token stays in memory only, so refreshing the page logs out.

## Frontend delivery to dev

Pull requests to `dev` run promotion-script tests, dependency installation,
dependency auditing and the frontend build. They do not publish to S3.

A push to `dev` publishes the build to an immutable release prefix:

    releases/<github.run_id>-<github.run_attempt>/

The publication job then:

1. Downloads the published release.
2. Validates non-empty HTML, assets and direct local HTML references.
3. Copies dependencies to `current/`, retaining previous objects.
4. Publishes `current/index.html` last.
5. Requests CloudFront invalidation for `/` and `/index.html`.

Promotion jobs use the `frontend-current-dev` concurrency group without
cancelling a running job. This prevents overlapping promotions but does
not guarantee chronological execution of all queued releases.

CloudFront must use `/current` as its S3 origin path for these promotions
to become active. During migration, copying to `current/` does not activate
a release while CloudFront still points to `releases/<id>/`.

## Promotion safety and limitations

`scripts/promote-release.sh` requires `BUCKET`, `RELEASE_ID` and
`DISTRIBUTION_ID`. Running it with a real AWS CLI writes to S3 and requests
an invalidation. It is not a dry-run command.

Copying multiple S3 objects is not atomic. A failed dependency upload
stops before publishing HTML; a failed HTML upload stops before invalidation.
Already copied objects are not automatically reverted.

Asset URLs must be content-hashed and immutable. Validation checks direct
HTML references, not transitive JavaScript or CSS dependencies.
Successful invalidation submission does not mean invalidation is complete.

Keep prior releases and assets for rollback and clients using older HTML.
## Manual rollback in dev

The `frontend-rollback.yml` workflow restores an existing release without
rebuilding the frontend or changing Terraform.

In GitHub Actions, select "Frontend rollback dev", choose the `dev` branch
and enter the release ID in `run_id-run_attempt` format.

The workflow validates the release, copies dependencies to `current/`,
publishes index.html last and requests selective CloudFront invalidation.
It shares the deployment concurrency group with normal promotions.

Rollback changes deployed S3 content, not Git history. A later deployment
can promote newer code again. Verify the workflow result and the deployed
UI after rollback. Staging and production rollback are not enabled yet.

## Local lab delivery (docker-desktop amd64)

The Docker Desktop laboratory delivers and promotes the frontend without AWS and
without any self-hosted runner: the lab build, smoke test, Floci push and node
side-load run as the versioned script `scripts/local-lab/deliver.sh` on this
machine, and GitHub only runs the promotion workflow, hosted by GitHub. Floci
ECR at `http://localhost:4566` is the registry of record; its immutable
repository is `deal-engine/frontend` at registry host
`000000000000.dkr.ecr.us-east-2.localhost:4566`.

Run the delivery from this repository while Docker Desktop (Kubernetes enabled)
and Floci are up:

    scripts/local-lab/deliver.sh            # tag <UTC yyyymmddHHMMSS>-1
    scripts/local-lab/deliver.sh --attempt 2

It refuses to start unless `docker`, `kubectl`, `aws` and `npm` are on PATH,
`AWS_PROFILE` is unset, the kube context is exactly `docker-desktop`, the
repository is `IMMUTABLE`, and the tag it computed does not exist yet. It uses
the Floci emulator credentials (`test`/`test`), never real AWS credentials. It
then runs `npm ci` and `npm run build`, builds the existing `Dockerfile` with
`--platform linux/amd64`, smoke tests the container (GET `/` and
`/client/route`, non-root uid), pushes that exact tested image, and side-loads
it into every node of `docker-desktop`, verifying the image in each node. Only
the `docker-desktop` context is accepted: `kind-*` and `k3d-*` contexts are
rejected, and node access is checked before the push, so a delivery that cannot
reach a node never leaves an image in the registry. A cleanup trap removes the
container, the Docker credentials and the temporary directory even when a step
fails.

The published tag is `<UTC yyyymmddHHMMSS>-<n>`, matched by
`^[1-9][0-9]*-[1-9][0-9]*$`, not a digest: side-loading an image into the kind
nodes rewrites its manifest digest, so a digest cannot identify the image the
cluster runs. The charts pin `imagePullPolicy: Never`, so a node that misses the
side-load fails with `ErrImageNeverPull` instead of pulling from Floci. The
script refuses to overwrite an existing tag, so delivery is append-only.

Promotion stays on GitHub. `Propose local GitOps promotion`
(`promote-local.yml`, GitHub-hosted `ubuntu-24.04`) accepts that tag, validated
against `^[1-9][0-9]*-[1-9][0-9]*$`, and edits only `image.tag` in
`environments/local/<env>/frontend-values.yaml`. It keeps the repository
assertion, the "only that file changed" assertion and the GitHub App token
flow. Promote the same tag `dev` → `staging` → `prod`; never rebuild or retag
for a later environment. Dispatch it with the tag the script printed:

    gh workflow run promote-local.yml \
      --repo AncientGear/deal-engine-tickets-frontend --ref dev \
      -f environment=dev -f image-tag=<tag>

`GITOPS_APP_PRIVATE_KEY` must be an **environment** secret of the
`gitops-promotion` environment, not a repository secret, and that environment
must allow deployments only from `dev`. A repository secret is readable by any
workflow dispatched from any branch, including a branch that edits
`promote-local.yml`; an environment secret with a deployment branch policy is
released only for an allowed ref, so a feature branch cannot mint the App
token. The job's `if: github.ref == 'refs/heads/dev'` guard names the same
single branch as the environment policy and is defense in
depth only, because the branch that edits the workflow also edits the guard.
`GITOPS_APP_ID` stays a repository variable.

The former self-hosted local workflow (`local-delivery.yml`) was removed: a
self-hosted runner on a public repository is reachable from branch-dispatched
workflows, and the lab is single-developer by nature. The AWS workflows
(`ci.yml`, `publish-s3.yml`, `frontend-rollback.yml`) are unchanged and keep
digest/release-ID rollback.

## Local promotion checks

Run from this repository:

    bash -n scripts/promote-release.sh
    bash -n scripts/local-lab/deliver.sh
    python3 scripts/tests/test_promote_release.py -v
    python3 scripts/tests/test_local_container.py

The Python tests use a simulated AWS CLI and do not access AWS, Docker,
Kubernetes or the network. The container tests also drive
`scripts/local-lab/deliver.sh` against stub `npm`, `docker`, `kubectl` and `aws`
binaries, and assert that no workflow requests a self-hosted runner and that the
AWS workflows stay byte-identical to `dev` (pinned SHA-256, never referencing
Floci, `docker-desktop` or `ctr --namespace`).