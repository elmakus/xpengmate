---
title: XPengMate in Home Assistant
sidebar_label: Home Assistant
---

XPengMate publishes observed values via MQTT. It is a logger, not a new source of car commands. No Tesla integration, Tesla account or Tesla vehicle definition is required. Use your existing broker credentials and only the topics needed by your HA installation. Keep the broker private.

## MQTT Discovery (automatic configuration)

Connect Home Assistant's MQTT integration to the same broker as XPengMate. Then enable [MQTT discovery](https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery) in XPengMate.

See the [environment variable reference](../configuration/environment_variables.md) for all MQTT settings.

| Variable                               | Description                                                                                    | Default         |
| -------------------------------------- | ---------------------------------------------------------------------------------------------- | --------------- |
| `MQTT_HOME_ASSISTANT_DISCOVERY`        | Set to `true` to enable discovery.                                                             | `false`         |
| `MQTT_HOME_ASSISTANT_DISCOVERY_URL`    | XPengMate URL surfaced in the discovered device panel (e.g. `https://teslamate.example.com/`). | _none_          |
| `MQTT_HOME_ASSISTANT_DISCOVERY_PREFIX` | Discovery topic prefix. Must match Home Assistant's `discovery_prefix` setting.                | `homeassistant` |

When enabled, XPengMate publishes one retained device discovery payload per
vehicle to `<discovery_prefix>/device/<node>/config` on the first vehicle
summary. The payload contains all of the vehicle's entities, and `<node>` is
`teslamate_<car_id>`. If
`MQTT_NAMESPACE` is set, it is inserted after `teslamate_` (e.g.
`teslamate_<namespace>_<car_id>`), so multiple XPengMate instances sharing a
broker do not collide on the same discovery topics. XPengMate groups the entities
under the `teslamate_car_<car_id>` device identifier (also namespace-scoped)
and includes the VIN as the device's serial number.

XPengMate publishes the vehicle name, each component's name and a stable
`unique_id`. Home Assistant uses its configured naming format to generate an
entity ID when it first discovers the entity. The vehicle tracker takes the
device name, while sensors have their own names such as **Range (Estimated)**.
Renaming the device keeps its current IDs until you choose
**Recreate entity IDs** from the device's menu. With the default format and no
assigned area, renaming the car to `Pearl` and recreating its IDs can produce
`device_tracker.pearl` and `sensor.pearl_state`. See
[Home Assistant's entity naming guide](https://www.home-assistant.io/docs/configuration/customizing-entities/#changing-the-attributes-of-an-entity).

On the first vehicle summary after each startup, XPengMate clears every retained
topic from its former per-entity discovery format, waits for Home Assistant to
process the removals, and then publishes one complete device discovery payload.
For installations already using device discovery, repeating this sequence is
state-idempotent but not silent. MQTT forwards each zero-byte retained publish
to Home Assistant even when the legacy retained topic is already absent, so
Home Assistant logs one harmless "conflicting MQTT discovery message" warning
for each of the 62 legacy topics per vehicle after every XPengMate restart.
These warnings do not change or remove any existing entity, and the retained
device payload is unchanged.

This cleanup does not use Home Assistant's discovery migration protocol. As a
result, entity registry settings and customizations from the former per-entity
format are not preserved when upgrading directly from XPengMate 4.1.x.

:::note[Migrating from manual MQTT YAML]

Remove the XPengMate entity definitions from your MQTT YAML first. If you used
`mqtt_sensors.yaml` only for XPengMate, remove its include from
`configuration.yaml`. Reload the manual MQTT configuration or restart Home
Assistant before enabling discovery to avoid duplicate unique IDs.

Discovery uses `teslamate_<car_id>_<component>` as the `unique_id`, for
example `teslamate_1_state`. With `MQTT_NAMESPACE=account_0`, the same
component uses `teslamate_account_0_1_state`. If the `unique_id` and platform
(for example, `sensor`) match your manual YAML, Home Assistant may reuse the
registry entry and keep its entity ID. A different namespace, a custom
`unique_id` or a change of platform can create a new entity. After discovery,
check the entity IDs referenced by your dashboards, automations and scripts.

:::

On startup, discovery configs are also cleared for cars that are no longer
tracked, e.g. because they were removed from the Tesla account or because
logging was disabled, so their entities are removed from Home Assistant.

While discovery is disabled, XPengMate publishes a zero-byte retained payload
to the device discovery topic and to each of the 62 legacy topics of every
vehicle on each startup, so the entities of a previously enabled discovery are
removed from Home Assistant. Nothing is left on the broker, but clients
subscribed to `<discovery_prefix>/#` see these empty messages after every
XPengMate restart, even if discovery was never enabled.

The cleanup runs on every startup because XPengMate cannot know whether
discovery configs exist: MQTT offers no reliable way to learn that all
retained messages have been received, and storing what was published would be
a second state that can drift from the broker, e.g. after restoring a database
backup. Repeating the cleanup is harmless, and a cleanup that failed, e.g.
because the broker was unreachable, is simply retried on the next start.

For a custom MQTT setup, see the [list of XPengMate topics and example payloads](mqtt.md#mqtt-topics).

:::note

Configs are only cleared at startup. A car removed while XPengMate is running
keeps its entities until the next restart, and changing
`MQTT_HOME_ASSISTANT_DISCOVERY_PREFIX` does not clean up topics published under
the previous prefix.

:::


## Confirm the transition

Inspect the selected car’s device and concrete entity IDs before updating any dashboard, automation, or script. A missing sensor is not a measured zero. On reconnect the broker may briefly return a previous retained value while queued cleanup is being delivered. Wait for a fresh reading before taking action. XPengMate does not publish the physical VIN as a new MQTT topic.

Upstream Tesla examples are not proof an individual sensor exists in the XPENG provider. See [MQTT](mqtt.md) for the protocol and namespace.
