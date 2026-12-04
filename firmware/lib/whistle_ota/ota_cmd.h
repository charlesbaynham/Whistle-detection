// Parser for the `ota` MQTT command (docs/mqtt.md). No Arduino dependencies, so it is tested on the host.
#pragma once
#include <cctype>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#include "cmd.h"

namespace wd_ota {

constexpr size_t URL_MAX = 192, REV_MAX = 32;
constexpr uint32_t SIZE_MAX_BYTES = 0x1F0000;  // beyond any app slot; Update.begin() enforces the real one

struct Cmd {
  char url[URL_MAX + 1];
  uint8_t sha256[32];
  uint32_t size;
  char rev[REV_MAX + 1];
};

// Copies the string value of `key` into out[n]; false if absent, not a string, escaped or too long.
inline bool get_string(const char* json, const char* key, char* out, size_t n) {
  const char* v = cmd::detail::value(json, key);
  if (!v || *v++ != '"') return false;
  const char* end = strchr(v, '"');
  if (!end || size_t(end - v) >= n || memchr(v, '\\', end - v)) return false;
  memcpy(out, v, end - v);
  out[end - v] = 0;
  return true;
}

// Exactly 2*n hex digits, any case.
inline bool hex_decode(const char* s, uint8_t* out, size_t n) {
  if (strlen(s) != 2 * n) return false;
  for (size_t i = 0; i < n; i++) {
    int byte = 0;
    for (int k = 0; k < 2; k++) {
      const char c = s[2 * i + k];
      const int d = c >= '0' && c <= '9' ? c - '0' : c >= 'a' && c <= 'f' ? c - 'a' + 10 : c >= 'A' && c <= 'F' ? c - 'A' + 10 : -1;
      if (d < 0) return false;
      byte = byte * 16 + d;
    }
    out[i] = uint8_t(byte);
  }
  return true;
}

// The revision ends up in a JSON string and in log lines, so it is restricted rather than escaped.
inline bool rev_ok(const char* s) {
  if (!*s) return false;
  for (; *s; s++)
    if (!(isalnum(uint8_t(*s)) || strchr("._+-", *s))) return false;
  return true;
}

// Returns nullptr on success, else a short error code for the `ota` topic.
inline const char* parse(const char* json, Cmd& out) {
  char sha[65], size_text[12];
  if (!get_string(json, "url", out.url, sizeof out.url) || strncmp(out.url, "http://", 7) || !out.url[7]) return "bad_url";
  if (!get_string(json, "sha256", sha, sizeof sha) || !hex_decode(sha, out.sha256, 32)) return "bad_sha256";
  const char* v = cmd::detail::value(json, "size");
  size_t digits = 0;
  while (v && v[digits] >= '0' && v[digits] <= '9' && digits < sizeof size_text - 1) digits++;
  if (!v || !digits || (v[digits] != ',' && v[digits] != '}' && v[digits] != ' ')) return "bad_size";
  memcpy(size_text, v, digits);
  size_text[digits] = 0;
  const unsigned long size = strtoul(size_text, nullptr, 10);
  if (!size || size > SIZE_MAX_BYTES) return "bad_size";
  out.size = uint32_t(size);
  if (!get_string(json, "rev", out.rev, sizeof out.rev) || !rev_ok(out.rev)) return "bad_rev";
  return nullptr;
}

}  // namespace wd_ota
