# Changelog — Anycubic Cloud Workbench (OrcaSlicer 2.5+ / Kobra X)

Histórico completo da criação e evolução do plugin **Anycubic Cloud Workbench** desde a primeira versão (**v1.0.0** em `2026-11-26`) até a versão atual (**v1.7.12** em `2026-12-29`).
Complete release history of **Anycubic Cloud Workbench** from **v1.0.0** (`2026-11-26`) to **v1.7.12** (`2026-12-29`).

---

## [1.7.12] — 2026-12-31

### English
- **Saved Files upgraded (large preview, batch deletion & print confirmation toggle):**
  - Redesigned the **Saved Files** modal into a 2-column layout with a large preview image, full metadata (source, size, estimated time, material, usage, date), and direct Print/Delete buttons.
  - Added multi-select checkboxes, **Select all**, selected count, and **Delete selected** (`wb_delete_saved_files`: single `idArr` batch call on Anycubic Cloud, sequential delete orders `104`/`102` on printer/USB).
  - Added a **Confirm before printing** toggle synced with `confirm_before_print` so every Print click shows a thumbnail confirmation bar when enabled (or prints directly when disabled).
- **Camera zoom, pan & fullscreen exit:** Scroll with mouse wheel or pinch on touchpad/touchscreen to zoom the live camera feed (`1×`–`4×` anchored at cursor), drag to pan when zoomed, double-click to toggle `2×`/`1×`, click `1×` to reset, and use the floating **Exit fullscreen** button (`Esc` supported).
- **Bug fixes & hardening:**
  - Support up to 8 used filaments in `_parse_gcode_metadata()` (dual ACE Pro).
  - Calculate chute purge mass using per-incoming-filament density instead of average density.
  - Guard `refresh_project()` and `wb_refresh_snapshot()` against late responses overwriting a newly switched printer's state, and validate target printer online/idle in `start_print()` before switching global monitoring.
  - Isolate `_wb_slot_overrides` by `printer_id` in `wb_set_slot()` and `_extract_filaments()`.
  - Escape `d.error` and `p.model` safely in `renderPrinters()`.
- **Complete dynamic 9-language translation fix:** Fixed the `translateText()` fallthrough bug (replaced `if (out !== trimmed)` with explicit `_dynHit`), added `29` missing dynamic rules plus translations for all new Saved Files and Camera zoom strings across all 9 languages, and fixed `ACE Pro X:` / `ACE 2 Pro X:` dryer status lines.

### Português (BR)
- **Arquivos salvos renovados (prévia grande, exclusão em lote e confirmação ao imprimir):**
  - Layout em 2 colunas com imagem de pré-visualização grande, metadados completos (origem, tamanho, tempo est., material, consumo e data) e botões diretos Imprimir/Excluir.
  - Seleção múltipla com checkboxes, **Selecionar todos**, contador e **Excluir selecionados** (`wb_delete_saved_files`: chamada única `idArr` na Nuvem Anycubic e exclusão sequencial via ordens `104`/`102` na impressora/USB).
  - Opção **Confirmar antes de imprimir** sincronizada com `confirm_before_print` para exibir confirmação com miniatura e metadados em todo clique de Imprimir (ou imprimir direto quando desmarcada).
- **Zoom, pan e saída da tela cheia na câmera:** Scroll do mouse ou pinça no touchpad/touchscreen (`1×`–`4×` ancorado no cursor), arrastar com zoom, duplo clique (`2×`/`1×`), botão `1× ↺` e botão flutuante **Sair da tela cheia** (`Esc`).
- **Correções de bugs e robustez:**
  - Suporte a até 8 filamentos usados em `_parse_gcode_metadata()` (ACE Pro duplo).
  - Massa de purga calculada usando a densidade real de cada filamento entrante em vez da média.
  - Proteção em `refresh_project()` e `wb_refresh_snapshot()` contra respostas atrasadas ao trocar de impressora, e validação de online/ociosa em `start_print()` antes de trocar o monitoramento global.
  - Isolamento de `_wb_slot_overrides` por `printer_id` em `wb_set_slot()` e `_extract_filaments()`.
  - Escape seguro de `d.error` e `p.model` em `renderPrinters()`.
- **Correção completa de traduções nos 9 idiomas:** Corrigido o fallthrough em `translateText()` (flag explícita `_dynHit`), adicionadas `29` regras dinâmicas + todas as strings novas de Arquivos salvos e zoom da câmera nos 9 idiomas, e corrigido `ACE Pro X:` / `ACE 2 Pro X:`.

---

## [1.7.11] — 2026-12-28

### English
- **Fixed `Estimated Time: 0s` in Anycubic Cloud / mobile app:** `_parse_gcode_metadata()` now parses `time_str` into `time_sec`, and `_wrap_gcode_as_3mf()` writes the real total duration (`time_sec + swap_extra_sec`) into `Metadata/slice_info.config` (`prediction`).
- **Realistic multi-color filament-change time estimate (`Start Print` + Pricing):** When the slicer profile leaves `machine_load_filament_time`, `machine_unload_filament_time`, and `machine_tool_change_time` at `0`, the plugin now estimates extra swap time from real tool changes and flush volume (`33 s/swap + purge_mm3 / 11 mm³/s` calibrated on Kobra X, `42 s/swap` on Bowden ACE Pro printers). Shown in `Start Print` across all 9 languages (`Time: 8h 25m 9s (+~4h 9m swaps ≈ 12h 34m)`) and included automatically in `pricing/bridge.py` machine-hour cost. Profiles that already define swap times are never double-counted.
- **Populated `Parameter Info` in `.gcode.3mf`:** `_wrap_gcode_as_3mf()` now copies print settings (`printer_model`, `nozzle_diameter`, `layer_height`, `wall_loops`, `sparse_infill_density`, `enable_support`, temps, speeds, filament types/colors) from the G-code footer into `Metadata/project_settings.config` while keeping all 9 validated flush keys untouched.

### Português (BR)
- **Correção de `Estimated Time: 0s` no app Anycubic:** `_parse_gcode_metadata()` agora preenche `time_sec` a partir de `time_str`, e `_wrap_gcode_as_3mf()` grava a duração total real (`time_sec + swap_extra_sec`) em `prediction` no `Metadata/slice_info.config`.
- **Estimativa realista de tempo de trocas (`Start Print` + Precificador):** Quando o perfil do fatiador deixa `machine_load_filament_time`, `machine_unload_filament_time` e `machine_tool_change_time` em `0`, o plugin estima o tempo extra a partir das trocas e volume real de purga (`33 s/troca + purge_mm3 / 11 mm³/s` calibrado na Kobra X, `42 s/troca` em ACE Pro Bowden). Exibido nos 9 idiomas no popup **Iniciar impressão** (`Tempo: 8h 25m 9s (+~4h 9m trocas ≈ 12h 34m)`) e somado automaticamente em `pricing/bridge.py` para hora-máquina. Perfis que já definem tempo de troca não são somados duas vezes.
- **`Parameter Info` preenchido no `.gcode.3mf`:** `_wrap_gcode_as_3mf()` agora copia parâmetros de fatiamento (`printer_model`, `nozzle_diameter`, `layer_height`, `wall_loops`, `sparse_infill_density`, `enable_support`, temperaturas, velocidades, tipos/cores) do rodapé do G-code para `Metadata/project_settings.config`, mantendo intactas as 9 chaves validadas de purga.

---

## [1.7.10] — 2026-12-26

### English
- **Fixed Device tab freezing after long sessions:** Added `AbortController` timeouts to `/wb/status` (`6 s`), `/wb/events` (`8 s`), and `/wb/cmd` (`15 s`) so a single stalled request can never lock `_polling` forever. Paused `/wb/events` automatically when the tab is hidden (`visibilitychange`) and added `pagehide` cleanup.
- **Single active long-poll + server hardening:** Added client-ID supersede on `GET /wb/events?cid=...` (wakes and retires old tab connections in `< 1 ms` so OrcaSlicer tab reloads cannot exhaust WebView2's 6-connection limit), reduced idle wait to `5 s`, increased `_BridgeHTTPServer.request_queue_size` to `64` (was Windows default `5`), and set `_BridgeHandler.timeout = 15.0`.
- **Fixed camera stuck on "Opening..." and Reconnect button:** Added a `25 s` start watchdog in `camStart()`, reconciled stuck `starting` state against `d.camera`, and wired **Reconnect** to a dedicated `camReconnect()` that resets even when stuck in `starting` or `connecting`.
- **Reduced 2-second DOM churn:** Skipped rewriting `#signinBlock` when language has not changed and skipped rebuilding `#diagErrorsList` when error history is unchanged.

### Português (BR)
- **Correção da aba `Device` travando após uso prolongado:** Adicionados timeouts via `AbortController` em `/wb/status` (`6 s`), `/wb/events` (`8 s`) e `/wb/cmd` (`15 s`) para que uma única requisição travada nunca congele `_polling` para sempre. O `/wb/events` agora pausa quando a aba fica oculta (`visibilitychange`) e encerra também em `pagehide`.
- **Long-poll único + robustez do servidor local:** Adicionado supersede por `cid` em `GET /wb/events?cid=...` (encerra conexões antigas em `< 1 ms` para que recargas da aba nunca esgotem o limite de 6 conexões do WebView2), espera ociosa reduzida para `5 s`, `request_queue_size = 64` (antes era o padrão `5` do Windows) e `_BridgeHandler.timeout = 15.0`.
- **Correção da câmera presa em "Abrindo..." e botão `Reconectar`:** Adicionado watchdog de `25 s` em `camStart()`, reconciliação automática do estado `starting` com `d.camera`, e nova função `camReconnect()` no botão **Reconectar** para destravar mesmo quando presa em `starting` ou `connecting`.
- **Menor uso de CPU/DOM a cada 2 s:** Evitada a reescrita de `#signinBlock` quando o idioma não mudou e do `#diagErrorsList` quando a lista de erros não mudou.

---

## [1.7.9] — 2026-12-26

### English
- **Instant Device tab events (long-poll `/wb/events`):** Replaced the 2-second polling wait on OrcaSlicer's native **Device** tab (`127.0.0.1:5766`) with an instant long-poll endpoint (`GET /wb/events` backed by `threading.Condition`). Event wake-up latency dropped from up to `2000 ms` to `~1.4 ms`, making Agora camera opening, printer switching, modals, and controls feel as responsive as the native **Anycubic Cloud** tab while preserving full `X-WB-Token` / `Host` / `Origin` / `Sec-Fetch-Site` security and instant shutdown cleanup.

### Português (BR)
- **Eventos instantâneos na aba `Device` (long-poll `/wb/events`):** Substituída a espera de `2 s` do polling na aba nativa **`Device`** (`127.0.0.1:5766`) pelo endpoint instantâneo `GET /wb/events` (`threading.Condition`). A latência de entrega caiu de até `2000 ms` para `~1,4 ms`, deixando abertura da câmera Agora, troca de impressora, modais e controles muito mais rápidos (no mesmo nível da aba **Anycubic Cloud**), mantendo toda a segurança `X-WB-Token` / `Host` / `Origin` / `Sec-Fetch-Site` e encerramento imediato ao fechar.

---

## [1.7.8] — 2026-12-26

### English
- **Native printer error popup:** Opens automatically on any tab (`Prepare`, `Preview`, `Device`, `Anycubic Cloud`) when MQTT reports a printer error, featuring 33 Anycubic error codes translated across all 9 languages, 60 s dedupe, per-session mute, and recent error history inside **Diagnostics → MQTT**.
- **Cancel-on-printer sync fix:** Fixed prints getting stuck as **Paused** while the printer was already **Live/Idle** after canceling on the printer touchscreen. Cancelled job IDs are now suppressed per printer (`30 min`) so stale cloud polling cannot resurrect them, and residual `paused`/`stopped` states clear cleanly while keeping temperatures live.
- **External spool (holder) option:** Added an **External spool (holder)** checkbox in the **Start Print** dialog for single-filament prints with no tool changes (all 9 languages). It auto-checks when all ACE slots are empty (e.g. ACE 2 Pro off) and sends `ams_info: null` so TPU prints cleanly from the holder.
- **China Mainland (`cn`) upload & connection fixes:** Fixed `HTTP 403 SignatureDoesNotMatch` on Huawei Cloud OBS / S3 V2 presigned PUT uploads by sending empty `Content-Type: ""` (and checking `q-header-list` for Tencent Cloud COS) while keeping `application/octet-stream` for SigV4. Added OBS/COS hosts to permissions, routed uploads and Agora handshake through `_urlopen_cloud()` with `seek(0)` on SSL retry, preserved disk preferences on `HS512` login, cleared old MQTT/job on region switch, and broadened CN phone/account identity parsing.
- **Unlimited drying persistence:** Saved active unlimited drying sessions to disk so restarting OrcaSlicer resumes auto-renewal automatically (every `30 min` or when remaining time hits `<= 30 min`), while safely clearing the session if the dryer already stopped (`status == 0`).

### Português (BR)
- **Popup nativo de erro da impressora:** Abre automaticamente em qualquer aba (`Preparar`, `Visualizar`, `Dispositivo`, `Anycubic Cloud`) com 33 códigos Anycubic traduzidos nos 9 idiomas, dedupe de `60 s`, opção de silenciar na sessão e histórico em **Diagnóstico → MQTT**.
- **Correção ao cancelar direto na impressora:** Corrigido o status preso em **Pausada** mesmo com a impressora **Ao vivo/Livre** após cancelar na tela da impressora. O plugin agora ignora o `project_id` cancelado por impressora (`30 min`), limpa estados residuais mantendo temperaturas e libera imediatamente um novo envio.
- **Carretel externo (suporte) no `Start Print`:** Nova opção para impressões de 1 filamento sem trocas (9 idiomas), auto-marcada quando todos os slots do ACE estão vazios (ex.: ACE 2 Pro desligado), enviando `ams_info: None` para imprimir TPU pelo suporte.
- **Pacote completo China Mainland (`cn`):** Corrigido `403 SignatureDoesNotMatch` no upload Huawei Cloud OBS / S3 V2 enviando `Content-Type: ""` (e checando `q-header-list` no Tencent Cloud COS), mantendo `application/octet-stream` no SigV4. Adicionados buckets OBS/COS às permissões, `_urlopen_cloud()` + `seek(0)` em upload/Agora, preservação de preferências no login `HS512`, limpeza de MQTT/job ao trocar região e campos extras de telefone/conta.
- **Persistência da secagem ilimitada:** Sessões ativas agora são salvas em disco e retomadas ao reiniciar o OrcaSlicer (renovando a cada `30 min` ou quando faltar `<= 30 min`), descartando com segurança se a secadora já tiver desligado (`status == 0`).

---

## [1.7.7] — 2026-12-24

### English
- **Device tab dashboard + Pricing:** `http://127.0.0.1:5766/` now serves the full dashboard (including Pricing and all 9 languages) inside OrcaSlicer's native `Device` tab via a per-session `X-WB-Token` shim with local `Host`/`Origin` checks, syncing slice/project events to both tabs.
- **ACE Pro refresh & polling fixes:** Fixed an early return in `renderFilaments()` blocking dryer/temp/humidity updates when slots were unchanged, merged partial MQTT `multiColorBox/report` packets preserving `slots`, lowered `REFRESH_INTERVAL` to `10 s` and focused auto-refresh to `12 s`, and cleared stale slot overrides on manual refresh.
- **Active-bridge post-slice filter:** Post-slice refresh now checks `print_host` via `orca.host.preset_bundle()` and refreshes only when targeting the local Workbench bridge (`127.0.0.1:5766` / `localhost:5766`). Pricing still tracks all printers.
- **ACE Pro dryer UX & NTC row:** Duration in hours (`0.5`–`24 h`), rounded integer NTC real temps without `(fw XX°C)`, continuous/unlimited drying (`60 min`, auto-renew every `30 min`), unified editable presets with **Restore defaults**, and dedicated **NTC Thermistor → Configure** sidebar row (zero scroll at `1280×720`).
- **China Mainland (`cn`) fixes:** Updated `cn` endpoints/permissions to `https://cloud-platform.anycubicloud.com` and `mqtt.anycubicloud.com:8883`, added direct `ProxyHandler({})` bypass for `cn`, phone fallback from `/user/profile/userInfo` for MQTT when `user_email` is empty, and manual `HS512` session JWT support (no memory reading).

### Português (BR)
- **Dashboard na aba Device + Precificação:** `http://127.0.0.1:5766/` agora serve o painel completo (com Precificador e 9 idiomas) na aba nativa **`Device`**, com token por sessão `X-WB-Token`, checagem de `Host`/`Origin` e sincronização de eventos nas duas abas.
- **ACE Pro sem Ctrl+R e polling mais rápido:** Corrigido early return em `renderFilaments()` que travava temperatura/umidade/secadora, merge de pacotes parciais `multiColorBox/report` preservando `slots`, `REFRESH_INTERVAL` em `10 s`, auto-refresh ativo em `12 s` e limpeza de overrides no refresh manual.
- **Filtro pós-fatiamento por ponte ativa:** Só atualiza após fatiar quando `print_host` da impressora ativa (`orca.host.preset_bundle()`) aponta para `127.0.0.1:5766` / `localhost:5766`. O precificador segue lendo qualquer impressora.
- **Secadora ACE Pro e linha NTC:** Duração em horas (`0.5`–`24 h`), temperaturas reais NTC inteiras sem `(fw XX°C)`, secagem contínua/ilimitada (`60 min`, renovação a cada `30 min`), presets unificados com **Restaurar padrões** e linha própria **Termistor NTC → Configurar** (sem rolagem em `1280×720`).
- **Correções China Mainland (`cn`):** Endpoints e permissões `cn` atualizados para `https://cloud-platform.anycubicloud.com` e `mqtt.anycubicloud.com:8883`, bypass de proxy com `ProxyHandler({})` em `cn`, fallback de telefone via `/user/profile/userInfo` no MQTT e suporte a JWT `HS512` colado manualmente (sem leitura de memória).

---

## [1.7.6] — 2026-12-22

### English
- **ACE Pro refresh, smart auto-refresh & post-slice sync:** Manual refresh now sends `multiColorBox/getInfo` over MQTT alongside `order_id 1206` before reloading printer and project state. Added silent auto-refresh (25 s when focused, 3 min in background, immediate on focus/tab return with debounce) and automatic background refresh right after slicing finishes (`GCodeExportFinished`).
- **Custom drying presets:** Added saved custom drying presets (name, temperature, duration) stored in `wb_prefs.json` directly inside the dryer modal, with quick click-to-fill and remove controls.
- **NTC 100K thermistor compensation (modded ACE Pro):** Added collapsible series resistor (`kΩ`, default `0`) and Beta (`K`, default `3950`) settings for modded ACE Pro units, converting temperatures bidirectionally between real and firmware values (displaying both when active). Zero impact on stock ACE Pro units. All new labels, placeholders, dynamic hints and backend messages are translated across all 9 languages.

### Português (BR)
- **Refresh do ACE Pro, auto-refresh inteligente e sincronização pós-slice:** O botão de atualizar agora envia `multiColorBox/getInfo` via MQTT junto com `order_id 1206` antes de recarregar impressora e projeto. Adicionado auto-refresh silencioso (25 s com a janela ativa, 3 min em segundo plano e imediato ao voltar para a aba) e atualização automática logo após concluir o fatiamento (`GCodeExportFinished`).
- **Presets personalizados de secagem:** Adicionado suporte a presets próprios salvos em `wb_prefs.json` (nome, temperatura e duração) direto no modal da secadora, com aplicação em 1 clique e botão para remover.
- **Compensação NTC 100K (ACE Pro modificado):** Adicionada seção recolhível com resistor em série (`kΩ`, padrão `0`) e coeficiente Beta (`K`, padrão `3950`) para conversão bidirecional exata entre temperatura real e temperatura do firmware (exibindo ambas quando ativo). Impacto zero em ACE Pro original. Todos os novos rótulos, placeholders, dicas dinâmicas e mensagens do backend estão traduzidos nos 9 idiomas.

---

## [1.7.5] — 2026-12-21

### English
- **Minimal filesystem permissions:** Removed legacy `~/Desktop` and `~/Documents` read permissions from `WATCH_ROOTS`. The plugin now requests read access only for `~/Downloads` (legacy `.gcode` fallback) and `AnycubicSlicerNext\log` (RS256 token auto-detection). All pricing data and PDF quotes continue stored inside OrcaSlicer's isolated plugin storage directory.

### Português (BR)
- **Permissões mínimas de sistema de arquivos:** Removidas as permissões legadas de leitura em `~/Desktop` e `~/Documents` de `WATCH_ROOTS`. O plugin agora solicita leitura apenas em `~/Downloads` (fallback legado de `.gcode`) e `AnycubicSlicerNext\log` (detecção automática de token RS256). Os dados e PDFs do precificador continuam salvos apenas no storage isolado do plugin no OrcaSlicer.

---

## [1.7.4] — 2026-12-21

### English
- **ACE Pro / ACE 2 Pro drying & live status fixes:** Publishes the official `multiColorBox/setDry` MQTT command (`status`, `target_temp`, `duration`, `remain_time: null`) via `STATE.mqtt_service` with REST fallback and triggers an immediate status refresh. Fixed MQTT `multiColorBox/report` merging so live drying status, temperature and humidity always update even when reports omit `slots`.
- **Full dynamic 9-language translation coverage:** Added 61 dynamic regex rules covering all 57 backend `%s`/`%d` status and error pop-ups (dryer, channels, homing, motion, temperatures, speed, camera light, build plate/nozzle, calibration, AI/assistance, login and cloud errors) plus 9-language window title and printer status warnings in the `Start Print` dialog.

### Português (BR)
- **Correções da secadora ACE Pro / ACE 2 Pro e atualização ao vivo:** Passa a enviar o comando oficial MQTT `multiColorBox/setDry` (`status`, `target_temp`, `duration`, `remain_time: null`) via `STATE.mqtt_service` com fallback REST e atualização imediata de status. Corrigido o merge de `multiColorBox/report` para que status de secagem, temperatura e umidade atualizem em tempo real mesmo quando o evento MQTT não traz `slots`.
- **Cobertura total de traduções dinâmicas nos 9 idiomas:** Adicionadas 61 regras dinâmicas cobrindo todas as 57 mensagens com `%s`/`%d` do backend (secadora, canais, movimento, temperaturas, velocidade, luz da câmera, placa/bico, calibração, IA/assistência, login e erros da nuvem) além de título e avisos de status de impressora nos 9 idiomas na janela `Iniciar impressão`.

---

## [1.7.3] — 2026-12-21

- PT-BR — Acesso ao precificador abaixo de Arquivos salvos, barra lateral compacta em janelas baixas e sincronização do idioma sem interromper a digitação.
- EN — Pricing access below Saved Files, compact sidebar on short windows, and language synchronization without interrupting typing.

## [1.7.2] — 2026-12-21

### English
- **English default & first-run language picker:** New installs now default to English with automatic browser-language detection and a compact first-run 9-language picker modal. Existing users keep their saved language.
- **Cloud Region selector (Global / China Mainland):** Added a region selector in the sign-in panel switching REST and MQTT endpoints between `cloud-universe.anycubic.com` / `mqtt-universe.anycubic.com` (`IS_CN=0`) and `cloud-universe.anycubic.cn` / `mqtt-universe.anycubic.cn` (`IS_CN=1`).
- **Complete 9-language translation audit:** Added `[placeholder]` translation loop, translated the full sign-in panel (`#signinBlock`, including Region label and token guide), filled 109 missing `I18N_EXTRA` keys, replaced all hardcoded `Skip Objects` ternaries, translated all 37 static backend status/error messages across all 9 languages and updated `showNotice` + `localStorage` initialization for all 9 languages.

### Português (BR)
- **Inglês padrão e seletor inicial de idioma:** Novas instalações agora iniciam em inglês com detecção automática do idioma do sistema e um popup compacto na 1ª abertura com os 9 idiomas. Usuários antigos mantêm o idioma salvo.
- **Seletor de Região da Nuvem (Global / China Mainland):** Adicionado seletor no painel de login alternando os endpoints REST e MQTT entre `cloud-universe.anycubic.com` / `mqtt-universe.anycubic.com` (`IS_CN=0`) e `cloud-universe.anycubic.cn` / `mqtt-universe.anycubic.cn` (`IS_CN=1`).
- **Auditoria completa de traduções nos 9 idiomas:** Adicionado loop de tradução para `[placeholder]`, traduzido todo o painel de login (`#signinBlock`, incluindo label Região e ajuda manual), preenchidas 109 chaves faltantes em `I18N_EXTRA`, substituídos todos os ternários fixos do *Pular peças*, traduzidas todas as 37 mensagens estáticas de erro/status do backend nos 9 idiomas e ajustados `showNotice` e `localStorage` para todos os 9 idiomas.

---

## [1.7.1] — 2026-12-21

### English
- **SSL fix:** Use `certifi` CA bundle when available and add an automatic fallback if `CERTIFICATE_VERIFY_FAILED` occurs on HTTPS requests to Anycubic Cloud (fixes connection errors on Windows 10 systems with outdated root certificates or macOS embedded Python).
- **ACE Pro / ACE 2 Pro polish:** Auto-detect ACE Pro (max 55°C) vs ACE 2 Pro (max 65°C), display real humidity (%) only when reported (> 0%), separate material presets (PLA 45°C 4h, PETG 55°C 6h, TPU 50°C 6h, ABS/ASA 55°C or 65°C 8h), align dryer modal layout and translate dynamic dryer status labels across all 9 languages.

### Português (BR)
- **Correção SSL:** Usa o pacote de certificados `certifi` quando disponível e adiciona fallback automático caso ocorra `CERTIFICATE_VERIFY_FAILED` nas requisições HTTPS para a Anycubic Cloud (resolve falhas de conexão no Windows 10 com certificados raiz desatualizados ou Python embutido do macOS).
- **Refino ACE Pro / ACE 2 Pro:** Detecção automática entre ACE Pro (máx. 55°C) e ACE 2 Pro (máx. 65°C), exibição de umidade (%) apenas quando reportada (> 0%), presets separados por material (PLA 45°C 4h, PETG 55°C 6h, TPU 50°C 6h, ABS/ASA 55°C ou 65°C 8h), alinhamento do modal da secadora e tradução dos rótulos dinâmicos nos 9 idiomas.

---

## [1.7.0] — 2026-12-19

### English

- **Print pricing and PDF quotes.** Turn sliced plates into a price per finished product. Review time, material costs by filament, estimated purge, machine costs, labor and packaging.
- Set batch sizes, account for surplus units and compare target margins with manual prices.
- Create branded quotes with payment details and material care tips. Export PDF or image files, or copy text for WhatsApp.
- Reopen quotes and revisions from local history. Automatic backups are stored outside the plugin code folder. New projects start with a clean estimate, with recovery of the previous draft.
- **ACE Pro.** Added drying controls on supported units and more filament choices. Availability depends on the hardware and firmware.
- The pricing interface supports nine languages. Check your currency and local rates before quoting. Changing currency does not convert amounts.

### Português (BR)

- **Precificação e orçamentos em PDF.** Calcule o preço por produto pronto a partir das placas fatiadas. Confira o tempo, o custo por filamento, a estimativa de purga, a máquina, a mão de obra e a embalagem.
- Configure lotes, trate excedentes e compare a margem desejada com a margem de um preço manual.
- Personalize propostas com sua marca, pagamento e cuidados por material. Exporte em PDF ou imagem e copie o texto para WhatsApp.
- Consulte orçamentos e revisões no histórico local. Os backups automáticos ficam fora da pasta do código. Novos projetos começam com um orçamento vazio e permitem recuperar o rascunho anterior.
- **ACE Pro.** Controles de secagem em unidades compatíveis e mais opções de filamento. A disponibilidade depende do equipamento e do firmware.
- A precificação está disponível em nove idiomas. Confira a moeda e os custos locais antes de emitir a proposta. A troca de moeda não converte valores.

## [1.6.14] — 2026-12-18

### Português (PT-BR)
- Removidas as divisórias entre os painéis do dashboard para uma interface mais limpa nos temas claro e escuro.

### English
- Removed dashboard panel dividers for a cleaner interface in both light and dark themes.

## [1.6.13] — 2026-12-16
### Português (PT-BR)
- **Estimativa de purga multicor + Total real na janela "Iniciar impressão":**
  - Em impressões multicor, o plugin agora conta automaticamente as trocas de ferramenta (`T<n>`) no G-code, cruza com a `flush_volumes_matrix` e a densidade do filamento, e exibe **`Purga est.: +X,X g (N trocas) · Total: Y,Y g`** logo abaixo do peso do filamento (traduzido nos 9 idiomas e validado na balança).

### English
- **Estimated multicolor purge + real total filament in the "Start Print" dialog:**
  - For multicolor prints, the plugin now counts every `T<n>` toolchange in the G-code, multiplies by the `flush_volumes_matrix` and filament density, and displays **`Est. purge: +X.X g (N swaps) · Total: Y.Y g`** right below the filament weight (translated across all 9 languages and scale-verified).

## [1.6.12] — 2026-12-15
### Português (PT-BR)
- **Correção de contraste no Tema Claro (Light Mode):**
  - Corrigido o seletor de idioma (`PT-BR` / `English` etc.) na barra lateral para exibir texto escuro sobre fundo branco com contraste nítido.
  - Reforçadas as bordas, divisórias, textos secundários (`--border`, `--border-subtle`, `--fg-secondary`, `--fg-muted`) e a legibilidade de botões desabilitados no Tema Claro.

### English
- **Light Mode contrast fixes:**
  - Fixed the language selector dropdown in the left sidebar so it renders crisp dark text on a white surface.
  - Strengthened borders, dividers, secondary/muted text tokens, and disabled button legibility in Light Mode.

## [1.6.11] — 2026-12-15
### Português (PT-BR)
- **Refinamento completo de UI/UX (Dark & Light):**
  - Nova hierarquia de superfícies, tokens `--surface-2` e `--ok` definidos, barra lateral mais limpa com linhas planas e divisória horizontal perfeitamente alinhada com o painel inferior.
  - Botões secundários (`ghost`) discretos e legíveis em ambos os temas, controles segmentados unificados, ícones vetoriais SVG consistentes (D-pad, eixo Z, chevrons e modais) e layout responsivo em 2 colunas até `900px`.
- **Tradução completa do aviso da câmera nos 9 idiomas:** corrigidas as partes do texto em volta de `Iniciar` no placeholder da câmera para `es`, `de`, `fr`, `it`, `zh`, `ru` e `ja`.

### English
- **Refined UI/UX redesign (Dark & Light themes):**
  - Cleaner surface hierarchy, added missing `--surface-2` and `--ok` tokens, flatter left sidebar rows with pixel-aligned horizontal divider across the bottom strip.
  - Quieter, legible secondary (`ghost`) buttons in both themes, unified segmented controls, consistent drawn SVG icons (D-pad, Z-axis, chevrons, modals), and 2-column responsive layout down to `900px`.
- **Complete 9-language camera placeholder translation:** fixed the split text segments around `Start` in the camera placeholder for `es`, `de`, `fr`, `it`, `zh`, `ru`, and `ja`.

## [1.6.10] — 2026-12-14
### Português (PT-BR)
- **Volumes de purga multicor (`Flushing volumes`) 100% funcionais pela Anycubic Cloud na Kobra X (e impressoras ACE):**
  - Empacotamento automático de arquivos multicor em **`.gcode.3mf`** (`Metadata/plate_1.gcode`, `.md5`, `.metadata`, `project_settings.config`, `slice_info.config`) com modelo de impressora e bico dinâmicos (compatível com Kobra X, Kobra 3, Kobra 3 Max, Kobra S1 e S1 Max) e fallback seguro para `.gcode`.
  - Injeção completa dos metadados de purga do Anycubic Slicer Next (`; paint_info`, `; project_info` com matriz `N×N` intacta, `; flush_multiplier_calculate_by_acnext: 1`, `; test_mode: 0`, `; flush_multiplier_any = 1`, `; flush_volumes_chan_multipliers`, `; flush_volumes_chan_multipliers_str` e `; printer_flush_multiplier = 1`) — validado na balança igualando exatamente a purga do Anycubic Slicer Next e eliminando manchas em trocas de cor (ex.: Marrom → Branco).
- **Auto-detecção da luz da câmara na Kobra S1 / S1 Max:**
  - O plugin agora captura automaticamente o `type` real reportado pela impressora no evento MQTT `light/report` e aplica fallback multi-tipo `(3, 2, 1)` quando necessário, permitindo ligar/desligar a luz da câmara diretamente pelo botão do Workbench.

### English
- **Full multicolor `Flushing volumes` support over Anycubic Cloud on Kobra X (and ACE printers):**
  - Automatically wraps multicolor prints into a native **`.gcode.3mf`** bundle (`Metadata/plate_1.gcode`, `.md5`, `.metadata`, `project_settings.config`, `slice_info.config`) with dynamic printer model and nozzle metadata (supporting Kobra X, Kobra 3, Kobra 3 Max, Kobra S1, and S1 Max) plus automatic fallback to `.gcode`.
  - Injects the complete Anycubic Slicer Next flush metadata set (`; paint_info`, full `N×N` `; project_info`, `; flush_multiplier_calculate_by_acnext: 1`, `; test_mode: 0`, `; flush_multiplier_any = 1`, `; flush_volumes_chan_multipliers`, `; flush_volumes_chan_multipliers_str`, and `; printer_flush_multiplier = 1`) — scale-verified to match Anycubic Slicer Next purge weight and eliminate dark-to-white color bleeding.
- **Kobra S1 / S1 Max chamber light auto-detection:**
  - Automatically captures the printer's exact light `type` ID from MQTT `light/report` payloads and sends multi-type fallback `(3, 2, 1)` when unknown so the chamber light toggle button works natively on Kobra S1 / S1 Max.

## [1.6.9] — 2026-12-13
### Português (PT-BR)
- **Correção definitiva dos volumes de purga (`Flushing volumes`) do OrcaSlicer na Kobra X:**
  - O plugin agora lê `flush_multiplier`, `flush_volumes_matrix` e `flush_volumes_vector` do `.gcode` gerado pelo OrcaSlicer e injeta automaticamente no cabeçalho `; project_info = ...` e `; flush_multiplier_calculate_by_acnext: 1` (o formato exato lido pelo firmware da Kobra X), fazendo a tabela de purga do OrcaSlicer funcionar de verdade e eliminando manchas em trocas de cor.

### English
- **Definitive fix for OrcaSlicer `Flushing volumes` on Kobra X:**
  - The plugin now reads `flush_multiplier`, `flush_volumes_matrix`, and `flush_volumes_vector` from OrcaSlicer G-code and automatically injects `; project_info = ...` and `; flush_multiplier_calculate_by_acnext: 1` into the header (matching Anycubic Slicer Next), so the Kobra X firmware respects OrcaSlicer's custom purge table and prevents color bleeding.

## [1.6.8] — 2026-12-13
### Português (PT-BR)
- **Tradução completa da janela "Iniciar impressão" nos 9 idiomas:**
  - Título da janela (`Iniciar impressão — Anycubic Cloud`) agora traduz automaticamente para o idioma ativo.
  - Dropdown dos canais (`Channel X — PLA`) e tooltip agora traduzem `Channel` / `Empty` para todos os 9 idiomas.

### English
- **Complete 9-language translation for the "Start Print" dialog:**
  - Dialog window title (`Start Print — Anycubic Cloud`) now translates automatically to the active language.
  - Channel dropdown options (`Channel X — PLA`) and tooltips now translate `Channel` / `Empty` across all 9 languages.

## [1.6.7] — 2026-12-13
### Português (PT-BR)
- **Suporte completo a 9 idiomas:** Português (PT-BR), English, Español, Deutsch, Français, Italiano, 中文 (Chinês), Русский (Russo) e 日本語 (Japonês), incluindo textos fixos, modais (Calibração, Detecção IA, Assistência, Arquivos, Mesa/Bico), tooltips, placeholders, textos dinâmicos e notificações (toasts) do backend.
- **Tema Claro/Escuro persistente:** o tema escolhido agora é salvo em `wb_prefs.json` e restaurado automaticamente ao reabrir o OrcaSlicer.
- **Luz da câmera na Kobra S1 / S1 Max:** corrigido o envio do comando `order 1233` priorizando `type: 1` (luz da câmara) em modelos Kobra S1 / S1 Max.
- **Contraste e bordas dos botões:** botões secundários (`ghost`) e de ação destrutiva (`danger`) agora possuem fundo e borda visíveis em ambos os temas (Claro e Escuro), sem depender de hover.

### English
- **Full 9-language support:** Português (PT-BR), English, Español, Deutsch, Français, Italiano, 中文 (Chinese), Русский (Russian), and 日本語 (Japanese), covering all UI text, modals (Calibration, AI Detection, Print Assist, Files, Bed/Nozzle), tooltips, placeholders, dynamic strings, and backend toast notifications.
- **Persistent Light/Dark theme:** selected theme is now saved to `wb_prefs.json` and automatically restored when relaunching OrcaSlicer.
- **Kobra S1 / S1 Max chamber light fix:** prioritized `order 1233` with `type: 1` (chamber light) on Kobra S1 / S1 Max printers.
- **Button contrast & borders:** sidebar/secondary (`ghost`) and danger buttons now have clear borders and background contrast in both Dark and Light themes without requiring hover.

## [1.6.6] — 2026-12-12
### Português (PT-BR)
- **API Key da ponte 100% automática entre múltiplos PCs e atualizações:**
  - A `bridge_api_key` agora é derivada automaticamente da conta Anycubic logada (`user_id` privado + `email`) e persistida em `bridge.key` fora da pasta da versão, mantendo a mesma chave em todos os notebooks/PCs logados na mesma conta e sobrevivendo a todas as atualizações do plugin.
  - Retrocompatível: o servidor local continua aceitando também a chave anterior da máquina/configuração sem quebrar perfis já configurados.

### English
- **Automatic cross-device & update-proof Bridge API Key:**
  - `bridge_api_key` is now automatically derived from the signed-in Anycubic account (private `user_id` + `email`) and persisted to a version-independent `bridge.key`, so every PC signed into the same account shares the same key seamlessly across OrcaCloud profile syncs and plugin updates.
  - Backward-compatible: the local bridge still accepts previously configured machine/config keys without breaking existing setups.

## [1.6.5] — 2026-12-12
### Português (PT-BR)
- **Correção definitiva do travamento (self-deadlock) no modal "Pular peças":**
  - Corrigido self-deadlock em `_wb_query_skip_objects_impl()` que chamava `_lookup_skip_geometry()` dentro de `with _wb_skip_lock:` (um `threading.Lock()` não-reentrante), congelando o OrcaSlicer inteiro e impedindo a consulta `/work/gcode/info` sempre que havia uma impressão ativa.
  - `_lookup_skip_geometry()` movido para fora do bloco de lock e `_wb_skip_lock` alterado para `threading.RLock()`.

### English
- **Definitive fix for OrcaSlicer freeze (self-deadlock) in "Skip objects" modal:**
  - Fixed a self-deadlock in `_wb_query_skip_objects_impl()` caused by calling `_lookup_skip_geometry()` while holding non-reentrant `_wb_skip_lock` (`threading.Lock()`), which blocked `/work/gcode/info` and froze the OrcaSlicer UI thread whenever a print was active.
  - Moved `_lookup_skip_geometry()` outside the lock block and switched `_wb_skip_lock` to `threading.RLock()`.

## [1.6.4] — 2026-12-11
### Português (PT-BR)
- **Correção do travamento do OrcaSlicer ao abrir/atualizar "Pular peças" em Inglês:**
  - Desconectado o `MutationObserver` (`_langObs.disconnect()`) durante `applyDashboardLang()` para impedir loop infinito de tradução quando o modal `Skip objects on plate` cria elementos SVG/DOM no modo `English`.
  - Incluído `skipObjectsModal` em `closeAllModals()`, adicionado fechamento ao clicar fora do modal e otimizada a consulta de peças (`timeout=5s`, sem `get_projects` redundante).

### English
- **Fixed OrcaSlicer freeze when opening/refreshing "Skip objects" in English mode:**
  - Disconnected `MutationObserver` (`_langObs.disconnect()`) during `applyDashboardLang()` to prevent a microtask/rAF translation loop when the `Skip objects on plate` modal updates SVG/DOM nodes.
  - Added `skipObjectsModal` to `closeAllModals()`, added backdrop click-to-close, and optimized object query timeouts.

## [1.6.3] — 2026-12-11
### Português (PT-BR)
- **Estabilidade do modal "Pular peças" e suporte a impressões da Nuvem:**
  - Adicionado cache de renderização (`lastSkipRenderKey`) no modal para evitar reconstrução do DOM/SVG a cada segundo e eliminar travamentos do OrcaSlicer ao clicar em Atualizar.
  - Adicionada trava contra consultas simultâneas (`_skip_query_in_flight`), debounce no botão Atualizar e consulta MQTT não-bloqueante.
  - Adicionado fallback de detecção de peças para arquivos iniciados direto da Nuvem (`file_id`, busca em `cloud` files e `source_info.models` via MQTT `PrintStart`).

### English
- **Skip Objects modal stability & Cloud print support:**
  - Added render memoization (`lastSkipRenderKey`) so the modal only redraws the SVG/DOM when data actually changes, fixing OrcaSlicer UI freezes on Refresh.
  - Added concurrency guard (`_skip_query_in_flight`), Refresh button debounce, and non-blocking MQTT skip query.
  - Added object detection fallback for prints started directly from Anycubic Cloud (`file_id`, cloud file lookup, and `source_info.models` from MQTT `PrintStart`).

## [1.6.2] — 2026-12-11
### Português (PT-BR)
- **Mapa Interativo 2D da Mesa no Modal "Pular peças":**
  - Layout em duas colunas igual ao oficial: prévia 2D da mesa à esquerda com todas as peças desenhadas a partir de `EXCLUDE_OBJECT_DEFINE` (`POLYGON`/`CENTER`) extraídos no envio do G-code.
  - Ao passar o mouse sobre qualquer peça na lista (ou direto na mesa), o contorno correspondente acende em **tracejado laranja** em tempo real; clicar na peça na mesa também seleciona/desmarca para pular.
  - Adicionado botão **`Limpar tudo`** e fallback visual para a miniatura `img` da placa quando o job vier da nuvem/USB sem geometria local.

### English
- **Interactive 2D Plate Map in "Skip objects" Modal:**
  - Two-column layout: interactive 2D build plate preview on the left rendering all parts from `EXCLUDE_OBJECT_DEFINE` (`POLYGON`/`CENTER`) captured during G-code upload.
  - Hovering over a list item (or directly over a part on the plate) highlights its exact contour with an **orange dashed outline**; clicking a part on the plate toggles selection.
  - Added **`Clear all`** button and cloud thumbnail fallback when a job starts from Cloud/USB without local geometry.

## [1.6.1] — 2026-12-11
### Português (PT-BR)
- **Correção crítica (`build_status`):** corrigido `NameError: name 'pid' is not defined` introduzido na v1.6.0 que impedia o envio do status inicial (travando a tela em *"Verificando conta..."*), além de ajustar o rótulo bilíngue do botão no modal de Pular Peças.

### English
- **Hotfix (`build_status`):** fixed `NameError: name 'pid' is not defined` introduced in v1.6.0 that blocked the initial status payload (leaving the dashboard stuck on *"Checking account..."*), and fixed the bilingual button label in the Skip Objects modal.

## [1.6.0] — 2026-12-11
### Português (PT-BR)
- **Pular Peças Individuais na Mesa (Skip / Exclude Objects):**
  - Novo botão **`Pular peças`** no card **Tarefa de impressão** (habilitado durante impressões ativas).
  - Ao abrir o modal, o plugin consulta automaticamente as peças da placa via `/work/gcode/info` (`plate_info.part.object_name`) e sincroniza em tempo real as peças já puladas via MQTT (`skip/query_obj` -> `skip/report`).
  - Permite selecionar uma ou várias peças individuais e enviar o comando oficial Anycubic Cloud (`sendOrder` `order_id: 1238`, `objects_skip_parts`) com confirmação, exibindo badge **`Pulada`** nas peças já excluídas.

### English
- **Skip Individual Objects on Plate (Exclude Objects):**
  - Added **`Skip objects`** button in the **Print Task** card (enabled during active prints).
  - Automatically fetches plate object names via `/work/gcode/info` (`plate_info.part.object_name`) and queries live skipped parts via MQTT (`skip/query_obj` -> `skip/report`).
  - Lets you select one or multiple individual objects and send the official Anycubic Cloud skip command (`sendOrder` `order_id: 1238`, `objects_skip_parts`) with confirmation, marking already-skipped parts with a **`Skipped`** badge.

## [1.5.10] — 2026-12-09
### Português (PT-BR)
- **Placa de impressão e bico independentes por máquina:**
  - `plate_type`, `last_calibrated_plate`, `nozzle_id` e `nozzle_label` agora ficam salvos individualmente por impressora (`per_printer[printer_id]` em `wb_prefs.json`). Trocar a placa na **ZERO2** para **PEI Lisa** não altera mais a placa **PEI Texturizada** configurada na **ZERO1**.
  - Adicionados `hotbed_settings` e `hardware_settings` ao objeto mantido em `select_printer()`.

### English
- **Per-printer build plate and nozzle persistence:**
  - `plate_type`, `last_calibrated_plate`, `nozzle_id`, and `nozzle_label` are now stored per printer ID (`per_printer[printer_id]` in `wb_prefs.json`). Changing the build plate on one machine no longer overwrites the other machine's plate or nozzle setting.
  - Preserved `hotbed_settings` and `hardware_settings` in `select_printer()`.

## [1.5.9] — 2026-12-09
### Português (PT-BR)
- **Sincronização real da placa sem calibração forçada:**
  - `_sync_plate_from_printer()` agora lê `hotbed_settings.material` (`1 = PEI Texturizada`, `2 = PEI Lisa / Transfer`, `3 = Low-Temp / Fria`) direto do status da Kobra X e atualiza `plate_type` e `last_calibrated_plate` automaticamente sem disparar Auto Leveling.
  - Adicionado checkbox **`Iniciar Auto Leveling após trocar (desmarque se já está calibrada na máquina)`** no modal de placa: vem marcado por padrão ao selecionar uma placa diferente, podendo ser desmarcado caso a placa já esteja calibrada na máquina.

### English
- **Real build plate sync without forced calibration:**
  - `_sync_plate_from_printer()` now reads `hotbed_settings.material` (`1 = Textured PEI Plate`, `2 = Smooth PEI Plate`, `3 = Cool Plate`) directly from the Kobra X status and updates `plate_type` and `last_calibrated_plate` automatically without triggering Auto Leveling.
  - Added **`Start Auto Leveling after switching (uncheck if already calibrated on machine)`** checkbox in the Build Plate modal: checked by default when selecting a different plate, and can be unchecked if already calibrated.

## [1.5.9] — 2026-12-09
### Português (PT-BR)
- **Correção da API Key com múltiplas impressoras:**
  - `_authorized()` agora aceita tanto a `bridge_api_key` salva no `config.json` quanto a chave derivada determinística da máquina (`_derive_bridge_api_key()`), evitando erro de API key inválida ao abrir o OrcaSlicer ou alternar entre perfis de duas impressoras.

### English
- **Multi-printer API Key fix:**
  - `_authorized()` now accepts both the `bridge_api_key` saved in `config.json` and the deterministic machine-derived key (`_derive_bridge_api_key()`), preventing invalid API key prompts when switching between multiple printer profiles in OrcaSlicer.

## [1.5.8] — 2026-12-09
### Português (PT-BR)
- **Sincronização automática da placa de impressão com a impressora:**
  - O plugin agora lê `hotbed_settings.material` diretamente do status da impressora na nuvem (`1 = PEI Texturizada`, `2 = PEI Lisa / Alta Temp.`, `3 = Low-Temp / Fria`) e atualiza automaticamente a placa exibida na barra lateral quando você troca a placa direto na máquina.
  - Adicionado suporte a `"High Temp Plate"` em `PLATE_LABELS` e no mapeamento de placas.
- **Conversor MakerWorld → Anycubic (`v1.0.0`):**
  - Adicionado suporte automático ao **Modo Claro** (`@media (prefers-color-scheme: light)`) do OrcaSlicer.

### English
- **Automatic build plate sync from printer:**
  - The plugin now reads `hotbed_settings.material` directly from the printer cloud status (`1 = Textured PEI Plate`, `2 = Smooth / High-Temp PEI Plate`, `3 = Cool Plate`) and automatically updates the sidebar plate label when changed on the machine.
  - Added `"High Temp Plate"` support to `PLATE_LABELS` and `plate_map`.
- **MakerWorld → Anycubic Converter (`v1.0.0`):**
  - Added automatic **Light Mode** (`@media (prefers-color-scheme: light)`) support for OrcaSlicer.

## [1.5.7] — 2026-12-08
- **Correção nas placas de impressão (barra lateral e modal):**
  - Padronizados os nomes das 3 placas no modal *Configurações da mesa aquecida* para **`PEI Texturizada`**, **`Low-Temp / Fria`** e **`PEI Lisa / Transfer`** (com tradução automática para inglês quando o idioma está em `English`).
  - Corrigido o comportamento em que o `bed_type`/`nozzle_label` do preview da tarefa na nuvem sobrescrevia a placa/bico configurados pelo usuário na barra lateral.

## [1.5.6] — 2026-12-08
- **Correções de tradução (PT-BR ↔ English):**
  - Corrigido o rótulo de temperatura alvo do bocal e da mesa (`Alvo 215°C` / `Alvo 65°C` → `Target 215°C` / `Target 65°C`) quando o idioma está em inglês.
  - Traduzidas as etapas dinâmicas ao iniciar a impressão com temperatura ou canal (`Aquecendo bocal (...)`, `Resfriando bocal (...)`, `Aquecendo mesa (...)`, `Resfriando mesa (...)`, `Secando filamento (...)`, `Alimentando/Retraindo ACE X · Canal Y` e `Em andamento`).

## [1.5.5] — 2026-12-05
- **Controle preciso de Ventoinha (0% a 100%):** adicionado slider contínuo (`0–100%`) acompanhado de campo numérico e botão **Definir / Set** (mantendo os atalhos `0%`, `50%`, `100%`).
- **Persistência entre atualizações do Orca Cloud:** login, impressora selecionada e preferências (incluindo *Nivelamento da mesa* no modal *Iniciar impressão*) agora ficam salvos em `plugin_data` e espelhados no `config.json` nativo do OrcaSlicer.
- **Tradução English 100% completa:** observador de DOM ao vivo (`MutationObserver`), descrição de detecção de correia em *Print Assistance*, tempos estimados em *Calibration*, todos os tooltips do *Move Axis* (incluindo *Home all axes*, *Home X & Y*, *Home Z*), etapas de impressão e mensagens do backend.
- **Suporte ampliado a múltiplas impressoras e modelos (ACE Pro):** até 8 canais (2× ACE Pro) com edição de canais 5–8 na 2ª unidade, exibição de status da secadora ACE Pro (`drying_status`) quando disponível, suporte a impressoras sem ACE (carretel externo) e isolamento de estado por impressora.
- **Correções:** auditoria de tipos (`get_config()` retornando `dict`), normalização de IDs `str(id)` e `_active_page_ref` em carregamento lazy.

## [1.5.4] — 2026-12-05
- **Tradução completa para English no painel, tooltips e janela Start Print:**
  - `applyDashboardLang` agora roda ao final de `render()` e também traduz todos os atributos `title` (hover tooltips), corrigindo `Light`, `Printing`, `In progress`, `Target 230°C`, `3s ago`, `0.4mm Hardened Steel`, mensagem da câmera desligada e tooltips de mesa/bico/nuvem.
  - `_show_start_print_dialog` agora envia `prefs.language` e usa o título nativo `Start Print — Anycubic Cloud`, traduzindo 100% da janela de confirmação de impressão e seus tooltips para inglês quando `English` está selecionado.

## [1.5.3] — 2026-12-05
- **Correção crítica de sintaxe JS no `applyDashboardLang`:** corrigido escape de aspas simples (`&#39;`) na tradução do comando macOS dentro do card de login, que impedia a execução do `<script>` do painel e mantinha o status preso em *"Verificando conta..."*.

## [1.5.2] — 2026-12-05
- **Tradução completa do card de login guiado (`PT-BR` ↔ `English`):** o novo card de login na aba *Anycubic Cloud* (título, botão de auto-detecção, instruções passo a passo, placeholder e guia manual Windows/macOS) agora acompanha automaticamente o seletor de idioma.

## [1.5.1] — 2026-12-05
- **Detecção automática de token RS256 aprimorada (macOS v2.0.0.7+, Windows e Linux):**
  - `_find_anycubic_log_token()` agora varre arquivos `*.log*` (incluindo `.log.0`, `.log.1`, etc.) e `*.txt`, além de fallback em arquivos `.conf`/`.json` da pasta do Anycubic Slicer Next.
  - `_token_from_log_text()` agora aceita tokens RS256 tanto em `id_token=...` quanto em JSON/texto bruto e seleciona sempre o token **mais recente** do arquivo.
- **Login guiado para iniciantes direto na aba `Anycubic Cloud`:**
  - Novo card de login com botão **Detectar automaticamente (Anycubic Slicer Next)** em 1 clique, campo direto para colar o token RS256 (ou linha do log) e tutorial expansível passo a passo para Windows e macOS.
  - Guia detalhado de login para iniciantes (Windows e macOS) adicionado ao `README.md` e à aba `Configuração`.

## [1.5.0] — 2026-12-04
- **Seletor de idioma Português (BR) / English:**
  - Novo botão **Idioma / Language (`PT-BR` ↔ `English`)** no rodapé da barra lateral esquerda, salvo de forma persistente em `wb_prefs.json`.
  - Tradução instantânea em toda a interface do Workbench (painel principal, câmera, gestão de 4 canais, controles térmicos/eixos, modais de *Arquivos salvos*, *Assistência*, *Detecção IA*, *Calibração*, *Placa*, *Bocal* e *MQTT*) e também na janela **Iniciar impressão / Start Print**.

## [1.4.2] — 2026-12-03
- **Contabilização completa de filamento, camadas e dimensões no histórico Anycubic Cloud:**
  - Adicionado `_ensure_anycubic_gcode_metadata()` antes do upload para a nuvem: quando o `.gcode` vem do OrcaSlicer sem os blocos finais nativos do Anycubic Slicer Next, o plugin anexa automaticamente `; total filament used [g]`, `; ams_info = begin / ; paint_info = [...] / ; ams_info = end` e `; statistics = begin` (`used_filament`, `print_time`, `model_size` e `total_layers`).
  - Corrige o histórico de impressão exibindo `Consumo estimado: 0,0 g`, `Camadas: 0` e dimensões ausentes nos envios feitos pelo OrcaSlicer.

## [1.4.1] — 2026-12-03
- **Miniaturas 3D das peças na lista de arquivos salvos:**
  - Miniaturas ampliadas (`54x54px`, `object-fit: contain`) com cruzamento automático por nome entre a memória interna da impressora/USB, o histórico de projetos da Anycubic Cloud (`getProjects`), os arquivos da Nuvem (`/work/index/files`) e cache local persistente (`wb_thumbs.json`) das prévias extraídas nos envios pelo OrcaSlicer.
  - Fallback automático para ícone 3D isométrico quando a peça ainda não possui miniatura conhecida ou se a imagem falhar.

## [1.4.0] — 2026-12-03
- **Gerenciador de Arquivos Salvos (Impressora, Pendrive USB e Nuvem 2 GB):**
  - Novo botão **Arquivos salvos** na barra lateral esquerda (*Info do dispositivo*) abrindo o modal com abas **Impressora**, **Pendrive (USB)** e **Nuvem (2 GB)**.
  - **Listagem em tempo real:** memória interna da impressora (`order_id=103` + MQTT `file/listLocal`), pendrive USB (`order_id=101` + MQTT `file/listUdisk`) e nuvem Anycubic (`POST /work/index/files` + consumo da cota via `/work/index/getUserStore`).
  - **Impressão direta sem refatiar:** botão **Imprimir** com confirmação inline e checkboxes de pré-impressão (*Nivelamento*, *Ressonância*, *Timelapse* e *Fluxo*) suportando `filetype=1` (Local), `filetype=2` (USB) e `file_id` (Nuvem), bloqueando automaticamente se a impressora já estiver imprimindo ou offline.
  - **Exclusão segura:** botão **Excluir** com confirmação inline para apagar arquivos antigos da memória interna (`order_id=104`), USB (`order_id=102`) ou Nuvem (`/work/index/delFiles`).
  - Filtro de busca instantâneo por nome de arquivo.

## [1.3.11] — 2026-12-03
- **Mapeamento de filamentos colorido estilo Anycubic Slicer Next:** na janela **Iniciar impressão**, em vez de colorir apenas a bolinha ao lado do seletor, a caixa inteira do canal selecionado (`.map-bottom` + `<select>`) e as opções do dropdown agora assumem a cor do filamento do canal escolhido, com contraste automático de texto (escuro em cores claras, branco em cores escuras) e divisória sutil entre o filamento do projeto e o canal da impressora.

## [1.3.10] — 2026-12-03
- **Disparo garantido do auto-updater no primeiro `poll`:** além de `on_load()`, o `check_for_updates_async(manual=False)` agora também é acionado automaticamente no primeiro ciclo de `poll` da aba *Anycubic Cloud* (protegido por flag de sessão `_auto_update_started`), garantindo que atualizações sejam verificadas mesmo quando o OrcaSlicer constrói a página em modo *lazy* sem chamar `on_load()`.

## [1.3.9] — 2026-12-03
- **Correção definitiva de envio multi-impressora (fim do erro HTTP 409 falso):**
  - Quando a confirmação **Iniciar impressão** está ativa e há outra impressora online livre na conta, o upload pelo OrcaSlicer não é mais bloqueado pelo status ocupado da impressora exibida no painel.
  - Isolamento completo de estado por impressora: `select_printer()` agora limpa payloads MQTT antigos (`print_payload`, `status_payload`, `last_message_ts`, `mqtt_printer_id`), `MqttService` descarta mensagens de conexões antigas e o período de carência pós-início (`_wb_print_started_by_printer`) passou a ser rastreado por `printer_id` em vez de uma única variável global.
  - `_print_in_progress()` e `start_print()` agora validam MQTT e projetos ativos exclusivamente da impressora de destino (`str(id)`), evitando que uma impressão na Impressora 01 bloqueie a Impressora 02.
  - A janela **Iniciar impressão** agora exibe o status real de cada máquina (`Online`, `Imprimindo`, `Offline`), pré-seleciona automaticamente uma impressora livre caso a atual esteja imprimindo/offline, mostra aviso inline se o usuário selecionar uma ocupada e troca automaticamente a impressora no Workbench ao confirmar o envio.

## [1.3.8] — 2026-12-02
- **Controle de armazenamento na nuvem (cota de 2 GB):**
  - Por padrão, os G-codes enviados pelo OrcaSlicer agora usam `is_temp_file=1` e `is_delete_file=1` (não ocupando o espaço de 2 GB da nuvem Anycubic).
  - Adicionado botão rápido **`Nuvem (2 GB): Não salvar / Salvar`** no rodapé lateral e checkbox **`Manter arquivo na nuvem (cota 2 GB)`** no popup *Iniciar impressão*.

## [1.3.7] — 2026-12-02
- **Correção crítica de escopo (`67fad41`):** ajustado o escopo de `_show_start_print_dialog`, restaurando todos os métodos da página `AnycubicCloudPage` após a refatoração da v1.3.6.

## [1.3.6] — 2026-12-02
- **Popup direto após upload (`f589e25`):** a janela **Iniciar impressão** agora abre automaticamente logo após o envio pelo OrcaSlicer, sem exigir que a aba *Anycubic Cloud* esteja aberta antes.

## [1.3.5] — 2026-12-02
- **Detecção robusta de canal ativo (`f00b0d2`):** fallback inteligente do canal/filamento em uso combinando cache do último envio, `extruder_colour` do fatiamento e `order_id=1206`.

## [1.3.4] — 2026-12-02
- **Leitura de `channel_no` e `multiColorBox` (`358c6bc`):** refinamento da leitura do slot/filamento ativo no protocolo da Kobra X via `channel_no` e relatórios `multiColorBox`.

## [1.3.3] — 2026-12-01
- **Acompanhamento contínuo de etapas oficiais (`3bb4340`):** suporte às 29 etapas oficiais da Kobra X via MQTT (`workReport`, `print/report` e `multiColorBox`), exibindo status detalhado em tempo real (*Cortando filamento*, *Retraindo canal X*, *Alimentando canal X*, *Purgando bocal*, *Limpando bocal*, *Aquecendo bocal/mesa*, *Nivelando mesa*, *Calibrando fluxo/offset Z*, *Imprimindo*, etc.) e trilha visual das etapas recentes na tarefa de impressão.
- **Botões Home e Movimento Manual pelo protocolo oficial (`3bb4340`):**
  - Casinha acima do movimento manual: **Home todos os eixos (`axis=5`)**.
  - Centro do controle XY: **Home apenas X e Y (`axis=4`)**.
  - Centro do controle Z: **Home apenas Z (`axis=3`)**.
  - Destravar motores / movimento manual usando **`order_id=1213`** (`turnOff`).
- **Correção no script de publicação (`637f2e0`):** `publicar_atualizacao.ps1` passou a calcular o hash **SHA-256 em LF** para bater exatamente com o arquivo servido no GitHub Raw.

## [1.3.2] — 2026-11-30
- **Auto-updater integrado via GitHub (`f4c8baa`):** verificação automática de novas versões no repositório público `rukasos/workbench-orca-kobra-x` ao abrir o OrcaSlicer (e botão **Atualizar** no rodapé da barra lateral), com validação de **SHA-256** e sintaxe Python antes de aplicar, preservando o login (`state.json`).
- **Script de publicação (`publicar_atualizacao.ps1`):** automação para empacotar e publicar novas versões do plugin.

## [1.3.1] — 2026-11-30
- **Correção do bug de 1% na tarefa ativa (`6887e48`):** `_progress_percent()` escalava `0 <= num <= 1` por 100, transformando **1% de progresso** em **100%** e fazendo o painel zerar a tarefa como *Pronta / Nenhuma impressão ativa* em impressões longas. Corrigido para `0 < num < 1`, protegendo também contra sub-ações emitindo `100%` e bloqueando vazamento de `remain_time` quando ociosa.
- **Filamento ativo via MQTT e `ams_box_mapping` (`6887e48`):** `_extract_filaments()` passou a ler `multiColorBox/report` (`_wb_mqtt_mcb`), `print/report` e `status/report` em tempo real, com fallback para `ams_box_mapping`, destacando o canal ativo com a etiqueta **Em uso** e os canais participantes com **Na tarefa**.
- **Limpeza de cache MQTT na troca de impressora (`6887e48`):** `select_printer()` limpa caches de temperatura, ventoinha, luz e filamentos ao alternar entre impressoras.

## [1.3.0] — 2026-11-30
- **Suporte completo a múltiplas impressoras (`172500d`, `85d388c`):**
  - Sincronização automática da câmera ao trocar de impressora no painel (evitando manter o vídeo da impressora anterior).
  - Novo **seletor de impressora** diretamente dentro da janela **Iniciar impressão**, atualizando na hora os 4 canais de filamento e o mapeamento de cores da máquina escolhida sem precisar cancelar o envio.
  - Incremento oficial de versionamento do plugin para `1.3.0`.

---

## [1.2.4] — 2026-11-27
- **Status de pré-impressão e refinamentos (`6a760d0`):** exibição de *Purgando* / *Aquecendo* em 0%, leitura *payload-first*, reconhecimento de `stoped` (com um `p` do firmware Anycubic) e `max_accel_extruding: 10000` no instalador.

## [1.2.3] — 2026-11-27
- **Controles na pré-impressão e movimento manual (`ddfd554`):** correção do botão **Parar** durante a pré-impressão, eliminação de flicker durante a purga, auto-hide da barra de upload e adição dos controles de **Home Todos** + **Movimento Manual**.

## [1.2.2] — 2026-11-27
- **Popup "Iniciar impressão" com Preview 3D (`f6f1ebf`):** janela dedicada ao enviar do OrcaSlicer com miniatura 3D do G-code, mapeamento interativo dos 4 canais (`ams_box_mapping`), opções de pré-impressão (nivelamento, compensação de ressonância, timelapse, calibração de fluxo), toasts sem flicker e atualização otimista de cor.

## [1.2.1] — 2026-11-27
- **Comandos nativos Kobra X e layout Full HD (`69305d3`):** mapeamento dos comandos reais da Kobra X (`order_id` `1212`, `1243`, `1253`, `1259`, `1261`), remodelação do layout para telas Full HD, correção de estabilidade durante trocas de cor e backup dos perfis Kobra X no OrcaSlicer.

## [1.2.0] — 2026-11-26
- **Desbloqueio de estado ao parar (`b6bdf6a`):** limpeza imediata da tarefa ao parar impressão (`free`/`stop`), proteção contra progresso antigo de cache e ajustes de `<select>` no Dark Mode.

## [1.1.4] — 2026-11-26
- **Telemetria MQTT em tempo real (`adf5479`):** captura dedicada de `tempature/report`, `fan/report`, `light/report` e `multiColorBox/report` via MQTT + redução do intervalo de refresh HTTP para 15s.

## [1.1.3] — 2026-11-26
- **Edição dos 4 canais de filamento e extrusor (`6a0b580`):** modal de edição de cor RGB e material dos 4 canais (`order_id=1211`) e correção de alimentação/retração (`order_id=1208`).

## [1.1.2] — 2026-11-26
- **Correção de payload `order_id=6` (`0406d66`):** ajuste do formato `data.settings` para temperatura, ventoinha e velocidade, além de desativar o monitoramento automático da pasta `Downloads`.

## [1.1.1] — 2026-11-26
- **Botão de atualização imediata (`ba5bc06`):** ação manual para forçar refresh de status, filamentos, tarefa ativa e reconexão MQTT.

## [1.1.0] — 2026-11-26
- **Painel completo de bancada (`848739c`):** inclusão dos 4 filamentos reais com cores RGB da Kobra X, miniatura 3D da tarefa, controles de temperatura/ventoinha/velocidade/luz/eixos/home e limpeza da seção de arquivos/API.

## [1.0.0] — 2026-11-26
- **Primeira versão — Nascimento do projeto (`5c0c4e2`):** criação do plugin **Anycubic Cloud Workbench** para OrcaSlicer 2.5+ (baseado no backend MIT `Bob-41/anycubic-plugin` v1.0.0) com interface Dark/Light nativa em PT-BR, câmera ao vivo Agora/KVS, ponte local `127.0.0.1:5766` e instalador 1-clique (`Instalar_Workbench_Kobra_X.bat` + `instalar_anycubic_cloud_workbench.ps1`).
