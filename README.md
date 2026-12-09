# Home Assistant integration for Casambi using Bluetooth

[![Discord](https://img.shields.io/discord/1186445089317326888)](https://discord.gg/jgZVugfx)

This is a Home Assistant integration for Casambi networks using Bluetooth. Since this is an unofficial implementation of the rather complex undocumented protocol used by the Casambi app there may be issues in networks configured differently to the one used to test this integration.
Please see the information below on how to report such issues.

A more mature HA integration for Casambi networks can be found under [https://github.com/hellqvio86/home_assistant_casambi](https://github.com/hellqvio86/home_assistant_casambi). This integration requires a network gateway to always connect the network to the Casambi cloud.

## Network configuration

See [https://github.com/lkempf/casambi-bt#casambi-network-setup](https://github.com/lkempf/casambi-bt#casambi-network-setup) for the proper network configuration. If you get "Unexcpected error" or "Failed to connect" different network configurations are the most common cause. Due to the high complexity of the protocol I won't be able to support all configurations allthough I might try if the suggested config doesn't work and the fix isn't to complex.

## Installation

### Manual

Place the `casambi_bt` folder in the `custom_components` folder.

### HACS

Add this repository as custom repository in the HACS store (HACS -> integrations -> custom repositories):

1. Setup HACS https://hacs.xyz/
2. Select HACS from the left sidebar
3. Search for `Casambi **Bluetooth**` in the searchbar at the top and select it. If you can't find it you might have to add this repository as a custom repository.
4. Click the Download button at the bottom right
5. Restart Home Assistant

## Features

Functionality exposed to HA:
- Lights
- Light groups
- Scenes

Supported control types:
- Dimmer
- White
- Rgb
- OnOff
- Temperature (Only for units since there are some open problems for groups.)
- Vertical
- Slider (units whose only controls are sliders, see [Slider channels](#slider-channels))

Not supported yet:
- Switches
- Sensors

## Options

Open the integration's **Configure** dialog to change:

- **Stale timeout (minutes)**: if the connection claims to be up but no data has arrived for this long, the integration reconnects to check the link. Default 10, `0` turns the check off. casambi-bt has no read or ping command, so the check is a reconnect; it never writes a light state. A network where nothing changes for longer than the timeout is reconnected once per timeout, which takes a few seconds.
- **Channel names** (one field per slider-only unit, only shown while the integration is loaded): see below.

## Slider channels

Some fixtures, e.g. the Entity Elettronica EN1812 in `EXT/Elements` mode, have no dimmer but several independent 8 bit slider controls, one per output. Each slider is one byte of the unit's state. For such units the integration creates:

- the unit light, which sets all channels at once, and
- one light per channel (state byte). Its unique id is the unit uuid plus the byte index, so renaming the entity keeps it attached.

A channel light shows *unknown* until the unit has reported its state after a start or reconnect. Setting a channel copies the last reported state and changes only that byte, so it is refused while the state is unknown instead of guessing the other channels. Writes to a unit are serialized, at least 0.5 s apart, rapid changes (slider drags) are merged so the last value wins, and a state whose length doesn't match the unit type is never sent.

Name the channels in the options dialog: comma separated, in byte order (byte 0 first). Channels without a name are created **disabled**. Without any names all channels are enabled as "Channel 1..N". Changed names apply after the automatic reload; HA keeps an entity's enabled/disabled choice once it exists, so enable or disable existing entities in the entity settings.

The byte order isn't necessarily the wiring order, and it can change after a power cycle of the fixture. To measure it, turn the unit light off, then turn on one channel light at a time and note which output lights up. With debug logging (see below) the log also shows every received state as hex (`Handling changed state 8181... for unit ...`) and every write (`Writing state ... to unit ...`).

Example mapping of one EN1812 with six outputs wired (measured once, it changed after a power cycle before): `2 Pendant right, 6 Spot 4, 1 Pendant left, 4 Spot 2, 3 Spot 1, 5 Spot 3` (bytes 6 and 7 unused, so they stay disabled).

## Troubleshooting

- **One Bluetooth connection at a time.** A Casambi network accepts a single BLE connection. If the Casambi app is open on a phone nearby, Home Assistant can't connect (and vice versa). The same goes for an ESPHome Bluetooth proxy that still holds an old connection.
- **Stale state.** The connection can stay "up" while no data arrives: lights show the wrong state and commands seem to do nothing. The integration detects this with the stale timeout, marks all entities unavailable and reconnects. It also reconnects on its own after a drop, with growing delays (5 s up to about 5 min) for as long as the integration is loaded.
- **Health entities** on the network device:
  - *Status* (connectivity): on while the connection is up and data is flowing, off while disconnected, reconnecting or stale.
  - *Last data received*: when the network last sent a unit state or switch event (updated at most once a minute). If it stops moving while Status is on, the link is stale.
  - A **repair** appears under Settings → Repairs when reconnecting has failed for 15 minutes. It disappears once the connection is back.
- **Recovery order**, if it doesn't come back on its own:
  1. Close the Casambi app on every phone and tablet.
  2. Power-cycle the ESPHome Bluetooth proxy, then wait a minute.
  3. Reload the integration.
  4. If the lights don't respond and the wall switch doesn't work either, the fixture has hung: switch its breaker off and on.
- Setup errors caused by Bluetooth (for example right after the proxy rebooted) are retried by Home Assistant automatically; only authentication and unsupported networks fail permanently.

## Reporting issues

Before reporting issues make sure that you have the debug log enabled for all relevant components. This can be done by placing the following in `configuration.yaml` of your HA installation:

```yaml
logger:
  default: info
  logs:
    CasambiBt: debug
    custom_components.casambi_bt: debug
```

The log might contain sensitive information about the network (including your network password and the email address used for the network) so sanitize it first or mail it to the address on my github profile referencing your issue.

## Development

When developing you might also want to change [https://github.com/lkempf/casambi-bt](casambi-bt). To make this more convenient run
```
pip install -e PATH_TO_CASAMBI_BT_REPO
```
in the homeassistant venv and then start HA with
```
hass -c config --skip-pip-packages casambi-bt
```

If you are unsure what these terms mean you might want to have a look at [https://developers.home-assistant.io/docs/development_environment](https://developers.home-assistant.io/docs/development_environment) first.
