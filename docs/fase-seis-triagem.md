# Fase Seis · Curadoria seletiva

A Fase Seis começou com a medição de quatro VODs de 15 horas da Fase Cinco em aberto. O teste desta fase usou os artefatos já disponíveis no PC e o feedback armazenado no banco local.

## Como o Cadim escolhe o que analisar

1. O Cadim usa a transcrição existente, o replay do chat, os sinais de comunidade e as vozes reconhecidas para escolher a evidência de cada bloco. Os picos de som de jogo ficam fora do sinal de voz. Picos de chat e clipes públicos ajudam a localizar acontecimentos.
2. Conversas com fala suficiente e sem um sinal visual forte vão para descoberta por texto. Quando há um sinal relevante, o Cadim busca quadros perto dele. Em blocos com pouca fala, uma reação de chat sozinha acrescenta um quadro e mantém os quadros distribuídos pelo bloco. Trechos sem pistas passam por amostragem visual de cobertura.
3. A confirmação analisa prévias para jogadas e reações que dependem de imagem ou áudio, com as mesmas exigências editoriais de evidência e desfecho. Quando duas propostas descrevem a mesma virada, a mais promissora vai primeiro. A alternativa segue para revisão se a primeira falhar ou se seu desfecho cair fora da faixa esperada.
4. Em uma execução com a janela completa de 20 minutos para a curadoria de um VOD, o sistema reserva até três minutos para confirmar prévias. Ao pausar a descoberta, mantém os blocos concluídos para retomada.

As imagens temporárias são isoladas por suas posições quando a triagem muda os segundos consultados. Os limites de duração e o piso de qualidade do Jurado foram mantidos.

## Comparação com o histórico

Nove VODs reais e 420 blocos de descoberta foram comparados em uma leitura local. Foram usados os caches de fala, chat e locutores disponíveis em cada VOD, além dos sinais presentes no manifesto. A comparação simula quadros planejados para uma execução sem cache de imagens. Nesta amostra, foi possível cruzar 35 clipes com avaliações existentes.

| Métrica | Método anterior | Triagem nova |
|---|---:|---:|
| Quadros planejados para descoberta | 519 | 322 |
| Clipes aprovados com quadro dentro do intervalo | 5 de 15 | 5 de 15 |
| Clipes aprovados com fala ou quadro dentro do intervalo | 15 de 15 | 15 de 15 |
| Clipes rejeitados com fala ou quadro dentro do intervalo | 17 de 20 | 16 de 20 |

A triagem planejou **38% menos quadros**. A primeira versão da regra perdeu cobertura de um clipe aprovado do Stag, cuja jogada aparecia longe do pico de chat. A regra passou a manter os quadros distribuídos quando o chat é a única pista em blocos com poucas falas. A versão final recuperou a cobertura na comparação.

A métrica verifica a presença de evidência nos intervalos já conhecidos. A avaliação editorial de ponta a ponta e o tempo real de rede e IA seguem pendentes. Para comparar a qualidade de seleção, o ensaio precisa executar os dois métodos sobre as mesmas lives e revisar os cortes gerados sem saber qual método os selecionou. [Dados do ensaio](../temp/fase-seis-triagem/evidencia.json)

## Reprodução local

```powershell
.\.venv\Scripts\python.exe -m scripts.validar_triagem_editorial --output temp/fase-seis-triagem/repeticao.json
```

O script lê os manifestos de `temp/` e abre o SQLite no modo somente leitura. O resultado contém contagens e IDs de clipes para repetição do ensaio.

**Suíte local.** Passaram 249 testes e 29 subtestes, com 11 avisos. Os testes novos verificam o uso de fala e sinais de audiência, a exclusão da voz de jogo da triagem vocal, a revisão de propostas duplicadas e a reserva de tempo para a confirmação visual.
