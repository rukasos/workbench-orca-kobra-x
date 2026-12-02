# Anycubic Cloud Workbench para OrcaSlicer 2.5+ (Kobra X)

Plugin local para **OrcaSlicer 2.5.0+** que integra a **Anycubic Kobra X** pela **Anycubic Cloud** (impressão remota fora da rede local, telemetria ao vivo, câmera Agora/KVS e ponte local `127.0.0.1:5766`), com interface nativa estilo fatiador desktop (Dark Mode padrão + botão alternar Claro/Escuro).

Baseado no backend open-source (MIT) `Bob-41/anycubic-plugin` v1.0.0, com camada de interface redesenhada em Português do Brasil. **Nenhuma credencial ou token é armazenada neste repositório.**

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

### Novidades (v1.3.7)
- **v1.3.7:** restaura todos os métodos da aba `Anycubic Cloud` corrigindo escopo do popup de início de impressão.
- **v1.3.6:** abre o popup **Iniciar impressão** imediatamente ao clicar em **Imprimir**, sem precisar trocar para a aba `Anycubic Cloud`.
- **v1.3.5 / v1.3.4:** detecção do canal/filamento em uso via cache do envio (`ams_box_mapping`), match de cor (`extruder_colour`), `channel_no` 1-based e consulta `1206` (`getInfoMultiColorBox`).
- **v1.3.3:** acompanhamento contínuo das **29 etapas oficiais** da Kobra X (`workReport` + `print/report` + `multiColorBox`) com trilha visual + botões Home corrigidos (`AXIS_MAP`: Home All `5`, Home XY `4`, Home Z `3`) e destravamento de motores (`1213`).
- **v1.3.2:** auto-updater integrado direto do GitHub + botão **Atualizar** na barra lateral.
- **v1.3.1 / v1.3.0:** suporte multi-impressora (câmera sincronizada + seletor no popup), detecção em 1% e slot ativo via MQTT.

📋 **Histórico completo desde a primeira versão:** veja [CHANGELOG.md](CHANGELOG.md).
