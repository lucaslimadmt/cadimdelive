# Cadim de Live em uma VM Oracle

## 1. Criar a máquina

1. No [Oracle Cloud Free Tier](https://www.oracle.com/br/cloud/free/), crie sua conta gratuita ou entre na conta existente. Escolha a região de origem com cuidado. A Oracle usa cartão para verificar a identidade e permite manter a conta gratuita sem fazer upgrade. [Cadastro e verificação](https://docs.oracle.com/en-us/iaas/Content/GSG/Tasks/signingup_topic-Sign_Up_for_Free_Oracle_Cloud_Promotion.htm)
2. No console, abra **Compute → Instances → Create instance**. Nomeie a instância `cadim-de-live`, escolha **Canonical Ubuntu 24.04 ARM**, tipo **VM.Standard.A1.Flex**, **2 OCPUs** e **12 GB de RAM**. Confira o selo **Always Free Eligible** e mantenha o volume de inicialização padrão.
3. Escolha uma rede com sub-rede pública e IP público para administração por SSH. Autorize a porta TCP 22 a partir do seu IP. Adicione a chave SSH pública, ou peça que o console gere um par e guarde a chave privada no seu computador. Anote o IP público. [Guia da primeira VM](https://docs.oracle.com/en-us/iaas/Content/Compute/tutorials/first-linux-instance/overview.htm)

O serviço consulta o Telegram a partir da VM e usa as conexões HTTPS de saída. O Streamlit continua local no PC.

Se já tem a VM, o [guia do coordenador da Fase Nove](../../docs/fase-nove-coordenador.md) mostra como delegar o render à GPU do PC pela mesma fila de revisão.

## 2. Copiar o código e instalar

No PowerShell, abra a raiz do Cadim. Substitua os caminhos de exemplo pela chave SSH e pelo IP da sua VM.

```powershell
$cadimChave = 'C:\caminho\chave-oracle.key'
$cadimHost = 'IP_DA_VM'
tar.exe -czf temp/cadim-oracle.tar.gz --exclude=__pycache__ src deploy/oracle main.py config.yaml canais.yaml requirements.txt .env.example scripts/backup_estado.py docs/fase-dez-backup.md
scp -i $cadimChave temp/cadim-oracle.tar.gz "ubuntu@${cadimHost}:~/"
ssh -i $cadimChave "ubuntu@$cadimHost"
```

Na VM, instale os componentes e crie a pasta usada pelo serviço.

```bash
sudo apt update
sudo apt install -y ffmpeg python3-venv fonts-dejavu-core libgl1 libglib2.0-0t64
mkdir -p ~/cadim-de-live
tar -xzf ~/cadim-oracle.tar.gz -C ~/cadim-de-live
cd ~/cadim-de-live
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install --index-url https://download.pytorch.org/whl/cpu 'torch>=2.9.1,<3' 'torchaudio>=2.9.1,<3'
.venv/bin/python -m pip install -r requirements.txt
ffmpeg -version
ffprobe -version
```

No `config.yaml` da VM, ajuste `runtime.hardware_video: false` para a A1. Se a cópia trouxer `ffmpeg_location` ou `whisper_cpp_path` apontando para seu Windows, retire esses caminhos da cópia da VM. O Whisper local e o FFmpeg na CPU atendem ao primeiro teste.

## 3. Configurar e testar o Telegram

1. Abra [@BotFather](https://t.me/BotFather), envie `/newbot` e crie um bot para a Oracle. Abra o chat privado do novo bot e envie `/start`. Se usar também o bot local, dê um token separado a cada ambiente para ambos receberem mensagens.
2. Na VM, crie o arquivo privado e use seu editor. Informe `TELEGRAM_BOT_TOKEN` e uma chave de `OPENROUTER_API_KEYS` para roteamento gratuito. O Ollama local é opcional e exige `OLLAMA_LOCAL_ENABLED=true` e um servidor com o modo nuvem desabilitado. [Criação de bots](https://core.telegram.org/bots/tutorial)

```bash
umask 077
cp -n .env.example .env
chmod 600 .env
nano .env
.venv/bin/python main.py --telegram-chat-id
```

3. Salve o `TELEGRAM_CHAT_ID` exibido no `.env`. Verifique a conexão e instale o serviço.

```bash
.venv/bin/python main.py --telegram-teste
mkdir -p ~/.config/systemd/user
install -m 0644 deploy/oracle/cadim-telegram.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now cadim-telegram.service
journalctl --user -u cadim-telegram.service -f
```

4. No Telegram, envie `/canais` e depois `/gerar 1` para começar com um canal. `/gerar 1 2` inclui dois canais na fila. O bot pega o VOD finalizado mais recente ainda pendente de cada canal. Use `/status` e `/retomar` se houver pendências. A VM entrega as prévias conforme os VODs são renderizados. Para validar a revisão, use **Reservar** ou **Rejeitar**. Ao rejeitar, responda à mensagem que pergunta o motivo.

Os MP4s finais, os checkpoints e as decisões ficam na VM. As prévias do Telegram usam uma cópia reduzida quando necessário. A primeira validação termina na aprovação manual.

O serviço retoma os lotes do Telegram após reiniciar, respeitando a espera entre tentativas e o horário de renovação da cota. Se o log indicar outro processo lendo o mesmo bot, mantenha um único consumidor por token. Se indicar webhook ativo, desative-o na integração que o cadastrou e inicie o serviço novamente. O Cadim mantém a configuração do webhook intacta.

## 4. Habilitar a publicação após validar a revisão

Para usar a VM também como agendador, configure o YouTube por API. Os arquivos OAuth do PC são `data/profiles/youtube_oauth_client.json` e `data/profiles/youtube_oauth_token.json`. Transfira os arquivos necessários por SSH para a mesma pasta na VM e restrinja as permissões a `600`. A publicação no TikTok pelo Buffer exige contas Free verificáveis no Buffer e no Cloudinary. Mantenha o material de teste na revisão até escolher a máquina responsável pela agenda.

O histórico de publicação fica no banco SQLite de cada ambiente. Até a implantação do coordenador, mantenha um único agendador ativo para cada conjunto de canais. Antes de mudar a máquina que publica, pare os agendadores e preserve o banco e os registros das duas máquinas para comparar as filas. Os JSONs antigos são arquivos da migração e deixam de receber novas decisões de publicação.

```bash
.venv/bin/python main.py --verificar-sessoes
install -m 0644 deploy/oracle/cadim-publicacao.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now cadim-publicacao.timer
```

**Aprovar** procura vaga no mesmo dia e informa o resultado no Telegram. O timer repõe a agenda de hora em hora, incluindo clipes guardados com **Reservar**. Para pausar a reposição, use `systemctl --user disable --now cadim-publicacao.timer`.

## 5. Backup e recuperação do coordenador

Para salvar o estado local da VM, execute `.venv/bin/python -m scripts.backup_estado criar` na raiz do projeto. Consulte o [guia de backup e restauração](../../docs/fase-dez-backup.md) para verificar o ZIP, aplicar retenção e enviar uma cópia opcional ao Google Drive.

## Testar só no PC

No painel, salve o **Token do bot do Telegram** e o **Chat ID** em **Configurações**. Use **Testar conexão do Telegram** e depois **Iniciar bot do Telegram**. Para obter o Chat ID localmente, salve primeiro o token, envie `/start` em uma conversa privada e rode:

```powershell
.\.venv\Scripts\python.exe main.py --telegram-chat-id
```

Envie `/pendentes` para receber até três clipes locais prontos que ainda aguardam aprovação.
