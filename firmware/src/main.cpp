// Whistle trigger for the ATOM Echo. The PDM mic at 16 kHz feeds a ring buffer and the v1 note-sequence detector
// (lib/whistle_dsp). An event of >=3 notes is a trigger: its clip is POSTed with debug metadata to a whistle-lab
// server (DEBUG_SERVER), which re-checks it with the full detector and replies with a verdict. Heartbeats go to
// the same server every 10 s. Debug mode (HA switch, docs/debug-stream.md): detection off, all audio streamed to the
// server for DEBUG_TIMEOUT_MS. With MQTT_HOST set, checked triggers and heartbeats also go to Home Assistant over
// MQTT (ha_mqtt.cpp, docs/mqtt.md). Also joins Wi-Fi and accepts ArduinoOTA uploads (and is flashed automatically when firmware/ changes on main).
#include <Arduino.h>
#include <ArduinoOTA.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <Preferences.h>
#include <PubSubClient.h>
#include <driver/i2s.h>
#include <math.h>

#include <atomic>
#include <vector>

#include "detector.h"
#include "ha_mqtt.h"
#include "ota.h"
#include "portal.h"
#include "settings.h"

namespace {
constexpr int PIN_LED = 27;       // SK6812
constexpr int PIN_BUTTON = 39;    // active low, external pull-up
constexpr int PIN_MIC_CLK = 33;   // shared with speaker LRCK: mic and speaker can't run together
constexpr int PIN_MIC_DATA = 23;
constexpr int PIN_SPK_BCLK = 19;  // NS4168 amp; its LRCK is PIN_MIC_CLK
constexpr int PIN_SPK_DATA = 22;
constexpr i2s_port_t MIC_PORT = I2S_NUM_0;  // PDM RX only exists on I2S0
constexpr uint32_t SAMPLE_RATE = wd::FS;
constexpr int HOP = wd::HOP, NFFT = wd::NFFT;

constexpr int MIN_NOTES = 3;           // notes.Params.min_notes_to_forward
constexpr float PRE_S = 0.25f, POST_S = 0.25f, MAX_CLIP_S = 4.0f;
constexpr uint32_t HEARTBEAT_MS = 10000;
constexpr uint32_t DEBUG_TIMEOUT_MS = 10 * 60 * 1000;  // debug mode reverts to normal operation after this
constexpr int DEBUG_FRAME_SAMPLES = 1024;
// What is configured, set once by net_init() from settings::cfg.
bool HAVE_WIFI, HAVE_SERVER, HAVE_NET_TASK;

// ---- ring buffer: int16 at 16 kHz in 32 KB blocks (the heap's largest free block is ~110 KB) ----
constexpr size_t BLOCK_SAMPLES = 16384;
constexpr int MAX_BLOCKS = 5;            // 5.1 s
constexpr size_t MIN_FREE_AFTER = 70000;       // leave this much heap for Wi-Fi and TCP
constexpr size_t MIN_FREE_AFTER_TLS = 105000;  // plus the mbedTLS buffers and handshake
int16_t* ring_blocks[MAX_BLOCKS];
int n_blocks = 0;
uint32_t ring_len = 0;                    // samples
std::atomic<uint32_t> write_pos{0};       // total samples written; wraps after 74 h, differences stay correct

void ring_init(size_t min_free) {
  while (n_blocks < MAX_BLOCKS && ESP.getMaxAllocHeap() >= BLOCK_SAMPLES * 2 &&
         ESP.getFreeHeap() >= BLOCK_SAMPLES * 2 + min_free) {
    ring_blocks[n_blocks] = static_cast<int16_t*>(malloc(BLOCK_SAMPLES * 2));
    if (!ring_blocks[n_blocks]) break;
    n_blocks++;
  }
  ring_len = n_blocks * BLOCK_SAMPLES;
}

inline int16_t& ring_at(uint32_t pos) {
  const uint32_t i = pos % ring_len;
  return ring_blocks[i / BLOCK_SAMPLES][i % BLOCK_SAMPLES];
}

// Sample `pos` is intact if the writer (which writes HOP samples before advancing write_pos) hasn't reached
// pos + ring_len.
inline bool ring_intact(uint32_t pos) { return write_pos.load() + HOP - pos <= ring_len; }

// ---- jobs for the network task ----
struct Job {
  bool trigger;
  uint32_t start, end;  // sample positions (trigger)
  String json;          // trigger metadata, or the heartbeat body
  // trigger, for MQTT
  float level_db;  // members left out of a brace-init are zeroed
  int n_notes;
  String intervals;
  uint32_t detected_ms;
  cmd::LearnReply learn;  // set when the server took the clip as a learn-session take
};
QueueHandle_t jobs;

// Written by the network task, read by loop().
std::atomic<uint32_t> n_sent{0}, n_failed{0}, n_overrun{0}, n_dropped{0};
std::atomic<int> led_result{0};          // 1 detected, -1 rejected/error
std::atomic<uint32_t> led_result_ms{0};
std::atomic<int> beep_result{0};         // a Result, played (once) by loop()
std::atomic<bool> uploading{false};
std::atomic<int> learn_take_n{0}, learn_take{0};  // server verdict on a learn take: +1 usable, -1 bad; consumed by loop()

// Debug mode: ha::debug_active is the mode (owned by loop()); the generation tells the network task a new
// session began, `debug_start` is the first sample to stream.
std::atomic<uint32_t> debug_gen{0}, debug_start{0}, debug_deadline{0};
std::atomic<bool> debug_streaming{false};  // the network task has a live connection to the server

bool audio_ok = false;
bool mic_paused = false;  // loop() released the mic for an HTTP OTA
uint32_t last_read = 0;  // millis() at the last mic read

// ---- mic ----
bool mic_init() {
  const i2s_config_t cfg = {
      .mode = i2s_mode_t(I2S_MODE_MASTER | I2S_MODE_RX | I2S_MODE_PDM),
      .sample_rate = SAMPLE_RATE,
      .bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT,
      .channel_format = I2S_CHANNEL_FMT_ONLY_RIGHT,
      .communication_format = I2S_COMM_FORMAT_STAND_I2S,
      .intr_alloc_flags = 0,
      .dma_buf_count = 8,
      .dma_buf_len = HOP,
  };
  i2s_pin_config_t pins = {};
  pins.mck_io_num = I2S_PIN_NO_CHANGE;
  pins.bck_io_num = I2S_PIN_NO_CHANGE;
  pins.ws_io_num = PIN_MIC_CLK;
  pins.data_out_num = I2S_PIN_NO_CHANGE;
  pins.data_in_num = PIN_MIC_DATA;
  // Log rather than abort: a crash loop here would also take OTA down.
  esp_err_t e = i2s_driver_install(MIC_PORT, &cfg, 0, nullptr);
  if (e == ESP_OK) e = i2s_set_pin(MIC_PORT, &pins);
  if (e != ESP_OK) Serial.printf("mic init failed: %s\n", esp_err_to_name(e));
  return e == ESP_OK;
}

// ---- speaker ----
// Square-ish loudness is set here; the little speaker is easily overdriven, so stay well below full scale.
constexpr float BEEP_AMPLITUDE = 6000;
constexpr int BEEP_MS = 90, GAP_MS = 50;
constexpr int SPK_DMA_BUFS = 4, SPK_DMA_LEN = 256;  // frames

struct Tone {
  int hz;  // 0 = silence
  int ms;
};

// Plays the tones and returns once they are out of the speaker, or early when `stop` (if given) says so.
// The mic must be uninstalled.
void play_tones(const Tone* tones, int n, bool (*stop)() = nullptr) {
  const i2s_config_t cfg = {
      .mode = i2s_mode_t(I2S_MODE_MASTER | I2S_MODE_TX),
      .sample_rate = SAMPLE_RATE,
      .bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT,
      .channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT,
      .communication_format = I2S_COMM_FORMAT_STAND_I2S,
      .intr_alloc_flags = 0,
      .dma_buf_count = SPK_DMA_BUFS,
      .dma_buf_len = SPK_DMA_LEN,
      .use_apll = false,
      .tx_desc_auto_clear = true,
  };
  i2s_pin_config_t pins = {};
  pins.mck_io_num = I2S_PIN_NO_CHANGE;
  pins.bck_io_num = PIN_SPK_BCLK;
  pins.ws_io_num = PIN_MIC_CLK;
  pins.data_out_num = PIN_SPK_DATA;
  pins.data_in_num = I2S_PIN_NO_CHANGE;
  esp_err_t e = i2s_driver_install(MIC_PORT, &cfg, 0, nullptr);
  if (e != ESP_OK) {
    Serial.printf("speaker init failed: %s\n", esp_err_to_name(e));
    return;
  }
  e = i2s_set_pin(MIC_PORT, &pins);
  if (e == ESP_OK) {
    int16_t buf[2 * 128];
    int fill = 0;
    size_t written;
    auto put = [&](int16_t v) {
      buf[fill++] = v;
      buf[fill++] = v;
      if (fill == int(sizeof buf / sizeof *buf)) {
        i2s_write(MIC_PORT, buf, sizeof buf, &written, portMAX_DELAY);
        fill = 0;
      }
    };
    constexpr int RAMP = SAMPLE_RATE * 5 / 1000;
    for (int t = 0; t < n && !(stop && stop()); t++) {
      const int len = SAMPLE_RATE * tones[t].ms / 1000;
      for (int i = 0; i < len; i++) {
        if (!tones[t].hz) put(0);
        else {
          const float env = std::min(1.f, std::min(i, len - 1 - i) / float(RAMP));  // no clicks
          put(int16_t(BEEP_AMPLITUDE * env * sinf(2 * float(M_PI) * tones[t].hz * i / SAMPLE_RATE)));
        }
        if (stop && i % 512 == 0 && stop()) break;
      }
    }
    // i2s_write returns when data is queued: push the tones out of the DMA with a ring's worth of silence.
    for (int i = 0; i < SPK_DMA_BUFS * SPK_DMA_LEN + 128; i++) put(0);
  } else {
    Serial.printf("speaker pins failed: %s\n", esp_err_to_name(e));
  }
  i2s_driver_uninstall(MIC_PORT);
}

// Reinstalls the mic after the speaker had I2S0. Returns false if it doesn't come back.
bool resume_mic() {
  if (!mic_init()) return false;
  // Drop the PDM start-up transient and the room's tail of the last beep.
  int16_t junk[HOP];
  size_t got;
  for (int i = 0; i < 12; i++) i2s_read(MIC_PORT, junk, sizeof junk, &got, portMAX_DELAY);
  return true;
}

// Swaps I2S0 from the mic to the speaker for the tones, then back. Nothing is recorded (and the beeps can't
// trigger) meanwhile.
bool beep(const int* freqs, int n) {
  Tone tones[16];
  for (int i = 0; i < n; i++) tones[2 * i] = {freqs[i], BEEP_MS}, tones[2 * i + 1] = {0, GAP_MS};
  i2s_driver_uninstall(MIC_PORT);
  play_tones(tones, 2 * n);
  return resume_mic();
}

// The verdict on a trigger. With HA, a detection's verdict is HA's `feedback` (docs/mqtt.md).
enum Result : int { SERVER_ERROR = -2, FAILED = -1, NONE = 0, DETECTED = 1, NO_ACTION = 2 };

// Three rising: detected (and HA acted). Two flat: HA has nothing set up for it. Three low falling:
// SERVER_ERROR, the whistle-lab check itself failed (no Wi-Fi, connect error, timeout, non-200). FAILED (rejected
// by the server, or HA didn't answer) is silent: LED only.
bool beep_result_tones(int r) {
  static const int UP[] = {1200, 1600, 2100}, FLAT[] = {1400, 1400}, ERR[] = {600, 450, 300};
  if (r == FAILED) return true;
  return r == DETECTED ? beep(UP, 3) : r == SERVER_ERROR ? beep(ERR, 3) : beep(FLAT, 2);
}

// Debug aid: the Nokia tune (an octave up, for the little speaker) on every boot, so a reboot is audible, e.g. after
// the Wi-Fi watchdog fires. Set BOOT_JINGLE false (or delete this and its call in setup()) to silence it.
constexpr bool BOOT_JINGLE = true;
void boot_jingle() {
  static const Tone NOKIA[] = {{1319, 90}, {1175, 90}, {740, 180}, {831, 180}, {1109, 90}, {988, 90}, {587, 180},
                               {659, 180}, {988, 90},  {880, 90},  {554, 180}, {659, 180}, {880, 360}};
  play_tones(NOKIA, sizeof NOKIA / sizeof *NOKIA);  // mic isn't installed yet at this point in setup()
}

// ---- network ----
// Shared secret for the server's WHISTLE_DEVICE_TOKEN check; empty = none sent.
const String& device_token_header() {
  static const String h = *settings::cfg.device_token ? String("X-Whistle-Token: ") + settings::cfg.device_token + "\r\n" : String();
  return h;
}

char server_host[64];
uint16_t server_port = 80;
bool server_tls = false;
char host_hdr[80];  // Host header value: the port is left out when it is the scheme default

// DEBUG_SERVER is host:port, http://host[:port] or https://host[:port] (TLS, port 443 by default).
void parse_server() {
  const char* s = settings::cfg.server;
  if (!strncmp(s, "http://", 7)) s += 7;
  else if (!strncmp(s, "https://", 8)) {
    s += 8;
    server_tls = true;
    server_port = 443;
  }
  strlcpy(server_host, s, sizeof(server_host));
  if (char* c = strchr(server_host, ':')) {
    *c = 0;
    server_port = atoi(c + 1);
  }
  if (char* c = strchr(server_host, '/')) *c = 0;
  if (server_port == (server_tls ? 443 : 80)) strlcpy(host_hdr, server_host, sizeof host_hdr);
  else snprintf(host_hdr, sizeof host_hdr, "%s:%u", server_host, unsigned(server_port));
}

void wav_header(uint8_t* h, uint32_t n) {
  auto u32 = [&](int o, uint32_t v) { memcpy(h + o, &v, 4); };
  auto u16 = [&](int o, uint16_t v) { memcpy(h + o, &v, 2); };
  memcpy(h, "RIFF", 4); u32(4, 36 + 2 * n); memcpy(h + 8, "WAVEfmt ", 8);
  u32(16, 16); u16(20, 1); u16(22, 1); u32(24, SAMPLE_RATE); u32(28, 2 * SAMPLE_RATE); u16(32, 2); u16(34, 16);
  memcpy(h + 36, "data", 4); u32(40, 2 * n);
}

// Reads one HTTP response, up to Content-Length, sleeping between polls. Not Stream::readString: in this core
// it spins until the timeout without yielding, which starves core 0 and trips the task watchdog.
bool read_response(WiFiClient& c, String& head, String& body, uint32_t timeout_ms) {
  String r;
  int body_at = -1, body_len = -1;
  uint8_t buf[256];
  for (const uint32_t t0 = millis(); millis() - t0 < timeout_ms;) {
    const int n = c.available() ? c.read(buf, sizeof buf) : 0;
    if (n <= 0) {
      if (!c.connected()) break;
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    for (int i = 0; i < n; i++) r += char(buf[i]);
    if (body_at < 0) {
      const int end = r.indexOf("\r\n\r\n");
      if (end < 0) continue;
      body_at = end + 4;
      String h = r.substring(0, end);
      h.toLowerCase();
      const int cl = h.indexOf("content-length:");
      if (cl >= 0) body_len = h.substring(cl + 15).toInt();
    }
    if (body_len >= 0 && int(r.length()) - body_at >= body_len) break;
  }
  if (body_at < 0) return false;
  head = r.substring(0, r.indexOf('\r'));
  body = r.substring(body_at);
  return body_len < 0 || int(body.length()) >= body_len;
}

// Connects to the server over `plain` or `tls` and returns whichever was used, or nullptr.
WiFiClient* connect_server(WiFiClientSecure& tls, WiFiClient& plain, const char* what) {
  // No certificate check: the server is on the LAN and the clips are not secret. TLS here is only to get past
  // the reverse proxy, which redirects plain HTTP to HTTPS.
  tls.setInsecure();
  WiFiClient& c = server_tls ? static_cast<WiFiClient&>(tls) : plain;
  c.setTimeout(5);  // seconds, for socket sends
  const bool up = server_tls ? tls.connect(server_host, server_port, 8000) : plain.connect(server_host, server_port, 3000);
  if (!up) {
    Serial.printf("%s: connect to %s:%u failed\n", what, server_host, server_port);
    return nullptr;
  }
  return &c;
}

// Sends a request whose body is written by `send` (exactly `len` bytes; none for a GET) and returns the
// response body, or "" on failure.
template <typename F>
String http_request(const char* method, const char* path, const char* content_type, size_t len, F send) {
  const String& token_header = device_token_header();
  WiFiClientSecure tls;
  WiFiClient plain;
  WiFiClient* conn = connect_server(tls, plain, path);
  if (!conn) return "";
  WiFiClient& c = *conn;
  c.printf("%s %s HTTP/1.1\r\nHost: %s\r\n%sContent-Type: %s\r\nContent-Length: %u\r\nConnection: close\r\n\r\n",
           method, path, host_hdr, token_header.c_str(), content_type, unsigned(len));
  if (!send(c)) return "";
  String status, body;
  // 10 s: the server runs the full detector before replying.
  if (!read_response(c, status, body, 10000)) {
    Serial.printf("%s: no complete response\n", path);
    return "";
  }
  if (!status.startsWith("HTTP/1.1 200")) {
    Serial.printf("%s: %s %s\n", path, status.c_str(), body.substring(0, 200).c_str());
    return "";
  }
  return body;
}

template <typename F>
String http_post(const char* path, const char* content_type, size_t len, F send) {
  return http_request("POST", path, content_type, len, send);
}

// ---- pattern playback data ----
// The registered patterns as GET /api/device/patterns returns them (one line per pattern, `label hz:ms:onset_ms
// ...`), cached in NVS so the button works before the first fetch and with the server down. The network task
// refreshes it; loop() plays it.
constexpr uint32_t PATTERNS_REFRESH_MS = 10 * 60 * 1000;
constexpr size_t PATTERNS_MAX = 3900;  // NVS string limit is 4000
SemaphoreHandle_t patterns_mu;
String patterns_text;
std::atomic<bool> patterns_refresh{false};  // set by the button, so the next press is current

String patterns_get() {
  xSemaphoreTake(patterns_mu, portMAX_DELAY);
  String s = patterns_text;
  xSemaphoreGive(patterns_mu);
  return s;
}

void patterns_load() {
  patterns_mu = xSemaphoreCreateMutex();
  Preferences p;
  p.begin("pat", true);
  patterns_text = p.getString("txt", "");
  p.end();
  Serial.printf("patterns: %d bytes cached\n", int(patterns_text.length()));
}

void patterns_fetch() {
  const String body = http_request("GET", "/api/device/patterns", "text/plain", 0, [](WiFiClient&) { return true; });
  if (body.isEmpty() || body.length() > PATTERNS_MAX) return;  // keep the old cache, whatever went wrong
  if (body == patterns_get()) return;
  Preferences p;
  p.begin("pat", false);
  p.putString("txt", body);
  p.end();
  xSemaphoreTake(patterns_mu, portMAX_DELAY);
  patterns_text = body;
  xSemaphoreGive(patterns_mu);
  Serial.printf("patterns: updated, %d bytes\n", int(body.length()));
}

// Minimal readers for the server's flat JSON reply: "" / NAN when the key is missing or null.
String json_str(const String& s, const char* key) {
  const String k = String("\"") + key + "\":\"";
  const int a = s.indexOf(k);
  if (a < 0) return "";
  const int b = s.indexOf('"', a + k.length());
  return b < 0 ? "" : s.substring(a + k.length(), b);
}

float json_num(const String& s, const char* key) {
  const String k = String("\"") + key + "\":";
  const int a = s.indexOf(k);
  if (a < 0) return NAN;
  const char* p = s.c_str() + a + k.length();
  char* end;
  const float v = strtof(p, &end);
  return end == p ? NAN : v;
}

bool post_trigger(Job& j) {
  static const char* B = "----whistleclip";
  const uint32_t n = j.end - j.start;
  String head = String("--") + B + "\r\nContent-Disposition: form-data; name=\"audio\"; filename=\"clip.wav\"\r\n"
                "Content-Type: audio/wav\r\n\r\n";
  // The overrun flag is known only after the audio has been streamed, so the metadata part comes last and is
  // padded to a fixed size (Content-Length must be known up front).
  String mid = String("\r\n--") + B + "\r\nContent-Disposition: form-data; name=\"meta\"\r\n\r\n";
  String tail = String("\r\n--") + B + "--\r\n";
  constexpr int FLAG_LEN = 17;  // `,"overrun":false}`, "true" padded with a space
  j.json.remove(j.json.length() - 1);  // drop the closing brace; the flag closes it
  const size_t len = head.length() + 44 + 2 * n + mid.length() + j.json.length() + FLAG_LEN + tail.length();
  char ctype[64];
  snprintf(ctype, sizeof ctype, "multipart/form-data; boundary=%s", B);

  bool overrun = false;
  String reply = http_post("/api/device/trigger", ctype, len, [&](WiFiClient& c) {
    uint8_t buf[1024];
    c.print(head);
    wav_header(buf, n);
    c.write(buf, 44);
    for (uint32_t p = j.start; p < j.end;) {
      const uint32_t m = std::min<uint32_t>(sizeof(buf) / 2, j.end - p);
      int16_t* out = reinterpret_cast<int16_t*>(buf);
      if (!ring_intact(p)) overrun = true;
      for (uint32_t i = 0; i < m; i++) out[i] = ring_at(p + i);
      if (!ring_intact(p)) overrun = true;
      if (c.write(buf, 2 * m) != 2 * m) return false;
      p += m;
    }
    c.print(mid);
    c.print(j.json);
    char flag[FLAG_LEN + 1];
    snprintf(flag, sizeof flag, ",\"overrun\":%-5s}", overrun ? "true" : "false");
    c.write(reinterpret_cast<uint8_t*>(flag), FLAG_LEN);
    c.print(tail);
    return true;
  });
  if (overrun) n_overrun++;
  if (reply.isEmpty()) return false;
  const bool detected = reply.indexOf("\"detected\":true") >= 0;
  Serial.printf("server: %s\n", reply.c_str());
  j.learn = cmd::parse_learn_reply(reply.c_str());
  if (j.learn.present) {
    learn_take_n = j.learn.n;
    learn_take = j.learn.ok ? 1 : -1;
    return true;
  }
  const String label = json_str(reply, "label"), veto = json_str(reply, "veto");
  ha::publish_detection({detected ? label.c_str() : "rejected", json_num(reply, "rho"), j.level_db, j.n_notes,
                         j.intervals, j.detected_ms, veto.isEmpty() ? nullptr : veto.c_str()});
  led_result = detected ? 1 : -1;
  led_result_ms = millis();
  return true;
}

bool post_heartbeat(Job& j) {
  return !http_post("/api/device/heartbeat", "application/json", j.json.length(), [&](WiFiClient& c) {
            return c.print(j.json) == j.json.length();
          }).isEmpty();
}

// ---- debug stream ----
// Frames are `<IIIH` (seq, sample position, device millis, n) + n int16, each sent as one HTTP chunk
// (src/whistle_lab/stream.py). The ring buffer is the stall buffer: if the link stalls for longer than the ring
// holds, the cursor jumps ahead and the position field shows the gap.
bool debug_running(uint32_t gen) { return ha::debug_active.load() && debug_gen.load() == gen; }

// Heartbeats still feed the HA sensors; triggers can't occur in debug mode.
void drain_jobs() {
  Job* j;
  while (xQueueReceive(jobs, &j, 0) == pdTRUE) {
    if (!j->trigger) ha::publish_telemetry(j->json);
    delete j;
  }
}

void pump(uint32_t ms) {
  for (const uint32_t t0 = millis(); millis() - t0 < ms;) {
    ha::poll();
    vTaskDelay(pdMS_TO_TICKS(20));
  }
}

void stream_session(uint32_t gen, uint32_t& cursor, uint32_t& seq) {
  const String& token_header = device_token_header();
  WiFiClientSecure tls;
  WiFiClient plain;
  WiFiClient* conn = connect_server(tls, plain, "debug stream");
  if (!conn) return;
  WiFiClient& c = *conn;
  c.printf("POST /api/device/stream HTTP/1.1\r\nHost: %s\r\n%sX-Whistle-Host: %s\r\nX-Whistle-Fw: " GIT_REV
           "\r\nContent-Type: application/octet-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n",
           host_hdr, token_header.c_str(), settings::cfg.hostname);
  debug_streaming = true;
  Serial.printf("debug stream: connected, from sample %u\n", unsigned(cursor));

  constexpr int BODY = 8;  // fixed offset of the frame in `out`: keeps the int16 samples aligned
  alignas(4) static uint8_t out[BODY + 14 + 2 * DEBUG_FRAME_SAMPLES + 2];
  bool ok = true;
  while (ok && debug_running(gen)) {
    ha::poll();
    drain_jobs();
    const uint32_t avail = write_pos.load() - cursor;
    if (avail > ring_len - 2 * HOP) {  // the writer is about to lap us (or has)
      cursor = write_pos.load() - ring_len / 2;
      n_overrun++;
      continue;
    }
    if (avail < DEBUG_FRAME_SAMPLES / 2) {
      vTaskDelay(pdMS_TO_TICKS(20));
      continue;
    }
    const uint32_t m = std::min<uint32_t>(avail, DEBUG_FRAME_SAMPLES);
    const uint32_t len = 14 + 2 * m;
    char size_line[8];
    const int sl = snprintf(size_line, sizeof size_line, "%x\r\n", unsigned(len));
    uint8_t* const start = out + BODY - sl;
    memcpy(start, size_line, sl);
    uint8_t* const f = out + BODY;
    const uint32_t hdr[3] = {seq, cursor, millis()};
    const uint16_t n16 = m;
    memcpy(f, hdr, 12);
    memcpy(f + 12, &n16, 2);
    int16_t* pcm = reinterpret_cast<int16_t*>(f + 14);
    for (uint32_t i = 0; i < m; i++) pcm[i] = ring_at(cursor + i);
    if (!ring_intact(cursor)) {  // overwritten while copying: drop the frame, the position gap says so
      cursor = write_pos.load() - ring_len / 2;
      n_overrun++;
      continue;
    }
    memcpy(f + len, "\r\n", 2);
    const size_t total = f + len + 2 - start;
    ok = c.write(start, total) == total;
    cursor += m;
    seq++;
  }
  debug_streaming = false;
  if (ok) {
    c.print("0\r\n\r\n");
    String status, body;
    read_response(c, status, body, 3000);
    Serial.printf("debug stream: ended: %s %s\n", status.c_str(), body.c_str());
  } else {
    Serial.println("debug stream: write failed, reconnecting");
  }
  c.stop();
}

void stream_debug() {
  const uint32_t gen = debug_gen.load();
  uint32_t cursor = debug_start.load(), seq = 0;
  while (debug_running(gen)) {
    if (WiFi.status() == WL_CONNECTED) stream_session(gen, cursor, seq);
    if (debug_running(gen)) pump(1000);  // connect failed or the link dropped
  }
  debug_streaming = false;
  Serial.println("debug stream: stopped");
}

void net_task(void*) {
  Job* j;
  uint32_t patterns_at = 0;
  for (;;) {
    ha::poll();
    if (const wd_ota::Cmd* c = ha::ota_request(); c && !ha::debug_active.load()) {
      ota::run(*c);  // reboots on success
      ha::ota_taken();
      continue;
    }
    if (ha::debug_active.load()) {
      stream_debug();
      continue;
    }
    if (HAVE_SERVER && WiFi.status() == WL_CONNECTED &&
        (patterns_refresh.exchange(false) || !patterns_at || millis() - patterns_at > PATTERNS_REFRESH_MS)) {
      patterns_at = millis() | 1;
      patterns_fetch();
    }
    // Short wait so the MQTT client is pumped between jobs.
    if (xQueueReceive(jobs, &j, pdMS_TO_TICKS(50)) != pdTRUE) continue;
    if (!j->trigger) ha::publish_telemetry(j->json);
    else if (!HAVE_SERVER) {  // nothing to check it: forward the raw trigger
      ha::publish_detection({"trigger", NAN, j->level_db, j->n_notes, j->intervals, j->detected_ms, nullptr});
      delete j;
      continue;
    }
    bool ok = false;
    if (HAVE_SERVER && WiFi.status() == WL_CONNECTED) {
      if (j->trigger) uploading = true;
      const uint32_t t0 = millis();
      ok = j->trigger ? post_trigger(*j) : post_heartbeat(*j);
      Serial.printf("net: %s %s in %lu ms\n", j->trigger ? "trigger" : "heartbeat", ok ? "ok" : "FAILED",
                    millis() - t0);
      uploading = false;
    }
    if (j->trigger) {
      if (ok) n_sent++;
      else n_failed++;
      if (!ok) {
        led_result = -1;
        led_result_ms = millis();
      }
      // A published detection is beeped when HA's feedback arrives (or doesn't).
      if (!ok) beep_result = SERVER_ERROR;
      else if (!j->learn.present && !ha::awaiting_feedback()) beep_result = led_result.load();
    }
    delete j;
  }
}

void enqueue(Job* j) {
  if (!HAVE_NET_TASK || xQueueSend(jobs, &j, 0) != pdTRUE) {
    if (HAVE_NET_TASK) n_dropped++;
    delete j;
  }
}

void net_init() {
  const settings::Settings& c = settings::cfg;
  HAVE_WIFI = *c.wifi_ssid;
  HAVE_SERVER = HAVE_WIFI && *c.server;
  if (!HAVE_WIFI) {  // setup() sends us to the portal first, so this is only a backstop
    Serial.println("no Wi-Fi configured: OTA and uploads disabled");
    return;
  }
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(c.hostname);
  WiFi.setAutoReconnect(true);
  WiFi.begin(c.wifi_ssid, c.wifi_password);
  ha::setup();
  if (ota::boot_rolled_back()) {
    Serial.println("ota: the previous image failed its trial and was rolled back");
    ha::publish_ota("error", 0, GIT_REV, "rolled_back");
  }
  HAVE_NET_TASK = HAVE_SERVER || ha::enabled;

  ArduinoOTA.setHostname(c.hostname);  // also advertises <hostname>.local over mDNS
  ArduinoOTA.setPassword(c.ota_password);
  ArduinoOTA.onStart([] {
    ota::acquire(ota::ESPOTA);  // net_poll() does not call handle() while an HTTP pull runs, so this cannot clash
    i2s_driver_uninstall(MIC_PORT);
    neopixelWrite(PIN_LED, 16, 0, 16);
    Serial.println("OTA start");
  });
  ArduinoOTA.onError([](ota_error_t e) {
    Serial.printf("OTA error %u, rebooting\n", e);  // mic was torn down in onStart
    delay(100);
    ESP.restart();
  });

  if (HAVE_SERVER) parse_server();
  patterns_load();
  if (HAVE_NET_TASK) {
    jobs = xQueueCreate(4, sizeof(Job*));
    xTaskCreatePinnedToCore(net_task, "net", 8192, nullptr, 1, nullptr, 0);  // loop() runs on core 1
  }
}

// Starts OTA (and mDNS) the first time the link comes up. Wi-Fi auto-reconnects after that, but that has been seen
// to wedge for good (board stayed powered, never rejoined), so a link that stays down is retried at
// WIFI_RETRY_MS and finally rebooted at WIFI_REBOOT_MS. The clock runs from boot or from the last time the link was up.
constexpr uint32_t WIFI_RETRY_MS = 10000, WIFI_REBOOT_MS = 30000;

settings::BootState boot_state;  // loaded by setup(); `fails` counts boots that never joined Wi-Fi

void wifi_watchdog() {
  static uint32_t up_ms = 0;
  static bool retried = false, ever_up = false;
  if (WiFi.status() == WL_CONNECTED) {
    up_ms = millis();
    retried = false;
    if (!ever_up && boot_state.fails) {
      boot_state.fails = 0;
      settings::boot_store(boot_state);
    }
    ever_up = true;
    return;
  }
  const uint32_t down = millis() - up_ms;
  if (down > WIFI_REBOOT_MS) {
    Serial.println("wifi: down for 30 s, rebooting");
    // Never up since boot: after FAILS_TO_PORTAL such boots in a row the next boot opens setup mode.
    if (!ever_up) {
      boot_state.fails++;
      settings::boot_store(boot_state);
    }
    delay(100);
    ESP.restart();
  }
  if (down > WIFI_RETRY_MS && !retried) {
    retried = true;
    Serial.println("wifi: down for 10 s, restarting the connection");
    WiFi.disconnect();
    WiFi.begin(settings::cfg.wifi_ssid, settings::cfg.wifi_password);
  }
}

void net_poll() {
  static bool started = false;
  if (!HAVE_WIFI) return;
  wifi_watchdog();
  if (!started && WiFi.status() == WL_CONNECTED) {
    ArduinoOTA.begin();
    started = true;
    Serial.printf("wifi up: %s, OTA at %s.local, server %s\n", WiFi.localIP().toString().c_str(), settings::cfg.hostname,
                  HAVE_SERVER ? settings::cfg.server : "(none)");
  }
  if (started && ota::owner.load() != ota::HTTP) ArduinoOTA.handle();
}

// Marks the running image good once everything an OTA could have broken works: Wi-Fi, MQTT (if configured) and the mic.
void validate_image() {
  static bool done = false;
  if (done || !audio_ok || WiFi.status() != WL_CONNECTED || (ha::enabled && !ha::connected())) return;
  ota::mark_healthy();
  done = true;
}

// ---- detection ----
wd::Detector det;
float frame[NFFT];
int16_t hop_buf[HOP];
float dc = 0;
uint32_t det_start = 0;  // write_pos when the detector saw its first sample

// Heartbeat-window stats (loop() only).
struct Stats {
  uint32_t frames, short_reads, tonal, notes, events, triggers;
  uint32_t dsp_us_sum, dsp_us_max;
  uint32_t loop_gap_ms_max;  // longest time between mic reads; the DMA holds 128 ms
  double band_db_sum, ms_sum;  // band median dB, mean square of the signal
} st{};
uint32_t frames_total = 0, triggers_total = 0;
uint32_t last_dsp_us_avg = 0, last_dsp_us_max = 0;

uint32_t t_to_pos(double t) { return det_start + uint32_t(lround(t * SAMPLE_RATE)); }

void on_event(const wd::Event& e) {
  st.events++;
  const wd::Note& first = e.notes[0];
  const wd::Note& last = e.notes[e.n - 1];
  Serial.printf("event: %d notes, %.2f s\n", e.n_total, last.end() - first.start());
  if (e.n_total < MIN_NOTES) return;

  st.triggers++;
  triggers_total++;
  Job* j = new Job{true, 0, 0, String()};
  j->end = t_to_pos(last.end() + POST_S);
  j->start = t_to_pos(first.start() - PRE_S);
  const bool truncated = j->end - j->start > MAX_CLIP_S * SAMPLE_RATE;
  if (truncated) j->start = j->end - uint32_t(MAX_CLIP_S * SAMPLE_RATE);
  if (int32_t(j->start - det_start) < 0) j->start = det_start;

  String& s = j->json;
  s.reserve(1200);
  char b[160];
  snprintf(b, sizeof b, "{\"host\":\"%s\",\"node\":\"%s\",\"fw\":\"" GIT_REV "\",\"notes\":[", settings::cfg.hostname,
           ha::node_id());
  s += b;
  int32_t note_frames = 0;
  for (int i = 0; i < e.n; i++) {
    const wd::Note& n = e.notes[i];
    note_frames += n.n_frames;
    snprintf(b, sizeof b, "%s[%.3f,%.3f,%.1f,%.1f,%.2f]", i ? "," : "", n.start() - first.start(), n.dur(),
             n.freq, n.prominence, n.concentration);
    s += b;
  }
  s += "],\"note_fields\":[\"start_s\",\"dur_s\",\"hz\",\"prominence_db\",\"concentration\"],\"intervals_st\":[";
  for (int i = 1; i < e.n; i++) {
    snprintf(b, sizeof b, "%s%.2f", i > 1 ? "," : "", 12 * log2f(e.notes[i].freq / e.notes[i - 1].freq));
    s += b;
  }
  const float span = last.end() - first.start();
  snprintf(b, sizeof b, "],\"n_notes\":%d,\"event_s\":%.3f,\"note_frame_fraction\":%.2f,", e.n_total, span,
           note_frames * float(HOP) / SAMPLE_RATE / span);
  s += b;
  snprintf(b, sizeof b, "\"clip_s\":%.3f,\"clip_pre_s\":%.2f,\"truncated\":%s,\"latency_s\":%.3f,",
           float(j->end - j->start) / SAMPLE_RATE, PRE_S, truncated ? "true" : "false",
           float(write_pos.load() - j->end) / SAMPLE_RATE);
  s += b;
  snprintf(b, sizeof b, "\"dsp_us_avg\":%u,\"dsp_us_max\":%u,\"heap\":%u,\"heap_min\":%u,\"rssi\":%d,",
           unsigned(last_dsp_us_avg), unsigned(last_dsp_us_max), ESP.getFreeHeap(), ESP.getMinFreeHeap(),
           int(WiFi.RSSI()));
  s += b;
  snprintf(b, sizeof b, "\"uptime_s\":%lu,\"trigger_n\":%u}", millis() / 1000, unsigned(triggers_total));
  s += b;
  j->n_notes = e.n_total;
  j->detected_ms = millis();
  j->intervals = "[";
  for (int i = 0; i < e.n; i++) {
    j->level_db = std::max(j->level_db, e.notes[i].prominence);
    if (i) {
      snprintf(b, sizeof b, "%s%.2f", i > 1 ? "," : "", 12 * log2f(e.notes[i].freq / e.notes[i - 1].freq));
      j->intervals += b;
    }
  }
  j->intervals += "]";
  Serial.printf("trigger #%u: %s\n", unsigned(triggers_total), s.c_str());
  enqueue(j);
}

void heartbeat() {
  static uint32_t last = 0;
  const uint32_t now = millis();
  if (now - last < HEARTBEAT_MS) return;
  last = now;
  const uint32_t f = std::max<uint32_t>(st.frames, 1);
  last_dsp_us_avg = st.dsp_us_sum / f;
  last_dsp_us_max = st.dsp_us_max;
  Job* j = new Job{false, 0, 0, String()};
  char b[704];
  snprintf(b, sizeof b,
           "{\"host\":\"%s\",\"fw\":\"" GIT_REV "\",\"uptime_s\":%u,\"frames\":%u,\"short_reads\":%u,"
           "\"tonal_frac\":%.3f,\"notes\":%u,\"events\":%u,\"triggers\":%u,\"sent\":%u,\"failed\":%u,"
           "\"overrun\":%u,\"dropped\":%u,\"level_dbfs\":%.1f,\"band_median_db\":%.1f,\"dsp_us_avg\":%u,"
           "\"dsp_us_max\":%u,\"loop_gap_ms_max\":%u,\"heap\":%u,\"heap_min\":%u,\"rssi\":%d,\"ring_s\":%.2f}",
           settings::cfg.hostname, now / 1000, unsigned(st.frames), unsigned(st.short_reads), st.tonal / float(f), unsigned(st.notes),
           unsigned(st.events), unsigned(st.triggers), unsigned(n_sent.load()), unsigned(n_failed.load()),
           unsigned(n_overrun.load()), unsigned(n_dropped.load()), 10 * log10(st.ms_sum / f + 1e-12),
           st.band_db_sum / f, unsigned(last_dsp_us_avg), unsigned(last_dsp_us_max),
           unsigned(st.loop_gap_ms_max), ESP.getFreeHeap(), ESP.getMinFreeHeap(), int(WiFi.RSSI()),
           float(ring_len) / SAMPLE_RATE);
  j->json = b;
  Serial.printf("heartbeat %s\n", b);
  enqueue(j);
  st = Stats{};
}

uint32_t identify_until_ms = 0;

// HA's Identify button: three equal beeps, distinct from the verdict tones, and the LED white for 5 s.
void identify() {
  static const int ID[] = {1800, 1800, 1800};
  identify_until_ms = millis() + 5000;
  neopixelWrite(PIN_LED, 40, 40, 40);
  audio_ok = beep(ID, 3);
  last_read = millis();
  Serial.printf("identify: beeped%s\n", audio_ok ? "" : ", mic did not restart");
}

// Debug mode on/off, from HA's switch or the timeout. Runs in loop(), which owns the detector.
void debug_update() {
  const int req = ha::debug_request.exchange(0);
  const bool on = ha::debug_active.load();
  if (req > 0 && !HAVE_SERVER) Serial.println("debug mode: no debug_server configured, ignored");
  else if (req > 0) {
    debug_deadline = millis() + DEBUG_TIMEOUT_MS;
    if (!on) {
      debug_start = write_pos.load();
      debug_gen++;
      ha::debug_active = true;
      Serial.printf("debug mode ON for %u s\n", unsigned(DEBUG_TIMEOUT_MS / 1000));
    }
  } else if (on && (req < 0 || int32_t(millis() - debug_deadline.load()) >= 0)) {
    ha::debug_active = false;
    det.~Detector();  // placement-new: no large temporary on this stack
    new (&det) wd::Detector();
    memset(frame, 0, sizeof frame);
    det_start = write_pos.load();
    Serial.printf("debug mode OFF (%s)\n", req < 0 ? "switched off" : "timeout");
  }

}

// ---- button: play back the registered patterns ----
constexpr int PATTERN_NOTE_MIN_MS = 40, PATTERN_NOTE_MAX_MS = 1500, PATTERN_GAP_MS = 700;
uint32_t no_patterns_until_ms = 0;

bool button_down() { return digitalRead(PIN_BUTTON) == LOW; }

// One true per press, after 25 ms of debounce. Holding does not repeat.
bool button_pressed() {
  static bool latched = false;
  static uint32_t down_since = 0;
  if (!button_down()) {
    latched = false;
    down_since = 0;
    return false;
  }
  if (!down_since) down_since = millis();
  if (latched || millis() - down_since < 25) return false;
  return latched = true;
}

// Ends the playback on a new press: the press that started it must be released first.
bool stop_armed = false;
bool stop_requested() {
  if (!button_down()) stop_armed = true;
  return stop_armed && button_down();
}

// Appends one pattern line as tones: a cue, then each note at its onset.
void add_pattern_tones(const char* line, std::vector<Tone>& out) {
  out.push_back({700, 80});
  out.push_back({0, 350});
  int pos_ms = 0;  // time since the first note's onset
  const char* p = strchr(line, ' ');
  while (p && *p) {
    char* end;
    const int hz = strtol(p + 1, &end, 10);
    if (*end != ':') break;
    const int ms = strtol(end + 1, &end, 10);
    if (*end != ':') break;
    const int onset = strtol(end + 1, &end, 10);
    p = end;
    if (hz < 300 || hz > 5000 || onset < pos_ms) continue;
    const int dur = constrain(ms, PATTERN_NOTE_MIN_MS, PATTERN_NOTE_MAX_MS);
    if (onset > pos_ms) out.push_back({0, onset - pos_ms});
    out.push_back({hz, dur});
    pos_ms = onset + dur;
  }
  out.push_back({0, PATTERN_GAP_MS});
}

// The button: every cached pattern in turn, each after a cue and at its own pitch and timing, so people can
// practise them. Another press stops it. The mic is off meanwhile (it shares I2S0 with the speaker).
void play_patterns() {
  patterns_refresh = true;
  const String text = patterns_get();
  std::vector<Tone> tones;
  for (int a = 0; a < int(text.length());) {
    int b = text.indexOf('\n', a);
    if (b < 0) b = text.length();
    if (b > a) add_pattern_tones(text.substring(a, b).c_str(), tones);
    a = b + 1;
  }
  if (tones.empty()) {
    Serial.println("patterns: none cached");
    no_patterns_until_ms = millis() + 1500;  // amber LED, no sound
    return;
  }
  Serial.printf("patterns: playing %u tones\n", unsigned(tones.size()));
  neopixelWrite(PIN_LED, 40, 40, 40);
  i2s_driver_uninstall(MIC_PORT);
  stop_armed = false;  // the press that started this doesn't stop it
  play_tones(tones.data(), tones.size(), stop_requested);
  audio_ok = resume_mic();
  last_read = millis();
  Serial.printf("patterns: done%s\n", audio_ok ? "" : ", mic did not restart");
}

// ---- learn mode ----
// Started by HA's `learn_start` while a server learn session waits for this node (docs/addon.md "Learn sessions"). The
// server answers each uploaded clip with whether it was a usable take; the clips are takes, not detections.
struct Learn {
  bool active;
  int takes, n;
  uint32_t deadline_ms;
} learn = {};

void learn_beep(const int* freqs, int n) {
  audio_ok = beep(freqs, n);
  last_read = millis();
}

void learn_end(const char* why, const int* cue = nullptr, int cue_n = 0) {
  learn.active = false;
  ha::learn_n = -1;
  Serial.printf("learn: %s after %d of %d takes\n", why, learn.n, learn.takes);
  if (cue) learn_beep(cue, cue_n);
}

void learn_update() {
  static const int PROMPT[] = {1000, 1400}, DONE[] = {1200, 1600, 2100}, TIMEOUT[] = {500, 400}, BAD[] = {400};
  const int req = ha::learn_request.exchange(0);
  if (req > 0 && (!HAVE_SERVER || ha::debug_active.load())) Serial.println("learn: needs a server and no debug mode, ignored");
  else if (req > 0) {
    learn = {true, ha::learn_takes.load(), 0, millis() + uint32_t(ha::learn_timeout_s.load()) * 1000};
    ha::learn_n = 0;
    Serial.printf("learn: start, %d takes within %d s\n", learn.takes, ha::learn_timeout_s.load());
    learn_beep(PROMPT, 2);
  } else if (req < 0 && learn.active) learn_end("stopped");
  if (!learn.active) return;

  if (const int take = learn_take.exchange(0)) {
    learn.n = learn_take_n.load();
    ha::learn_n = learn.n;
    led_result = take;
    led_result_ms = millis();
    neopixelWrite(PIN_LED, take < 0 ? 64 : 0, take > 0 ? 64 : 0, 0);
    if (learn.n >= learn.takes) return learn_end("complete", DONE, 3);
    if (take < 0) learn_beep(BAD, 1);
    else {
      int ticks[8];
      std::fill_n(ticks, 8, 1500);
      learn_beep(ticks, std::min(learn.n, 8));
    }
    led_result_ms = millis();
  } else if (int32_t(millis() - learn.deadline_ms) > 0) learn_end("timed out", TIMEOUT, 2);
}

void led_update(float level_dbfs) {
  const uint32_t now = millis();
  const int res = led_result.load();
  if (button_down() || now < identify_until_ms) neopixelWrite(PIN_LED, 40, 40, 40);
  else if (ha::debug_active.load()) {  // cyan while streaming, blinking while there is no connection
    const bool lit = debug_streaming || now / 500 % 2;
    neopixelWrite(PIN_LED, 0, lit ? 48 : 0, lit ? 48 : 0);
  }
  else if (now < no_patterns_until_ms) neopixelWrite(PIN_LED, 40, 30, 0);
  else if (res && now - led_result_ms.load() < 1500) neopixelWrite(PIN_LED, res < 0 ? 64 : 0, res > 0 ? 64 : 0, 0);
  else if (uploading) neopixelWrite(PIN_LED, 40, 30, 0);
  else if (learn.active) neopixelWrite(PIN_LED, 0, 0, 8 + 56 * abs(int(now % 1200) - 600) / 600);
  else {
    // -70 dBFS -> off, -20 dBFS -> full blue.
    const float frac = constrain((level_dbfs + 70.f) / 50.f, 0.f, 1.f);
    neopixelWrite(PIN_LED, 0, 0, uint8_t(frac * 48));
  }
}

// ---- setup mode ----
constexpr uint32_t HOLD_FOR_SETUP_MS = 2000, VERIFY_WIFI_MS = 20000;
volatile uint8_t last_disconnect_reason = 0;

// True if the button was held from power-up for HOLD_FOR_SETUP_MS (the way into setup with working Wi-Fi).
bool held_at_boot() {
  if (!button_down()) return false;
  for (const uint32_t t0 = millis(); millis() - t0 < HOLD_FOR_SETUP_MS; delay(10)) {
    if (!button_down()) return false;
    neopixelWrite(PIN_LED, 40, 40, 40);
  }
  return true;
}

void setup_cue() {
  static const Tone T[] = {{700, 120}, {0, 60}, {700, 120}, {0, 60}, {1000, 250}};
  play_tones(T, sizeof T / sizeof *T);
}

// After the portal saved new settings: checks each, and returns the settings::Field bits of those that failed.
// Wi-Fi is already being joined by net_init(). A failed Wi-Fi skips the others, which need it.
uint8_t verify_settings() {
  using namespace settings;
  const Settings& c = cfg;
  uint8_t failed = 0;
  for (const uint32_t t0 = millis(); WiFi.status() != WL_CONNECTED && millis() - t0 < VERIFY_WIFI_MS; delay(50))
    neopixelWrite(PIN_LED, millis() / 250 % 2 ? 40 : 0, millis() / 250 % 2 ? 30 : 0, 0);
  if (WiFi.status() != WL_CONNECTED) {
    switch (last_disconnect_reason) {
      case WIFI_REASON_NO_AP_FOUND: failed = F_SSID; break;
      case WIFI_REASON_AUTH_FAIL:
      case WIFI_REASON_AUTH_EXPIRE:
      case WIFI_REASON_HANDSHAKE_TIMEOUT:
      case WIFI_REASON_MIC_FAILURE: failed = F_WPASS; break;
      default: failed = F_SSID | F_WPASS;
    }
    Serial.printf("verify: wifi FAILED (disconnect reason %u)\n", unsigned(last_disconnect_reason));
    return failed;
  }
  Serial.println("verify: wifi ok");
  if (*c.mqtt_host) {
    WiFiClient wc;
    PubSubClient m(wc);
    m.setServer(c.mqtt_host, c.mqtt_port);
    m.setSocketTimeout(5);
    char id[28];
    snprintf(id, sizeof id, "whistle_verify_%04x", unsigned(esp_random() & 0xffff));
    const bool auth = *c.mqtt_user;
    if (m.connect(id, auth ? c.mqtt_user : nullptr, auth ? c.mqtt_password : nullptr)) {
      m.disconnect();
      Serial.println("verify: mqtt ok");
    } else {
      const int st = m.state();
      failed |= (st == MQTT_CONNECT_BAD_CREDENTIALS || st == MQTT_CONNECT_UNAUTHORIZED) ? F_MUSER | F_MPASS : F_MHOST | F_MPORT;
      Serial.printf("verify: mqtt FAILED (state %d)\n", st);
    }
  }
  if (HAVE_SERVER) {
    WiFiClient t;
    if (t.connect(server_host, server_port, 4000)) Serial.println("verify: server ok");
    else {
      failed |= F_SERVER;
      Serial.printf("verify: server FAILED (%s:%u)\n", server_host, unsigned(server_port));
    }
  }
  return failed;
}

}  // namespace

void setup() {
  Serial.begin(115200);
  pinMode(PIN_BUTTON, INPUT);
  neopixelWrite(PIN_LED, 0, 0, 16);
  Serial.printf("whistle-fw %s: boot, heap %u free, %u max block\n", GIT_REV, ESP.getFreeHeap(),
                ESP.getMaxAllocHeap());
  settings::load();
  boot_state = settings::boot_load();
  const bool manual = held_at_boot();  // hold the button while powering up
  if (BOOT_JINGLE) boot_jingle();      // regardless of Wi-Fi state; the mic isn't up yet

  // Setup mode (portal.h): by button, after failed verification of just-saved settings, with nothing configured,
  // or when the saved Wi-Fi has not come up on several boots in a row.
  const settings::Settings& c = settings::cfg;
  if (manual) portal::run(portal::MANUAL, 0, setup_cue);
  if (boot_state.mode == settings::SETUP) portal::run(portal::VERIFY_FAILED, boot_state.failed, setup_cue);
  if (!*c.wifi_ssid) portal::run(portal::NO_WIFI, 0, setup_cue);
  if (boot_state.fails >= settings::FAILS_TO_PORTAL) portal::run(portal::UNREACHABLE, 0, setup_cue);

  WiFi.onEvent([](arduino_event_id_t, arduino_event_info_t info) { last_disconnect_reason = info.wifi_sta_disconnected.reason; },
               ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
  // Wi-Fi and OTA first, so they get their memory and stay up whatever happens to the audio path.
  net_init();
  if (boot_state.mode == settings::VERIFY) {
    boot_state.failed = verify_settings();
    boot_state.fails = 0;
    boot_state.mode = boot_state.failed ? settings::SETUP : settings::RUN;
    settings::boot_store(boot_state);
    if (boot_state.failed) {
      Serial.println("verify: failed, rebooting into setup mode");
      delay(100);
      ESP.restart();
    }
    Serial.println("verify: settings ok");
  }
  ring_init(server_tls ? MIN_FREE_AFTER_TLS : MIN_FREE_AFTER);
  audio_ok = ring_len && mic_init();
  Serial.printf("whistle-fw %s: %s, ring %.2f s (%d blocks), heap %u free, %u max block\n", GIT_REV,
                audio_ok ? "mic up" : "AUDIO DISABLED", float(ring_len) / SAMPLE_RATE, n_blocks,
                ESP.getFreeHeap(), ESP.getMaxAllocHeap());
  det_start = write_pos.load();
  last_read = millis();
}

void loop() {
  net_poll();
  validate_image();
  if (ota::owner.load() == ota::HTTP) {  // the network task owns the flash: no mic, no detector
    if (audio_ok && !mic_paused) {
      i2s_driver_uninstall(MIC_PORT);
      mic_paused = true;
    }
    neopixelWrite(PIN_LED, 16, 0, 16);
    delay(20);
    return;
  }
  if (mic_paused) {  // the pull failed
    mic_paused = false;
    audio_ok = resume_mic();
    last_read = millis();
  }
  debug_update();
  const bool debug = ha::debug_active.load();
  if (ha::identify_requested.exchange(false) && !debug) identify();
  if (audio_ok && !debug && button_pressed()) play_patterns();
  if (!audio_ok) {  // keep OTA alive and show the fault
    neopixelWrite(PIN_LED, millis() / 500 % 2 ? 64 : 0, 0, 0);
    delay(10);
    return;
  }
  learn_update();
  if (!audio_ok) return;
  switch (learn.active ? ha::NONE : ha::feedback.exchange(ha::NONE)) {
    case ha::OK: beep_result = DETECTED; break;
    case ha::NO_ACTION: beep_result = NO_ACTION; break;
    case ha::DUP: Serial.println("feedback: dup (another room heard it louder)"); break;  // stay quiet
    case ha::TIMEOUT: beep_result = FAILED; break;
  }
  if (const int r = beep_result.exchange(NONE)) {
    led_result_ms = millis();
    neopixelWrite(PIN_LED, r == DETECTED ? 0 : 64, r == DETECTED ? 64 : r == NO_ACTION ? 32 : 0, 0);
    audio_ok = beep_result_tones(r);
    Serial.printf("beep: %s%s\n", r == DETECTED ? "success" : r == NO_ACTION ? "no action" : r == SERVER_ERROR ? "server error" : "failure",
                  audio_ok ? "" : ", mic did not restart");
    led_result_ms = millis();  // hold the colour for its full time after the beeps
    last_read = millis();
    if (!audio_ok) return;
  }
  size_t got = 0;
  i2s_read(MIC_PORT, hop_buf, sizeof(hop_buf), &got, portMAX_DELAY);
  const uint32_t gap = millis() - last_read;
  last_read += gap;
  st.loop_gap_ms_max = std::max(st.loop_gap_ms_max, gap);
  if (gap > 100) Serial.printf("loop stalled %u ms\n", unsigned(gap));
  if (got != sizeof(hop_buf)) {
    st.short_reads++;
    return;
  }

  // DC blocker (the PDM path has an offset), then into the ring and the detector's sliding frame.
  const uint32_t pos = write_pos.load();
  double ms = 0;
  memmove(frame, frame + HOP, (NFFT - HOP) * sizeof(float));
  for (int i = 0; i < HOP; i++) {
    dc += 0.004f * (hop_buf[i] - dc);  // ~10 Hz corner
    const int16_t y = int16_t(constrain(lroundf(hop_buf[i] - dc), -32768L, 32767L));
    ring_at(pos + i) = y;
    frame[NFFT - HOP + i] = y / 32768.f;
    ms += double(y) * y;
  }
  write_pos.store(pos + HOP);
  const float ms_frame = ms / HOP / (32768.0 * 32768.0);
  const float level_dbfs = 10 * log10f(ms_frame + 1e-12f);

  // The first frame needs NFFT samples, so frame i covers samples [i*HOP, i*HOP + NFFT) after det_start.
  if (!ha::debug_active.load() && pos + HOP - det_start >= uint32_t(NFFT)) {
    const uint32_t t0 = micros();
    const wd::Event* e = det.push(frame);
    const uint32_t dt = micros() - t0;
    frames_total++;
    st.frames++;
    st.dsp_us_sum += dt;
    st.dsp_us_max = std::max(st.dsp_us_max, dt);
    st.ms_sum += ms_frame;
    st.band_db_sum += det.features().band_median_db;
    if (det.features().tonal) st.tonal++;
    if (det.note_emitted()) {
      const wd::Note& n = det.emitted_note();
      st.notes++;
      Serial.printf("note: %.0f Hz, %.2f s, prom %.1f dB, conc %.2f\n", n.freq, n.dur(), n.prominence,
                    n.concentration);
    }
    if (e) on_event(*e);
  }

  heartbeat();
  led_update(level_dbfs);
}
