# Fase 10 · Backup e restauração

O coordenador usa o SQLite de `data/state/cadim.sqlite3`. O backup copia transações confirmadas pela API de backup online do SQLite, inclusive as presentes no WAL. O Google Drive pode guardar o ZIP dessa cópia. [API de backup do SQLite](https://www.sqlite.org/backup.html)

O ZIP inclui o banco, `config.yaml`, `canais.yaml` e, quando existem, o registro de entregas e decisões do Telegram e as pausas de cota. O banco guarda a fila, avaliações, revisões, histórico de publicação e referências à mídia. Os próprios vídeos, áudios, modelos, logs, `.env` e credenciais OAuth ficam fora do ZIP. Para recuperar gravações ou re-renderizar clipes em outra máquina, os arquivos de mídia precisam estar disponíveis separadamente. Algumas referências salvas no banco usam caminho absoluto.

## Criar e restaurar no Windows

Na raiz do projeto, use o Python do ambiente virtual. Na VM Linux, use `.venv/bin/python` nos mesmos comandos.

```powershell
$python = '.\.venv\Scripts\python.exe'
& $python -m scripts.backup_estado criar
$backup = Get-ChildItem -LiteralPath 'data/backups' -Filter 'cadim-snapshot-*.zip' -File |
    Sort-Object Name -Descending | Select-Object -First 1
& $python -m scripts.backup_estado verificar $backup.FullName
& $python -m scripts.backup_estado restaurar $backup.FullName 'temp/recuperacao-estado'
```

A restauração só publica a pasta nova após conferir o SHA-256 dos arquivos, a integridade e as relações do SQLite e a contagem de registros. Para o ensaio, abra o banco restaurado em modo de leitura. Para trocar o estado em produção, preserve os arquivos atuais e pare o bot, o painel e os workers antes de implantar a cópia. Reconcilie a agenda com as plataformas antes de retomar envios. As ações externas posteriores ao snapshot podem já ter sido aceitas pelas plataformas e os JSONs auxiliares são copiados separadamente do ponto de consistência do SQLite.

Para manter as sete cópias locais válidas mais recentes, rode `python -m scripts.backup_estado limpar --manter 7` no ambiente virtual. O comando só remove ZIPs locais no formato desta fase que passaram na verificação. Os backups antigos de outros formatos são preservados. Na nuvem, use `drive-listar` para localizar e revisar cópias antigas antes de remover pelo próprio Drive.

## Google Drive opcional

Use um projeto Google Cloud com a API Drive habilitada no nível **Standard**, sem conta de faturamento vinculada. A flag confirma essa configuração a cada comando remoto. O aplicativo consulta a franquia da conta antes de enviar e bloqueia transferências quando o espaço é insuficiente ou quando a API deixa de informar o limite. [Cotas da API do Drive](https://developers.google.com/workspace/drive/api/guides/quotas)

1. Salve o JSON de um cliente OAuth de desktop em `data/profiles/drive_oauth_client.json`. Use um cliente dedicado ao backup. A autorização usa `drive.file`, que dá acesso por arquivo. [Escopos da API do Drive](https://developers.google.com/workspace/drive/api/guides/api-specific-auth)
2. Rode `drive-conectar` no PC para autorizar no navegador. Se a VM for a responsável por enviar backups, transfira o `drive_oauth_token.json` para a mesma pasta na VM por SSH e aplique `chmod 600` ao token.
3. Envie o ZIP e guarde o ID para testar a recuperação. O arquivo é criado como privado na conta autorizada.

```powershell
& $python -m scripts.backup_estado drive-conectar --standard-sem-faturamento
& $python -m scripts.backup_estado drive-enviar --standard-sem-faturamento $backup.FullName
& $python -m scripts.backup_estado drive-listar --standard-sem-faturamento
& $python -m scripts.backup_estado --pasta 'temp/retorno-drive' drive-baixar --standard-sem-faturamento ID_DO_ARQUIVO
```

Para concluir o teste remoto, rode `restaurar` sobre o ZIP baixado, em outra pasta nova. A integração do Drive depende dessa configuração e o projeto começa com backup local.

## Evidência do ensaio local

Foi criado um ZIP de 136.200 bytes a partir do banco em uso. A restauração isolada reproduziu o dump SQL completo e preservou 10 VODs, 84 clipes, 93 revisões, 69 avaliações e 168 registros de publicação. Os testes simulam autorização ausente, cota desconhecida ou insuficiente, reutilização de uma cópia no Drive e download íntegro ou corrompido. A recuperação do Drive com conta real fica pendente até a integração ser autorizada.
