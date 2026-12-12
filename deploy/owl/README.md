# Pull-based deploy on a single host (owl)

A locked-down, outbound-only GitOps deploy for a lab box. The host **pulls**
`origin/main` on a timer and redeploys with Docker Compose. Nothing inbound is
exposed, no CI runner runs on the box, and no GitHub credentials or secrets live
in the repo. This is the recommended shape while `napsolutions/cairn` stays
**public** — a self-hosted CI runner on a public repo would let fork PRs run code
on the box, which this design avoids entirely.

Files here:

| File | Goes to | Purpose |
|------|---------|---------|
| `deploy.sh` | runs from the checkout | fetch → verify → ff-only → `compose up -d --build` → health-check → rollback |
| `cairn-deploy.service` | `/etc/systemd/system/` | one-shot unit that runs `deploy.sh` |
| `cairn-deploy.timer` | `/etc/systemd/system/` | polls every 5 min (outbound only) |
| `docker-compose.override.example.yaml` | deploy root as `docker-compose.override.yaml` | pin ports to loopback/LAN, cap resources |

## The threat model, briefly

Because the host deploys whatever is on `main`, **locking down the deploy means
locking down what can reach `main`, then hardening the box.** Two halves:

### A. Control what ships (GitHub side — needs a repo admin)

1. **Branch protection on `main`.** Require a pull request, at least one review,
   and disallow force-pushes and deletions. This is what stops arbitrary code
   from reaching the branch the box deploys. Settings → Branches, or (the full
   body is required by the API — send it on stdin):
   ```bash
   gh api -X PUT repos/napsolutions/Cairn/branches/main/protection \
     -H 'Accept: application/vnd.github+json' --input - <<'JSON'
   {
     "required_status_checks": null,
     "enforce_admins": true,
     "required_pull_request_reviews": { "required_approving_review_count": 1 },
     "restrictions": null,
     "allow_force_pushes": false,
     "allow_deletions": false
   }
   JSON
   ```
2. **Require signed commits**, and have the box verify them (below). This is a
   separate endpoint from branch protection:
   ```bash
   gh api -X POST repos/napsolutions/Cairn/branches/main/protection/required_signatures \
     -H 'Accept: application/vnd.github+json'
   ```
   Then a leaked token or a bad merge can't ship code the box will run, because
   it won't carry a trusted signature.
3. **Keep the deploy trigger off pull requests.** This design never runs PR code
   on the box (it only pulls `main`), so there is nothing to configure — just
   don't add a self-hosted runner later.

### B. Harden the box (owl side)

4. **Verify signatures on the box.** `deploy.sh` runs `git verify-commit` on the
   target commit and refuses anything without a trusted signature
   (`CAIRN_REQUIRE_SIGNED=1`, the default). Import the signer key(s) for the
   `cairn` user so verification has a trust root:
   - GPG: `gpg --import trusted-signers.asc` (as the `cairn` user).
   - or SSH-signed commits: set an allowed-signers file —
     ```bash
     git config --global gpg.format ssh
     git config --global gpg.ssh.allowedSignersFile ~/.config/git/allowed_signers
     ```
   Test: `git verify-commit origin/main` should print a Good signature.
5. **No GitHub credentials on the box.** The repo is public, so clone over
   anonymous HTTPS — no deploy key, no token. The box can fetch but has no write
   access to anything.
6. **Secrets stay on the box.** `dispatch.yaml` (API tokens) and `datas/` are
   git-ignored and never leave owl. Lock them down:
   ```bash
   chmod 600 /opt/cairn/dispatch.yaml
   chown cairn:cairn /opt/cairn/dispatch.yaml
   ```
7. **Least-privilege user.** Run as a dedicated `cairn` user, not root. It must
   be in the `docker` group so Compose can reach the Docker socket — note that
   **docker-group membership is effectively root on the host**, so treat owl as a
   trusted single-purpose box and don't co-host sensitive services.
8. **Network.** The deploy needs only **outbound 443** to GitHub and image
   registries. Nothing inbound. With `ufw`:
   ```bash
   sudo ufw default deny incoming
   sudo ufw default allow outgoing
   sudo ufw allow from <LAN_SUBNET>/24 to any port 22 proto tcp   # SSH from LAN only, e.g. 192.168.0.0/24
   sudo ufw enable
   ```
   Keep the Cairn server off `0.0.0.0`: use the compose override to bind
   `127.0.0.1:8000` (reach it via `ssh -L 8000:127.0.0.1:8000 owl`) or a single
   LAN IP.
9. **Fast-forward only + rollback.** `deploy.sh` refuses a non-fast-forward
   (rewritten history) and, if a build or the health check fails, resets to the
   previous commit and redeploys. So a bad `main` can't leave the box wedged on a
   broken build.
10. **Audit.** `journalctl -u cairn-deploy` is the deploy log; each run prints the
    old → new commit and the outcome.

## One-time setup on owl

```bash
# 1. Dedicated user, in the docker group.
sudo useradd -m -s /bin/bash cairn
sudo usermod -aG docker cairn

# 2. Clone to the deploy dir (public repo → no credentials).
sudo mkdir -p /opt/cairn && sudo chown cairn:cairn /opt/cairn
sudo -u cairn git clone https://github.com/napsolutions/Cairn.git /opt/cairn

# 3. Place secrets (NOT from git) and the hardening override.
sudo -u cairn cp /opt/cairn/dispatch.example.yaml /opt/cairn/dispatch.yaml
sudo -u cairn $EDITOR /opt/cairn/dispatch.yaml          # fill in real tokens
sudo -u cairn chmod 600 /opt/cairn/dispatch.yaml
sudo -u cairn cp /opt/cairn/deploy/owl/docker-compose.override.example.yaml \
                 /opt/cairn/docker-compose.override.yaml

# 4. Trust the commit signer (see step 4 above), then confirm:
sudo -u cairn git -C /opt/cairn verify-commit origin/main

# 5. Pull the base image once (sized build; see caveat below).
docker pull ghcr.io/astral-sh/uv:python3.13-trixie

# 6. Install the units and enable the timer.
sudo cp /opt/cairn/deploy/owl/cairn-deploy.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now cairn-deploy.timer
```

## Test a deploy

```bash
sudo systemctl start cairn-deploy.service   # run once now
journalctl -u cairn-deploy -f               # watch it fetch, build, health-check
docker compose -f /opt/cairn/docker-compose.yaml ps
curl -fsS http://127.0.0.1:8000/projects     # server up (from owl, or over the SSH tunnel)
```

To roll out a change: merge it to `main` (through the protected PR flow); owl
picks it up within the timer interval, or run the service by hand to deploy now.

## Caveats

- **Build index.** The app image (`Dockerfile`) installs Python deps via the
  Aliyun mirror (`mirrors.aliyun.com`), inherited from upstream. Outside China
  the first build can be slow. If it is a problem, point it at PyPI (edit the two
  `uv sync -i …` lines, or parametrize the index) — a separate change.
- **`CAIRN_REQUIRE_SIGNED=0`** disables signature verification. If you do that,
  branch protection (A) is your only guard on what the box runs — keep it on.
- This deploys the **full stack** (server + dispatcher, with the Docker socket
  mounted so the dispatcher can run worker containers) from the repo's
  `docker-compose.yaml`. For a server-only or worker-only split, trim the compose
  services accordingly.
