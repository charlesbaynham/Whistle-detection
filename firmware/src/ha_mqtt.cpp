// MQTT link to Home Assistant, option A of docs/ha-integration-plan.md: the node announces itself with MQTT
// discovery (an event entity, an Identify button, diagnostic sensors) and publishes one event per checked
// trigger. Wire format: docs/mqtt.md. Runs on the network task.
#include "ha_mqtt.h"
#include "settings.h"

#include <PubSubClient.h>
#include <Preferences.h>
#include <WiFi.h>
#include <esp_mac.h>
#include <time.h>

namespace ha {

bool enabled = false;

std::atomic<bool> identify_requested{false};
std::atomic<int> feedback{NONE};
std::atomic<int> debug_request{0};
std::atomic<bool> debug_active{false};
std::atomic<int> learn_request{0}, learn_takes{0}, learn_timeout_s{0}, learn_n{-1};

namespace {
constexpr int SCHEMA = 1;
constexpr int MAX_TYPES = 16, MAX_TYPE_LEN = 32;
constexpr uint32_t RETRY_MS = 5000;
constexpr uint16_t BUF = 1536;  // largest message is the event discovery config with 16 types

WiFiClient tcp;
PubSubClient mqtt(tcp);
char node[7];            // last 3 MAC bytes, hex
char base[24];           // whistle/<node>
char uid[16];            // whistle_<node>
char t_status[40], t_cmd[40], t_detection[48], t_telemetry[48], t_info[40], t_feedback[48], t_debug[40], t_learn[40], t_ota[40];
int debug_published = -1;  // -1: the switch's state topic needs (re)publishing
int learn_published = -1;

// Event types HA has been told about. HA drops events whose type isn't in the discovery config, so a new
// server label is added (and persisted) before its first event is published.
char types[MAX_TYPES][MAX_TYPE_LEN + 1];
int n_types = 0;
Preferences prefs;
uint32_t det_seq = 0, boot_nonce = 0;
char pending_id[16] = "";  // detection awaiting HA's feedback
uint32_t pending_since = 0;
wd_ota::Cmd ota_cmd;
bool ota_pending = false;
String ota_json;  // last `ota` state, republished on every connect

void load_types() {
  prefs.begin("ha", false);
  String s = prefs.getString("types", "");
  n_types = 0;
  strlcpy(types[n_types++], "rejected", sizeof types[0]);
  strlcpy(types[n_types++], "trigger", sizeof types[0]);
  for (int a = 0; a < int(s.length()) && n_types < MAX_TYPES;) {
    int b = s.indexOf(',', a);
    if (b < 0) b = s.length();
    if (b > a) strlcpy(types[n_types++], s.substring(a, b).c_str(), sizeof types[0]);
    a = b + 1;
  }
}

void save_types() {
  String s;
  for (int i = 2; i < n_types; i++) s += String(i > 2 ? "," : "") + types[i];
  prefs.putString("types", s);
}

int find_type(const char* t) {
  for (int i = 0; i < n_types; i++)
    if (!strcmp(types[i], t)) return i;
  return -1;
}

// Lower-case, [a-z0-9_] only, so labels are safe as HA event types and JSON strings.
void sanitize(const char* in, char* out) {
  int n = 0;
  for (; *in && n < MAX_TYPE_LEN; in++) {
    const char c = tolower(*in);
    out[n++] = isalnum(uint8_t(c)) ? c : '_';
  }
  out[n] = 0;
  if (!n) strcpy(out, "unlabelled");
}

// Copies `in` into a JSON string body, dropping characters that would need escaping.
String json_safe(const char* in) {
  String out;
  for (; *in; in++)
    if (*in != '"' && *in != '\\' && uint8_t(*in) >= 0x20) out += *in;
  return out;
}

String device_json() {
  return String("{\"identifiers\":[\"") + uid + "\"],\"name\":\"" + settings::cfg.hostname +
         "\",\"manufacturer\":\"M5Stack\",\"model\":\"ATOM Echo\",\"sw_version\":\"" GIT_REV "\"}";
}

// Fields every discovery config shares. default_entity_id pins the entity id to the node id: HA would
// otherwise derive it from the device name (the hostname), which collides between nodes.
String common(const char* domain, const char* key, const char* name) {
  return String("\"name\":\"") + name + "\",\"unique_id\":\"" + uid + "_" + key + "\",\"default_entity_id\":\"" +
         domain + "." + uid + "_" + key + "\",\"availability_topic\":\"" + t_status + "\",\"device\":" + device_json();
}

bool pub(const char* topic, const String& payload, bool retain) {
  const bool ok = mqtt.publish(topic, payload.c_str(), retain);
  if (!ok) Serial.printf("mqtt: publish %s (%u B) failed\n", topic, unsigned(payload.length()));
  return ok;
}

void publish_event_config() {
  String types_json;
  for (int i = 0; i < n_types; i++) types_json += String(i ? ",\"" : "\"") + types[i] + "\"";
  pub((String("homeassistant/event/") + uid + "/whistle/config").c_str(),
      "{" + common("event", "whistle", "Whistle") + ",\"state_topic\":\"" + t_detection + "\",\"event_types\":[" +
          types_json + "],\"icon\":\"mdi:whistle\"}",
      true);
}

void publish_sensor_config(const char* key, const char* name, const char* unit, const char* dev_class) {
  String s = "{" + common("sensor", key, name) + ",\"state_topic\":\"" + t_telemetry + "\",\"value_template\":\"{{ value_json." +
             key + " }}\",\"entity_category\":\"diagnostic\",\"state_class\":\"measurement\",\"expire_after\":45";
  if (*unit) s += String(",\"unit_of_measurement\":\"") + unit + "\"";
  if (*dev_class) s += String(",\"device_class\":\"") + dev_class + "\"";
  s += "}";
  pub((String("homeassistant/sensor/") + uid + "/" + key + "/config").c_str(), s, true);
}

void publish_discovery() {
  publish_event_config();
  pub((String("homeassistant/button/") + uid + "/identify/config").c_str(),
      "{" + common("button", "identify", "Identify") + ",\"command_topic\":\"" + t_cmd +
          "\",\"payload_press\":\"{\\\"cmd\\\":\\\"identify\\\"}\",\"device_class\":\"identify\","
          "\"entity_category\":\"config\"}",
      true);
  pub((String("homeassistant/switch/") + uid + "/debug_stream/config").c_str(),
      "{" + common("switch", "debug_stream", "Debug audio stream") + ",\"command_topic\":\"" + t_cmd +
          "\",\"payload_on\":\"{\\\"cmd\\\":\\\"debug_on\\\"}\",\"payload_off\":\"{\\\"cmd\\\":\\\"debug_off\\\"}\","
          "\"state_topic\":\"" + t_debug + "\",\"entity_category\":\"config\",\"icon\":\"mdi:microphone-message\"}",
      true);
  publish_sensor_config("rssi", "Wi-Fi signal", "dBm", "signal_strength");
  publish_sensor_config("heap", "Free heap", "B", "data_size");
  publish_sensor_config("uptime_s", "Uptime", "s", "duration");
  publish_sensor_config("level_dbfs", "Mic level", "dBFS", "");
  publish_sensor_config("band_median_db", "Noise floor", "dB", "");
  pub(t_info,
      String("{\"v\":1,\"node\":\"") + node + "\",\"host\":\"" + settings::cfg.hostname + "\",\"fw\":\"" GIT_REV "\",\"ip\":\"" +
          WiFi.localIP().toString() + "\"}",
      true);
}

void on_ota_cmd(const char* json) {
  if (ota_pending) return publish_ota("error", 0, ota_cmd.rev, "busy");
  wd_ota::Cmd c{};
  if (const char* err = wd_ota::parse(json, settings::cfg.server, c)) return publish_ota("error", 0, "", err);
  ota_cmd = c;
  ota_pending = true;
  if (debug_active) debug_request = -1;  // the stream would hold the network task
}

void on_cmd(const cmd::Cmd& c, const char* json) {
  switch (c.kind) {
    case cmd::IDENTIFY: identify_requested = true; break;
    case cmd::DEBUG_ON: debug_request = 1; break;
    case cmd::DEBUG_OFF: debug_request = -1; break;
    case cmd::LEARN_START:
      learn_takes = c.takes;
      learn_timeout_s = c.timeout_s;
      learn_request = 1;
      break;
    case cmd::LEARN_STOP: learn_request = -1; break;
    case cmd::OTA: on_ota_cmd(json); break;
    case cmd::REBOOT:
      mqtt.publish(t_status, "offline", true);
      mqtt.disconnect();
      delay(200);
      ESP.restart();
      break;
    case cmd::UNKNOWN: Serial.println("mqtt: unknown cmd");
  }
}

void on_message(char* topic, uint8_t* payload, unsigned len) {
  String msg;
  msg.reserve(len);
  for (unsigned i = 0; i < len; i++) msg += char(payload[i]);
  Serial.printf("mqtt: %s %s\n", topic, msg.c_str());
  if (!strcmp(topic, "homeassistant/status")) {
    if (msg == "online") publish_discovery();  // HA restarted: it may have lost non-retained state
    return;
  }
  if (!strcmp(topic, t_feedback)) {
    if (!*pending_id || msg.indexOf(String("\"id\":\"") + pending_id + "\"") < 0) return;  // stale or not ours
    *pending_id = 0;
    feedback = msg.indexOf("\"ok\"") >= 0 ? OK : msg.indexOf("\"dup\"") >= 0 ? DUP : NO_ACTION;
    return;
  }
  if (!strcmp(topic, t_cmd)) on_cmd(cmd::parse(msg.c_str()), msg.c_str());
}

void try_connect() {
  static uint32_t last = 0;
  if (last && millis() - last < RETRY_MS) return;
  last = millis();
  const settings::Settings& c = settings::cfg;
  const bool auth = *c.mqtt_user;
  const bool ok = mqtt.connect(uid, auth ? c.mqtt_user : nullptr, auth ? c.mqtt_password : nullptr, t_status, 1, true,
                               "offline");
  if (!ok) {
    Serial.printf("mqtt: connect to %s:%d failed, state %d\n", c.mqtt_host, c.mqtt_port, mqtt.state());
    return;
  }
  Serial.printf("mqtt: connected to %s:%d as %s\n", c.mqtt_host, c.mqtt_port, uid);
  mqtt.publish(t_status, "online", true);
  mqtt.subscribe(t_cmd, 1);
  mqtt.subscribe(t_feedback, 1);
  mqtt.subscribe("homeassistant/status", 1);
  debug_published = -1;
  learn_published = -1;
  publish_discovery();
  pub(t_ota, ota_json, true);
}
}  // namespace

const char* node_id() { return node; }

void setup() {
  uint8_t mac[6];
  esp_read_mac(mac, ESP_MAC_WIFI_STA);
  snprintf(node, sizeof node, "%02x%02x%02x", mac[3], mac[4], mac[5]);
  enabled = *settings::cfg.wifi_ssid && *settings::cfg.mqtt_host;
  if (!enabled) return;
  snprintf(uid, sizeof uid, "whistle_%s", node);
  snprintf(base, sizeof base, "whistle/%s", node);
  snprintf(t_status, sizeof t_status, "%s/status", base);
  snprintf(t_info, sizeof t_info, "%s/info", base);
  snprintf(t_cmd, sizeof t_cmd, "%s/cmd", base);
  snprintf(t_detection, sizeof t_detection, "%s/detection", base);
  snprintf(t_telemetry, sizeof t_telemetry, "%s/telemetry", base);
  snprintf(t_feedback, sizeof t_feedback, "%s/feedback", base);
  snprintf(t_debug, sizeof t_debug, "%s/debug", base);
  snprintf(t_learn, sizeof t_learn, "%s/learn", base);
  snprintf(t_ota, sizeof t_ota, "%s/ota", base);
  publish_ota("idle", 0, GIT_REV);
  boot_nonce = esp_random() & 0xffff;
  load_types();
  mqtt.setServer(settings::cfg.mqtt_host, settings::cfg.mqtt_port);
  mqtt.setBufferSize(BUF);
  mqtt.setKeepAlive(30);       // the network task can block for ~10 s in an HTTP upload
  mqtt.setSocketTimeout(5);
  mqtt.setCallback(on_message);
  configTime(0, 0, "pool.ntp.org");  // for detection timestamps
  Serial.printf("mqtt: node %s, broker %s:%d\n", node, settings::cfg.mqtt_host, settings::cfg.mqtt_port);
}

void poll() {
  if (!enabled || WiFi.status() != WL_CONNECTED) return;
  if (!mqtt.connected()) try_connect();
  mqtt.loop();
  const int dbg = debug_active.load();
  if (dbg != debug_published && mqtt.connected() && mqtt.publish(t_debug, dbg ? "ON" : "OFF", true)) debug_published = dbg;
  const int ln = learn_n.load();
  if (ln != learn_published && mqtt.connected()) {
    char b[64];
    snprintf(b, sizeof b, "{\"v\":1,\"active\":%s,\"n\":%d,\"takes\":%d}", ln < 0 ? "false" : "true", max(ln, 0),
             learn_takes.load());
    if (mqtt.publish(t_learn, b, false)) learn_published = ln;
  }
  if (*pending_id && millis() - pending_since > FEEDBACK_MS) {
    Serial.printf("mqtt: no feedback for %s\n", pending_id);
    *pending_id = 0;
    feedback = TIMEOUT;
  }
}

bool awaiting_feedback() { return *pending_id; }

bool connected() { return enabled && mqtt.connected(); }

void publish_detection(const Detection& d) {
  if (!connected()) {
    // Not queued: a stale "lights off" replayed after a reconnect is worse than none.
    Serial.println("mqtt: not connected, detection dropped");
    return;
  }
  char type[MAX_TYPE_LEN + 1];
  sanitize(d.event_type, type);
  if (find_type(type) < 0) {
    if (n_types < MAX_TYPES) {
      strlcpy(types[n_types++], type, sizeof types[0]);
      save_types();
    } else strcpy(type, "trigger");  // table full; the label is still in `label`
    publish_event_config();
    // Give HA time to apply the new config before the event that uses it.
    for (const uint32_t t0 = millis(); millis() - t0 < 500;) {
      mqtt.loop();
      vTaskDelay(pdMS_TO_TICKS(20));
    }
  }
  const time_t now = time(nullptr);
  const uint32_t age_ms = millis() - d.detected_ms;
  char id[16];
  snprintf(id, sizeof id, "%04x-%u", unsigned(boot_nonce), unsigned(++det_seq));
  char b[256];
  snprintf(b, sizeof b,
           "{\"v\":%d,\"event_type\":\"%s\",\"id\":\"%s\",\"t\":%.3f,\"age_ms\":%u,\"level\":%.1f,"
           "\"n_notes\":%d,\"score\":",
           SCHEMA, type, id,
           now > 1600000000 ? double(now) - age_ms / 1000.0 : 0.0, unsigned(age_ms), d.level_db, d.n_notes);
  String s = b;
  s += isnan(d.score) ? String("null") : String(d.score, 1);
  s += ",\"label\":\"";
  s += json_safe(d.event_type);  // the server's label as given, for display
  s += "\",\"veto\":";
  s += d.veto ? String("\"") + json_safe(d.veto) + "\"" : String("null");
  s += ",\"intervals\":" + d.intervals + "}";
  if (pub(t_detection, s, false) && strcmp(type, "rejected")) {  // the integration ignores rejections
    strlcpy(pending_id, id, sizeof pending_id);
    pending_since = millis();
  }
}

const wd_ota::Cmd* ota_request() { return ota_pending ? &ota_cmd : nullptr; }

void ota_taken() { ota_pending = false; }

void publish_ota(const char* state, int pct, const char* rev, const char* error) {
  ota_json = String("{\"v\":1,\"state\":\"") + state + "\",\"pct\":" + pct + ",\"rev\":\"" + json_safe(rev) + "\"";
  if (error) ota_json += String(",\"error\":\"") + json_safe(error) + "\"";
  ota_json += "}";
  if (connected()) pub(t_ota, ota_json, true);
}

void flush() {
  if (!connected()) return;
  mqtt.publish(t_status, "offline", true);
  mqtt.disconnect();
  delay(200);
}

void publish_telemetry(const String& json) {
  if (connected()) pub(t_telemetry, json, false);
}

}  // namespace ha
