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
  int rem5h;   // % restante da janela de 5 horas (0..100)
  int rem7d;   // % restante da janela semanal (0..100)
  int days7d;  // dias restantes ate fechar a janela de 7 dias (0..9, ou -1)
  bool ok;
};

#if MOCK_MODE
ProviderQuota providers[3] = {
  {"OpenAI", 28, 66, 2, true},
  {"Claude",  9, 39, 1, true},
  {"Gemini", 94, 42, 2, true},
};
String lastClock = "16:26";
#else
ProviderQuota providers[3] = {
  {"---", 0, 0, -1, false},
  {"---", 0, 0, -1, false},
  {"---", 0, 0, -1, false},
};
String lastClock = "--:--";
#endif

const unsigned long RETRY_INTERVAL_MS = 10000UL;
bool inErrorState = false;
int attemptCount = 0;
String lastError = "";
unsigned long lastCountdownDrawMs = 0;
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

void drawStatusScreen(const String& headerRight, const String& line1, const String& line2 = "", const String& line3 = "") {
  display.clearDisplay();
  drawHeader(headerRight);

  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(0, 20);
  display.print(line1);
  if (line2.length() > 0) {
    display.setCursor(0, 34);
    display.print(line2);
  }
  if (line3.length() > 0) {
    display.setCursor(0, 48);
    display.print(line3);
  }

  display.display();
}

void drawErrorScreen(unsigned long retryInSec) {
  String headerRight = (WiFi.status() == WL_CONNECTED) ? "ERRO" : "NO WIFI";
  String detail = lastError.length() > 0 ? lastError : "Erro desconhecido";
  String retryLine = "Tent. #" + String(attemptCount + 1) + " em " + String(retryInSec) + "s";
  drawStatusScreen(headerRight, "Falha na conexao", detail, retryLine);
}

void drawMonitorScreen() {
  display.clearDisplay();
  String right = MOCK_MODE ? lastClock : ((WiFi.status() == WL_CONNECTED) ? lastClock : "NO WIFI");
  drawHeader(right);

  // Cabecalho das colunas em y=16 (inicio exato da area azul do OLED bicolor)
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(52, 16);
  display.print("5H");
  display.setCursor(98, 16);
  display.print("7D");

  const int rowY[3] = {26, 39, 52};
  for (int i = 0; i < 3; i++) {
    int y = rowY[i];

    display.setTextColor(SSD1306_WHITE);
    display.setCursor(0, y);
    display.print(providers[i].label.substring(0, 6));

    drawRemainingBar(40, y, 36, 8, providers[i].rem5h);
    drawRemainingBar(82, y, 36, 8, providers[i].rem7d);

    display.setCursor(121, y);
    if (providers[i].days7d >= 0 && providers[i].days7d <= 9) {
      display.print(providers[i].days7d);
    } else {
      display.print("-");
    }
  }

  display.display();
}

void stepMockData() {
  static int step = 0;
  step++;

  providers[0].rem5h = (providers[0].rem5h + 95) % 101;
  providers[0].rem7d = (providers[0].rem7d + 98) % 101;
  providers[0].days7d = (providers[0].days7d + 7) % 8;
  providers[1].rem5h = (providers[1].rem5h + 96) % 101;
  providers[1].rem7d = (providers[1].rem7d + 97) % 101;
  providers[1].days7d = (providers[1].days7d + 7) % 8;
  providers[2].rem5h = (providers[2].rem5h + 94) % 101;
  providers[2].rem7d = (providers[2].rem7d + 99) % 101;
  providers[2].days7d = (providers[2].days7d + 7) % 8;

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

bool fetchStatus(bool showProgress, int attemptNum) {
  String hdr = (attemptNum <= 1) ? "BOOT" : ("TRY #" + String(attemptNum));
  String title = (attemptNum <= 1) ? "Iniciando..." : "Reconectando...";
  String attemptLine = "Tentativa #" + String(attemptNum);

  if (WiFi.status() != WL_CONNECTED) {
    if (showProgress) {
      drawStatusScreen(hdr, title, "Conectando WiFi...", attemptLine);
    }
    if (!connectWiFi()) {
      Serial.println("[WiFi] Falha ao conectar.");
      lastError = "WiFi nao conectado";
      return false;
    }
  }

  if (showProgress) {
    drawStatusScreen(hdr, title, "Consultando API...", attemptLine);
  }

  HTTPClient http;
  http.setTimeout(10000);
  http.begin(API_URL);
  int code = http.GET();
  if (code != 200) {
    Serial.printf("[HTTP] GET %s -> %d (%s)\n", API_URL, code, http.errorToString(code).c_str());
    lastError = (code < 0) ? "Servidor offline" : ("Erro HTTP " + String(code));
    http.end();
    return false;
  }

  String payload = http.getString();
  http.end();

  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, payload);
  if (err) {
    Serial.printf("[JSON] Erro parse: %s\n", err.c_str());
    lastError = "Erro no JSON";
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
    providers[idx].days7d = item["days_7d"].is<int>() ? item["days_7d"].as<int>() : -1;
    providers[idx].ok = item["ok"] | false;
    idx++;
  }

  if (idx == 0) {
    Serial.println("[JSON] Nenhum provedor retornado.");
    lastError = "Dados vazios";
    return false;
  }

  lastError = "";
  Serial.printf("[OK %s] ", lastClock.c_str());
  for (int i = 0; i < 3; i++) {
    Serial.printf("%s(5H=%d%% 7D=%d%% %dd) ",
                  providers[i].label.c_str(),
                  providers[i].rem5h,
                  providers[i].rem7d,
                  providers[i].days7d);
  }
  Serial.println();
  return true;
}

void runFetchCycle(bool showProgress) {
  bool ok;
  if (showProgress) {
    attemptCount++;
    ok = fetchStatus(true, attemptCount);
  } else {
    ok = fetchStatus(false, 1);
    if (!ok) {
      attemptCount = 1;
    }
  }

  lastFetchMs = millis();
  if (ok) {
    inErrorState = false;
    attemptCount = 0;
    drawMonitorScreen();
  } else {
    inErrorState = true;
    lastCountdownDrawMs = lastFetchMs;
    drawErrorScreen(RETRY_INTERVAL_MS / 1000);
  }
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

#if MOCK_MODE
  drawMonitorScreen();
#else
  drawStatusScreen("BOOT", "Iniciando...", "Preparando...");
  runFetchCycle(true);
#endif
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
  if (inErrorState) {
    if (now - lastFetchMs >= RETRY_INTERVAL_MS) {
      runFetchCycle(true);
    } else if (now - lastCountdownDrawMs >= 1000) {
      lastCountdownDrawMs = now;
      unsigned long remSec = (RETRY_INTERVAL_MS - (now - lastFetchMs) + 999) / 1000;
      drawErrorScreen(remSec);
    }
  } else if (now - lastFetchMs >= FETCH_INTERVAL_MS) {
    runFetchCycle(false);
  }
#endif

  delay(50);
}
