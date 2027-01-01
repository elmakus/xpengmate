---
title: PostgreSQL major-version changes
sidebar_label: Upgrading PostgreSQL
---

**An application update to XPengMate 4.6 is not a request to upgrade the production database.** Keep existing PG18 data and its configured PostgreSQL 18 image or package together. Never mount the same data directory into a different major or discard a prior volume as an upgrade step.

Stop all writers, including the logger, history/scheduled imports and migrations. Create a custom-format database backup with compatible tools, verify its hash, and restore it into a separate empty instance with compatible pg_restore. Preserve the original instance and volume for rollback. Compare schema, migration ledger, receipt ownership, record counts and booked costs, then verify the application and Grafana on the clone. Resume writers only after a separately approved cutover.

The development PostgreSQL 19 service has its own state directory. Pin the existing NixOS PostgreSQL major explicitly; do not increase system.stateVersion to force a migration. The Nix plain-SQL restore helper uses an explicit isolated target and verified SHA-256, and does not restart the live service.

See the repository’s docs/UPGRADE_4_6.md for the application migrations and rollback guardrails.
