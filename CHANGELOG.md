# Changelog — Anycubic Cloud Workbench (Kobra X)

Registro completo de todas as versões e alterações do plugin desde o lançamento inicial.

---

## [1.3.7] — 2026-12-02
### Corrigido
- **Escopo de `_show_start_print_dialog`:** movida a função de popup para fora da classe `AnycubicCloudPage`, restaurando `_sync_config_token`, `on_load` e demais métodos da aba `Anycubic Cloud` (que causavam falha no `poll` e status offline aparente).

## [1.3.6] — 2026-12-02
### Corrigido
- **Popup imediato ao clicar em Imprimir:** o popup **Iniciar impressão** agora abre automaticamente logo após o upload do G-code para a ponte (`127.0.0.1:5766`), mesmo estando na aba **Preparar** ou **Visualização**, sem precisar abrir a aba `Anycubic Cloud`.

## [1.3.5] — 2026-12-02
### Melhorado
- **Detecção garantida do filamento/canal em uso:**
  - Cache local dos canais escolhidos em `ams_box_mapping` no momento do envio (`start_print`).
  - Match automático por RGB (`slice_param.extruder_colour`) quando a nuvem Anycubic retorna `loaded_slot: -1` e omite `ams_box_mapping`.
  - Disparo automático de `order_id: 1206` (`getInfoMultiColorBox`) ao atualizar dados da impressora.

## [1.3.4] — 2026-12-02
### Corrigido
- Leitura de `channel_no` (1-based) em `print/report`, `status/report`, `multiColorBox/report` e estágio ativo, além de fallback para não apagar os 4 carreteis quando `multiColorBox/report` chega sem `slots`.

## [1.3.3] — 2026-12-01
### Adicionado
- **Acompanhamento contínuo de etapas (protocolo oficial `workReportStatus` + `printStartStatus`):** reconhecimento em tempo real das **29 etapas oficiais** da Kobra X (*Cortando filamento*, *Retraindo canal X*, *Alimentando canal X*, *Purgando bocal*, *Limpando bocal*, *Aquecendo bocal/mesa com temperatura alvo*, *Nivelando mesa*, *Calibrando fluxo/offset Z*, *Varredura de ressonância*, *Imprimindo*, etc.).
- **Trilha visual de etapas** ao vivo no card **Tarefa de impressão** e leitura de `status/report` (`workReport`) + `multiColorBox/report` (`feed_status`).
### Corrigido
- **Botões Home (`AXIS_MAP` oficial):** casinha superior esquerda faz **Home todos os eixos (`axis=5`)**, centro do D-pad faz **Home X e Y (`axis=4`)**, centro do Z faz **Home Z (`axis=3`)** e destravamento manual de motores usa **`order_id=1213`** (`turnOff`).

## [1.3.2] — 2026-11-30
### Adicionado
- **Auto-updater integrado:** verificação automática no repositório público `rukasos/workbench-orca-kobra-x` + botão **Atualizar** no rodapé esquerdo, com validação de hash **SHA-256 (LF)**, verificação de sintaxe Python em memória e backup `.bak` sem tocar em `state.json`.
- Script [publicar_atualizacao.ps1](publicar_atualizacao.ps1) para publicação automática de releases públicas.

## [1.3.1] — 2026-11-30
### Corrigido
- Detecção de impressão ativa já em `1%` de progresso.
- Leitura do slot de filamento ativo em tempo real via MQTT.

## [1.3.0] — 2026-11-30
### Adicionado
- **Suporte Multi-Impressora:**
  - Troca de impressora encerra automaticamente a câmera anterior e reconecta na nova impressora selecionada.
  - Seletor de impressora no topo da janela **Iniciar impressão**, atualizando os 4 canais e o mapeamento automático de cores na hora.

## [1.2.0] — 2026-11-29
### Adicionado
- **Popup "Iniciar impressão" nativo:** prévia 3D, tempo/peso do G-code, mapeamento inteligente dos 4 canais (`ams_box_mapping`) e checkboxes de calibração pré-impressão (Nivelamento, Vibração, Fluxo, Timelapse).
- **Comandos reais Kobra X (`Workbench.dll`):** auto-alimentação (`1212`), detecção IA (`1243`), placa/bocal/assistência (`1253`), calibrações (`1259`) e extrusora (`1261`).
- Layout otimizado para Full HD.
### Corrigido
- Status `Purgando / Aquecendo` em `0%`, prioridade para payload ao vivo, reconhecimento de `stoped` (com 1 `p`), botão **Parar** na pré-impressão, remoção de flicker na purga, auto-hide da barra de upload, Home Todos + Movimento Manual e `machine_max_acceleration_extruding: ["10000"]` no instalador.

## [1.1.0] — 2026-11-27 / 2026-11-28
### Adicionado
- **4 carreteis reais** do Multi Color Box com edição de cor/material (`order_id: 1211`) e correção de avançar/retrair filamento (`order_id: 1208`).
- **Miniatura 3D** do trabalho atual e controles completos de temperatura, ventoinha, modo de velocidade, luz e movimentação de eixos/Home.
- Botão de **atualização imediata** (status, filamentos, tarefa e reconexão MQTT).
### Corrigido
- Captura em tempo real dos tópicos MQTT `tempature/report`, `fan/report`, `light/report` e `multiColorBox/report` com redução de polling HTTP para 15s.
- Correção do payload `order_id=6` (`data.settings`) para temperatura/ventoinha/velocidade.
- Limpeza imediata de tarefa ao parar impressão (`free`/`stop`) e ajustes de `<select>` no Dark Mode.

## [1.0.0] — 2026-11-26
### Lançamento Inicial
- Plugin **Anycubic Cloud Workbench** para OrcaSlicer 2.5+ baseado no backend MIT `Bob-41/anycubic-plugin`, com interface desktop redesenhada em Português do Brasil (Dark/Light Mode).
- Telemetria ao vivo via MQTT, câmera Agora/KVS, ponte OctoPrint local (`127.0.0.1:5766`) e instalador 1-clique (`Instalar_Workbench_Kobra_X.bat`).
