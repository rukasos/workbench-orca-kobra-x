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

## Atualização Rápida (quem já tem instalado)
1. **Feche o OrcaSlicer** completamente.
2. Extraia o pacote e dê duplo clique em **`Instalar_Workbench_Kobra_X.bat`**.
3. **Reabra o OrcaSlicer** — seu login e suas impressoras continuam salvos.

### Novidades desta versão (Multi-Impressora)
- **Câmera sincronizada ao trocar de impressora:** ao clicar em **Trocar**, a transmissão da impressora anterior é encerrada automaticamente e reconectada na nova impressora selecionada.
- **Troca de impressora na janela "Iniciar impressão":** contas com 2 ou mais impressoras agora exibem um seletor de impressora no topo da janela de envio, atualizando os 4 canais e o mapeamento automático de cores na hora.
