# Cadim de Live | Fase Zero

Auditoria de 26/11/2026, no horário de São Paulo. Base pública [c53d242](https://github.com/lucaslimadmt/cadimdelive/commit/c53d242291780fc556c5b84485fdfbdfefd84146), branch `main`. A comparação por SHA-256 confirmou que os 127 arquivos enviados a partir da pasta local ainda tinham o mesmo conteúdo. O `LICENSE` já existia no GitHub. Os testes e as medições abaixo usaram essa base, com dados de trabalho locais. As reproduções criaram arquivos descartáveis em `temp/`.

**Gate da Fase Zero: PASS.** O mapa, a suíte, as reproduções isoladas, a medição local e os dois MP4 originais estão registrados. A auditoria fixa as falhas observadas para regressão. A aprovação das correções de mídia pertence à Fase Quatro. O texto do plano está disponível no chat. Os prompts completos do Word não estavam acessíveis.

## Mapa verificado na base

| Etapa | Entrada e implementação | Evidência e limites |
|---|---|---|
| Painel e CLI | [`main.py`](../main.py), [`src/ui/painel.py`](../src/ui/painel.py), [`JobRunner`](../src/ui/jobs.py) | `--agenda` leu a configuração e exibiu a grade de 27/11. Testes exercitam o painel. A execução cria um log por tarefa. |
| Descoberta e mídia | [`inventory.py`](../src/crawler/inventory.py), [`collection.py`](../src/crawler/collection.py), [`curation_media.py`](../src/crawler/curation_media.py) | Há coleta por intervalo, reaproveitamento local, validação com FFprobe e retry de cortes incompletos em resolução menor. O log de 23/11 demonstra um MP4 vazio vindo de um download da Kick na versão anterior. |
| ASR e locutores | [`curation.py`](../src/curation.py), [`transcriber.py`](../src/intelligence/transcriber.py), [`whisper_cpp.py`](../src/intelligence/whisper_cpp.py), [`speakers.py`](../src/transcriber/speakers.py) | Há caminho para legenda do YouTube, áudio compactado com mapa temporal e persistência de `transcript.json`. Faster-Whisper funcionou offline nessa máquina. O executável Vulkan não estava configurado para uma medição real. |
| Curadoria e APIs | [`multimodal.py`](../src/intelligence/multimodal.py), [`editorial.py`](../src/intelligence/editorial.py), [`llm_router.py`](../src/intelligence/llm_router.py), [`phase_mapper.py`](../src/intelligence/phase_mapper.py) | A base tem limite de 20 minutos por análise editorial, pausas no roteador, prévias seletivas e checkpoints JSON. O estado local de análise incompleta não representa um `WAITING_QUOTA` canônico. A medição histórica de ponta a ponta é anterior a essas mudanças. |
| Estado e concorrência | [`StateManager`](../src/utils/state_manager.py), [`execution_lock.py`](../src/utils/execution_lock.py), [`UploadStore`](../src/uploader/scheduler.py), [`CalibrationStore`](../src/intelligence/scoring.py) | A fonte de estado está repartida entre JSONs locais. Há escrita atômica, trava de processo e de VOD. Os testes cobrem recuperação de PID morto e exclusão mútua local. O coordenador com leases persistentes ainda pertence às fases posteriores. |
| Render e revisão | [`curated_processing.py`](../src/editor/curated_processing.py), [`curated_renderer.py`](../src/editor/curated_renderer.py), [`vertical_renderer.py`](../src/editor/vertical_renderer.py), [`temp_cleanup.py`](../src/utils/temp_cleanup.py) | O render atual usa FFmpeg com gancho temporário e renderizou 9:16 com AMF. `subtitles`/libass existe no FFmpeg e o gerador legado usa ASS para a marca. O filtro atual não queima legendas de fala, portanto o sucesso do render não valida legendas ou tracking do corpus. |
| Telegram | [`telegram_review.py`](../src/uploader/telegram_review.py), [`telegram_generation.py`](../src/uploader/telegram_generation.py) | O transporte atual é HTTPX síncrono com `getUpdates`. A entrega de prévias usa uma tarefa de upload e associa `message_id`, `clip_id` e `render_id`. A revisão por Reply chama `revise_clip` no fluxo do polling. Os testes cobrem respostas durante uploads e rejeição de revisões antigas. |
| Publicação e nuvem | [`scheduler.py`](../src/uploader/scheduler.py), [`youtube_api.py`](../src/uploader/youtube_api.py), [`buffer_api.py`](../src/uploader/buffer_api.py), [`cloudinary_host.py`](../src/uploader/cloudinary_host.py), [`deploy/oracle/`](../deploy/oracle) | A configuração local seleciona API do YouTube, Buffer e Cloudinary. Os adaptadores de R2 e navegador continuam no código. A suíte cobre envio simulado, reconciliação, aprovação vencida e proteção contra reenvio. Não houve publicação, chamada de IA remota, teste de OCI ou restauração de Drive nesta fase. A política global R$0 ainda precisa ser implementada e provada na Fase Um. |

## Reproduções de falha

| Caso | Como foi reproduzido | Resultado |
|---|---|---|
| `409` de polling do Telegram | `httpx.MockTransport` respondeu `409` no `getUpdates`, primeiro com interrupção por outro consumidor e depois com webhook ativo. | O código gera a mesma mensagem para as duas causas. Não houve `409` correspondente nos logs locais inspecionados. A classificação genérica está provada em simulação, a origem de um incidente real continua sem evidência. |
| Gemini Files e `409` | Buscas no código produtivo por `files.upload`, `files.get` e `FileState`. Inspeção de `LLMRouter._request`. | O roteador atual envia os bytes inline para `generate_content`. Não foi localizado upload por Gemini Files para reproduzir nesse commit. |
| Revisão após limpeza | Uma cópia descartável de uma estrutura de VOD foi criada em `temp/`. `_input` encontrou o bruto. Depois de `clean_rendered_vod(..., preserve_audio=True)`, `_input` foi chamado novamente. | O bruto sumiu e `_input` lançou `FileNotFoundError`. Áudio e transcrição permaneceram. O caminho de exportação condiciona essa limpeza a artefato completo e ausência de margens brutas registradas. A amostra atual de 84 exportações locais ainda tinha seus brutos, portanto a falha não é universal. |
| Cortes vazios e cotas | Inspeção do log real de 23/11 e execução da suíte atual, que injeta corte incompleto, `429` repetido e prévia ausente. | O log mostrou a falha real. Os testes verificam repetição em até 360p, pausa da chave e avanço de outras prévias. A correção do trecho exato da Kick não foi reexecutada remotamente. |

## Tempos históricos e amostra local

No log `data/logs/3db5159c1c2d483db7e1981e918dfdcc.log`, o lote anterior ficou ativo de 18:25:47 até a última linha às 23:14:05, cerca de **4h48min**. O último checkpoint do GabePeixe foi gravado às 23:16:53, cerca de **4h51min** depois do início, quando ainda estava na identificação de locutores. A ação era **Curar selecionados**, sem renderização nesse processo. Esses tempos são anteriores à política atual de pausa e limite editorial.

| VOD | Preparação até início da IA | Curadoria até início do download final | Download final | Referência no log |
|---|---:|---:|---:|---|
| Coringa | 16m59s | 2h06m04s | 31s | Linhas 3, 102, 789 e 816 |
| Stag | 9m47s | 2h01m26s | 40s até a falha | Linhas 817, 907, 1565 e 1582 |
| GabePeixe | ASR iniciou às 23:02:58 e o último bloco foi iniciado às 23:13:04 | Sem início registrado | Três cortes comunitários já salvos | Linhas 1611, 1642, 1697 e 1722 |

Contagem no mesmo log: OpenRouter `429` × 1.003, validação × 257, `400` × 16. Gemini `503` × 20, `504` × 11, timeout de leitura × 7. A auditoria anterior já havia medido aproximadamente **2h19min** em duas execuções para outro VOD do Stag de 6h52min49s. Trata-se de outra amostra, tomada sob outro desenho de curadoria. [Auditoria anterior, página 1](../pdf/Cadim%20de%20Live%20-%20Auditoria%20tecnica.pdf)

A máquina medida é Windows 11, Ryzen 5 5500 com 6 núcleos e 12 threads, Radeon RX 6600 e 31,9 GiB de RAM. O ambiente usa Python 3.14.3, FFmpeg 9.1, Faster-Whisper 1.2.1, CTranslate2 4.9.0 e Torch 2.11.0 CPU. FFmpeg anuncia `ass`, `subtitles`, AMF, QSV, NVENC e libx264. AMF foi o encoder efetivamente usado neste teste.

| Amostra de 20 s | Extração WAV mono 16 kHz | Whisper `tiny` CPU/int8 | CPU do processo na etapa ASR | Pico acumulado do processo Python | Render AMF | Saída |
|---|---:|---:|---:|---:|---:|---|
| Coringa, quadro inteiro, carregamento inicial do ASR | 0,121 s | 2,289 s | 8,953 s | 277,6 MiB | 8,747 s | 1080 × 1920, 60 fps, 20 s |
| GabePeixe, split, modelo ASR já carregado | 0,091 s | 0,780 s | 5,172 s | 283,7 MiB | 7,306 s | 1080 × 1920, 60 fps, 20 s |

Fontes locais da amostragem: exportações `curado-95b679b69ebf353a5e919d97` e `curado-929e90c7986ee3b337574a13`. Foram usados os primeiros 20 s da janela final de cada `CuratedExport`, com o arquivo `clips_raw` indicado pelo manifesto e saída isolada. O ASR foi executado com `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1` e uma instância de `Transcriber`. A medição de RAM é o pico do próprio processo Python, sem memória dos subprocessos. Os logs históricos não medem CPU, GPU ou RAM por etapa. Os dois trechos são uma leitura local de execução, sem comparação de qualidade entre layouts e sem extrapolação para 4 × 15h.

## Resultado e pendências

| Verificação | Resultado |
|---|---|
| SHA público e correspondência com os arquivos locais enviados | PASS |
| `.venv\Scripts\python.exe -m pytest -q --disable-warnings` | PASS. 206 testes e 29 subtestes em 56,48 s. |
| Rota CLI de agenda, reproduções isoladas e duas exportações AMD AMF | PASS para o escopo medido. |
| MP4 originais de referência e identificação do corpus congelado | PASS. Os dois originais foram identificados por SHA-256 e conferidos ao longo da linha do tempo. |
| Medição equivalente depois da mudança em 4 × 15h | PENDENTE. A exigência de 120 minutos será medida na Fase Cinco. |
| Uso da OCI, restore de Drive, integração viva dos publicadores e R$0 | PENDENTE. Os testes locais desta fase não certificam esses ambientes. |

Os dois MP4 e os intervalos observados ficam como comparação da Fase Zero. A Fase Quatro deve executar a regressão de legendas e enquadramento nas mesmas janelas.

## Candidatos locais para o corpus de mídia

Foram localizadas quatro exportações v7 do Stag compatíveis com o perfil descrito no plano. Todas foram decodificadas integralmente com `ffmpeg -xerror -err_detect explode` e verificadas com FFprobe. Em todos os arquivos, o vídeo era H.264 `yuv420p`, 1080 × 1920 a 60 fps, com áudio AAC. Nenhum trazia uma faixa separada de legendas. Os textos observados já estão gravados nos pixels.

| Arquivo | Duração | Verificação visual comparada à fonte horizontal |
|---|---:|---|
| `curado-19427ed00ef6521fe6186dfd.mp4` | 57,500 s | Em 57,200 s, o diálogo na parte inferior já aparece no bruto do jogo. |
| `curado-b5cce107b084be73046e2941.mp4` | 74,934 s | Em 4,200 s, a legenda no meio da gameplay aparece na exportação e está ausente no quadro bruto correspondente. |
| `curado-b9e46b3a9b19cc7cf7cca83b.mp4` | 74,533 s | Em 37,267 s, coexistem a legenda original do jogo na parte inferior e uma sobreposição editorial no meio. |
| `curado-d3a013531bf9869d55b6cada.mp4` | 74,920 s | Em 56,190 s, a sobreposição editorial com o nome Zamigus aparece apenas na exportação. |

Os quatro exibem facecam acima e gameplay abaixo nos quadros amostrados. O gancho estava presente em 0,500 s e 3,900 s e ausente em 4,200 s. A amostragem inclui ainda um quadro em cada quarto do clipe e outro perto do fim. Ela não comprova a sincronização linha a linha, a precisão do tracking ao longo de toda a cena ou a identidade dos arquivos citados no plano. O corpus inclui apenas exemplos de gameplay com facecam. A baseline anterior contém um ensaio de execução com quadro inteiro.

SHA-256 na ordem da tabela:

```text
184f25dffd21e3a5b4d892ae7da0aaf7dadc3ce7e02e8ae668f826504c960393
e0b876f0aa2480fda4fe8d814d316a351f99c1046840ffdba11407323f74e59d
59b0c5483bca1ba705429b695dc1022ae9a0092a0b7e59328f0d0f8561411685
7bfb1c52e67bbe30f3d9620492c3bf9f9c206f5bbb743339b19e1f0a24cb187d
```

Para repetir a coleta em uma pasta de saída nova, informe os MP4 locais ao verificador:

```powershell
.\.venv\Scripts\python.exe -m scripts.validar_midia_baseline --output temp/fase-zero-repeticao caminho\video.mp4
```

O verificador grava as folhas de quadros e `evidencia.json`, com hash, metadados, timestamps e diferenças de formato. A execução registrada está em [`temp/fase-zero-midia-candidatos/evidencia.json`](../temp/fase-zero-midia-candidatos/evidencia.json). Os PNG `quadros-01.png` a `quadros-04.png` seguem a ordem da tabela. `fonte-01.png` a `fonte-04.png` registram os quadros brutos usados na comparação. Esses arquivos ficam locais em `temp/`.

Os quatro candidatos permanecem como referências suplementares. Os dois arquivos identificados pelo usuário formam o corpus congelado.

## Corpus original confirmado

| Original | Referência local de conteúdo idêntico | Duração | SHA-256 |
|---|---|---:|---|
| `07af5c333e99c1117e4505a8c3f695c5.mp4` | `curado-67b6096eb0928e13134557e3.mp4`, Coringa | 75,000 s | `e94eff293c955c0464c9242decec7b5981a86db02ae580177fe78e147321f047` |
| `ada1d4084d9bbfa3a55ae946c90ebbff.mp4` | `curado-19427ed00ef6521fe6186dfd.mp4`, Stag | 57,500 s | `184f25dffd21e3a5b4d892ae7da0aaf7dadc3ce7e02e8ae668f826504c960393` |

Ambos passaram na decodificação integral e na conferência 1080 × 1920, 60 fps, H.264/AAC. O comparativo inclui quadros antes e depois dos quatro segundos de gancho e ao longo do clipe. Em 37,500 s do Coringa, o recorte vertical corta as laterais do diálogo que já estava gravado no jogo. Em 56,250 s, tanto o diálogo quanto o objetivo no rodapé também aparecem no bruto. O Stag mostra diálogo do jogo em 57,200 s, presente no bruto. Esses pontos passam a ser casos de regressão. A correção de layout e legendas ao longo de todas as cenas continua a ser avaliada na Fase Quatro. [Evidência técnica local](../temp/fase-zero-midia-originais/evidencia.json)
