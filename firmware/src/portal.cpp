#include "portal.h"

#include <ArduinoOTA.h>
#include <DNSServer.h>
#include <WebServer.h>
#include <WiFi.h>

#include "settings.h"

namespace portal {
namespace {
using namespace settings;

constexpr uint32_t IDLE_UNREACHABLE_MS = 5 * 60 * 1000;  // then retry the saved Wi-Fi
constexpr uint32_t IDLE_OTHER_MS = 10 * 60 * 1000;       // then boot normally (NO_WIFI waits forever)

WebServer web(80);
DNSServer dns;
uint32_t last_activity;
String ssid_options;  // <option> list from the scan at entry

String esc(const char* s) {
  String o;
  for (; *s; s++) switch (*s) {
      case '&': o += "&amp;"; break;
      case '<': o += "&lt;"; break;
      case '>': o += "&gt;"; break;
      case '"': o += "&quot;"; break;
      default: o += *s;
    }
  return o;
}

String scan_options() {
  String o;
  const int n = WiFi.scanNetworks();
  for (int i = 0; i < n; i++) {
    const String s = WiFi.SSID(i);
    if (s.length() && o.indexOf("\"" + s + "\"") < 0) o += "<option value=\"" + esc(s.c_str()) + "\">";
  }
  WiFi.scanDelete();
  return o;
}

const char* PAGE_HEAD =
    "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>Whistle node setup</title><style>"
    "body{font:16px system-ui,sans-serif;max-width:30em;margin:1em auto;padding:0 1em}"
    "fieldset{margin:1em 0;border:1px solid #888;border-radius:6px}legend{font-weight:600}"
    "label{display:block;margin:.6em 0 .1em}input{width:100%;box-sizing:border-box;padding:.4em;font:inherit}"
    "input[type=checkbox]{width:auto}.err input{border:2px solid #c00}.err small{color:#c00;font-weight:600}"
    "small{color:#555}.ban{background:#fee;border:1px solid #c00;padding:.5em;border-radius:6px}"
    "button{font:inherit;padding:.5em 1em;margin:.3em 0}</style>";

struct Row {
  uint8_t bit;
  const char* id;
  const char* label;
  const char* value;
  const char* type;
  const char* hint;       // optional help text
  const char* error;      // shown when the field is marked
  const char* list;
  const char* clear_id;  // password fields: a "clear it" checkbox instead of echoing the value
};

String row(const Row& r, uint8_t failed) {
  const bool secret = r.clear_id;
  String s = String("<div") + (failed & r.bit ? " class=err" : "") + "><label for=" + r.id + ">" + r.label +
             "</label><input id=" + r.id + " name=" + r.id + " type=" + r.type;
  if (r.list) s += String(" list=") + r.list;
  s += " autocomplete=off autocapitalize=none";
  if (secret) s += *r.value ? " placeholder='(saved - leave blank to keep)'" : " placeholder='(none)'";
  else s += String(" value=\"") + esc(r.value) + "\"";
  s += ">";
  if (secret && *r.value) s += String("<small><input type=checkbox name=") + r.clear_id + " value=1> clear it</small> ";
  if (failed & r.bit) s += String("<small>") + r.error + "</small>";
  if (r.hint) s += String("<br><small>") + r.hint + "</small>";
  return s + "</div>";
}

String banner(Reason reason, uint8_t failed) {
  switch (reason) {
    case VERIFY_FAILED:
      return failed ? "<p class=ban>The settings you saved did not work (fields marked in red). They are shown as you "
                      "entered them; fix them and save again.</p>"
                    : "<p class=ban>Setup mode.</p>";
    case UNREACHABLE:
      return "<p class=ban>The saved Wi-Fi could not be joined on several boots in a row. The board will retry the "
             "saved network in a few minutes unless you save new settings.</p>";
    case NO_WIFI: return "<p class=ban>No Wi-Fi is configured yet.</p>";
    default: return "";
  }
}

void send_form(Reason reason, uint8_t failed) {
  const Settings& c = cfg;
  char port[8];
  snprintf(port, sizeof port, "%u", c.mqtt_port);
  String p = PAGE_HEAD;
  p += "<h1>Whistle node setup</h1>" + banner(reason, failed) + "<form method=post action=/save>";
  p += "<fieldset><legend>Wi-Fi</legend>";
  p += row({F_SSID, "ssid", "Network name", c.wifi_ssid, "text", nullptr, "Network not found - check the name.", "nets", nullptr},
           failed);
  p += row({F_WPASS, "wpass", "Password", c.wifi_password, "password", nullptr, "Password rejected.", nullptr, "clr_wpass"},
           failed);
  p += "<datalist id=nets>" + ssid_options + "</datalist></fieldset>";
  p += "<fieldset><legend>MQTT (Home Assistant) - leave the host empty for none</legend>";
  p += row({F_MHOST, "mhost", "Broker host or IP", c.mqtt_host, "text", nullptr, "Could not connect to the broker.", nullptr, nullptr}, failed);
  p += row({F_MPORT, "mport", "Port", port, "number", nullptr, "Could not connect to the broker.", nullptr, nullptr}, failed);
  p += row({F_MUSER, "muser", "User", c.mqtt_user, "text", nullptr, "Login refused.", nullptr, nullptr}, failed);
  p += row({F_MPASS, "mpass", "Password", c.mqtt_password, "password", nullptr, "Login refused.", nullptr, "clr_mpass"}, failed);
  p += "</fieldset><fieldset><legend>whistle-lab server - leave empty for none</legend>";
  p += row({F_SERVER, "srv", "Server", c.server, "text", "host:port, or http://host:port", "Could not reach the server.", nullptr, nullptr}, failed);
  p += row({0, "tok", "Device token", c.device_token, "password", nullptr, "", nullptr, "clr_tok"}, failed);
  p += "</fieldset><fieldset><legend>Device</legend>";
  p += row({0, "host", "Hostname", c.hostname, "text", "mDNS name: <hostname>.local", "", nullptr, nullptr}, failed);
  p += row({0, "otapw", "OTA password", c.ota_password, "password", "also the setup Wi-Fi password when 8+ characters", "", nullptr, "clr_otapw"}, failed);
  p += "</fieldset><button type=submit>Save and reboot</button></form>";
  p += "<form method=post action=/reset onsubmit=\"return confirm('Forget saved settings and use the built-in "
       "defaults?')\"><button>Use built-in defaults</button></form>";
  p += String("<p><small>Firmware " GIT_REV " &middot; ") + c.hostname + " &middot; " + WiFi.softAPmacAddress() + "</small></p>";
  web.send(200, "text/html", p);
}

void send_message(const char* title, const char* body) {
  web.send(200, "text/html", String(PAGE_HEAD) + "<h1>" + title + "</h1><p>" + body + "</p>");
}

// Copies a form field into `dst` (truncating), trimmed. Passwords keep their spaces.
void take(const char* name, char* dst, size_t size, bool trim = true) {
  String v = web.arg(name);
  if (trim) v.trim();
  strlcpy(dst, v.c_str(), size);
}

// Secret fields: blank keeps the saved value unless "clear" is ticked.
void take_secret(const char* name, const char* clear, char* dst, size_t size) {
  if (web.hasArg(clear)) *dst = 0;
  else if (web.arg(name).length()) take(name, dst, size, false);
}

// A DNS label: lower-case letters, digits and '-'. Empty or all-invalid input keeps the saved name.
void take_hostname(char* dst, size_t size) {
  String h = web.arg("host");
  h.trim();
  h.toLowerCase();
  String out;
  for (char ch : h) out += (isalnum(ch) || ch == '-') ? ch : '-';
  if (out.length()) strlcpy(dst, out.c_str(), size);
}

[[noreturn]] void reboot_after(uint32_t ms) {
  for (const uint32_t t0 = millis(); millis() - t0 < ms;) {
    web.handleClient();
    delay(5);
  }
  ESP.restart();
  for (;;) {}
}

void handle_save() {
  last_activity = millis();
  Settings s = cfg;
  take("ssid", s.wifi_ssid, sizeof s.wifi_ssid);
  take_secret("wpass", "clr_wpass", s.wifi_password, sizeof s.wifi_password);
  take("mhost", s.mqtt_host, sizeof s.mqtt_host);
  const long port = web.arg("mport").toInt();
  if (port >= 1 && port <= 65535) s.mqtt_port = port;
  take("muser", s.mqtt_user, sizeof s.mqtt_user);
  take_secret("mpass", "clr_mpass", s.mqtt_password, sizeof s.mqtt_password);
  take("srv", s.server, sizeof s.server);
  take_secret("tok", "clr_tok", s.device_token, sizeof s.device_token);
  take_hostname(s.hostname, sizeof s.hostname);
  take_secret("otapw", "clr_otapw", s.ota_password, sizeof s.ota_password);
  if (!*s.wifi_ssid) {
    send_message("Not saved", "The network name cannot be empty. <a href=/>Back</a>");
    return;
  }
  settings::save(s);
  boot_store({0, settings::VERIFY, 0});
  Serial.println("portal: saved, rebooting to verify");
  send_message("Saved", "The board is rebooting and will check the new settings. If one does not work it comes "
                        "back in setup mode with the failed field marked. Reconnect to your normal Wi-Fi now.");
  reboot_after(1500);
}

void handle_reset() {
  last_activity = millis();
  clear_overrides();
  boot_store({0, settings::VERIFY, 0});
  send_message("Reset", "Saved settings forgotten; rebooting with the built-in defaults.");
  reboot_after(1500);
}

void breathe(bool failed) {
  const uint32_t t = millis() % 2000;
  const float k = (t < 1000 ? t : 2000 - t) / 1000.f;
  const uint8_t v = 4 + uint8_t(k * 40);
  neopixelWrite(27, v, failed ? 0 : v / 3, 0);  // amber; red when something failed
}

}  // namespace

void run(Reason reason, uint8_t failed, void (*cue)()) {
  Serial.printf("portal: setup mode, reason %d, failed fields 0x%02x\n", int(reason), failed);
  WiFi.disconnect(true);
  WiFi.mode(WIFI_STA);
  ssid_options = scan_options();

  uint8_t mac[6];
  esp_read_mac(mac, ESP_MAC_WIFI_SOFTAP);
  char ap[64];
  snprintf(ap, sizeof ap, "%s-setup-%02x%02x", cfg.hostname, mac[4], mac[5]);
  // WPA2 needs >= 8 characters; the OTA password doubles as the AP password (open AP if it is too short).
  const bool wpa = strlen(cfg.ota_password) >= 8;
  WiFi.mode(WIFI_AP);
  WiFi.softAP(ap, wpa ? cfg.ota_password : nullptr);
  delay(200);
  const IPAddress ip = WiFi.softAPIP();
  Serial.printf("portal: AP '%s' (%s), http://%s/\n", ap, wpa ? "password = OTA password" : "open", ip.toString().c_str());

  dns.start(53, "*", ip);
  web.on("/", HTTP_GET, [&] {
    last_activity = millis();
    send_form(reason, failed);
  });
  web.on("/save", HTTP_POST, handle_save);
  web.on("/reset", HTTP_POST, handle_reset);
  web.onNotFound([ip] {  // captive-portal probes (/generate_204, /hotspot-detect.html, ...) land here
    last_activity = millis();
    web.sendHeader("Location", "http://" + ip.toString() + "/");
    web.send(302, "text/plain", "");
  });
  web.begin();

  // Recovery without USB: ArduinoOTA over the AP (upload to 192.168.4.1 with the OTA password).
  ArduinoOTA.setHostname(cfg.hostname);
  ArduinoOTA.setPassword(cfg.ota_password);
  ArduinoOTA.onStart([] { neopixelWrite(27, 16, 0, 16); });
  ArduinoOTA.onError([](ota_error_t) { ESP.restart(); });
  ArduinoOTA.begin();

  if (cue) cue();
  last_activity = millis();
  const uint32_t idle_ms = reason == UNREACHABLE ? IDLE_UNREACHABLE_MS : IDLE_OTHER_MS;
  for (;;) {
    dns.processNextRequest();
    web.handleClient();
    ArduinoOTA.handle();
    breathe(failed);
    if (reason != NO_WIFI && millis() - last_activity > idle_ms) {
      Serial.println("portal: idle, leaving setup mode");
      // UNREACHABLE: one more try at the saved Wi-Fi, then straight back here. Otherwise boot normally.
      boot_store({reason == UNREACHABLE ? uint8_t(settings::FAILS_TO_PORTAL - 1) : uint8_t(0), settings::RUN, 0});
      ESP.restart();
    }
    delay(2);
  }
}

}  // namespace portal
