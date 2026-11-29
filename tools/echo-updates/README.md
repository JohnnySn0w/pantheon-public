# Echo update origin

This directory contains the reversible T-6019 package for the dedicated
`svc:echo-updates` tailnet origin. It serves the existing
`/var/lib/pantheon/echo-updates` publish directory from
`127.0.0.1:8457`.

The existing `svc:echo-recorder` `/updates/` route remains the rollback
origin throughout. Nothing in this package invokes Tailscale or changes
echo-demo-app configuration.

## Package

- `echo_updates_server.py` — loopback-only static HTTP server.
- `echo-updates.service` — hardened system service with a dynamic identity.
- `install.sh` — `install`, `configure`, `check`, `update`, and `remove`.
- `deployment.json` — machine-readable host, mapping, cutover, and rollback contract.

## Reviewed activation sequence

Run only from a reviewed commit.

1. The operator creates `echo-updates` in the Tailscale admin console for the VPS.
2. Install and start the local backend:

   ```bash
   sudo ./tools/echo-updates/install.sh install
   ```

3. Add the persistent service-scope mapping while preserving the fallback:

   ```bash
   sudo ./tools/echo-updates/install.sh configure
   ```

4. Apply the node-side mapping:

   ```bash
   sudo tailscale serve --service=svc:echo-updates --bg --https=443 http://127.0.0.1:8457
   ```

5. The operator approves the pending VPS host and grants the required policy access.
6. Verify the local package and tailnet origin:

   ```bash
   sudo ./tools/echo-updates/install.sh check
   curl --fail --show-error https://echo-updates.example.ts.net/latest.json
   ```

7. Change echo-demo-app’s configured base URL to:

   ```text
   https://echo-updates.example.ts.net/
   ```

## Update

From the reviewed replacement commit:

```bash
sudo ./tools/echo-updates/install.sh update
sudo ./tools/echo-updates/install.sh check
```

The update is transactional: a failed restart or manifest probe restores the
previous installed server and unit.

## Rollback and removal

First restore echo-demo-app’s base URL to the preserved fallback:

```text
https://echo-recorder.example.ts.net/updates/
```

Verify that fallback before removing the dedicated origin:

```bash
curl --fail --show-error https://echo-recorder.example.ts.net/updates/latest.json
sudo tailscale serve clear svc:echo-updates
sudo ./tools/echo-updates/install.sh remove
```

`remove` deletes only the dedicated backend, unit, state, and
`echo-updates:8457` persistence line. It refuses to proceed unless the
echo-recorder fallback line is still present, and it never deletes published
artifacts.
