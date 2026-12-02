#!/usr/bin/with-contenv bashio
# All-in-one: runs the relay (uvicorn) AND the Frigate bridge in one container.
# The bridge posts to the relay locally on 127.0.0.1:3421.

# ---- relay env --------------------------------------------------------------
export APEX_ADMIN_USERNAME="$(bashio::config 'admin_username')"
export APEX_ADMIN_PASSWORD="$(bashio::config 'admin_password')"
export APEX_PORT="3421"
export APEX_DATA_DIR="/data"
export APEX_TEAM_ID="3Q9ZUDN4QZ"
export APEX_BUNDLE_ID="com.brandontoth.apexsight.native"

# ---- Cloudflare Realtime TURN (remote WebRTC relay) -------------------------
# Mint short-lived TURN creds so live view + two-way talk relay through Cloudflare's
# edge when the LAN go2rtc candidate is unreachable across the Cloudflare tunnel.
export TURN_KEY_ID="$(bashio::config 'turn_key_id')"
export TURN_API_TOKEN="$(bashio::config 'turn_api_token')"

# ---- bridge env -------------------------------------------------------------
export RELAY_URL="http://127.0.0.1:3421"
export PAIRING_CODE="$(bashio::config 'pairing_code')"
# Retired codes still accepted (as aliases of pairing_code) while phones update. Comma-separated.
export LEGACY_PAIRING_CODES="$(bashio::config 'legacy_pairing_codes')"
# Per-phone keys (1.43.0): on = every /v1 call from outside needs the phone's own key.
if bashio::config.true 'require_device_key'; then export REQUIRE_DEVICE_KEY=true; fi
# Driveway deterrent HA webhook IDs — secrets, so they live in the options, not the repo.
export WEBHOOK_COP_LIGHTS="$(bashio::config 'webhook_cop_lights')"
export WEBHOOK_SIREN="$(bashio::config 'webhook_siren')"
export WEBHOOK_VOICE="$(bashio::config 'webhook_voice')"
export WEBHOOK_LIGHTS_SIREN="$(bashio::config 'webhook_lights_siren')"
export WEBHOOK_DETERRENT="$(bashio::config 'webhook_deterrent')"
export FRIGATE_BASE_URL="$(bashio::config 'frigate_base_url')"
# LAN host for go2rtc's RTSP port (:8554). frigate_base_url is the PUBLIC hostname the
# phones use; :8554 is not exposed there, so live two-way talk must pull over the LAN.
export FRIGATE_RTSP_HOST="$(bashio::config 'frigate_rtsp_host')"
# The bridge's own (unauthenticated) Frigate API reads default to http://<frigate_rtsp_host>:5000.
# Only for a Frigate whose API isn't there. has_value: an unset optional can read back as "null".
if bashio::config.has_value 'frigate_api_url'; then
  export FRIGATE_API_URL="$(bashio::config 'frigate_api_url')"
fi
# Frigate 0.18 Profiles: one MQTT publish per mode change instead of 18 HA switch calls.
export USE_FRIGATE_PROFILES="$(bashio::config 'use_frigate_profiles')"
export TOPIC="$(bashio::config 'topic')"
export ALERTS_ONLY="$(bashio::config 'alerts_only')"

# ---- doorbell talkback (play audio to the Aqara doorbell speaker) ------------
export DOORBELL_IP="$(bashio::config 'doorbell_ip')"
export DOORBELL_GAIN="$(bashio::config 'doorbell_gain')"
export DOORBELL_TTS_ENGINE="$(bashio::config 'doorbell_tts_engine')"
export DOORBELL_LEAD_MS="$(bashio::config 'doorbell_lead_ms')"
export DOORBELL_TAIL_MS="$(bashio::config 'doorbell_tail_ms')"
export DOORBELL_DRAIN_MS="$(bashio::config 'doorbell_drain_ms')"
export DOORBELL_RING_DEBOUNCE="$(bashio::config 'doorbell_ring_debounce')"

# ---- smart alerts (1.31.0): package pickup, vehicle home/away, lingering ------
# has_value guards: an unset optional can read back as "null"; the bridge falls back to defaults.
for opt in smart_package_alerts package_confirm_seconds package_min_dwell_seconds package_image_check \
           smart_vehicle_alerts vehicle_cameras vehicle_home_zones vehicle_depart_confirm_seconds \
           smart_linger_alerts linger_person_seconds linger_car_seconds linger_zones; do
  if bashio::config.has_value "${opt}"; then
    export "$(echo "${opt}" | tr '[:lower:]' '[:upper:]')=$(bashio::config "${opt}")"
  fi
done

if bashio::services.available "mqtt"; then
  export MQTT_HOST="$(bashio::services mqtt 'host')"
  export MQTT_PORT="$(bashio::services mqtt 'port')"
  export MQTT_USER="$(bashio::services mqtt 'username')"
  export MQTT_PASSWORD="$(bashio::services mqtt 'password')"
fi
if [ -n "$(bashio::config 'mqtt_host')" ]; then export MQTT_HOST="$(bashio::config 'mqtt_host')"; fi
if [ "$(bashio::config 'mqtt_port')" != "0" ] && [ -n "$(bashio::config 'mqtt_port')" ]; then export MQTT_PORT="$(bashio::config 'mqtt_port')"; fi
if [ -n "$(bashio::config 'mqtt_user')" ]; then export MQTT_USER="$(bashio::config 'mqtt_user')"; fi
if [ -n "$(bashio::config 'mqtt_password')" ]; then export MQTT_PASSWORD="$(bashio::config 'mqtt_password')"; fi

if bashio::config.is_empty 'admin_password'; then
  bashio::log.warning "admin_password is empty — set it in Configuration to use the web GUI."
fi

cd /srv

bashio::log.info "Starting ApexSight relay on :${APEX_PORT}"
python3 -m uvicorn app.main:app --host 0.0.0.0 --port "${APEX_PORT}" &

sleep 3
bashio::log.info "Starting ApexSight Frigate bridge → ${RELAY_URL}, topic ${TOPIC}"
python3 /bridge.py &

# If either component exits, stop so the Supervisor restarts the whole add-on.
wait -n
bashio::log.warning "A component exited — restarting add-on."
exit 1
