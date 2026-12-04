FROM alpine:3.20
COPY voice_fallback /src/voice_fallback
CMD ["sh", "-c", "mkdir -p /homeassistant/custom_components && rm -rf /homeassistant/custom_components/voice_fallback && cp -r /src/voice_fallback /homeassistant/custom_components/voice_fallback && echo 'Voice Fallback copied to custom_components; restart Home Assistant to load it.' && ls -la /homeassistant/custom_components/voice_fallback"]
