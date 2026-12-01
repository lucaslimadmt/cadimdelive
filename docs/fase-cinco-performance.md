# Fase Cinco · Desempenho no PC

**Meta de quatro VODs de 15 horas em até 120 minutos reprovada (FAIL).** O teste usou trechos locais de quatro VODs reais entre 8h12 e 13h58. As duas curadorias pendentes haviam sido canceladas a pedido do Lucas. A validação com downloads, cotas de API e passagem completa até a revisão segue pendente.

## Medições

Windows, Ryzen 5 5500 (12 threads lógicas), Radeon RX 6600 e 32 GB de RAM. A CPU usou faster-whisper `tiny` em int8 com lote de 16. A RX 6600 usou whisper.cpp `tiny` via Vulkan. Os dois motores receberam o mesmo áudio compactado em cada teste. A primeira linha inclui o carregamento do modelo na CPU. O teste de locutores inclui a abertura de um processo por amostra, com os pesos ECAPA locais e sem voz de referência confirmada.

| VOD e tamanho da amostra | Extrair WAV | Compactar | Whisper CPU | Whisper Vulkan | Locutores |
|---|---:|---:|---:|---:|---:|
| Coringa · 120 s | 0,57 s | 0,60 s | 8,09 s | 8,52 s | 23,44 s |
| GabePeixe · 120 s | 0,53 s | 0,62 s | 18,45 s | 3,18 s | 13,74 s |
| Allan Stag · 120 s | 0,66 s | 0,76 s | 5,97 s | 2,20 s | 16,09 s |
| Brabox · 120 s | 0,50 s | 0,57 s | 1,61 s | 2,81 s | 14,31 s |
| GabePeixe · 900 s | 1,74 s | 1,71 s | 55,63 s | 27,88 s | 15,34 s |

Em um mesmo trecho real de 20 s, a exportação levou **13,10 s com AMD AMF** e **24,92 s com libx264**. O FFprobe confirmou 1080 × 1920, 60 fps, H.264, AAC e `yuv420p` nas duas saídas. O AMF economizou 47% do tempo desse render. Os filtros e a entrada foram os mesmos.

As transcrições divergiram. Os dois motores escolheram português no bloco de 15 min, com 32,5% de concordância entre as sequências de palavras. Em outro trecho, escolheram idiomas diferentes. É preciso conferir contra o áudio para saber qual deles acertou mais palavras e bordas de fala. A transcrição segue em CPU por padrão. O Vulkan está instalado no projeto para teste controlado. A renderização já usa AMD AMF neste PC.

## Mudanças no fluxo

- O Whisper salva cada bloco concluído antes de iniciar o seguinte. Ao retomar, recupera a fala, os tempos no relógio do VOD e as marcas de energia. A troca de arquivo, modelo ou intervalo invalida o bloco correspondente. O cache intermediário é removido depois de consolidar o `transcript.json`.
- O replay do chat e a preparação antecipada de áudio passaram a usar filas separadas. Um replay lento deixa de ocupar a fila que prepara o próximo VOD. O modo notebook evita a preparação antecipada.
- A leitura do JSON do Vulkan agora recompõe as letras quando seus bytes vêm divididos entre tokens. O primeiro ensaio de 15 min falhou ao ler um desses tokens. A repetição terminou após a correção.
- Os logs mostram tempo de parede por operação, inclusive download, compactação, transcrição, locutores, prévia 360p, chamada de IA, render e lote até revisão. O campo `cpu_python` mede CPU do processo Python inteiro no intervalo, incluindo atividade sobreposta. FFmpeg, a CLI Vulkan, o subprocesso de locutores e o uso de GPU ficam fora desse campo.

### Complemento · Retomada e análise de locutores

- A descoberta reutiliza a resposta dos blocos avaliados com os três quadros. A retomada reconhece o resultado mesmo depois de remover os JPEGs locais. Mudanças na fala, nas pistas de chat, nos sinais ou no contexto editorial trocam a chave. Blocos avaliados com amostras parciais continuam elegíveis para uma revisão com todos os quadros.
- A etapa de locutores pula a leitura e a detecção de fala em janelas sem falas transcritas fora da busca inicial por referência vocal. O progresso continua cobrindo toda a duração e as falas são classificadas nas mesmas posições.

Em um trecho real de 20 minutos do Brabox a partir de 02:56:00, a etapa de locutores analisou duas das cinco janelas. A média de duas execuções sem cache de locutores passou de **18,06 s para 14,59 s**, cerca de **19% a menos**. As duas versões produziram os mesmos rótulos, tempos, energia e pitch. O ganho depende da distribuição das falas no VOD. [Antes](../temp/fase-cinco-complemento/locutores-antes.json) · [Depois](../temp/fase-cinco-complemento/locutores-depois.json)

### Complemento · Ajuste de CPU do Whisper

Foram comparados dois blocos de 15 minutos de VODs do GabePeixe e do Coringa. O teste usou os mesmos arquivos de áudio compactados, o modelo `tiny` e os mesmos parâmetros de transcrição. Após um aquecimento de 18 segundos, foram cronometradas as duas amostras com 6, 12, 12 e 6 threads. A transcrição completa das duas amostras, com 1.590 palavras e seus timestamps no VOD, foi idêntica nas quatro rodadas.

| Execução em CPU | Tempo médio de transcrição dos dois blocos |
|---|---:|
| Um motor com 12 threads | 25,00 s |
| Um motor com 6 threads | 20,46 s |

O ajuste reduziu o tempo das amostras em **18,2%**. No ensaio inicial, dois motores simultâneos com seis threads cada baixaram de 20,44 s para 19,41 s frente a um único motor com seis threads. Para este PC, foi configurado um motor com **6 threads** para evitar manter duas cópias do modelo pelo ganho adicional de cerca de 5%. A opção **Limite de threads do Whisper em CPU** fica nas configurações locais. O modo notebook ainda aplica o menor limite entre a configuração e seu teto térmico. [Ensaio inicial](../temp/fase-cinco-asr-cpu/evidencia.json) · [Repetição aquecida](../temp/fase-cinco-asr-cpu-confirmacao/evidencia.json) · [Execução com o limite salvo](../temp/fase-cinco-asr-configurada/evidencia.json)

## O gargalo medido e a meta

A compactação dos trechos locais curtos ficou abaixo de um segundo por amostra. A abertura do processo de locutores e o render ainda custam tempo e variam com a fonte. Na linha de base histórica, dois VODs passaram mais de duas horas cada entre o começo da curadoria e o download final. O mesmo lote registrou 1.003 respostas OpenRouter 429 e 20 Gemini 503. [Tempos históricos](fase-zero-baseline.md)

O tempo das amostras variou entre sessões de medição, inclusive para o mesmo áudio. Compare configurações dentro do mesmo ensaio. Uma estimativa por bloco tem alcance limitado porque a fala muda ao longo do VOD, caches podem reduzir trabalho e rede e APIs podem adicionar espera. O teste de ponta a ponta precisa contar o tempo da primeira preparação à entrega dos clipes para revisão e registrar qualidade, volume, cache, chamadas de IA e esperas por cota.

### Execução real após o ajuste do Whisper

Em 27/11/2026, dois usos de **Curar selecionados** analisaram o mesmo VOD do Coringa de 9.857 s (2h44min17s). A primeira tentativa durou **10min31s** até o último registro de curadoria. O download de áudio levou 65,5 s, o Whisper com seis threads somou 115,1 s em 11 blocos e a análise de locutores durou 42,8 s. As chamadas editoriais somaram 218,0 s. A retomada ocupou **6min18s**, com 332,2 s em chamadas editoriais. A transcrição e a análise de locutores vieram do cache. As métricas de operações sobrepostas devem ser lidas individualmente. [Tentativa inicial](../data/logs/f86f33b3c1fb497c9cc845d57cd7760f.log) · [Retomada](../data/logs/cc27dfc407db4ce092328e878e6c0e36.log)

As duas tentativas receberam HTTP 402 nas rotas de vídeo da OpenRouter. O painel passou a manter o motivo dessa recusa junto com eventuais erros de descoberta. O modelo recusado entra em pausa para essa modalidade e tipo de resposta durante a sessão. A política R$0 foi mantida. [Erros da OpenRouter](https://learn.openrouter.ai/courses/first-request/when-a-request-fails)

A retomada gravou o manifesto com três cortes da comunidade e omitiu um corte editorial já confirmado na primeira tentativa. O bruto de 58,7 s e o registro no banco permitiram restaurar o editorial (00:30:00–00:30:48,692). O manifesto volta a ter quatro cortes e conserva o status de análise incompleta. Novas tentativas incompletas preservam cortes anteriores do mesmo VOD e da mesma receita, junto com seus brutos. A seleção completa pode reavaliar o conjunto.

Essas duas execuções mediram a curadoria até a última gravação do bruto. O teste de quatro VODs de 15 horas até a revisão permanece pendente.

## Reprodução

O ensaio lê apenas arquivos informados e usa pesos já disponíveis. Guarda as medições em JSON dentro de uma pasta de saída nova e remove os WAV e MP4 de teste ao sair.

Para comparar dois limites de CPU, repita o comando com os mesmos argumentos de amostragem, trocando `--cpu-threads 6` por `--cpu-threads 12` e usando outra pasta de saída. Para isolar a transcrição, informe apenas `--audio`, `--seconds`, `--cpu-threads` e `--output`.

```powershell
.\.venv\Scripts\python.exe -m scripts.benchmark_local `
  --audio 'temp/<streamer>/<vod>/audio.m4a' --seconds 900 --locutores `
  --vulkan 'data/models/whisper.cpp/windows-vulkan/whisper-cli.exe' `
  --vulkan-model 'data/models/whisper.cpp/ggml-tiny.bin' `
  --render-manifest 'output/<streamer>/<clipe>.json' `
  --output 'temp/fase-cinco-repeticao'
```

O binário Vulkan veio dos pacotes UCRT64 do MSYS2. O modelo multilíngue `ggml-tiny.bin` foi conferido contra o SHA-256 do repositório oficial de pesos. [whisper.cpp no MSYS2](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-whisper.cpp) · [ggml no MSYS2](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-ggml) · [Modelos do whisper.cpp](https://github.com/ggml-org/whisper.cpp/tree/master/models)

O painel aceita o caminho `data/models/whisper.cpp/windows-vulkan/whisper-cli.exe` no campo **Executável whisper.cpp (Vulkan)**. O peso já está na pasta padrão `data/models/whisper.cpp` para o modelo `tiny`.

[Evidência dos ensaios curtos](../temp/fase-cinco-benchmark/evidencia.json) · [Evidência do bloco de 15 minutos](../temp/fase-cinco-bloco-completo-final/evidencia.json)

**Suíte local.** Passaram 244 testes e 29 subtestes, com 11 avisos. As regressões cobrem os checkpoints de transcrição e de quadros, a aplicação do limite de CPU, a preservação do clipe durante retomadas incompletas e o tratamento separado dos erros de vídeo e texto.
