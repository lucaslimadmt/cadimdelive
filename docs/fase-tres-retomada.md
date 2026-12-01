# Cadim de Live | Fase Três

O SQLite passou a guardar o pedido original, a tentativa atual, o prazo da reserva de trabalho e o próximo horário de execução. O mesmo trabalho pode ser retomado por um processo novo. As reservas duram 60 segundos e são renovadas a cada 12 segundos enquanto o processo trabalha. Uma reserva substituída impede o processo antigo de concluir a tarefa no banco.

| Situação | Resultado |
|---|---|
| Interrupção abrupta | Ao vencer a reserva, o trabalho fica elegível para retomada com a seleção original. O Cadim reaproveita os arquivos e checkpoints completos. |
| Falha temporária | Há até três tentativas por ciclo. Após a primeira e a segunda falha, a fila espera 15 e 30 segundos. |
| Cota esgotada | O trabalho fica em espera até o horário informado. A espera preserva os resultados parciais e o botão de retomada respeita o prazo. |
| Tentativas esgotadas | O trabalho fica como pendente de intervenção, com o histórico preservado. O usuário pode iniciar um novo ciclo pela seleção original ou com `/retomar` no Telegram. |

No PC, **Gerar Clipes → Retomar pendências** e `main.py --retomar-pendencias` executam os trabalhos elegíveis. O bot em execução confere automaticamente os lotes que ele recebeu. Um lote completo volta até a revisão manual. O agendamento continua a depender da aprovação.

## Diagnóstico de HTTP 409

- **Webhook ativo no Telegram.** O Cadim verifica o webhook antes de começar a consultar mensagens. A leitura para com um aviso de configuração. O webhook e as mensagens pendentes são preservados. [Bot API do Telegram](https://core.telegram.org/bots/api#getwebhookinfo)
- **Outro processo lendo o mesmo bot.** O log identifica a disputa pelo polling. O serviço tenta novamente após 5 e 10 segundos e para se o conflito persistir. O Cadim ordena as atualizações recebidas, ignora as que já foram confirmadas e usa o identificador da atualização para reaproveitar o mesmo lote se `/gerar` for recebido novamente. [Atualizações do Telegram](https://core.telegram.org/bots/api#getupdates)
- **Conflito na requisição de IA.** O roteador registra o provedor e a operação, omite o corpo original e pausa o modelo antes de tentar outra rota que a política R$0 permita. A inspeção confirmou que a rota atual envia conteúdo inline. O projeto não chama Gemini Files. Na API de arquivos, o Google exige estado `ACTIVE` para uso em inferência. [Estados de arquivos Gemini](https://ai.google.dev/api/files#State)

## Segurança e escopo

A atualização alterou o esquema local de 1 para 2. A comparação de todas as linhas antes e depois confirmou que o histórico da Fase Dois foi preservado. O Cadim reencontrou duas curadorias pendentes e associou as seleções originais à fila. Repetir a conferência criou zero entradas novas. Tarefas antigas sem um pedido correspondente exigem nova seleção. A retomada automática após abrir o bot vale para os lotes do Telegram. Curadorias e edições iniciadas no PC ficam disponíveis pelo botão de retomada. A operação compartilhada entre máquinas continua prevista para a fase do coordenador.

A validação usa respostas simuladas para os provedores. A política R$0 continua ativa.

## Evidência local

**Gate local aprovado.** Passaram 233 testes e 29 subtestes no Windows em 76,07 segundos.

O teste de interrupção encerra um processo de verdade entre a curadoria e a renderização. Um novo processo lógico lê o pedido original, respeita o vencimento da reserva e conclui o trabalho uma vez. Outros testes verificam disputa por uma mesma tarefa, limite de tentativas, pausa obrigatória por cota, recebimento repetido de comandos e tratamento independente de webhook ativo, polling concorrente e conflito na API de IA.

O backup local anterior à migração está em [cadim-antes.sqlite3](../temp/fase-tres-sjm_jbd1/cadim-antes.sqlite3). A verificação de integridade do SQLite passou antes de habilitar as duas pendências recuperadas.
