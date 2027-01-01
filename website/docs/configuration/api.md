---
title: XPENG provider configuration
sidebar_label: Provider API
---

:::info XPengMate
This page documents Tesla APIs. The XPENG fork uses its own engine and provider, not Tesla account tokens. Follow the fork-specific [installation guide](../installation/docker.md) and keep private services off the public network.
:::


Choose the XPENG source explicitly in the XPengMate settings page. In relay mode the engine consumes the Tesla-compatible **internal provider** supplied by XPengtk, not Tesla’s Fleet API. Native mode uses the existing XPENG client. Do not enter Tesla account credentials or add a second provider simply to refresh a dashboard.

Keep the existing internal provider and settings API authentication. External applications should use the supported [MQTT interface](../integrations/mqtt.md). Missing source fields remain unknown; the engine does not contact the vehicle just to turn an unavailable metric into a number.

See the repository README and its 4.6 upgrade checklist for the fork’s supported configuration and data boundaries.
