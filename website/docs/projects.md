---
title: Integrating with XPengMate
---

Use [MQTT](integrations/mqtt.md) and [Home Assistant discovery](integrations/home_assistant.md) for supported external automation. A Tesla-specific integration or Fleet API client is not an XPENG telemetry source. Check whether an observed value is supported on the selected car; never substitute zero for absence.

Direct database readers and internal HTTP routes are not a stable public integration contract. The in-tree history importer and provisioned Grafana dashboards deliberately evolve alongside the schema. Listing an external tool does not endorse arbitrary code, write access, an AI provider or sharing vehicle data.
