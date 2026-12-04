FROM alpine:3.20
COPY voice_fallback /src/voice_fallback
COPY mcp_assist /src/mcp_assist
CMD ["sh", "-c", "set -e; mkdir -p /homeassistant/custom_components; for c in voice_fallback mcp_assist; do rm -rf /homeassistant/custom_components/$c.new; cp -r /src/$c /homeassistant/custom_components/$c.new; rm -rf /homeassistant/custom_components/$c; mv /homeassistant/custom_components/$c.new /homeassistant/custom_components/$c; echo \"$c copied\"; done; grep -c RATE_LIMIT_MAX_WAIT /homeassistant/custom_components/mcp_assist/agent.py; echo 'Restart Home Assistant to load them.'"]
