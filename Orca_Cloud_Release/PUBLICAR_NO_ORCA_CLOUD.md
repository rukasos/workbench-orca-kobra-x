# Guia de Publicação no Orca Cloud (OrcaSlicer Plugin Hub)

Todos os arquivos prontos para subir estão nesta pasta (`Orca_Cloud_Release/`):

- **Arquivo do Plugin (sem auto-updater externo):** `anycubic_cloud_workbench_any.py`
- **Ícone oficial (1024×1024):** `icon.png`
- **Capturas de tela sanitizadas:** `screenshots/workbench-dashboard.png`, `screenshots/start-print-dialog.png`, `screenshots/saved-files-modal.png`

> **Observação:** Esta build foi gerada pelo script `gerar_versao_orca_cloud.py` removendo completamente o auto-updater externo do GitHub (`raw.githubusercontent.com` e sobrescrita de `__file__`), para atender às diretrizes de segurança do Orca Plugin Hub. As atualizações passam a ser gerenciadas diretamente pelo OrcaSlicer.

---

## Passo a Passo no Orca Cloud

1. Acesse **[https://cloud.orcaslicer.com](https://cloud.orcaslicer.com)** e faça login na sua conta.
2. No menu lateral esquerdo, clique em **Plugins** → aba **Shared**.
3. Clique no botão **`+` (Create Plugin)** no canto inferior direito.
4. Preencha os campos com os textos prontos abaixo:
   - **Plugin Files:** arraste `Orca_Cloud_Release/anycubic_cloud_workbench_any.py`
   - **Thumbnail / Icon:** envie `Orca_Cloud_Release/icon.png`
   - **Gallery / Screenshots (se disponível):** envie as 3 imagens da pasta `Orca_Cloud_Release/screenshots/`
5. Ative a chave **Public plugin** e clique em **Create plugin**.

---

## Campos do Formulário (Copiar e Colar)

- **Name:** `Anycubic Cloud Workbench`
- **Version:** `1.5.0`
- **Minimum OrcaSlicer version:** `2.5.0`
- **Tags:** `anycubic`, `kobra-x`, `cloud`, `ace-pro`, `multicolor`, `webcam`, `printer-control`
- **License:** `MIT`

---

## Description (Markdown — Copiar e Colar)

```markdown
# Anycubic Cloud Workbench (Kobra X & Multi-Color ACE Pro)

Full-featured **Anycubic Cloud** workbench page and local OctoPrint-compatible bridge (`127.0.0.1:5766`) for **OrcaSlicer 2.5.0+**, tailored for the **Anycubic Kobra X** and multi-color **ACE Pro** printers.

> Based on the open-source MIT backend `Bob-41/anycubic-plugin`, redesigned with a native desktop slicer UI, full multi-color workflow, saved files manager, and automatic G-code statistics compatibility.

## Key Features
- **Live Telemetry & 29 Official Print Stages (MQTT):** Real-time nozzle/bed temperatures, progress, layers, remaining time, and continuous stage trail (heating, bed leveling, filament cut/retract/feed, purging, printing).
- **Cloud Camera (WebRTC — Agora & AWS KVS):** Watch your printer remotely with live light toggle and fullscreen mode, without interfering with active prints.
- **4-Channel ACE Pro Material Management:** Live color & material display, active/in-job channel highlight, and quick channel color/material editor.
- **Color-Matched "Start Print" Dialog:** Opens automatically after slicing & uploading from OrcaSlicer with 3D preview, full-color channel mapping cards, pre-print calibration toggles (Auto Leveling, Vibration Compensation, Timelapse, Flow Calibration), multi-printer selector, and 2 GB cloud quota control (`is_temp_file` / `is_delete_file`).
- **Saved Files Manager (Printer · USB · Cloud):** Browse, search, start printing without re-slicing, or delete files stored on the printer's internal memory, USB drive (U-Disk), or Anycubic Cloud — with automatic 3D thumbnails.
- **Full Anycubic Cloud History Compatibility:** Automatically appends missing Anycubic Slicer Next metadata blocks (`total filament used [g]`, `ams_info` / `paint_info`, and `statistics`) before upload so filament consumption (g/m), layers, and model dimensions are recorded accurately in Anycubic Cloud history.
- **Bilingual UI (English & Portuguese BR):** 1-click **Language (`PT-BR` / `English`)** switcher in the sidebar footer, persisted across restarts and applied to both the main dashboard and the Start Print dialog.
- **Printer Controls:** Temperature targets, speed modes (Silent / Standard / Sport), fan control, axis movement (XY/Z/Home), motor unlock, and extruder feed/retract.

## Quick Setup
1. Install and enable **Anycubic Cloud Workbench** in OrcaSlicer (`Plugins` dialog) and approve the requested permissions.
2. Run **Anycubic Login** (auto-detects the RS256 token from Anycubic Slicer Next logs or accepts manual paste in the Config tab) and **Select Printer**.
3. Configure your Physical Printer host in OrcaSlicer as **Octo/Klipper** pointing to `http://127.0.0.1:5766` using the local API Key shown in the Workbench sidebar (**Copiar API**).
4. Slice and click **Print** — the confirmation dialog opens automatically!

---

## Principais Recursos (PT-BR)
- **Painel completo em Português** com modo Escuro/Claro, telemetria MQTT ao vivo e acompanhamento das 29 etapas oficiais da Kobra X.
- **Câmera ao vivo (Agora / KVS)** com controle de luz e tela cheia.
- **Gestão dos 4 canais ACE Pro** e janela **Iniciar impressão** com mapeamento de filamentos em caixas inteiras coloridas, suporte multi-impressora e controle da cota de 2 GB da nuvem.
- **Gerenciador de Arquivos Salvos** (Memória interna da impressora, Pendrive USB e Nuvem) com miniaturas 3D, impressão direta e exclusão segura.
- **Contabilização completa no histórico Anycubic Cloud** (consumo em gramas/metros, camadas e dimensões da peça nos envios pelo OrcaSlicer).

## Support / Apoie o Projeto
If you find this plugin useful, consider supporting development on Ko-fi: [https://ko-fi.com/rukasus](https://ko-fi.com/rukasus)
```

---

## Changelog / Release Notes (Copiar e Colar)

```markdown
### v1.4.2 (Orca Cloud Hub Release)
- **Saved Files Manager:** Browse, search, print directly, or delete files stored on Printer Local memory, USB (U-Disk), and Anycubic Cloud (2 GB) with automatic 3D thumbnails.
- **Full History Metadata:** Automatically injects `total filament used [g]`, `ams_info`/`paint_info`, and `statistics` (`used_filament`, `print_time`, `model_size`, `total_layers`) into OrcaSlicer G-code uploads so Anycubic Cloud tracks filament consumption and layers accurately.
- **Color-Matched Filament Mapping:** Full-color channel selector cards with automatic text contrast in the Start Print confirmation dialog.
- **Multi-Printer & 2 GB Quota Control:** Per-printer MQTT/job isolation, automatic free-printer pre-selection, and temporary-file toggle to avoid filling the 2 GB Anycubic Cloud storage quota.
- **Orca Cloud Hub Compliance:** External GitHub auto-updater removed; updates are handled natively by OrcaSlicer Plugin Hub.
```
