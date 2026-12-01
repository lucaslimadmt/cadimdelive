# Fase Oito · Revisão no Telegram

O bot do Cadim usa a Bot API por HTTP. Um processo lê as mensagens do chat autorizado. O envio de vídeo, a edição 9:16 e o agendamento usam filas de execução separadas.

| Ação | O que acontece |
|---|---|
| `/pendentes` | O bot separa até três versões de clipe por lote. A ordem e o progresso ficam salvos caso o serviço reinicie. |
| `/status` | No PC, mostra prévias, ajustes e agendamentos na fila. Na nuvem, mantém o acompanhamento de lotes de geração. |
| Responder com `/gancho`, `/legenda` ou `/corte +3 -2` | Salva um pedido para a versão exata da prévia e confirma o recebimento. A renderização roda em segundo plano. |
| **Aprovar**, **Reservar** ou **Rejeitar** | Aplica a decisão à versão daquela mensagem. Com ajuste pendente no mesmo clipe, o bot pede para aguardar a nova prévia. |
| `/reenviar` | Libera uma nova tentativa de envio sem confirmação quando o vídeo estiver ausente no chat. |

Uma resposta antiga conserva o vínculo com o clipe original e a versão enviada. Antes de renderizar, o Cadim confere se a versão ainda é a atual e continua em revisão. Se o painel estiver executando outro lote, o pedido do Telegram permanece salvo e é retomado quando a trava liberar.

Se o Telegram aceitar o vídeo e a conexão cair antes da resposta, o envio fica marcado como incerto. Quando a pessoa responde à própria prévia, o bot consegue validar a identidade do remetente da mensagem original e recuperar o vínculo com a revisão. Se a prévia estiver ausente, o comando `/reenviar` permite nova tentativa. O bot respeita a espera de HTTP 429 para vídeos e continua recebendo comandos. [sendVideo](https://core.telegram.org/bots/api#sendvideo) · [getUpdates](https://core.telegram.org/bots/api#getupdates) · [CallbackQuery](https://core.telegram.org/bots/api#callbackquery)

## Verificação

A leitura em modo de consulta abriu o estado real e encontrou 31 entregas legadas. Os ensaios automatizados usam transportes e respostas simuladas. Eles enviam atualizações enquanto a thread de upload ou renderização está bloqueada, verificam a retomada do mesmo lote, impedem alterações em uma versão substituída e recuperam um envio incerto somente a partir de uma mensagem do bot. A operação em nuvem continua prevista para a fase do coordenador.

**Suíte local.** Passaram 256 testes e 29 subtestes, com 11 avisos.
