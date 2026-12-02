# Anycubic Cloud Workbench para OrcaSlicer 2.5+ (Kobra X)

Plugin local para **OrcaSlicer 2.5.0+** que integra a **Anycubic Kobra X** pela **Anycubic Cloud** (impressão remota fora da rede local, telemetria ao vivo, câmera Agora/KVS e ponte local `127.0.0.1:5766`), com interface nativa estilo fatiador desktop (Dark Mode padrão + botão alternar Claro/Escuro).

Baseado no backend open-source (MIT) `Bob-41/anycubic-plugin` v1.0.0, com camada de interface redesenhada em Português do Brasil. **Nenhuma credencial ou token é armazenada neste repositório.**

---

## Pré-requisitos no Notebook Novo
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
- **v1.3.7:** correção de escopo de `_show_start_print_dialog` restaurando os métodos de `AnycubicCloudPage`.
- **v1.3.6:** popup **Iniciar impressão** abre direto após o upload mesmo sem abrir a aba Workbench antes.
- **v1.3.4 / v1.3.5:** detecção aprimorada do canal/filamento ativo (`channel_no`, `multiColorBox`, cache de envio, `extruder_colour` e `order_id=1206`).
- **v1.3.3:** acompanhamento contínuo das 29 etapas oficiais (MQTT `workReport` + `print/report` + `multiColorBox`) + botões Home (`AXIS_MAP`) e movimento manual (`order_id=1213`).
- **v1.3.2:** auto-updater integrado direto do GitHub + botão **Atualizar** na barra lateral.
- **v1.3.1:** correção de detecção de impressão ativa em 1% e slot de filamento ativo ao vivo via MQTT.
- **v1.3.0 (Multi-Impressora):** câmera sincronizada ao trocar de impressora + seletor de impressora na janela **Iniciar impressão** atualizando os 4 canais e o mapeamento de cores na hora.
