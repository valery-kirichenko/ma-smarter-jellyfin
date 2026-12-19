FROM ghcr.io/music-assistant/server:2.11.1
COPY smarter_jellyfin/ /opt/smarter_jellyfin/
COPY install_source.py verify_source.py /opt/
# Drop the official-image marker in this derivative image.
RUN /app/venv/bin/python -I /opt/install_source.py && /app/venv/bin/python -I /opt/verify_source.py && rm -f /app/build_info.json
LABEL io.hass.name="Smarter Jellyfin" io.hass.version="2.11.1.1"
