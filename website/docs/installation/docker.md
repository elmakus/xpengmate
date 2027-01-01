---
title: Docker install
sidebar_label: Docker
---

Use the Compose file and environment example **from the same XPengMate checkout**. The TeslaMate application/registry image alone has no XPENG engine or ZIP history importer.

## Requirements

Use an always-on Docker host with Compose and BuildKit. Preserve your existing PostgreSQL major and data directory. The fork's Compose example uses PostgreSQL 18; PostgreSQL 19 qualification uses a separate database, not an in-place image change.

## Instructions

1. Start with the [XPengMate quick start](https://github.com/xpengtoolkit/xpengmate#quick-start) and the checked-out `docker-compose.yml`. Keep the environment file private. Supply distinct installation secrets and the credentials required for your chosen XPENG source; do not paste them into diagnostics.
2. For an upgrade, stop writers and rehearse on a restored copy before changing the existing installation. Follow the upgrade checklist in `docs/UPGRADE_4_6.md` in the same checkout.
3. Choose one live data source. The supported default is the XPengtoolkit provider relay; HA entity observations are an alternative. Historical XPENG ZIPs can be imported without EVConduit. These sources do not require Tesla OAuth.
4. The supplied host ports are 4100 (web) and 3003 (Grafana). The engine and history host ports bind to loopback; keep PostgreSQL and MQTT private. Do not deploy on a publicly reachable interface without distinct access controls. Verify same-car observations and datasource health on the clone before cutover.

For the original **Tesla-only** installation rather than the XPENG fork, see the [TeslaMate Docker guide](https://github.com/teslamate-org/teslamate/blob/v4.6.0/website/docs/installation/docker.md).
