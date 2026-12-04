// Runtime settings (Wi-Fi, MQTT, server) and the boot state that drives setup mode.
// NVS is the source of truth. The first boot of a build that has not yet "pinned" (NVS flag `pinned`) writes every
// field there from the effective values (build-time defaults from secrets.ini, overlaid by any saved override), so
// the board keeps working when later flashed with a secret-free build whose defaults are empty.
#pragma once
#include <Arduino.h>

namespace settings {

constexpr uint8_t FAILS_TO_PORTAL = 3;  // boots in a row that never joined Wi-Fi before setup mode opens

struct Settings {
  char wifi_ssid[33], wifi_password[65];
  char mqtt_host[65], mqtt_user[33], mqtt_password[65];
  uint16_t mqtt_port;
  char server[97];  // host:port or http(s)://host[:port]; empty = no server
  char device_token[65];
  char hostname[33];      // mDNS / Wi-Fi hostname; default whistle-<node> where <node> is the last 3 MAC bytes
  char ota_password[65];  // ArduinoOTA, and the setup AP's WPA2 key when >= 8 characters
};

extern Settings cfg;  // loaded once by load(); only the portal changes it (then reboots)

Settings defaults();
void load();
void save(const Settings& s);  // writes every field
void clear_overrides();         // forgets NVS, so the build defaults are pinned again

// Fields the last failed verification pointed at; bit = portal field.
enum Field : uint8_t { F_SSID = 1, F_WPASS = 2, F_MHOST = 4, F_MPORT = 8, F_MUSER = 16, F_MPASS = 32, F_SERVER = 64 };

// What the next boot should do.
enum Mode : uint8_t {
  RUN = 0,     // normal
  VERIFY = 1,  // settings were just saved: check them, and fall back to SETUP if one fails
  SETUP = 2,   // verification failed: open the portal showing `failed`
};

struct BootState {
  uint8_t fails;   // consecutive boots that never joined Wi-Fi
  Mode mode;
  uint8_t failed;  // Field bits, meaningful in SETUP
};

BootState boot_load();
void boot_store(const BootState& s);  // writes only what changed

}  // namespace settings
