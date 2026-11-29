# Schauss House apps (Home Assistant)

Home Assistant app repository. Add `https://github.com/jojoschauss/personal#ha-apps`
under Settings > Apps > App store > Repositories.

- **tuya_device_bridge** — one steady local connection per Tuya device (the two house
  door locks share one gateway connection), offered to Home Assistant over MQTT with
  the same entity IDs Tuya Local used. Device IDs, keys and addresses are read at
  runtime, read-only, from the existing Tuya Local entries; none are stored here.
