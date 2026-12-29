# Anycubic Cloud Workbench for OrcaSlicer 2.5+ (Kobra X)

[![Support on Ko-fi](https://img.shields.io/badge/Ko--fi-Support%20this%20project-FF5E5B?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/rukasus)
[![Version](https://img.shields.io/badge/Version-v1.7.11-009688?style=for-the-badge)](./CHANGELOG.md)
[![OrcaSlicer](https://img.shields.io/badge/OrcaSlicer-2.5.0%2B-2563EB?style=for-the-badge)](https://github.com/SoftFever/OrcaSlicer)
[![License: MIT](https://img.shields.io/badge/License-MIT-475569?style=for-the-badge)](./CHANGELOG.md)

**Language / Idioma:** [English](#english) · [Português (BR)](#português-br)

**1.7.11** — [Pricing module / Módulo de precificação](pricing/README.md)

---

## Screenshots / Capturas de Tela

### Main Workbench Dashboard (Dark & Light) / Painel Principal (Escuro e Claro)
![Anycubic Cloud Workbench Dashboard (Dark)](docs/images/workbench-dashboard.png)
![Anycubic Cloud Workbench Dashboard (Light)](docs/images/workbench-dashboard-light.png)

### Color-Matched "Start Print" Dialog / Janela "Iniciar impressão" com Mapeamento Colorido
![Start Print Dialog with Color-Matched Filament Mapping](docs/images/start-print-dialog.png)

### Saved Files Manager (Printer · USB · Cloud) / Gerenciador de Arquivos Salvos
![Saved Files Manager Modal](docs/images/saved-files-modal.png)

---

## English

Local plugin for **OrcaSlicer 2.5.0+** that integrates **Anycubic Kobra X** (and multi-color **ACE Pro** printers) via **Anycubic Cloud** — remote printing outside your LAN, live MQTT telemetry, WebRTC camera (Agora & AWS KVS), and a local OctoPrint-compatible bridge (`127.0.0.1:5766`), with a native desktop slicer UI (Dark Mode by default + Light/Dark toggle).

> Based on the open-source (MIT) backend `Bob-41/anycubic-plugin`, redesigned with a full workbench UI and multi-color workflow.

### Key Features
- **Print pricing & PDF quotes** — [Pricing](pricing/README.md) reads sliced plates, calculates costs per finished product and shows profit at your chosen price. Export branded quotes and reopen them from local history.
- **Live Telemetry & 29 Official Print Stages (MQTT):** Real-time nozzle/bed temperatures, progress, layers, remaining time, and continuous stage trail (heating, bed leveling, filament cut/retract/feed, purging, printing).
- **Cloud Camera (WebRTC — Agora & AWS KVS):** Watch your printer remotely with live light toggle and fullscreen mode, without interfering with active prints.
- **4-Channel ACE Pro Material Management:** Live color & material slots, active/in-job channel indicator, and quick channel editor.
- **Color-Matched "Start Print" Popup:** Opens automatically after uploading from OrcaSlicer with 3D preview, full-color channel mapping cards (Anycubic Slicer Next style), pre-print calibration toggles, multi-printer selector, and 2 GB cloud quota control (`is_temp_file` / `is_delete_file`).
- **Saved Files Manager (Printer · USB · Cloud):** Browse, search, start printing without re-slicing, or delete files stored on the printer's internal memory, USB drive (U-Disk), or Anycubic Cloud — with automatic 3D thumbnails.
- **Full Anycubic Cloud History Compatibility:** Automatically appends missing Anycubic Slicer Next metadata blocks (`total filament used [g]`, `ams_info`/`paint_info`, and `statistics`) before upload so filament consumption (g/m), layers, and model dimensions are recorded accurately in Anycubic Cloud history.

### Prerequisites
1. **OrcaSlicer 2.5.0+** installed and opened at least once (with the `Anycubic Kobra X 0.4 nozzle` printer added).
2. **Anycubic Slicer Next** installed and signed in to your Anycubic account *(for automatic RS256 token detection without typing your password)*.
3. **LAN Mode disabled** on the Kobra X (so it remains connected to Anycubic Cloud and the mobile app).

### Quick Installation (1-Click on Windows)
1. **Close OrcaSlicer** completely.
2. Double-click **`Instalar_Workbench_Kobra_X.bat`** (or run `instalar_anycubic_cloud_workbench.ps1`).
   - Copies the plugin to `%APPDATA%\OrcaSlicer\orca_plugins\anycubic_cloud_workbench\`.
   - Automatically generates your machine's local **API Key** and creates the **`Anycubic Kobra X 0.4 nozzle - Anycubic Cloud`** preset pointing to `Octo/Klipper` at `127.0.0.1:5766`.
3. **Open OrcaSlicer 2.5+** → click the **`▾` arrow next to File > Plugins** → click **Refresh**.
   - *(If another `Anycubic Cloud` plugin is enabled, disable it first to free port `5766`.)*
4. Enable **`Anycubic Cloud Workbench`** and approve the requested permissions.
5. Expand **`Anycubic Cloud Workbench`** and run (`▷`):
   - **`Anycubic Login`** *(reads your token from Anycubic Slicer Next logs or Config tab)*
   - **`Select Printer`** *(choose your **Anycubic Kobra X**)*
6. On the **Prepare** tab, select **`Anycubic Kobra X 0.4 nozzle - Anycubic Cloud`** and click **Print**.

### How to Sign In / Get Your RS256 Token (Beginners, Windows & macOS)
1. **Easiest method (1 click — Windows, macOS & Linux):**
   - Open **Anycubic Slicer Next** and sign in to your Anycubic account (you can close it afterwards).
   - In OrcaSlicer, open the **Anycubic Cloud** tab and click **Detectar automaticamente (Anycubic Slicer Next)** — the plugin scans `.log` and `.log.0` files automatically and signs you in.
2. **Manual method on macOS (Anycubic Slicer Next v2.0.0.7+):**
   - Newer macOS builds write logs to `.log.0` files. After signing in to Anycubic Slicer Next, open **Terminal** and run:
     ```bash
     grep -rhoE 'eyJhbGciOiJSUzI1NiIs[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+' ~/Library/Application\ Support/AnycubicSlicerNext/log/ | tail -n 1 | pbcopy
     ```
   - This copies your latest RS256 token to your clipboard. Paste (`Cmd+V`) directly into the **Anycubic Cloud** tab login box and click **Entrar / Sign in**.
3. **Manual method on Windows:**
   - Open `%APPDATA%\AnycubicSlicerNext\log\`, search any recent `.log` / `.log.0` file for `eyJhbGciOiJSUzI1NiIs`, copy the token (or the whole log line), and paste it directly into the **Anycubic Cloud** tab.

### Automatic Updates (v1.3.2+)
- Automatically checks `rukasos/workbench-orca-kobra-x` on startup (or via the **Atualizar** button in the sidebar).
- Verifies **SHA-256** and Python syntax before applying, keeping your login (`state.json`) untouched.
- Full release history: **[CHANGELOG.md](./CHANGELOG.md)**.

### Support this Project
If this plugin helped you print on your **Anycubic Kobra X** from OrcaSlicer, consider buying me a coffee on Ko-fi:

[![Support on Ko-fi](https://img.shields.io/badge/Support%20on%20Ko--fi-ko--fi.com%2Frukasus-FF5E5B?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/rukasus)

---

## Português (BR)

Plugin local para **OrcaSlicer 2.5.0+** que integra a **Anycubic Kobra X** pela **Anycubic Cloud** (impressão remota fora da rede local, telemetria ao vivo, câmera Agora/KVS e ponte local `127.0.0.1:5766`), com interface nativa estilo fatiador desktop (Dark Mode padrão + botão alternar Claro/Escuro).

> Baseado no backend open-source (MIT) `Bob-41/anycubic-plugin` v1.0.0, com camada de interface redesenhada em Português do Brasil.

### Principais Recursos
- **Precificação e orçamentos em PDF** — O [precificador](pricing/README.md) lê as placas fatiadas, calcula o custo por produto pronto e mostra o lucro para o preço escolhido. Exporte propostas com sua marca e consulte o histórico local.
- **Telemetria ao vivo e 29 etapas oficiais (MQTT):** temperaturas de bocal/mesa, progresso, camadas, tempo restante e trilha contínua das etapas (aquecendo, nivelamento, corte/retração/alimentação, purga, imprimindo).
- **Câmera ao vivo (WebRTC — Agora e AWS KVS):** acompanhe a impressão remotamente com controle de luz e tela cheia, sem interferir na impressão.
- **Gestão dos 4 canais ACE Pro:** cores e materiais em tempo real, destaque do canal em uso / na tarefa e editor rápido de cor/material.
- **Janela "Iniciar impressão" com Mapeamento Colorido:** abre automaticamente após o envio pelo OrcaSlicer com miniatura 3D, caixas inteiras coloridas (estilo Anycubic Slicer Next), opções de pré-impressão, seletor multi-impressora e controle da cota de 2 GB da nuvem (`is_temp_file` / `is_delete_file`).
- **Gerenciador de Arquivos Salvos (Impressora · USB · Nuvem):** liste, filtre, imprima sem refatiar ou exclua arquivos da memória interna da impressora, pendrive USB ou Nuvem Anycubic — com miniaturas 3D automáticas.
- **Histórico completo na Anycubic Cloud:** injeta automaticamente os blocos de metadados (`total filament used [g]`, `ams_info`/`paint_info` e `statistics`) antes do envio, contabilizando consumo de filamento (`g`/`m`), camadas e dimensões da peça nos envios feitos pelo OrcaSlicer.

### Pré-requisitos
1. **OrcaSlicer 2.5.0+** instalado e aberto ao menos uma vez (com a impressora `Anycubic Kobra X 0.4 nozzle` adicionada).
2. **Anycubic Slicer Next** instalado e logado na sua conta Anycubic *(para detecção automática do token RS256 sem digitar senha)*.
3. **LAN Mode desligado** na Kobra X (para ela permanecer conectada na Anycubic Cloud e no app do celular).

### Instalação Rápida (1 Clique)
1. **Feche o OrcaSlicer** completamente.
2. Dê duplo clique em **`Instalar_Workbench_Kobra_X.bat`** (ou rode `instalar_anycubic_cloud_workbench.ps1`).
   - Copia o plugin para `%APPDATA%\OrcaSlicer\orca_plugins\anycubic_cloud_workbench\`.
   - Calcula automaticamente a **API Key local exclusiva deste computador** e cria o preset **`Anycubic Kobra X 0.4 nozzle - Anycubic Cloud`** apontando para `Octo/Klipper` em `127.0.0.1:5766`.
3. **Abra o OrcaSlicer 2.5+** → clique na **setinha `▾` ao lado de Arquivo > Plugins** → clique em **Atualizar**.
   - *(Se existir outro plugin `Anycubic Cloud` ativado, desmarque-o primeiro para liberar a porta `5766`.)*
4. Marque **Ativar** em **`Anycubic Cloud Workbench`** e aceite as permissões.
5. Expanda **`Anycubic Cloud Workbench`** e clique no botão `▷` de:
   - **`Anycubic Login`** *(detecta o token nos logs do Anycubic Slicer Next)*
   - **`Select Printer`** *(selecione a sua **Anycubic Kobra X**)*
6. Na aba **Preparar**, selecione **`Anycubic Kobra X 0.4 nozzle - Anycubic Cloud`** e clique em **Imprimir**.

### Guia Passo a Passo de Login (Iniciantes, Windows & macOS)
1. **Jeito mais fácil (1 clique — Windows, macOS e Linux):**
   - Instale e abra o **Anycubic Slicer Next** e faça login na sua conta Anycubic (pode fechar depois).
   - No OrcaSlicer, abra a aba **Anycubic Cloud** e clique no botão **Detectar automaticamente (Anycubic Slicer Next)** — o plugin lê os arquivos `.log` e `.log.0` e faz o login sozinho.
2. **Modo manual no Windows:**
   - Abra a pasta `%APPDATA%\AnycubicSlicerNext\log\`, abra o arquivo `.log` ou `.log.0` mais recente no Bloco de Notas, procure por `eyJhbGciOiJSUzI1NiIs`, copie o token (ou a linha inteira) e cole direto no campo da aba **Anycubic Cloud**.
3. **Modo manual no macOS (Anycubic Slicer Next v2.0.0.7+):**
   - Após logar no Anycubic Slicer Next, abra o **Terminal** e execute:
     ```bash
     grep -rhoE 'eyJhbGciOiJSUzI1NiIs[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+' ~/Library/Application\ Support/AnycubicSlicerNext/log/ | tail -n 1 | pbcopy
     ```
   - O token já fica copiado — é só colar (`Cmd+V`) na aba **Anycubic Cloud** e clicar em **Entrar**.

### Atualização Automática (v1.3.2+)
- Verifica atualizações automaticamente no repositório público `rukasos/workbench-orca-kobra-x` ao abrir o OrcaSlicer (ou ao clicar em **Atualizar** no rodapé da barra lateral).
- Valida o hash **SHA-256** e a sintaxe Python antes de aplicar, sem mexer no seu login (`state.json`).
- Histórico completo desde a v1.0.0: **[CHANGELOG.md](./CHANGELOG.md)**.

### Apoie o Projeto
Se este plugin ajudou você a usar sua **Anycubic Kobra X** no OrcaSlicer, considere pagar um café no Ko-fi:

[![Apoiar no Ko-fi](https://img.shields.io/badge/Apoiar%20no%20Ko--fi-ko--fi.com%2Frukasus-FF5E5B?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/rukasus)
