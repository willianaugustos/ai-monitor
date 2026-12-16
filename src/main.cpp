#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>

#if __has_include("secrets.h")
  #include "secrets.h"
#else
  #include "secrets.h.example"
#endif

// Defina 1 para validar a interface com dados mock (sem Wi-Fi)
// Defina 0 para buscar dados reais do server/server.py (API_URL)
#define MOCK_MODE 0

#define SCREEN_WIDTH 128
#define SCREEN_HEIGHT 64
#define OLED_RESET -1
#define OLED_ADDR 0x3C

#define I2C_SDA 21
#define I2C_SCL 22

Adafruit_SSD1306 display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, OLED_RESET);

struct ProviderQuota {
  String label;
  int rem5h;  // % restante da janela de 5 horas (0..100)
  int rem7d;  // % restante da janela semanal (0..100)
  bool ok;
};

ProviderQuota providers[3] = {
  {"OpenAI", 28, 66, true},
  {"Claude",  9, 39, true},
  {"Gemini", 94, 42, true},
};

String lastClock = "16:26";
unsigned long lastFetchMs = 0;
unsigned long lastMockStepMs = 0;

void drawHeader(const String& rightText) {
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(0, 1);
  display.print("LIMITS");

#if MOCK_MODE
  display.setCursor(44, 1);
  display.print("MOCK");
#endif

  int16_t x1, y1;
  uint16_t w, h;
  display.getTextBounds(rightText, 0, 0, &x1, &y1, &w, &h);
  display.setCursor(SCREEN_WIDTH - w, 1);
  display.print(rightText);

  display.drawLine(0, 10, SCREEN_WIDTH, 10, SSD1306_WHITE);
}

// Barra solida mostrando diretamente o % restante (0..100)
void drawRemainingBar(int x, int y, int w, int h, int remainingPct) {
  if (remainingPct < 0) remainingPct = 0;
  if (remainingPct > 100) remainingPct = 100;

  display.drawRect(x, y, w, h, SSD1306_WHITE);
  int innerMax = w - 2;
  int fillW = (innerMax * remainingPct) / 100;
  if (fillW > 0) {
    display.fillRect(x + 1, y + 1, fillW, h - 2, SSD1306_WHITE);
  }
}

void drawMonitorScreen() {
  display.clearDisplay();
  String right = MOCK_MODE ? lastClock : ((WiFi.status() == WL_CONNECTED) ? lastClock : "NO WIFI");
  drawHeader(right);

  // Cabecalho das colunas em y=16 (inicio exato da area azul do OLED bicolor)
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(56, 16);
  display.print("5H");
  display.setCursor(102, 16);
  display.print("7D");

  const int rowY[3] = {26, 39, 52};
  for (int i = 0; i < 3; i++) {
    int y = rowY[i];

    display.setTextColor(SSD1306_WHITE);
    display.setCursor(0, y);
    display.print(providers[i].label.substring(0, 6));

    drawRemainingBar(42, y, 40, 8, providers[i].rem5h);
    drawRemainingBar(88, y, 40, 8, providers[i].rem7d);
  }

  display.display();
}

void stepMockData() {
  static int step = 0;
  step++;

  providers[0].rem5h = (providers[0].rem5h + 95) % 101;
  providers[0].rem7d = (providers[0].rem7d + 98) % 101;
  providers[1].rem5h = (providers[1].rem5h + 96) % 101;
  providers[1].rem7d = (providers[1].rem7d + 97) % 101;
  providers[2].rem5h = (providers[2].rem5h + 94) % 101;
  providers[2].rem7d = (providers[2].rem7d + 99) % 101;

  int hh = 16 + ((26 + step) / 60);
  int mm = (26 + step) % 60;
  char clk[8];
  snprintf(clk, sizeof(clk), "%02d:%02d", hh % 24, mm);
  lastClock = clk;
}

bool connectWiFi(unsigned long timeoutMs = 15000) {
  if (WiFi.status() == WL_CONNECTED) return true;
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < timeoutMs) {
    delay(400);
  }
  return WiFi.status() == WL_CONNECTED;
}

bool fetchStatus() {
  if (!connectWiFi()) {
    Serial.println("[WiFi] Falha ao conectar.");
    return false;
  }

  HTTPClient http;
  http.setTimeout(10000);
  http.begin(API_URL);
  int code = http.GET();
  if (code != 200) {
    Serial.printf("[HTTP] GET %s -> %d\n", API_URL, code);
    http.end();
    return false;
  }

  String payload = http.getString();
  http.end();

  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, payload);
  if (err) {
    Serial.printf("[JSON] Erro parse: %s\n", err.c_str());
    return false;
  }

  lastClock = doc["clock"] | "--:--";
  JsonArray arr = doc["providers"].as<JsonArray>();
  int idx = 0;
  for (JsonObject item : arr) {
    if (idx >= 3) break;
    providers[idx].label = item["label"] | "---";
    providers[idx].rem5h = item["rem_5h"] | 0;
    providers[idx].rem7d = item["rem_7d"] | 0;
    providers[idx].ok = item["ok"] | false;
    idx++;
  }

  Serial.printf("[OK %s] ", lastClock.c_str());
  for (int i = 0; i < 3; i++) {
    Serial.printf("%s(5H=%d%% 7D=%d%%) ",
                  providers[i].label.c_str(),
                  providers[i].rem5h,
                  providers[i].rem7d);
  }
  Serial.println();
  return true;
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println("\n=== AI MONITOR (5H / 7D Remaining) ===");

  Wire.begin(I2C_SDA, I2C_SCL);
  if (!display.begin(SSD1306_SWITCHCAPVCC, OLED_ADDR)) {
    Serial.println("[OLED] Falha ao inicializar SSD1306 em 0x3C!");
    while (true) delay(1000);
  }

#if !MOCK_MODE
  fetchStatus();
  lastFetchMs = millis();
#endif

  drawMonitorScreen();
}

void loop() {
  unsigned long now = millis();

#if MOCK_MODE
  if (now - lastMockStepMs >= 3000) {
    lastMockStepMs = now;
    stepMockData();
    drawMonitorScreen();
  }
#else
  if (now - lastFetchMs >= FETCH_INTERVAL_MS) {
    lastFetchMs = now;
    fetchStatus();
    drawMonitorScreen();
  }
#endif

  delay(50);
}
