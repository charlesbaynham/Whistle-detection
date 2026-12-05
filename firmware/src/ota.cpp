#include "ota.h"

#include <HTTPClient.h>
#include <Preferences.h>
#include <Update.h>
#include <WiFi.h>
#include <esp_ota_ops.h>
#include <mbedtls/sha256.h>

#include "ha_mqtt.h"
#include "settings.h"

// The core validates a new image as soon as it boots unless told otherwise; we validate once Wi-Fi, MQTT and the
// mic are up (mark_healthy), so a bad image reverts after one reset.
extern "C" bool verifyRollbackLater() { return true; }

namespace ota {

std::atomic<uint8_t> owner{NONE};

bool acquire(Owner o) {
  uint8_t expected = NONE;
  return owner.compare_exchange_strong(expected, o);
}

void release() { owner = NONE; }

namespace {
constexpr size_t CHUNK = 1024;
constexpr uint32_t STALL_MS = 10000, CONNECT_MS = 5000, MIN_PUBLISH_GAP_MS = 10000;
constexpr int PCT_STEP = 5;
constexpr const char* NVS_NS = "ota";
constexpr const char* TRIAL_KEY = "trial";

char error_text[24];

const char* http_error(int code) {
  snprintf(error_text, sizeof error_text, code > 0 ? "http_%d" : "connect_%d", code > 0 ? code : -code);
  return error_text;
}

// Streams the image into the inactive slot, hashing as it goes. Returns an error code or nullptr.
const char* download(const wd_ota::Cmd& c) {
  WiFiClient client;
  HTTPClient http;
  http.setConnectTimeout(CONNECT_MS);
  http.setTimeout(STALL_MS);
  if (!http.begin(client, c.url)) return "bad_url";
  if (*settings::cfg.device_token) http.addHeader("X-Whistle-Token", settings::cfg.device_token);
  const int code = http.GET();
  if (code != HTTP_CODE_OK) return http_error(code);
  if (http.getSize() != int(c.size)) return "size_mismatch";
  if (!Update.begin(c.size)) return "update_begin";

  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts_ret(&sha, 0);
  WiFiClient& stream = *http.getStreamPtr();
  uint8_t buf[CHUNK];
  uint32_t got = 0, last_data = millis(), last_pub = millis();
  int last_pct = 0;
  const char* err = nullptr;
  while (!err && got < c.size) {
    const int avail = stream.available();
    if (avail <= 0) {
      if (!stream.connected()) err = "connection_lost";
      else if (millis() - last_data > STALL_MS) err = "timeout";
      else delay(2);
      continue;
    }
    const size_t n = stream.read(buf, min(min(sizeof buf, size_t(avail)), size_t(c.size - got)));
    if (!n) continue;
    last_data = millis();
    if (Update.write(buf, n) != n) {
      err = "flash_write";
      break;
    }
    mbedtls_sha256_update_ret(&sha, buf, n);
    got += n;
    const int pct = int(uint64_t(got) * 100 / c.size);
    if (pct >= last_pct + PCT_STEP || millis() - last_pub > MIN_PUBLISH_GAP_MS) {
      ha::publish_ota("downloading", pct, c.rev);
      last_pct = pct;
      last_pub = millis();
    }
  }
  uint8_t digest[32];
  mbedtls_sha256_finish_ret(&sha, digest);
  mbedtls_sha256_free(&sha);
  if (err) return err;
  ha::publish_ota("verifying", 100, c.rev);
  return memcmp(digest, c.sha256, sizeof digest) ? "sha256_mismatch" : nullptr;
}

void mark_trial() {
  Preferences p;
  p.begin(NVS_NS, false);
  p.putBool(TRIAL_KEY, true);
  p.end();
}

void clear_trial() {
  Preferences p;
  p.begin(NVS_NS, false);
  p.remove(TRIAL_KEY);
  p.end();
}

bool trial_pending() {
  Preferences p;
  p.begin(NVS_NS, true);
  const bool t = p.getBool(TRIAL_KEY, false);
  p.end();
  return t;
}
}  // namespace

void run(const wd_ota::Cmd& c) {
  if (!acquire(HTTP)) {
    ha::publish_ota("error", 0, c.rev, "busy");
    return;
  }
  Serial.printf("ota: %s -> %s (%u B)\n", c.rev, c.url, unsigned(c.size));
  ha::publish_ota("downloading", 0, c.rev);
  const uint32_t t0 = millis();
  const char* err = download(c);
  if (!err && !Update.end(true)) err = "update_end";
  if (err) {
    Update.abort();
    Serial.printf("ota: failed: %s\n", err);
    ha::publish_ota("error", 0, c.rev, err);
    release();
    return;
  }
  Serial.printf("ota: %u B in %lu ms, net task stack high-water %u B free\n", unsigned(c.size), millis() - t0,
                unsigned(uxTaskGetStackHighWaterMark(nullptr)));
  mark_trial();
  ha::publish_ota("rebooting", 100, c.rev);
  ha::flush();
  ESP.restart();
}

bool boot_rolled_back() {
  if (!trial_pending()) return false;
  esp_ota_img_states_t state;
  const esp_partition_t* other = esp_ota_get_next_update_partition(nullptr);
  const bool aborted = other && esp_ota_get_state_partition(other, &state) == ESP_OK && state == ESP_OTA_IMG_ABORTED;
  if (aborted) clear_trial();  // otherwise this is the trial boot itself: mark_healthy() clears it
  return aborted;
}

void mark_healthy() {
  esp_ota_mark_app_valid_cancel_rollback();
  if (trial_pending()) clear_trial();
}

}  // namespace ota
