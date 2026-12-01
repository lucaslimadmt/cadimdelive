# Cadim de Live

**@cadimdelive · Um cadim de live todo dia**

Projeto de automação local para transformar trechos de lives da Twitch, Kick e YouTube em clipes verticais para Shorts e TikTok. O painel local gerencia canais, configurações, execução, clipes e agenda.

## Instalação no Windows

Use Python 3.12 de 64 bits como referência e execute os comandos abaixo no PowerShell, na pasta do projeto. Se houver várias versões no computador, use `py -3.12` no primeiro comando.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Os comandos chamam diretamente o Python do ambiente virtual e também funcionam quando o PowerShell restringe a execução de scripts de ativação.

O manifesto inclui `opencv-python` e o MediaPipe instala `opencv-contrib-python` como dependência. Ambos fornecem o módulo `cv2`. A escolha de uma única distribuição deve ser resolvida na etapa de integração da edição de vídeo. [Orientação do OpenCV sobre os pacotes Python](https://pypi.org/project/opencv-python/)

### FFmpeg

Baixe uma compilação para Windows com `libx264`, `libass` e o filtro `drawtext` a partir da página oficial, extraia o pacote e adicione a pasta `bin` ao `Path` do seu usuário. Abra outro terminal e confirme que os dois executáveis estão disponíveis. O garimpo e a edição usam FFmpeg para mídia e FFprobe para validar a saída. [Downloads oficiais do FFmpeg](https://ffmpeg.org/download.html)

```powershell
ffmpeg -version
ffprobe -version
```

### Deno para downloads do YouTube

Para garimpar no YouTube, instale o Deno e confirme com `deno --version`. O pacote `yt-dlp[default]` instala os scripts de JavaScript do yt-dlp, e o yt-dlp detecta o Deno no `Path`. [Guia do yt-dlp para YouTube](https://github.com/yt-dlp/yt-dlp/wiki/EJS)

### Chromium para o Playwright

Instale o navegador para agendar ou autenticar pelo painel. No Windows, o agendador também pode usar o Microsoft Edge instalado se o Chromium do Playwright estiver ausente. [Documentação de navegadores do Playwright](https://playwright.dev/python/docs/browsers)

```powershell
.\.venv\Scripts\python.exe -m playwright install chromium
```

## Configuração inicial

1. Copie o modelo de variáveis de ambiente. Para a curadoria, configure `OPENROUTER_API_KEYS` ou use `OLLAMA_LOCAL_ENABLED=true` com o Ollama rodando em modo local (`OLLAMA_NO_CLOUD=1`). `OLLAMA_MODEL` define o modelo local. As variáveis do processo têm precedência sobre o arquivo. O projeto ignora `.env` no Git.

   ```powershell
   Copy-Item .env.example .env
   ```

2. Em `canais.yaml`, substitua os exemplos pausados. Use `twitch`, `kick` ou `youtube` em `platform` e coloque a URL completa do canal. Adicione ou remova itens sob `channels`. Use `active: true` para ativar e `active: false` para pausar. Defina a cota com `clips_quota` e, se desejar, informe `topic_filter`. Comece com `calibrated: false`. Para iniciar sem canais, use `channels: []`.
3. Em `config.yaml`, ajuste a marca, a duração, as opções de execução e a grade. A duração padrão é de 61 a 90 segundos. A grade usa o fuso `America/Sao_Paulo`. A janela padrão de 09h a 22h30 usa intervalo preferido de 30 minutos.

## Executar

```powershell
.\.venv\Scripts\python.exe main.py
.\.venv\Scripts\python.exe main.py --agenda
.\.venv\Scripts\python.exe iniciar_painel.py
```

O primeiro comando valida a configuração e prepara os diretórios locais. O segundo também imprime a prévia de amanhã. Para abrir o painel em `http://127.0.0.1:8501`, use o terceiro comando ou dê duplo clique em `abrir_cadim_de_live.bat`. Use `Ctrl+C` no terminal para encerrar. [Documentação do Streamlit](https://docs.streamlit.io/develop/concepts/architecture/run-your-app)

O painel abre no **Dashboard**. Use **Consultar transmissões** para buscar lives e VODs recentes dos canais ativos em Kick, YouTube e Twitch. Cada consulta de canal e plataforma tem limite de 45 segundos. O histórico identifica itens **PROCESSADO** e bloqueia a seleção por padrão. Use **Permitir selecionar itens já processados** para liberar uma seleção excepcional.

Marque as transmissões desejadas e use **Continuar para Gerar Clipes → Curar selecionados**. Configure as listas de chaves em **Configurações** e deixe FFmpeg e FFprobe no PATH. Se os executáveis estiverem em outra pasta, informe-a em **Configurações → Status do Sistema Local** ou em `runtime.ffmpeg_location` no `config.yaml`.

A curadoria reaproveita legendas nativas em português no YouTube e usa Whisper na rota de áudio. O FFmpeg compacta o áudio para a transcrição e o mapa temporal recoloca as falas no relógio do VOD original. O painel acompanha seis etapas, com avanço real de download, posição do replay, progresso da transcrição, lotes de visão e ETA aproximado. Em `temp/<streamer_slug>/<vod_id>/` são mantidos o áudio, a transcrição, o replay indexado por segundo, as prévias leves e os cortes escolhidos. O histórico é atualizado após a análise e os downloads finais.

A busca editorial usa a fala para descobrir histórias e opiniões. Chat, clipes públicos, picos de reprodução e voz reconhecida direcionam os quadros da análise visual. Jogadas e reações que dependem de imagem passam por confirmação com uma prévia curta. [Curadoria seletiva](docs/fase-seis-triagem.md)

Os cortes confirmados são ajustados a pausas próximas. Só depois o Cadim escreve o gancho, o título e a legenda com base na janela final. Avaliações de cortes parecidos ajudam a ordenar os candidatos que passaram no crivo. [Narrativa e feedback](docs/fase-sete-narrativa.md)

Em **Gerar Clipes → Editar em 9:16**, o FFmpeg exporta os cortes locais que ainda aguardam edição para `output/<streamer_slug>/`, com MP4 de `1080x1920` e manifesto JSON. A exportação funciona offline. Para mudar o gancho de um clipe já exportado, use **Aprovação → Ajustar este clipe**. Em **Clipes Gerados**, é possível assistir ao MP4, copiar a descrição e abrir a pasta.

Na edição automática, o Cadim cruza bordas que permanecem na mesma posição com a presença do rosto ou com a região salva da webcam. Quando o áudio original do VOD está disponível localmente, compara dois pontos do bruto com a referência para confirmar o segundo real em que o download começou. Ambas as técnicas foram adaptadas do [PeakCut](https://github.com/haziqahmedqasmi/PeakCut) sob a [licença MIT](src/editor/PEAKCUT-LICENSE.txt).

Em **Streamers**, os links de cada plataforma e as preferências de enquadramento e duração são salvos no `canais.yaml`. Use **Recorte manual da facecam** para informar posição e tamanho como porcentagens do quadro original. A curadoria multimodal usa o layout confirmado em cada prévia. O recorte manual e a detecção local continuam disponíveis para o fluxo textual. Em **Configurações**, as integrações são armazenadas no `.env`, e a janela de execução é salva separadamente da grade de publicação.

Em **Streamers**, defina as categorias preferidas separadas por vírgula e o modo padrão. Em **Gerar Clipes**, você pode mudar o modo e os termos para cada transmissão. O filtro usa correspondência parcial sem diferenciar maiúsculas e minúsculas. Quando a plataforma fornece capítulos, só os intervalos correspondentes passam por download, Whisper e Gemini. Sem capítulos, o painel usa a categoria geral do VOD. Se ela não bater, use **Rodar este item em Live completa**.

Em **Configurações → Status do Sistema Local**, você pode verificar o encoder e o motor Whisper e escolher o modelo `tiny`, `base` ou `small`. O FFmpeg testa AMD AMF e NVIDIA NVENC antes de usar o dispositivo, com fallback para libx264. O campo **Limite de threads do Whisper em CPU** permite ajustar a transcrição para a máquina. Use **0** no painel para voltar à escolha automática. Para usar Vulkan, configure um `whisper-cli.exe` com suporte Vulkan e tenha o arquivo `ggml-<modelo>.bin` na pasta `models` ao lado do executável ou no caminho informado no painel. [Documentação do whisper.cpp](https://github.com/ggml-org/whisper.cpp#vulkan-support)

O FFmpeg também detecta Intel Quick Sync. O faster-whisper da curadoria usa lotes de 16 e salva os blocos de transcrição concluídos para retomar se o lote for interrompido. Em modo padrão, a preparação do áudio do próximo VOD pode rodar enquanto o VOD atual é transcrito, mesmo com o replay do chat em andamento. **Modo Notebook (economia térmica)** desliga essa preparação antecipada e limita o Whisper a cerca de 65% das threads lógicas. Os logs registram o tempo de cada etapa. Consulte as [medições da RX 6600 na Fase Cinco](docs/fase-cinco-performance.md).

Para usar a janela de execução com o Agendador de Tarefas do Windows, configure a ação com o Python da `.venv` e os argumentos `main.py --curar-agendado <fila.json>`. A fila pode ser reutilizada de `data/state/filas/`. No horário padrão, novos blocos param às 06:00 (São Paulo). O lote usa o tempo restante para concluir os cortes disponíveis, renderizar e limpar os temporários exportados. Checkpoints e brutos pendentes ficam disponíveis para retomar.

Quando a limpeza pós-exportação está ativa, o painel remove o áudio e os brutos assim que todos os cortes do VOD têm MP4 final validado. Os manifestos e a transcrição são preservados. Para aplicar um novo gancho depois dessa limpeza, autorize o reprocessamento do VOD no Dashboard. **Limpar arquivos temporários** libera o cache de `temp/` quando a pipeline está ociosa. Os MP4 finais e os arquivos de estado ficam preservados.

Ao reabrir o painel, o Cadim verifica se o processo do lote anterior ainda está ativo. Registros órfãos são removidos e o áudio em cache fica disponível para retomar a curadoria. Em **Gerar Clipes**, **Destravar execução anterior** confere o estado novamente e libera o painel assim que o sistema soltar a trava.

### Calibrar e garimpar

No `canais.yaml`, ative pelo menos um canal com transmissões arquivadas. Use a URL do **canal** e mantenha `calibrated: false` na primeira execução.

```powershell
.\.venv\Scripts\python.exe main.py --calibrar
.\.venv\Scripts\python.exe main.py --garimpar
```

- `--calibrar` é um comando legado da CLI e usa até dez VODs recentes por canal, incluindo VODs já concluídos. Na Kick, o padrão são três, ajustáveis em `calibration.kick_vods_limit`. A calibração calcula média e desvio padrão em janelas de 10 segundos, aprende reações recorrentes, grava o perfil em `data/profiles/` e atualiza `calibrated: true` quando há dados suficientes. Para refazer a calibração pela CLI, volte a flag para `false`.
- `--garimpar` reutiliza perfis válidos e calibra os canais que precisarem. Para cada VOD novo, seleciona até `clips_quota` candidatos sem sobreposição, com a duração configurada. Baixa cada intervalo com até 10 segundos de margem em cada ponta, respeitando os limites do VOD. As margens podem se cruzar. Um VOD curto pode caber inteiro no intervalo com margem.
- Os arquivos e seus JSONs ficam em `temp/<streamer_slug>/<vod_id>/`. O JSON registra o candidato, o intervalo solicitado à origem e a duração medida. O FFmpeg conserva os quadros-chave do original, portanto o início efetivo pode variar alguns segundos. A leitura de manifestos e fragmentos de preparação faz parte do download.
- Com `notebook_eco_mode: true`, o garimpo baixa um trecho por vez, limita o vídeo a 480p e pede uma thread de entrada ao FFmpeg. No modo padrão, o teto é de 720p. O código copia os fluxos sem recodificar.
- O histórico em `data/state/cadim.sqlite3` registra VODs concluídos com trechos ou sem picos. Falhas ficam pendentes. Uma nova execução retoma o plano já salvo e reutiliza os trechos que têm mídia e metadados completos.

O replay precisa estar disponível para leitura. O chat-downloader atende Twitch e YouTube. Se o parser do YouTube falhar antes de emitir mensagens, o garimpo tenta ler a faixa de chat do yt-dlp. Na Kick, usa a interface web de replay do player, sujeita a mudanças e limites do provedor. Se um replay estiver ausente, bloqueado ou temporariamente indisponível, a CLI registra o motivo e segue com o restante do trabalho. [Plataformas do chat-downloader](https://github.com/xenova/chat-downloader) · [Referência da paginação de replay na Kick](https://github.com/75ohmantenna/chat-downloader-fork/blob/master/docs/kick-integration-guide.md)

Na Kick, o leitor espera 0,5 s entre páginas e 2 s antes de começar cada VOD. Um HTTP 429 permite até duas novas tentativas, com recuo de 2 s e 4 s. Se a Kick pedir mais tempo em `Retry-After`, a rotina respeita a espera até 30 s e adia a consulta quando o prazo for maior.

A calibração da Kick lê até 120 páginas ou 90 s por VOD. O garimpo lê até 500 páginas ou 300 s por VOD. Cada solicitação tem limites de 4 s para conexão, 8 s de inatividade de leitura e 15 s supervisionados de duração total. O log mostra a primeira página, novos marcos a cada dez páginas e atualizações aproximadamente a cada dez segundos, inclusive quando está aguardando dados.

Após um 429 ou um limite de tempo/páginas, a calibração pode usar um replay parcial com pelo menos seis janelas cobertas e 20 mensagens válidas nessas janelas. A janela mais antiga da leitura pode estar cortada e fica fora das estatísticas. Perfis assim têm `source: partial`. Se houve 429, zero mensagens válidas e nenhum perfil salvo, a rotina grava um perfil provisório com `source: fallback` e mantém `calibrated: false`. Um perfil existente é preservado se a nova tentativa não produzir dados suficientes. O garimpo mantém pendentes os VODs cujo replay ficou incompleto. Se o limite persistir, aguarde alguns minutos e reduza o lote.

### Editar trechos pendentes

Instale o aplicativo Ollama para Windows se for usar o editor local. Com o serviço ativo, baixe o modelo padrão abaixo. Se `OLLAMA_MODEL` indicar outro modelo local, baixe esse modelo. [Ollama no Windows](https://docs.ollama.com/windows)

```powershell
ollama pull qwen2.5:3b
.\.venv\Scripts\python.exe main.py --editar
```

O comando lê os pares de mídia e JSON criados pelo garimpo, inclusive de canais que foram pausados depois do download. Também é possível combinar `--garimpar --editar` para executar as duas etapas em ordem.

- O Whisper usa `small` em CPU/int8 no modo eco. No modo padrão, usa `medium` em CUDA/float16 quando disponível e recorre a `base` em CPU/int8 em caso de falha. A primeira execução baixa os pesos para `data/models/`.
- O Editor Chefe legado usa Ollama quando o modo local estiver habilitado. Se o serviço estiver indisponível, a transcrição fica salva e o vídeo bruto permanece pendente. Reprovações ficam registradas para evitar repetir a análise.
- A decisão aprovada usa offsets relativos ao arquivo bruto. A edição confere os limites de fala e exige duração **maior que 61 s e menor que 90 s** com o padrão. O MP4 final tem 1080×1920, H.264, gancho, assinatura e áudio AAC quando há áudio na origem. A descrição permanece no manifesto para a postagem.
- A facecam é estimada por um rosto estável em um dos cantos. O MediaPipe usa um modelo pequeno baixado no primeiro uso. Se a detecção não puder ser usada, o vídeo original fica centralizado sobre fundo desfocado. No Windows, o renderizador usa Arial quando a fonte configurada estiver ausente. [Modelo do detector de rostos do MediaPipe](https://developers.google.com/edge/mediapipe/solutions/vision/face_detector#models)
- Cada MP4 tem um JSON em `output/<streamer_slug>/` com offsets, título, descrição com crédito, hashtags e informações da renderização. Com `editing.cleanup_processed_temp: true`, o bruto e seus arquivos auxiliares são removidos depois que o par final é gravado. Brutos de VODs com garimpo parcial são mantidos até o garimpo concluir.

### Agendar clipes e executar a pipeline

1. Em **Configurações → Controles atuais da pipeline e publicação**, escolha as plataformas, indique o público dos clipes do YouTube e ajuste a grade e o limite total de envios. Use um perfil e contas adequados a todos os clipes que entrarão no mesmo lote.
2. Em **Aprovação → Controles de publicação**, clique em **Abrir login no navegador**. Entre nas contas e feche as abas do Studio depois de concluir a autenticação. A sessão fica em `data/profiles/browser_profile/`. A pasta contém dados de login e deve ficar no computador.
3. Use **Verificar sessões** para conferir o acesso aos Studios sem transferir vídeos. **Aprovar e agendar** libera a versão revisada e procura a próxima vaga, inclusive nos dias seguintes. Se uma prioridade continuar na fila, **Tentar agendar este clipe** permite antecipar a próxima tentativa automática. **Pipeline completa** prepara os clipes para aprovação.
4. Se um envio ficar **Sem confirmação**, use **Autorizar novo envio** no card do clipe. O Cadim consulta o YouTube quando conhece o ID do envio e preserva o bloqueio se ele ainda estiver agendado ou visível. Quando faltar informação da conta ou do vídeo, confira o envio anterior na plataforma e marque a confirmação no card. A autorização recupera a aprovação e a fila originais. Use **Tentar agendar este clipe** ou **Agendar** para enviar.
5. Se você excluir no Studio um vídeo que o Cadim ainda mostra como **Agendado** ou **Publicado**, clique em **Verificar no YouTube** no card. Se o ID não estiver mais no canal vinculado, o Cadim recupera a aprovação e libera a vaga na agenda. A verificação consulta o YouTube e atualiza a fila local.

```powershell
.\.venv\Scripts\python.exe main.py --login-browser
.\.venv\Scripts\python.exe main.py --agendar
.\.venv\Scripts\python.exe main.py --pipeline
```

- A agenda usa o fuso de São Paulo e mantém reservas locais independentes por plataforma. O primeiro horário livre precisa estar a pelo menos 20 minutos. O TikTok aceita horários em passos de cinco minutos e até dez dias à frente. Compare a grade local com compromissos adicionados manualmente nos Studios. [Agendamento no YouTube](https://support.google.com/youtube/answer/1270709) · [Agendamento no TikTok](https://ads.tiktok.com/business/en-US/blog/introducing-video-scheduler-now-you-can-plan-tiktoks-in-advance)
- Com **Revisar antes de transferir**, **Agendar** salva rascunhos locais. Para liberar um envio, confira o clipe e aprove o item na aba **Aprovação**. A plataforma recebe o vídeo na próxima execução do agendador. **Descartar** bloqueia os envios locais pendentes.
- Se a conexão cair depois do início da transferência, a reserva fica marcada para conferência. Em **Aprovação → Conferência no Studio**, confirme o estado observado ou autorize um novo envio depois de verificar que nenhum vídeo ou rascunho ficou na conta.

## Estrutura

| Diretório | Responsabilidade |
| --- | --- |
| `src/crawler/` | Busca de VODs e download dos intervalos selecionados |
| `src/intelligence/` | Calibração do chat das últimas dez lives, radar de chat, transcrição Whisper e Editor Chefe IA |
| `src/editor/` | Composição 9:16 com facecam, tela principal, gancho e assinatura |
| `src/uploader/` | Fila, grade e agendamento no YouTube Studio e no TikTok Studio |
| `src/ui/` | Painel local Streamlit |
| `src/utils/` | Configuração e caminhos. Base para logs, limpeza de temporários e desligamento |
| `data/profiles/` | Perfis JSON de chat calibrados por streamer |
| `data/state/` | Banco local `cadim.sqlite3` com histórico, curadoria, feedback e fila de publicação. A pasta também guarda o log do painel |
| `temp/` | Arquivos intermediários |
| `output/` | Clipes renderizados |
| `data/revision_sources/` | Segmentos com margem e transcrições recortadas, usados para reeditar |

Para cada VOD da Kick ou Twitch, o Cadim prepara até três clipes da comunidade, em ordem de visualizações, além da curadoria própria. Cada trecho precisa corresponder ao relógio do VOD e à janela selecionada. Os cortes duplicados ficam em uma única versão, com preferência pelo clipe da comunidade. O painel e o Telegram mostram a origem e as visualizações antes da aprovação. Na Twitch, preencha **Twitch Client ID** e **Twitch Client Secret** em **Configurações**, ou use `TWITCH_CLIENT_ID` e `TWITCH_CLIENT_SECRET` no `.env`. O YouTube pode acrescentar picos do mapa de **Mais reproduzidos**. [Referência da API de clipes da Twitch](https://dev.twitch.tv/docs/api/reference/clips)

A descoberta prioriza a transcrição em blocos com fala suficiente. Quadros ajudam em blocos com poucas falas ou sinais da comunidade. A análise editorial tem até 20 minutos por VOD em cada tentativa. Os cortes disponíveis e os blocos analisados ficam salvos para a próxima execução.

## Curadoria multimodal

Cadastre `OPENROUTER_API_KEYS` em **Configurações → Chaves de API & Integrações**. A curadoria usa a primeira chave e restringe as consultas a modelos gratuitos com preço máximo zero. A confirmação em vídeo exige um modelo gratuito compatível. Quando a cota da conta termina, a curadoria textual pode continuar com o Ollama local. As etapas que dependerem da cota ficam em `WAITING_QUOTA` e podem ser retomadas depois do horário informado. A trava R$0 bloqueia as chamadas e os testes de chave de Gemini e Groq enquanto o Cadim não puder verificar a cobrança. [Política R$0](docs/fase-um-custo-zero.md)

A curadoria lê a transcrição em blocos de 12 minutos com contexto nas divisas, atividade de chat disponível e quadros pontuais. Cada proposta precisa indicar um acontecimento e seu contexto, auge e desfecho. Falas candidatas devem constar na transcrição local. Propostas dependentes da imagem passam por uma conferência em vídeo do momento. O corte respeita as bordas das palavras e a faixa de 20–75 s. O piso editorial é 70 e, em caso de sobreposição, prevalece a maior nota. A quantidade final acompanha os momentos aprovados. O PC pode baixar dois cortes finais em paralelo e o Modo Notebook usa um download por vez. Os resultados salvos permitem retomar a análise.

### Perfil de voz local

Instale as dependências de `requirements.txt` no mesmo ambiente do painel. A voz é segmentada pelo VAD local do faster-whisper e comparada com o modelo público SpeechBrain ECAPA-TDNN. Na primeira execução, os pesos do modelo são baixados. O áudio analisado e o vetor de referência ficam no computador. PyTorch usa CUDA quando disponível e CPU nos demais casos. [VAD do faster-whisper](https://github.com/SYSTRAN/faster-whisper/blob/master/faster_whisper/vad.py) [Modelo SpeechBrain](https://huggingface.co/speechbrain/spkrec-ecapa-voxceleb) [Instalação do TorchAudio](https://docs.pytorch.org/audio/main/installation.html)

Em **Streamers → Perfil de voz do streamer**, envie 15 a 30 segundos de fala limpa ou escolha, ouça e confirme um trecho de um `audio.m4a` local. A confirmação grava um `.npy` em `data/voiceprints/`. A sugestão de uma fala inicial continua provisória até a confirmação. Para aplicar uma referência nova a um VOD já concluído, use **Permitir selecionar itens já processados** no Dashboard.

Os segmentos podem receber `[STREAMER]`, `[PESSOA_PRESENTE]`, `[JOGO_MIDIA]` ou `[INCERTO]`. A distinção de outras vozes depende do contexto da fase. Quando SpeechBrain, Torch ou o modelo estiverem indisponíveis, o log identifica o fallback e guarda energia e pitch dos trechos analisados com identidade `[INCERTO]`. A variação acústica só pontua a voz reconhecida do streamer e, em IRL, pessoas presentes.

Em **Gerar Clipes**, abra o corte bruto para ver o trecho antes da edição. Em **Aprovação → Editar título e descrição**, salve o texto direto no manifesto. Use **Ajustar este clipe** para alterar bordas, gancho ou layout e renderizar apenas esse clipe. O ajuste individual tem prioridade sobre o cadastro e a detecção. O layout com webcam usa 730 px para a câmera e 1190 px para gameplay, com os dois quadros preenchidos e sem distorção. O **Full-Cam IRL** preserva a largura da cena. A descrição acrescenta o nome do streamer, o jogo quando identificado e as hashtags. O YouTube conserva a história inteira na adaptação ao limite. Se a duração exceder o que cabe com aceleração moderada, o clipe aguarda ajuste antes do envio.

**Pipeline completa** usa a fila selecionada ou consulta o conteúdo recente dos canais ativos. A execução termina em **Aprovação** e o agendador exige aprovação manual. Logs individuais ficam em `data/logs/`, com histórico acrescentado em `data/state/painel_execucao.log`. Um VOD com análise incompleta permanece disponível para retomada. A atualização preserva os clipes compatíveis e reaproveita o áudio e a transcrição já salvos.

O painel, a CLI e o Telegram na mesma máquina consultam o mesmo SQLite. A importação dos históricos JSON ocorre uma vez. Para conferir a migração e indexar clipes e checkpoints já existentes com o Cadim parado, execute `.\.venv\Scripts\python.exe -m scripts.migrar_estado`. [Migração e volta para a versão anterior](docs/fase-dois-estado-canonico.md)

Se uma execução for interrompida, abra **Gerar Clipes → Retomar pendências** ou rode `.\.venv\Scripts\python.exe main.py --retomar-pendencias`. A seleção salva pode ser retomada sem voltar ao Dashboard. Depois de uma interrupção abrupta, o trabalho fica disponível quando vencer a reserva da execução anterior, em até um minuto após a última renovação. Pendências de cota seguem o horário registrado. [Retomada e conflitos do Telegram](docs/fase-tres-retomada.md)

### Enquadramento, legendas e espaço

O split mantém a webcam em cima e a largura original do gameplay embaixo. No modo IRL, a cena inteira fica visível. A fala do Cadim começa com legendas desativadas. Para ativá-las, use **Legendas de fala** em **Ajustar este clipe** ou habilite o padrão em **Configurações**. As legendas ficam numa faixa própria e usam os horários salvos na transcrição. O texto que já veio gravado no vídeo continua visível.

O Cadim guarda o trecho bruto com margem, a transcrição desse intervalo e o layout para reedição. Com a limpeza ligada, os áudios e brutos de trabalho de um VOD concluído podem ser removidos de `temp/` depois que todos os cortes estiverem seguros. O padrão é manter as fontes por sete dias depois da publicação ou do descarte em todos os destinos. O MP4 final continua na galeria. [Validação do renderer e política de retenção](docs/fase-quatro-midia.md)

### Revisão pelo Telegram

Configure o token do bot e o Chat ID em **Configurações**. Abra a conversa do bot no Telegram, envie `/start` e clique em **Iniciar bot do Telegram** no painel. Pelo terminal, use `.venv\Scripts\python.exe main.py --telegram`. Com o PC ligado, o bot acompanha as novas exportações do painel e da CLI. O log do processo iniciado pelo painel fica em `data/logs/telegram/worker.log`.

**Aprovar** tenta agendar o clipe em uma vaga do mesmo dia nas plataformas configuradas e informa o resultado no chat. **Reservar** guarda o clipe para reposição da agenda. **Rejeitar** solicita o motivo da decisão. Você pode promover um clipe reservado tocando em **Aprovar** na própria prévia.

A aba **Aprovação** separa os clipes enviados ao Telegram dos vídeos editados nas últimas 24 horas. Os arquivos antigos continuam disponíveis pela **Galeria**. **Agendados** e **Publicados** acompanham as confirmações das plataformas e têm filtro por streamer.

Você pode aprovar, reservar ou rejeitar outros clipes enquanto um envio está em andamento. O painel salva a decisão e inicia o próximo agendamento quando o atual terminar.

Use `/pendentes` para solicitar um lote de até três prévias e `/status` para acompanhar a fila. Responda diretamente à prévia com `/gancho novo texto`, `/legenda novo texto` ou `/corte +3 -2` para colocar um ajuste em segundo plano. Se um envio ficar sem confirmação, confira o chat antes de usar `/reenviar`. [Revisão no Telegram](docs/fase-oito-telegram.md)

### Publicação por API

Selecione os métodos em **Configurações → Agendamento de Execução → Conexões de publicação**. A fila só transfere as versões aprovadas. **Verificar sessões** apenas confere as conexões. A tentativa por API conserva o ID remoto e a confirmação de horário na mesma fila. Se o envio ficar sem confirmação, confira a plataforma antes de autorizar nova tentativa.

O painel mostra o título de publicação com o nome do streamer, o acontecimento e o jogo identificado na categoria do capítulo ou do VOD. Ajuste o nome exibido em **Streamers → Nome nas postagens**. Trechos de IRL, conversa e react usam o streamer e o acontecimento.

Em **Configurações → Conexões de publicação**, defina a duração máxima dos Shorts do YouTube. O padrão é 60 segundos. Quando um clipe aprovado excede o limite, o Cadim gera uma cópia temporária, confere a duração com FFprobe e agenda essa versão na próxima vaga. A adaptação mantém os primeiros quatro segundos em ritmo normal, acelera levemente o restante quando cabe no limite e recorta o final quando seria necessária uma aceleração maior. O arquivo original é usado no TikTok. Reivindicações de direitos autorais ainda podem restringir Shorts mais curtos. [Regras de direitos autorais para Shorts](https://support.google.com/youtube/answer/15424877?hl=pt-BR)

**YouTube**

1. Habilite a **YouTube Data API v3** no Google Cloud e configure a tela de consentimento. Crie um cliente OAuth do tipo **App para computador** e salve o JSON em `data/profiles/youtube_oauth_client.json`. Para uso contínuo, confira o estado do app no Google Cloud. No modo **Testing** para usuários externos, o token de renovação de permissões do YouTube dura sete dias. [OAuth para aplicativos de computador](https://developers.google.com/identity/protocols/oauth2/native-app) · [Validade dos tokens](https://developers.google.com/identity/protocols/oauth2)
2. Selecione **API oficial do YouTube**, defina se o conteúdo é para crianças e clique em **Conectar YouTube**. Autorize o canal correto no navegador padrão. O Cadim grava os tokens em `data/profiles/youtube_oauth_token.json` e os renova durante o uso.
3. Use **Verificar sessões** para conferir o nome do canal. Depois, aprove um clipe de teste e confira no Studio o agendamento e o horário de São Paulo.
4. O Cadim confere se o vídeo tem formato vertical ou quadrado e até três minutos. Após o envio, aguarda até dois minutos pelo processamento no YouTube para aplicar a miniatura vertical baseada no gancho. Se ainda estiver pendente, use **Sincronizar miniatura** no card do clipe ou **Aprovação → Controles de publicação → Sincronizar publicação** para conferir todos os pendentes. [Formato do Shorts](https://support.google.com/youtube/answer/15424877) · [Miniaturas pelo YouTube Data API](https://developers.google.com/youtube/data/reference/rest/v3/thumbnails/set)

**TikTok pelo Buffer**

Selecione **Buffer** e **Cloudinary Free** em **Configurações → Agendamento de Execução → Conexões de publicação**. **Verificar sessões** confere a conta TikTok, os limites da organização no Buffer e o plano e os créditos do Cloudinary. O Cadim usa até 10 vagas simultâneas no Buffer e confere a franquia antes de hospedar cada MP4. Quando a cota estiver ocupada ou indisponível, o clipe permanece aprovado na fila. O R2 continua bloqueado pela política R$0. As cópias temporárias identificadas pelo Cadim podem ser limpas após a confirmação da publicação. [Fila do Buffer Free](https://support.buffer.com/articles/how-many-posts-can-i-schedule-in-advance-Kmy2IEecqm) · [Créditos do Cloudinary Free](https://cloudinary.com/documentation/billing_and_plans)

Com o Telegram configurado, o agendador avisa sobre confirmações, falhas de conexão e postagens verificadas em execuções seguintes. O Agendador de Tarefas do Windows pode repor a fila de hora em hora com o PC ligado e uma sessão do Windows aberta.

Responda ao vídeo com `/aprovar motivo` para agendar, `/reservar` para guardar na reserva, `/rejeitar motivo` para registrar o descarte, `/gancho texto` ou `/legenda texto` para editar. Use `/corte +3 -2` para começar três segundos depois e terminar dois segundos antes, respeitando a margem do bruto. A versão revisada volta para o mesmo chat. A aprovação e a reserva usam a fila do painel.

### Reserva de publicação

`Aprovar` procura horários do mesmo dia na janela configurada. O Cadim preserva os horários já reservados e, se necessário, reduz o intervalo preferido até 10 minutos. Prioridades que não couberem continuam pendentes para revisão no painel. O estoque de reserva oferece os clipes por nota decrescente depois das prioridades e pode ocupar vagas em dias seguintes.
`.venv\Scripts\python.exe main.py --agendar` verifica ambas as filas, inclusive quando não há live.

Para habilitar a reposição automática no Windows com o usuário conectado, execute
`powershell -File .\configurar_agenda_diaria.ps1 -Horario 07:30` uma vez. A tarefa roda de hora em
hora no minuto informado, usa as conexões salvas e grava cada execução em `data/logs/`. O Windows
inicia a agenda pelo `pythonw.exe`, sem abrir um terminal.
