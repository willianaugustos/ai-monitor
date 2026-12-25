# ai-monitor

Monitor físico e **otimizador de uso** de cotas (**janela de 5 horas** e **janela semanal 7D**) para assinaturas de IA (**OpenAI / Codex**, **Anthropic / Claude** e **Google / Gemini**), usando **ESP32 + display OLED 0.96" I2C**, coletor local em **Python (stdlib + SQLite)**, dashboard web e servidor **MCP** (HTTP e stdio).

Além de monitorar as cotas, o `ai-monitor` inclui uma **engine de recomendação versionada** (`ENGINE_VERSION = "1.0.0"`) que calcula a distribuição percentual ideal entre provedores, ordem de reserva (`fallback_order`) e sugestão de esforço (`high`/`medium`/`low`), considerando os **horários de atividade** do usuário e gravando snapshots completos para auditoria.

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
    ├── server.py                    # Servidor HTTP + poller + /mcp (stdlib Python)
    ├── db.py                        # Persistência SQLite (readings, settings, recommendation_logs)
    ├── recommender.py               # Engine versionada de recomendação (ENGINE_VERSION)
    ├── mcp_core.py                  # Protocolo MCP JSON-RPC 2.0 (reutilizado por HTTP e stdio)
    ├── mcp_server.py                # Entrypoint MCP via stdio
    ├── claude_statusline.py         # Hook statusLine para o Claude Code
    ├── tests/
    │   └── test_recommender_and_mcp.py
    ├── static/index.html            # Dashboard web (Monitor, Recomendação, Horários)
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
- `GET /` — Dashboard web com 3 abas: **Monitor**, **Recomendação** (inclui auditoria e snippets MCP) e **Horários de Atividade**
- `GET /api/status` — Última leitura de cada provedor (`rem_5h`, `rem_7d`, `reset_5h`, `reset_7d`)
- `GET /api/history?provider=&limit=50` — Histórico salvo no SQLite
- `GET /api/refresh` — Força nova coleta imediata
- `GET /api/recommendation?refresh=0&record=0&caller=web&max_age_sec=` — Recomendação atual (`distribution`, `fallback_order`, postura/esforço e motivos); use `record=1` para gravar snapshot de auditoria
- `GET /api/recommendation/history?limit=50&engine_version=&caller=` — Histórico auditado de recomendações e snapshots
- `GET /api/settings/activity` — Lê configuração atual dos horários de atividade
- `POST` / `PUT /api/settings/activity` — Valida e salva horários de atividade (`enabled`, `start_time`, `end_time`, `weekdays`)
- `POST /mcp` — Endpoint MCP Streamable HTTP (JSON-RPC 2.0)
- `POST /api/manual` — Registra manualmente `% restante` de um provedor
- `GET /health` — Health check (inclui `engine_version`)

### Integração MCP (openBot e outros clientes)

Tools expostas (mesmo contrato via HTTP e stdio):
- `get_usage_recommendation` (`caller`, `force_refresh`, `max_age_sec`) — retorna distribuição, ordem de reserva, postura/esforço e **sempre grava snapshot de auditoria** em `recommendation_logs`.
- `get_quota_status` (`force_refresh`) — snapshot bruto de cotas.
- `get_recommendation_history` (`limit`, `engine_version`, `caller`) — consulta snapshots auditados.
- `get_activity_schedule` — horários de atividade configurados.

**Streamable HTTP** (servidor já ativo na porta `8765`):
```json
{
  "mcpServers": {
    "ai-monitor": {
      "type": "http",
      "url": "http://localhost:8765/mcp"
    }
  }
}
```

**stdio** (processo local):
```json
{
  "mcpServers": {
    "ai-monitor": {
      "command": "/opt/homebrew/bin/python3",
      "args": ["/caminho/para/ai-monitor/server/mcp_server.py"]
    }
  }
}
```

### Versionamento e auditoria da engine

A versão fica definida em `ENGINE_VERSION` em `server/recommender.py` (iniciada em `1.0.0`). Sempre que a heurística de recomendação for aprimorada, suba `ENGINE_VERSION` (SemVer). Cada consulta registrada em `recommendation_logs` salva:
- `engine_version`, `caller`, `transport` (`mcp_http`, `mcp_stdio`, `http`), `created_at`;
- `distribution`, `fallback_order`, `schedule_json`, `snapshot_json` (cotas exatas daquele instante) e `result_json`.

### Testes unitários

```bash
python3 -m unittest discover -s server/tests -v
```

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
