# Schauss House apps (Home Assistant)

Home Assistant app repository. Add `https://github.com/jojoschauss/personal#ha-apps`
under Settings > Apps > App store > Repositories.

- **tuya_device_bridge** — one steady local connection per Tuya device (the two house
  door locks share one gateway connection; also the sewer and well pump breakers and
  the main robot vacuum), offered to Home Assistant over MQTT with
  the same entity IDs Tuya Local used. Device IDs, keys and addresses are read at
  runtime, read-only, from the existing Tuya Local entries; none are stored here.
- **tapo_plug_bridge** — tolerant local control for Tapo plugs with poor Wi-Fi
  (Christmas lights, Sun Room speaker plug). Connects straight to each plug with its
  saved TPAP login (no discovery broadcast), keeps the last state through drops, and
  keeps retrying a requested on/off until the plug confirms it. Logins are read at
  runtime, read-only, from the existing tplink_tpap entries; none are stored here.
