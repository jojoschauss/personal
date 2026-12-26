FROM alpine:3.20
COPY ocpp_relay_commands /src/ocpp_relay_commands
CMD ["sh", "-c", "set -e; d=/homeassistant/custom_components; mkdir -p $d; rm -rf $d/ocpp_relay_commands; cp -r /src/ocpp_relay_commands $d/; echo 'ocpp_relay_commands copied. Restart Home Assistant to load it.'"]
