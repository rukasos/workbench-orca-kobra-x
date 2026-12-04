# Anycubic Cloud Workbench para OrcaSlicer 2.5+ (Kobra X)

[![Apoie no Ko-fi](https://img.shields.io/badge/Ko--fi-Apoie%20o%20projeto-FF5E5B?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/rukasus)

Plugin local para **OrcaSlicer 2.5.0+** que integra a **Anycubic Kobra X** pela **Anycubic Cloud** (impressão remota fora da rede local, telemetria ao vivo, câmera Agora/KVS e ponte local `127.0.0.1:5766`), com interface nativa estilo fatiador desktop (Dark Mode padrão + botão alternar Claro/Escuro).

Baseado no backend open-source (MIT) `Bob-41/anycubic-plugin` v1.0.0, com camada de interface redesenhada em Português do Brasil. **Nenhuma credencial ou token é armazenada neste repositório.**

---

## Capturas de Tela

### Painel Principal (Workbench ao vivo)
Telemetria completa via MQTT, câmera WebRTC, gestão dos 4 canais ACE Pro com indicação do filamento em uso, controle térmico/velocidade/eixos e trilha das 29 etapas oficiais da Kobra X:

![Painel Principal do Anycubic Cloud Workbench](docs/images/workbench-dashboard.png)

### Janela "Iniciar impressão" com Mapeamento Colorido de Filamentos
Ao clicar em **Imprimir** no OrcaSlicer, abre o popup de confirmação com miniatura 3D, mapeamento de canais com **caixa inteira colorida** (estilo Anycubic Slicer Next), opções de pré-impressão e controle da cota de 2 GB da nuvem:

![Janela Iniciar Impressão com Mapeamento Colorido](docs/images/start-print-dialog.png)

### Gerenciador de Arquivos Salvos (Impressora · USB · Nuvem)
Liste, filtre, imprima sem refatiar ou exclua arquivos diretamente da memória interna da impressora, pendrive USB ou Nuvem Anycubic — com miniaturas 3D automáticas:

![Gerenciador de Arquivos Salvos](docs/images/saved-files-modal.png)

---

## Pré-requisitos
1. **OrcaSlicer 2.5.0+** instalado e aberto ao menos uma vez (com a impressora `Anycubic Kobra X 0.4 nozzle` adicionada).
2. **Anycubic Slicer Next** instalado e logado na sua conta Anycubic *(para detecção automática do token RS256 sem digitar senha)*.
3. **LAN Mode desligado** na Kobra X (para ela permanecer conectada na Anycubic Cloud e no app do celular).

---

## Instalação Rápida (1 Clique)

1. **Feche o OrcaSlicer** completamente.
2. Dê duplo clique em **`Instalar_Workbench_Kobra_X.bat`** (ou rode `instalar_anycubic_cloud_workbench.ps1`).
   - O script copia o plugin para `%APPDATA%\OrcaSlicer\orca_plugins\anycubic_cloud_workbench\`.
   - Calcula automaticamente a **API Key local exclusiva deste computador** e cria o preset **`Anycubic Kobra X 0.4 nozzle - Anycubic Cloud`** já apontando para `Octo/Klipper` em `127.0.0.1:5766`.
3. **Abra o OrcaSlicer 2.5+** → clique na **setinha `▾` ao lado de Arquivo > Plugins** → clique em **Atualizar**.
   - *(Se existir outro plugin `Anycubic Cloud` ativado, desmarque-o primeiro para liberar a porta `5766`.)*
4. Marque **Ativar** em **`Anycubic Cloud Workbench`** e aceite as permissões.
5. Expanda **`Anycubic Cloud Workbench`** e clique no botão `▷` de:
   - **`Anycubic Login`** *(detecta o token nos logs do Anycubic Slicer Next)*
   - **`Select Printer`** *(selecione a sua **Anycubic Kobra X**)*
6. Na aba **Preparar**, selecione a impressora **`Anycubic Kobra X 0.4 nozzle - Anycubic Cloud`** (em *Predefinições do usuário*) e clique em **Imprimir** (`Enviar` ou `Enviar e Imprimir`).

---

## Atualização Automática (v1.3.2+)
A partir da versão **1.3.2**, o plugin verifica atualizações automaticamente no repositório público `rukasos/workbench-orca-kobra-x` sempre que o OrcaSlicer é aberto (ou ao clicar em **Atualizar** no rodapé da barra lateral esquerda).
- Antes de aplicar, o plugin valida o hash **SHA-256** e a sintaxe Python do arquivo baixado.
- Se houver versão nova, ele aplica automaticamente sem mexer no seu login (`state.json`) e exibe um aviso para **reiniciar o OrcaSlicer**.

## Atualização Manual (quem está em versão anterior à 1.3.2)
1. **Feche o OrcaSlicer** completamente.
2. Extraia o pacote e dê duplo clique em **`Instalar_Workbench_Kobra_X.bat`**.
3. **Reabra o OrcaSlicer** — seu login e suas impressoras continuam salvos.

### Novidades e Histórico Completo
- Veja o histórico detalhado desde a v1.0.0 até a versão atual em **[CHANGELOG.md](./CHANGELOG.md)**.
- **v1.4.2:** injeção automática de estatísticas e `paint_info` no G-code para contabilizar consumo de filamento (`g`/`m`), camadas e dimensões no histórico da Anycubic Cloud.
- **v1.4.1:** miniaturas 3D automáticas das peças na lista de arquivos salvos.
- **v1.4.0:** gerenciador de **Arquivos salvos** (Memória interna da impressora, Pendrive USB e Nuvem 2 GB) com imprimir e excluir.
- **v1.3.11:** mapeamento de filamentos com caixa inteira colorida (estilo Anycubic Slicer Next) e contraste automático.
- **v1.3.10:** disparo garantido do auto-updater também no primeiro `poll` da aba.
- **v1.3.9:** correção multi-impressora sem erro HTTP 409 falso e seleção automática de impressora livre.
- **v1.3.8:** controle de armazenamento na nuvem (cota de 2 GB) com `is_temp_file` / `is_delete_file`.
- **v1.3.7:** correção de escopo de `_show_start_print_dialog` restaurando os métodos de `AnycubicCloudPage`.
- **v1.3.6:** popup **Iniciar impressão** abre direto após o upload mesmo sem abrir a aba Workbench antes.
- **v1.3.4 / v1.3.5:** detecção aprimorada do canal/filamento ativo (`channel_no`, `multiColorBox`, cache de envio, `extruder_colour` e `order_id=1206`).
- **v1.3.3:** acompanhamento contínuo das 29 etapas oficiais (MQTT `workReport` + `print/report` + `multiColorBox`) + botões Home (`AXIS_MAP`) e movimento manual (`order_id=1213`).
- **v1.3.2:** auto-updater integrado direto do GitHub + botão **Atualizar** na barra lateral.
- **v1.3.1:** correção de detecção de impressão ativa em 1% e slot de filamento ativo ao vivo via MQTT.
- **v1.3.0 (Multi-Impressora):** câmera sincronizada ao trocar de impressora + seletor de impressora na janela **Iniciar impressão** atualizando os 4 canais e o mapeamento de cores na hora.

---

## Apoie o Projeto / Support
Se este plugin ajudou você a usar sua **Anycubic Kobra X** no OrcaSlicer, considere pagar um café no Ko-fi:

[![Ko-fi rukasus](https://img.shields.io/badge/Apoiar%20no%20Ko--fi-ko--fi.com%2Frukasus-FF5E5B?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/rukasus)
