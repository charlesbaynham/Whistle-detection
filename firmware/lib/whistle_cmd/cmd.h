// Parsers for the node's flat JSON messages (docs/mqtt.md, docs/addon.md "Learn sessions"). No Arduino
// dependencies, so tests/test_firmware_cmd.py builds firmware/tools/cmd_test.cpp against it natively.
#pragma once
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>

namespace cmd {

enum Kind { UNKNOWN, IDENTIFY, REBOOT, DEBUG_ON, DEBUG_OFF, LEARN_START, LEARN_STOP, OTA };

struct Cmd {
  Kind kind = UNKNOWN;
  char session[32] = "";
  int takes = 3;
  int timeout_s = 90;
};

namespace detail {
// Pointer to the value after `"key":`, or nullptr.
inline const char* value(const char* s, const char* key) {
  char k[24];
  snprintf(k, sizeof k, "\"%s\"", key);
  const char* p = strstr(s, k);
  if (!p) return nullptr;
  p += strlen(k);
  while (*p == ' ') p++;
  if (*p++ != ':') return nullptr;
  while (*p == ' ') p++;
  return p;
}

inline bool str(const char* s, const char* key, char* out, size_t n) {
  const char* p = value(s, key);
  if (!p || *p++ != '"') return false;
  const char* e = strchr(p, '"');
  if (!e) return false;
  snprintf(out, n, "%.*s", int(e - p), p);
  return true;
}

inline int integer(const char* s, const char* key, int fallback) {
  const char* p = value(s, key);
  char* end;
  const long v = p ? strtol(p, &end, 10) : 0;
  return p && end != p ? int(v) : fallback;
}
}  // namespace detail

// `{"cmd":"learn_start","session":"abc","takes":3,"timeout_s":90}`; a bare `identify` / `reboot` also works.
inline Cmd parse(const char* msg) {
  static const struct { const char* name; Kind kind; } NAMES[] = {
      {"identify", IDENTIFY},   {"reboot", REBOOT},           {"debug_on", DEBUG_ON},
      {"debug_off", DEBUG_OFF}, {"learn_start", LEARN_START}, {"learn_stop", LEARN_STOP},
      {"ota", OTA}};
  Cmd c;
  char name[16];
  if (!detail::str(msg, "cmd", name, sizeof name)) snprintf(name, sizeof name, "%s", msg);
  for (const auto& n : NAMES)
    if (!strcmp(name, n.name)) c.kind = n.kind;
  if (c.kind == LEARN_START) {
    detail::str(msg, "session", c.session, sizeof c.session);
    c.takes = std::max(1, std::min(10, detail::integer(msg, "takes", c.takes)));
    c.timeout_s = std::max(10, std::min(600, detail::integer(msg, "timeout_s", c.timeout_s)));
  }
  return c;
}

// The `learn` object of a trigger reply: `{"detected":false,"learn":{"session":"abc","n":1,"ok":true}}`.
struct LearnReply {
  bool present = false;
  int n = 0;
  bool ok = false;
};

inline LearnReply parse_learn_reply(const char* reply) {
  LearnReply r;
  const char* obj = detail::value(reply, "learn");
  if (!obj || *obj != '{') return r;
  r.present = true;
  r.n = detail::integer(obj, "n", 0);
  const char* ok = detail::value(obj, "ok");
  r.ok = ok && !strncmp(ok, "true", 4);
  return r;
}

}  // namespace cmd
