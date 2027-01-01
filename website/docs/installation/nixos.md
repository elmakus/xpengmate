---
title: NixOS install
sidebar_label: NixOS
---

The flake in this XPengMate checkout exports `nixosModules.default`. The module and its package names keep the historical TeslaMate spelling. Point your flake at the exact XPengMate revision you reviewed, not at TeslaMate `main`: the latter is a different application.

The NixOS module provisions the native app and optional PostgreSQL, Grafana and MQTT services. It is **not** an XPENG provider and does not provision the fork's Python engine/history containers. Configure those separately; use [the fork's Compose setup](docker.md) if you want all services together.

## Database and backup

- Keep production PostgreSQL 18 on the existing compatible package and data directory. Don't change `system.stateVersion` to migrate a database. Use a separate fresh directory to evaluate 19.
- For an externally managed database, select an appropriate `services.teslamate.postgres.package` for the client tools. Use a `pg_dump` version compatible with the server.
- Store secrets outside the Nix store. Keep the web and database on private addresses and inspect any port collisions before enabling services.
- The plain SQL backup helper prints a checksum and refuses to overwrite an existing dump. To restore, specify `--isolated-target TARGET_DATABASE VERIFIED_DUMP EXPECTED_SHA256` and an empty target. It does not drop a production database or restart services.
- Rehearse and compare data, dashboard UIDs and repeated imports before switching writers. See `docs/UPGRADE_4_6.md` in the checkout.

The [upstream NixOS guide](https://github.com/teslamate-org/teslamate/blob/v4.6.0/website/docs/installation/nixos.md) applies to a Tesla installation; do not copy its provider or installation target into an existing XPengMate instance.
