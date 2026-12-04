#include "settings.h"

#include <Preferences.h>

namespace settings {

Settings cfg;

namespace {
struct Str {
  const char* key;
  size_t off, size;
};
#define STR(key, member) {key, offsetof(Settings, member), sizeof(Settings::member)}
constexpr Str STRS[] = {STR("ssid", wifi_ssid), STR("wpass", wifi_password), STR("mhost", mqtt_host),
                        STR("muser", mqtt_user), STR("mpass", mqtt_password), STR("srv", server),
                        STR("tok", device_token),
                        STR("host", hostname), STR("otapw", ota_password)};
constexpr const char* PORT_KEY = "mport";
constexpr const char* PINNED_KEY = "pinned";
constexpr const char* NAMESPACE = "cfg";

char* at(Settings& s, const Str& f) { return reinterpret_cast<char*>(&s) + f.off; }
const char* at(const Settings& s, const Str& f) { return reinterpret_cast<const char*>(&s) + f.off; }
}  // namespace

Settings defaults() {
  Settings s{};
  strlcpy(s.wifi_ssid, WIFI_SSID, sizeof s.wifi_ssid);
  strlcpy(s.wifi_password, WIFI_PASSWORD, sizeof s.wifi_password);
  strlcpy(s.mqtt_host, MQTT_HOST, sizeof s.mqtt_host);
  strlcpy(s.mqtt_user, MQTT_USER, sizeof s.mqtt_user);
  strlcpy(s.mqtt_password, MQTT_PASSWORD, sizeof s.mqtt_password);
  s.mqtt_port = MQTT_PORT;
  strlcpy(s.server, DEBUG_SERVER, sizeof s.server);
  strlcpy(s.device_token, DEVICE_TOKEN, sizeof s.device_token);
  strlcpy(s.ota_password, OTA_PASSWORD, sizeof s.ota_password);
  strlcpy(s.hostname, HOSTNAME, sizeof s.hostname);
  if (!*s.hostname) {
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(s.hostname, sizeof s.hostname, "whistle-%02x%02x%02x", mac[3], mac[4], mac[5]);
  }
  return s;
}

namespace {
void write_all(Preferences& p, const Settings& s) {
  for (const Str& f : STRS) p.putString(f.key, at(s, f));
  p.putUShort(PORT_KEY, s.mqtt_port);
}
}  // namespace

void load() {
  cfg = defaults();
  Preferences p;
  p.begin(NAMESPACE, false);
  for (const Str& f : STRS)
    if (p.isKey(f.key)) p.getString(f.key, at(cfg, f), f.size);
  if (p.isKey(PORT_KEY)) cfg.mqtt_port = p.getUShort(PORT_KEY, cfg.mqtt_port);
  if (!p.isKey(PINNED_KEY)) {
    write_all(p, cfg);
    p.putBool(PINNED_KEY, true);
    Serial.println("settings pinned to NVS");
  }
  p.end();
}

void save(const Settings& s) {
  Preferences p;
  p.begin(NAMESPACE, false);
  write_all(p, s);
  p.end();
  cfg = s;
}

void clear_overrides() {
  Preferences p;
  p.begin(NAMESPACE, false);
  p.clear();
  p.end();
  load();
}

BootState boot_load() {
  Preferences p;
  p.begin("boot", false);
  BootState s{p.getUChar("fails", 0), Mode(p.getUChar("mode", RUN)), p.getUChar("failed", 0)};
  p.end();
  return s;
}

void boot_store(const BootState& s) {
  const BootState old = boot_load();
  Preferences p;
  p.begin("boot", false);
  if (s.fails != old.fails) p.putUChar("fails", s.fails);
  if (s.mode != old.mode) p.putUChar("mode", s.mode);
  if (s.failed != old.failed) p.putUChar("failed", s.failed);
  p.end();
}

}  // namespace settings
