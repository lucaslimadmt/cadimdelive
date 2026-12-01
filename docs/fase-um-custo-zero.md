# Cadim de Live | Fase Um

A trava R$0 foi implementada na cópia local em 26/11/2026. O registro em [cost_policy.py](../src/utils/cost_policy.py) bloqueia por padrão operações que não tenham permissão explícita. As chaves do `.env` foram preservadas.

| Provedor | Comportamento com a trava ativa |
|---|---|
| OpenRouter | Usa a primeira chave, o roteador `openrouter/free` para texto e imagem e modelos `:free` do catálogo que tenham preço zero e suportem o tipo de entrada. A requisição limita a zero os campos de preço aceitos pela API. A análise em vídeo pode ficar pendente se nenhum modelo gratuito suportar a entrada. [Variantes gratuitas](https://openrouter.ai/collections/free-models/) · [Limite de preço](https://openrouter.ai/docs/guides/routing/provider-selection#max-price) |
| Ollama | O fallback de texto pode ser habilitado com `OLLAMA_LOCAL_ENABLED=true`. Antes de enviar o prompt, o Cadim verifica no servidor local que o modo nuvem está desabilitado. [Modo local do Ollama](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features) |
| Gemini e Groq | Chamadas de inferência e testes de chave ficam bloqueados enquanto o Cadim não puder verificar custo zero para as credenciais. [Preços da API Gemini](https://ai.google.dev/gemini-api/docs/pricing) · [Limites de gastos do Groq](https://console.groq.com/docs/spend-limits) |
| Buffer, Cloudinary e R2 | O Buffer agenda no TikTok após confirmar os limites Free da organização e o Cloudinary retorna explicitamente o plano Free e sua franquia. Cada MP4 precisa caber na margem de créditos. Clipes sem vaga ou franquia disponível continuam aprovados. A limpeza de cópias temporárias é restrita àquelas identificadas pelo Cadim e com publicação confirmada. O R2 permanece bloqueado. [API do Buffer](https://support.buffer.com/articles/what-is-buffers-api-GtIYIQilz5) · [Cloudinary](https://cloudinary.com/documentation/billing_and_plans) · [Cloudflare R2](https://developers.cloudflare.com/r2/pricing/) |
| YouTube e Telegram | A API padrão do YouTube e o bot normal do Telegram continuam habilitados. A opção de disparo pago do Telegram é bloqueada antes do envio. [Cota da API do YouTube](https://developers.google.com/youtube/data/getting-started) · [Bot API do Telegram](https://core.telegram.org/bots/api#paid-broadcasts) |

## Pausa por cota

Um HTTP 429 de conta no OpenRouter grava o horário de retomada em `data/state/provider_quotas.json`. Esse arquivo persiste entre execuções e contém apenas o nome do provedor e um timestamp. A decisão respeita o prazo de espera retornado pelo serviço. Uma falha localizada em um modelo permite consultar outro modelo gratuito elegível. Quando a etapa precisa aguardar a cota da conta, o VOD fica em `WAITING_QUOTA`, com checkpoints e mídia já baixada disponíveis para retomada.

## Verificação

**Gate local aprovado.** Passaram 213 testes e 29 subtestes. Os testes simulam uma conta OpenRouter sem cota, retomada em outro processo, limite de preço na requisição, fallback local e bloqueio antes de consultas ou envios que poderiam gerar cobrança. Também verificam que a curadoria conserva os clipes comunitários já baixados quando a análise entra em espera.

Comando executado no Windows

```powershell
.\.venv\Scripts\python.exe -m pytest -q --tb=line --disable-warnings
```

A validação usou respostas simuladas dos serviços. Nenhum clipe foi publicado nem houve inferência remota com as chaves do usuário.
