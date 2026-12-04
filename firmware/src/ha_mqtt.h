// MQTT link to Home Assistant (option A: discovery only). Protocol: docs/mqtt.md.
// Everything except the setters runs on the network task; PubSubClient is not thread-safe.
#pragma once
#include <Arduino.h>

#include <atomic>

#include "cmd.h"
#include "ota_cmd.h"

namespace ha {

extern bool enabled;  // Wi-Fi and a broker host are configured; set by setup()

struct Detection {
  const char* event_type;  // server label, "rejected", or "trigger" when there is no server
  float score;             // server rho; NAN if none
  float level_db;          // loudest note's prominence over the band median, dB
  int n_notes;
  String intervals;        // JSON array text, semitones
  uint32_t detected_ms;    // millis() at the end of the event
  const char* veto;        // server veto name, or nullptr
};

void setup();                    // after WiFi.mode(); reads the MAC
void poll();                     // network task: (re)connect, pump the client
bool connected();
void publish_detection(const Detection& d);
bool awaiting_feedback();        // a published detection has had no `feedback` yet
void publish_telemetry(const String& json);
const char* node_id();           // the <node> in whistle/<node>/..., valid after setup()

// HA's verdict on our last detection (docs/mqtt.md, `feedback`). TIMEOUT: none within FEEDBACK_MS.
enum Feedback : int { NONE, OK, NO_ACTION, DUP, TIMEOUT };
constexpr uint32_t FEEDBACK_MS = 2500;

// Set by the network task, consumed by loop() (which owns I2S0).
extern std::atomic<bool> identify_requested;
extern std::atomic<int> feedback;

// Debug stream switch (docs/debug-stream.md). debug_request: +1 on, -1 off, set by the network task and consumed
// by loop(), which owns the mode. debug_active is loop()'s answer; poll() publishes changes to the switch's state.
extern std::atomic<int> debug_request;
extern std::atomic<bool> debug_active;

// Learn mode (docs/mqtt.md `learn_start`). learn_request: +1 start with learn_takes / learn_timeout_s, -1 stop; set by
// the network task, consumed by loop(), which owns the mode. learn_n is loop()'s answer: -1 when not learning, else
// the usable takes so far; poll() publishes changes to the `learn` topic.
extern std::atomic<int> learn_request, learn_takes, learn_timeout_s, learn_n;

// HTTP-pull OTA (docs/mqtt.md, `ota`). The network task runs the pending request (ota.h), then calls ota_taken().
const wd_ota::Cmd* ota_request();
void ota_taken();
void publish_ota(const char* state, int pct, const char* rev, const char* error = nullptr);  // retained
void flush();  // before a deliberate reboot: say "offline" and let the broker see it

}  // namespace ha
