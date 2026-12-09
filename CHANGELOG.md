# Changelog

## Unreleased

### Added

- Per-channel lights for units whose only controls are 8 bit sliders (e.g. Entity Elettronica EN1812): one light per state byte, unique id from unit uuid and byte index. Names come from the options dialog; channels without a name are created disabled.
- Options dialog: stale timeout (default 10 minutes, 0 disables) and channel names.
- Staleness watchdog: if the link claims to be connected but nothing arrives for the stale timeout, entities go unavailable and the integration reconnects. The probe never writes a light state.
- Diagnostic sensor *Last data received* and a repair issue after 15 minutes of failed reconnects, with recovery steps.
- Tests (pytest-homeassistant-custom-component) and a CI job running them.

### Changed

- Reconnecting retries forever while the entry is loaded, with exponential backoff (5 s to 5 min) and jitter, and logs every failure with its underlying cause. Previously some errors ended the retry loop.
- All entities, including scenes, follow the connection: unavailable while disconnected, reconnecting or stale. The status sensor now updates on connection changes.
- Transient setup errors (Bluetooth/GATT, protocol, timeouts, device not found, cloud not reachable) raise `ConfigEntryNotReady` so Home Assistant retries; the message now includes the original error.
- Failed commands raise an error in Home Assistant instead of failing silently.
- Writes to slider-only units are validated (0..255, state length), serialized per unit, at least 0.5 s apart and coalesced. The unit light of a slider-only unit reports the brightest channel.
