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

### Novidades (v1.3.3)
- **Acompanhamento contínuo de etapas (MQTT `workReport` + `print/report` + `multiColorBox`):** identifica todas as 29 etapas oficiais da Kobra X em tempo real (*Cortando filamento*, *Retraindo canal X*, *Alimentando canal X*, *Purgando bocal*, *Limpando bocal*, *Aquecendo bocal/mesa com temperatura alvo*, *Nivelando mesa*, *Calibrando fluxo/offset Z*, *Imprimindo*, etc.) + trilha visual das etapas recentes na tarefa de impressão.
- **Botões Home corrigidos pelo protocolo oficial (`AXIS_MAP`):** casinha acima do movimento manual faz **Home todos os eixos (`axis=5`)**, centro do círculo XY faz **Home apenas X e Y (`axis=4`)**, centro do Z faz **Home apenas Z (`axis=3`)**, e movimento manual usa **`order_id=1213`** (`turnOff`).
- **v1.3.2:** auto-updater integrado direto do GitHub + botão **Atualizar** na barra lateral.
- **v1.3.1:** correção de detecção de impressão ativa em 1% e slot de filamento ativo ao vivo via MQTT.
- **v1.3.0 (Multi-Impressora):** câmera sincronizada ao trocar de impressora + seletor de impressora na janela **Iniciar impressão** atualizando os 4 canais e o mapeamento de cores na hora.
