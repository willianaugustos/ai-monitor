# ai-monitor

Monitor físico de cotas de uso (**janela de 5 horas** e **janela semanal 7D**) para assinaturas de IA (**OpenAI / Codex**, **Anthropic / Claude** e **Google / Gemini**), usando **ESP32 + display OLED 0.96" I2C**, coletor local em **Python (stdlib + SQLite)** e dashboard web de histórico.

> **Em breve:** fotos da montagem em bancada na pasta `docs/images/`.

## Visão geral da arquitetura

```text
┌──────────────────────┐
│  OpenAI (Codex CLI)  │── ~/.codex/sessions/**/*.jsonl ──┐
└──────────────────────┘                                  │
┌──────────────────────┐                                  ▼
│ Anthropic (Claude)   │── statusLine hook ────────▶ [ SQLite WAL ]
└──────────────────────┘                                  ▲
┌──────────────────────┐                                  │
│  Google (agy CLI)    │── agy usage --json ──────────────┘
└──────────────────────┘          │
                                  ▼
                        [ server/server.py ]  (porta 8765 via launchd)
                           ├── GET /            → Dashboard web + histórico
                           ├── GET /api/status  → JSON compacto para o ESP32
                           └── GET /api/history → Leituras persistidas
                                  │
                                  ▼  Wi-Fi (HTTP GET a cada 60s)
                        [ ESP32 + OLED 0.96" ]
```

### Por que coletor local no Mac (e não Docker/Cloudflare puro)?
As janelas de **5 horas (`5H`)** e **7 dias (`7D`)** pertencem às **assinaturas** (ChatGPT Plus/Pro, Claude Pro/Max, Antigravity/Gemini), e não às APIs *pay-as-you-go* de faturamento em dólar. No macOS, as sessões autenticadas das CLIs locais já renovam esses limites sem expor tokens ou depender de *scraping* de cookies em nuvem.

## Hardware

- **Placa:** `ESP32-D0WD-V3` (rev 3.1)
- **Display:** OLED 0.96" I2C **SSD1306** (`128 × 64`, endereço `0x3C`)
  - *Nota:* módulos bicolor comuns têm os `16 px` superiores amarelos fixos e os `48 px` inferiores azuis fixos. As coordenadas detalhadas estão documentadas em [`DISPLAY.md`](DISPLAY.md).
- **Ligação I2C:**
  - `SDA` → `GPIO 21`
  - `SCL` → `GPIO 22`
  - `VCC` → `3.3V`
  - `GND` → `GND`

## Estrutura do projeto

```text
ai-monitor/
├── DISPLAY.md                       # Mapa de pixels e zonas de cor do OLED
├── platformio.ini                   # Configuração PlatformIO (esp32dev)
├── include/
│   └── secrets.h.example            # Template de Wi-Fi e URL do servidor
├── src/
│   └── main.cpp                     # Firmware ESP32 (OLED + Wi-Fi + modo mock)
└── server/
    ├── server.py                    # Servidor HTTP + poller (stdlib Python)
    ├── db.py                        # Persistência e histórico em SQLite (WAL)
    ├── claude_statusline.py         # Hook statusLine para o Claude Code
    ├── static/index.html            # Dashboard web de histórico e status atual
    ├── com.willian.ai-monitor.plist # Template LaunchAgent para macOS
    ├── config.example.json          # Fallback inicial dos provedores
    └── .env.example                 # Variáveis opcionais (HOST, PORT, POLL_INTERVAL_SEC)
```

## Como rodar

### 1. Configurar o servidor Python + SQLite

O backend usa **apenas a biblioteca padrão do Python** (zero dependências `pip`).

```bash
cp server/.env.example server/.env
cp server/config.example.json server/config.json
python3 server/server.py
```

Endpoints disponíveis em `http://localhost:8765`:
- `GET /` — Dashboard web com cards atuais e tabela de histórico
- `GET /api/status` — Última leitura de cada provedor (`rem_5h`, `rem_7d`, `reset_5h`, `reset_7d`)
- `GET /api/history?provider=&limit=50` — Histórico salvo em `server/data/ai_monitor.db`
- `GET /api/refresh` — Força nova coleta imediata
- `POST /api/manual` — Registra manualmente `% restante` de um provedor
- `GET /health` — Health check

### 2. Conectar as fontes reais de cada provedor

- **Google (Gemini):** usa `agy usage --json` automaticamente no loop de polling (`POLL_INTERVAL_SEC=300` por padrão).
- **OpenAI (Codex):** lê `payload.rate_limits` (`window_minutes=300` e `10080`) nos arquivos locais em `~/.codex/sessions/**/*.jsonl`, sem acessar `auth.json`.
- **Anthropic (Claude):** adicione o hook `statusLine` em `~/.claude/settings.json` apontando para `server/claude_statusline.py`:

```json
"statusLine": {
  "type": "command",
  "command": "python3 /caminho/para/ai-monitor/server/claude_statusline.py"
}
```

### 3. Manter rodando no macOS com `launchd` (opcional)

1. Ajuste os caminhos em `server/com.willian.ai-monitor.plist` para o seu usuário e Python.
2. Instale e ative:

```bash
mkdir -p ~/Library/Logs/ai-monitor ~/Library/LaunchAgents
cp server/com.willian.ai-monitor.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.willian.ai-monitor.plist
```

> **Firewall do macOS:** se o Firewall estiver ativo e o ESP32 receber timeout (`-11`) na LAN, libere o binário do Python usado pelo `launchd` em *Ajustes do Sistema → Rede → Firewall → Opções* (ou via `socketfilterfw`).

### 4. Gravar o firmware no ESP32

```bash
cp include/secrets.h.example include/secrets.h
```

Edite `include/secrets.h` com seu `WIFI_SSID`, `WIFI_PASSWORD` e `API_URL` (`http://<IP_DO_MAC>:8765/api/status`).

Em `src/main.cpp`:
- `MOCK_MODE 1` testa o layout no OLED sem precisar de Wi-Fi.
- `MOCK_MODE 0` consulta o servidor local via Wi-Fi a cada `FETCH_INTERVAL_MS` (`60000 ms` por padrão).

Compile e envie para a placa:

```bash
pio run -t upload
pio device monitor
```

> **Dica de rede:** como o IP do Mac via DHCP pode mudar após o *lease*, crie uma reserva de DHCP no roteador para o MAC do Mac ou use mDNS (`hostname.local`).
