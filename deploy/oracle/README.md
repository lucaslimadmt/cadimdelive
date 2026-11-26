# Cadim de Live em uma VM Oracle

## 1. Criar a máquina

1. No [Oracle Cloud Free Tier](https://www.oracle.com/br/cloud/free/), crie sua conta gratuita ou entre na conta existente. Escolha a região de origem com cuidado. A Oracle usa cartão para verificar a identidade e permite manter a conta gratuita sem fazer upgrade. [Cadastro e verificação](https://docs.oracle.com/en-us/iaas/Content/GSG/Tasks/signingup_topic-Sign_Up_for_Free_Oracle_Cloud_Promotion.htm)
2. No console, abra **Compute → Instances → Create instance**. Nomeie a instância `cadim-de-live`, escolha **Canonical Ubuntu 24.04 ARM**, tipo **VM.Standard.A1.Flex**, **2 OCPUs** e **12 GB de RAM**. Confira o selo **Always Free Eligible** e mantenha o volume de inicialização padrão.
3. Escolha uma rede com sub-rede pública e IP público para administração por SSH. Autorize a porta TCP 22 a partir do seu IP. Adicione a chave SSH pública, ou peça que o console gere um par e guarde a chave privada no seu computador. Anote o IP público. [Guia da primeira VM](https://docs.oracle.com/en-us/iaas/Content/Compute/tutorials/first-linux-instance/overview.htm)

O serviço consulta o Telegram a partir da VM e usa as conexões HTTPS de saída. O Streamlit continua local no PC.

## 2. Copiar o código e instalar

No PowerShell, abra a raiz do Cadim. Substitua os caminhos de exemplo pela chave SSH e pelo IP da sua VM.

```powershell
$cadimChave = 'C:\caminho\chave-oracle.key'
$cadimHost = 'IP_DA_VM'
tar.exe -czf temp/cadim-oracle.tar.gz --exclude=__pycache__ src deploy/oracle main.py config.yaml canais.yaml requirements.txt .env.example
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
2. Na VM, crie o arquivo privado e use seu editor. Informe `TELEGRAM_BOT_TOKEN`, pelo menos uma chave de `GEMINI_API_KEYS` e as integrações que já usa, quando necessárias. [Criação de bots](https://core.telegram.org/bots/tutorial)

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

## 4. Habilitar a publicação após validar a revisão

Para usar a VM também como agendador, configure o YouTube por API e o TikTok por Buffer. A VM precisa da autorização OAuth do mesmo canal do YouTube e das chaves do Buffer e da hospedagem. Os arquivos OAuth do PC são `data/profiles/youtube_oauth_client.json` e `data/profiles/youtube_oauth_token.json`. Transfira os arquivos necessários por SSH para a mesma pasta na VM e restrinja as permissões a `600`. Mantenha o material de teste na revisão até escolher a máquina responsável pela agenda.

O histórico de publicação é local a cada ambiente. Se os dois enviam ao mesmo canal, mantenha um único agendador ativo e leve o histórico de reservas `data/state/scheduled_clips.json` de um ambiente para o outro antes de trocar, sempre com os agendadores parados. A primeira troca é direta com o histórico da VM vazio. Se os dois ambientes já tiverem registros próprios, confira os dois históricos antes de ativar o timer. O painel e a geração local continuam disponíveis no PC.

```bash
.venv/bin/python main.py --verificar-sessoes
install -m 0644 deploy/oracle/cadim-publicacao.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now cadim-publicacao.timer
```

**Aprovar** procura vaga no mesmo dia e informa o resultado no Telegram. O timer repõe a agenda de hora em hora, incluindo clipes guardados com **Reservar**. Para pausar a reposição, use `systemctl --user disable --now cadim-publicacao.timer`.

## Testar só no PC

No painel, salve o **Token do bot do Telegram** e o **Chat ID** em **Configurações**. Use **Testar conexão do Telegram** e depois **Iniciar bot do Telegram**. Para obter o Chat ID localmente, salve primeiro o token, envie `/start` em uma conversa privada e rode:

```powershell
.\.venv\Scripts\python.exe main.py --telegram-chat-id
```

Envie `/pendentes` para receber até três clipes locais prontos que ainda aguardam aprovação.
