# Cadim de Live | Fase Dois

O painel, a CLI e o Telegram da mesma instalação usam `data/state/cadim.sqlite3`. O banco preserva os vínculos entre VOD, job, candidato, clipe, revisão, feedback, arquivo local e envio. O material de mídia continua no sistema de arquivos. Os checkpoints de mídia e os registros de progresso antigos continuam úteis para retomar ou conferir uma execução.

| Registro | Identidade e comportamento |
|---|---|
| VOD | Plataforma e ID de origem. O histórico preserva o canal cadastrado e a versão da curadoria. Dois cadastros do mesmo VOD usam a mesma trava local. |
| Job | Curadoria por VOD e janela, edição por clipe e lote do Telegram. O resultado final da curadoria e o histórico de VOD processado são gravados juntos. |
| Candidato | Origem, intervalo, fase, nota, situação e motivo de descarte para as novas decisões do motor editorial. Candidatos legados são recuperados quando os manifestos existem. |
| Clipe e revisão | Cada render tem seu ID. O histórico guarda os metadados das revisões e as referências ao bruto, MP4 e manifesto que pôde identificar. A versão atual ocupa o caminho de saída habitual. |
| Feedback e publicação | A decisão de aprovação e o motivo entram na mesma transação. O SQLite impede duas reservas para a mesma plataforma no mesmo instante. Envios já registrados conservam o status e os identificadores remotos. |

Se o Cadim fechar depois de promover o MP4 curado e antes de promover o manifesto, a próxima edição recupera a revisão preparada. A fila de aprovação só aceita o par que corresponde entre si. Arquivos físicos de revisões anteriores e brutos removidos por retenção continuam sujeitos às regras de mídia vigentes. A retenção para reedição pertence à Fase Quatro.

## Migração verificada no Windows

Em 26/11/2026, a migração foi executada duas vezes em uma base isolada antes da importação local. O banco local passou nas verificações de integridade do SQLite e importou os seguintes registros.

| VODs | Resultados | Jobs | Candidatos | Clipes | Revisões | Feedbacks | Arquivos | Publicação |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 9 | 7 | 8 | 51 | 84 | 93 | 69 | 242 | 168 |

Os três JSONs legados de VODs processados, publicação e feedback mantiveram o mesmo SHA-256. A comparação dos registros completos confirmou igualdade dos 7 resultados de VOD, das 168 entradas de publicação e dos 69 feedbacks. Os 51 candidatos importados têm vínculo com seus jobs. Das 93 revisões, 84 têm manifesto e as demais preservam o identificador conhecido no histórico da publicação. Nenhum vídeo foi enviado durante a migração.

**Gate local aprovado.** Passaram 219 testes e 29 subtestes. Os testes cobrem migração repetida, encerramento abrupto de um processo com transação aberta, aprovação interrompida durante a gravação do feedback, concorrência pelo mesmo horário com fusos diferentes e recuperação do MP4 cuja promoção foi interrompida. Também verificam que dois pedidos simultâneos de geração no Telegram deixam um único lote ativo. A CLI exibiu a prévia da agenda normalmente.

## Conferir a migração ou voltar à versão anterior

Com os componentes do Cadim parados, execute na pasta do projeto.

```powershell
.\.venv\Scripts\python.exe -m scripts.migrar_estado
```

O comando pode ser repetido. Se precisar voltar ao código anterior depois de ter aprovado ou processado clipes nesta fase, exporte uma cópia atual do estado legado para um diretório novo.

```powershell
.\.venv\Scripts\python.exe -m scripts.migrar_estado --exportar-legados .\temp\estado-para-retorno
```

Antes de abrir o código anterior, preserve o banco SQLite e guarde os JSONs legados originais. Use a cópia exportada nas respectivas pastas de estado e calibração da versão anterior. A exportação contém a visão que a versão antiga entende. O histórico completo das revisões permanece no SQLite.

O banco ainda é local. Leases, retomada automática de jobs e separação das causas de HTTP 409 pertencem à Fase Três. Compartilhar a fila entre PC e Oracle pertence à implantação do coordenador.
