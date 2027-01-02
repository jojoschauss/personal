# Schauss House apps (Home Assistant)

Home Assistant app repository. Add `https://github.com/jojoschauss/personal#ha-apps`
under Settings > Apps > App store > Repositories.

- **tuya_device_bridge** — one steady local connection per Tuya device (the two house
  door locks share one gateway connection; also the sewer and well pump breakers,
  the main robot vacuum and, since 1.4, the house thermostat moved over from the shop IPC
  bridge with its entity IDs kept), offered to Home Assistant over MQTT with
  the same entity IDs Tuya Local used. Device IDs, keys and addresses are read at
  runtime, read-only, from the existing Tuya Local entries; none are stored here.
- **tapo_plug_bridge** — tolerant local control for Tapo plugs with poor Wi-Fi
  (Christmas lights, Sun Room speaker plug). Connects straight to each plug with its
  saved TPAP login (no discovery broadcast), keeps the last state through drops, and
  keeps retrying a requested on/off until the plug confirms it. Logins are read at
  runtime, read-only, from the existing tplink_tpap entries; none are stored here.
- **feed_fetcher** — downloads public JSON feeds into the media folder on a schedule,
  for sensors that read the file (first use: SaskPower's outage feed). Asks under its
  own name, keeps the last good file when a download fails, and waits at least an hour
  after a site refuses it.
- **hotline_watch** — reads the Saskatchewan Highway Hotline road-conditions report in
  a headless browser every 20 minutes (minimum 15), keeps the segments around the listed
  towns and offers them over MQTT (sensor.highway_problems_near_home,
  binary_sensor.highway_problem_near_home, sensor.highway_watch_status). Saves the
  Hotline map picture and the rows read to /media/hotline. `hotline_watch.py` also runs
  on its own, outside Home Assistant (see its header).
- **kiosk_keeper** — keeps Fully Kiosk in front on the wall tablets (Surface Pro with
  FydeOS; more under more_tablets, such as the garage Fire tablet). Checks over Android's network debugging which app is in front and brings the
  kiosk back after it has been gone for a moment. Offered over MQTT: a switch that pauses
  it (it turns itself back on), a "bring back now" button, a status and a counter.
- **ocpp_relay_commands_installer** — copies the OCPP Relay Commands integration into
  config/custom_components. It gives the OCPP Relay integration the charger actions
  `ha_ocpp_relay.send_command`, `remote_start`, `remote_stop`, `pause_charging` and
  `resume_charging`. It lives in its own folder, so OCPP Relay updates don't remove it.
  Start once, restart Home Assistant, then add "OCPP Relay Commands".
