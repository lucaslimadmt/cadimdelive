# Fase Nove · Coordenador e modo Rua

No modo Rua, o Telegram e a fila ficam na VM. Quando o PC está disponível, ele pode assumir o render 9:16 de um trecho já curado. Recebe apenas o bruto desse corte, os parâmetros de edição e, quando ativada, a transcrição da legenda. A VM continua responsável pela descoberta, transcrição, curadoria, revisão e publicação. O worker no PC usa o FFmpeg e o encoder disponíveis no próprio computador.

O serviço de coordenação escuta em `127.0.0.1`. O PC acessa a fila pelo SSH já usado para a VM. A fila fica no SQLite da VM. Ela entrega uma concessão renovável, confere a revisão e valida o MP4 recebido antes de entregar o resultado à etapa normal de aprovação. Se o PC parar de responder, a concessão vence e a VM pode renderizar em CPU. Resultados tardios da concessão anterior são recusados.

Com o PC desligado, a VM continua usando o fluxo de execução local. O tempo de curadoria e a disponibilidade dos provedores gratuitos continuam sujeitos aos recursos da VM e às cotas.

O coordenador só oferece o render quando houve contato com o worker nos últimos 20 segundos. Aguarda até 12 segundos para o PC assumir a tarefa. A tarefa ativa tem concessão renovável de 60 segundos e o tempo total da delegação fica limitado a cinco minutos. O modo Casa continua disponível no PC. O resultado do worker entra na fila de revisão do Telegram na Oracle.

## Habilitação em uma VM existente

Atualize o código na VM. Na mesma conta de usuário que executa o serviço Telegram, crie o arquivo privado usado pelos serviços.

```bash
cd ~/cadim-de-live
umask 077
mkdir -p ~/.config/cadim
if [ ! -e ~/.config/cadim/render.env ]; then
  { printf 'CADIM_COORDINATOR_RENDER=1\n'; python3 -c 'import secrets; print("CADIM_RENDER_TOKEN=" + secrets.token_urlsafe(32))'; } > ~/.config/cadim/render.env
fi
chmod 600 ~/.config/cadim/render.env
install -m 0644 deploy/oracle/cadim-coordenador.service deploy/oracle/cadim-telegram.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now cadim-coordenador.service
systemctl --user restart cadim-telegram.service
```

No PowerShell, abra o túnel em uma janela que ficará aberta. Preencha a chave e o destino da VM que você já usa.

```powershell
$cadimChave = 'C:\caminho\chave-oracle.key'
$cadimDestino = 'ubuntu@IP_DA_VM'
ssh -i $cadimChave -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 127.0.0.1:8766:127.0.0.1:8766 $cadimDestino
```

Em outra janela do PowerShell, na raiz do projeto, use as mesmas duas variáveis para carregar o segredo no ambiente do processo, sem exibi-lo.

```powershell
$cadimChave = 'C:\caminho\chave-oracle.key'
$cadimDestino = 'ubuntu@IP_DA_VM'
$env:CADIM_RENDER_TOKEN = (ssh -i $cadimChave $cadimDestino "sed -n 's/^CADIM_RENDER_TOKEN=//p' ~/.config/cadim/render.env").Trim()
.\.venv\Scripts\python.exe -m src.coordinator.worker
```

Os serviços usam a porta SSH existente e o armazenamento da VM. A habilitação não cria recursos na Oracle. Confira as franquias na conta antes de habilitar o tráfego de produção. [Encaminhamento local do OpenSSH](https://man.openbsd.org/ssh.1#L) · [Franquias Always Free da Oracle](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)

## Validação

O ensaio local usa o mesmo SQLite para o coordenador e o caminho de renderização principal. Com o worker ausente, o FFmpeg usa libx264. Depois de o worker conectar, ele recebe outro corte, usa AMD AMF e devolve um MP4 H.264/AAC a 1080×1920 a 30 fps. Foram testados acesso sem credencial, acesso ao bruto sem concessão, renovação e recusa de uma concessão vencida.

O critério de 48–72 horas na Oracle segue pendente. Para medir, registre a execução com o PC desligado, o retorno do PC pelo túnel e uma queda do worker entre o recebimento e a entrega de um render. O log da VM deve mostrar a recuperação e uma única versão disponível para revisão.

**Suíte local.** Passaram 258 testes e 29 subtestes, com 11 avisos.
