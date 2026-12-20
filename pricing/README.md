# Precificação 1.0.10 / Pricing 1.0.10

## Português

Novo projeto ou reinício abre um orçamento limpo. Em Orçamentos, recupere o último rascunho anterior se necessário.

Workbench 1.7.0. Abra Precificação e configure os custos antes da primeira proposta. O fatiamento atualiza automaticamente um pedido novo. O próximo fatiamento substitui as placas do rascunho, preservando edições de propostas arquivadas. Confirme a seleção, a massa por cor e os componentes. Se a leitura falhar, use os campos manuais. Uma placa manual representa os totais informados. O número de placas nesse grupo determina as preparações. Para um lote parcial com dados reais, adicione e marque as placas parciais.

Salvar orçamento arquiva a proposta. Em Orçamentos, abra o registro para conferir a composição interna e exportar os dados comerciais. O PDF A4 usa Inter e Montserrat locais (OFL), com texto vetorial e fallback em imagem para linhas sem cobertura. Verifique a prévia antes da emissão. Configure a moeda antes dos preços, pois trocar a moeda não converte o valor.

O histórico e os PDFs são salvos automaticamente fora da pasta do código. Opcionalmente, use Configurações → Backup para exportar uma cópia em local seguro. Os backups incluem dados de clientes. A restauração substitui o histórico local. Conserve também uma cópia em outro dispositivo.

## English

New projects and restarts open a clean quote. Quotes offers recovery of the last previous draft.

Workbench 1.7.0. Open Pricing and set rates before issuing a quote. Slicing updates new orders automatically. The next slice replaces draft plates, protecting archived quote edits. Verify the selection, weights and component count. Manual entries use aggregate time and weight. The plate count controls preparation. Add and mark partial plates to use actual data for the last batch.

Save a quote, then open Quotes to inspect the internal breakdown and download the original A4 PDF with local Inter and Montserrat (OFL), vector text and image fallback for unsupported lines. Check the preview before issuing. Set currency before entering prices. Currency selection does not convert amounts.

History and PDFs are stored automatically outside the code folder. Optionally export a backup from Settings → Backup to a safe location. It contains customer data. Restoring replaces local history. Keep an off-device copy.

## Manutenção por agentes / Agent maintenance

| Fonte / Source | Responsabilidade / Responsibility |
| --- | --- |
| engine.py | Cálculo decimal puro / Pure decimal calculation |
| bridge.py | Eventos, metadados e RPC / Slice events, metadata and RPC |
| storage.py | Histórico e backup / History and backup |
| mount.js, panel.js, panel.css | Painel isolado / Isolated panel |
| workflow.js, document.js | Emissão e exportação / Issuing and export |
| labels.txt, commercial.txt | Chave e traduções / Key and translations in pt, en, es, de, fr, it, zh, ru, ja |
| verify.py, smoke.js | Contratos e teste de interface / Contracts and simulated browser checks |

Edite as fontes acima. Não edite a região GENERATED PRICING. Execute da pasta do plugin com Python 3.12+ e Node. / Edit the sources above, never the GENERATED PRICING block. Run from the plugin directory with Python 3.12+ and Node.

```powershell
python -Werror::SyntaxWarning pricing/verify.py
python -Werror::SyntaxWarning -m py_compile anycubic_cloud_workbench.py
```

verify.py chama assemble.py e atualiza somente o plugin de origem. Um caminho HTML opcional gera um teste com ponte simulada, sem impressora real. Não distribuir esse HTML. / verify.py calls assemble.py and rebuilds only the source plugin. An optional output HTML path generates a simulated bridge test. Never ship the fixture.

Dados / Data: plugin.storage()/pricing (orcamentos/*.pdf), quotes.json schema 1, draft.json, auto-*.json. Antes de mudar o esquema, criar migração testada com cópia anterior e recuperação. / Test a migration and recovery before changing the schema.

As linhas agrupam perfil, cor e preço por kg. Perdas e falhas ficam separadas. / Lines group profile, color and price per kg. Waste and failures remain separate.
