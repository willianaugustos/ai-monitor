# Especificação e Dimensões do Display (`ai-monitor`)

Referência validada fisicamente no hardware conectado em bancada.

## Hardware

- **MCU:** `ESP32-D0WD-V3 (revision v3.1)` (MAC `00:70:07:26:ba:74`)
- **USB-Serial:** WCH/QinHeng `0x1a86:0x55d4` (`/dev/cu.usbserial-5B060110331`)
- **Display:** OLED 0.96" I2C **SSD1306 bicolor fixo** (`128 × 64` px)
- **Endereço I2C:** `0x3C`
- **Pinos:** `SDA = GPIO 21`, `SCL = GPIO 22`, `RST = -1`

## Zonas de Cor Físicas (fixas de fábrica)

O painel **não exibe RGB** (verde/laranja/vermelho não existem nesse OLED). Cada pixel tem cor física fixa conforme o eixo `Y`:

| Faixa `Y` | Altura | Cor física | Uso recomendado |
| :--- | :---: | :--- | :--- |
| `y = 0..15` | `16 px` | **Amarelo** | Cabeçalho (`LIMITS`, status `MOCK`/`LIVE`, relógio) |
| `y = 16..63` | `48 px` | **Azul** | Cabeçalho de colunas (`5H` / `7D`) e linhas dos provedores |

> **Validado na tela:** `y = 14` e `y = 15` ainda tocavam a faixa amarela em parte do texto; **`y = 16`** é o ponto exato onde a área azul começa limpa.

## Mapa do Layout Atual (`128 × 64`, fonte padrão `6 × 8`)

```text
y=0..15  (amarelo)  | LIMITS   MOCK         15:30   (texto y=1, linha divisória y=10)
--------------------+---------------------------------------------------------------
y=16..63 (azul)     |           5H       7D         (x=54 e x=96, y=16)
                    | OpenAI    72%*     34%        (label x=0, 5H x=50, 7D x=92, y=26)
                    | Claude    [91%!]   61%*       (label x=0, 5H x=50, 7D x=92, y=39)
                    | Gemini    19%      28%        (label x=0, 5H x=50, 7D x=92, y=52)
```

### Coordenadas exatas (`src/main.cpp`)

- **Cabeçalho (`drawHeader`):**
  - `LIMITS`: `x = 0, y = 1`
  - `MOCK` (quando `MOCK_MODE = 1`): `x = 44, y = 1`
  - Relógio (`HH:MM`): alinhado à direita em `x = 128 - w, y = 1`
  - Linha horizontal: `y = 10` (`x = 0..127`)
- **Colunas (`drawMonitorScreen`):**
  - `5H`: `x = 54, y = 16`
  - `7D`: `x = 96, y = 16`
- **Linhas dos 3 provedores:**
  - `y = 26` (`OpenAI`)
  - `y = 39` (`Claude`)
  - `y = 52` (`Gemini`)
  - Nome do provedor: `x = 0` (até 6 caracteres)
  - Valor `5H`: `x = 50`
  - Valor `7D`: `x = 92`
  - Espaçamento vertical entre linhas: `13 px` (`8 px` de glifo + `5 px` de respiro)

## Faixas de Alerta (monocromático)

| Faixa lógica | Percentual | Representação no OLED |
| :--- | :---: | :--- |
| `LEVEL_GREEN` | `0% – 59%` | Texto normal (ex.: `34%`) |
| `LEVEL_ORANGE` | `60% – 84%` | Texto normal com `*` (ex.: `72%*`) |
| `LEVEL_RED` | `85% – 100%` | Badge invertida `28 × 9 px` com `!` (ex.: `[91%!]`) |

> Para exibir cores reais (verde/laranja/vermelho) no futuro, é necessário trocar para um display TFT colorido SPI (ex.: `ST7789` / `ST7735`) ou adicionar um LED RGB/WS2812B externo no ESP32.
