# Cadim de Live | Fase Quatro

Na edição curada, o FFmpeg mantém a proporção do vídeo e preserva as laterais no modo IRL e na área de gameplay. A webcam recortada aparece acima do jogo no modo dividido. A preferência manual do clipe tem precedência sobre o cadastro do streamer. O modo automático usa a análise do clipe e, quando precisa detectar a câmera localmente, usa amostras do próprio corte. Na falta de uma região confirmada, a cena inteira permanece visível.

A legenda de fala fica desligada por padrão. Pode ser habilitada na revisão de um clipe ou como preferência global. A legenda usa os horários originais da transcrição, ajustados à janela final, e ocupa uma faixa abaixo do vídeo. Com horário por palavra, a palavra ativa recebe a cor de destaque. Com horário apenas por frase, o texto aparece como legenda convencional. O FFmpeg recebe o texto em um ASS UTF-8 separado e mantém o gancho apenas no intervalo `[0,4)`. Texto do jogo gravado nos pixels também permanece no vídeo.

## Reedição e retenção

O diretório `data/revision_sources/` guarda o trecho bruto de cada nova exportação, a transcrição limitada à margem original, o layout e a origem da legenda. O Cadim reaproveita o mesmo arquivo no disco usando um vínculo local quando possível. Se precisar copiar, confere o SHA-256 antes de aceitar a cópia. A reedição encontra essa fonte mesmo depois da limpeza de `temp/`.

Os arquivos de trabalho de um VOD completo só são liberados depois de confirmar que os clipes e suas fontes ficaram disponíveis. A retenção padrão da fonte é de sete dias após a confirmação da publicação ou o descarte em todos os destinos, com ajuste de 1 a 365 dias em **Configurações**. A limpeza de fontes fora do prazo acompanha a sincronização de publicação. Clipe em revisão, aguardando postagem ou com envio incerto mantém a fonte. O MP4 final e o histórico permanecem disponíveis.

A retenção é aplicada às novas exportações e aos clipes reeditados. O corpus histórico foi usado para verificação em uma pasta isolada. Os clipes existentes e a fila de curadoria local permaneceram preservados.

## Reprodução do corpus

```powershell
.\.venv\Scripts\python.exe -m scripts.validar_midia_revisao --output temp/fase-quatro-repeticao
```

O ensaio usa os brutos locais do Coringa e do Stag, reexporta o intervalo original e confere o formato, a decodificação integral e a integridade dos originais. Os testes também cobrem o intervalo de legenda com margem de corte, caracteres especiais, faixa de legenda independente, composição IRL, reedição após remover o bruto e o manifesto temporários, e retenção por destino.

| Caso | Verificação local |
|---|---|
| Coringa, 75 s | 1080 × 1920, 60 fps, H.264/AAC, AMD AMF. Aos 37,5 s, a legenda nativa do jogo aparece inteira. Aos 56,25 s, diálogo e objetivo continuam visíveis. [Quadros](../temp/fase-quatro-corpus-final/coringa/timestamps.png) |
| Stag, 57,5 s | 1080 × 1920, 60 fps, H.264/AAC, AMD AMF. Aos 57,2 s, o diálogo original continua na cena. [Quadros](../temp/fase-quatro-corpus-final/stag/timestamps.png) |
| Legenda de fala ativada em 10 s do Coringa | 16 eventos ASS gerados a partir do Whisper. A fala fica abaixo do vídeo e continua após o gancho sair aos 4 s. O texto do jogo permanece dentro do gameplay. [Quadros](../temp/fase-quatro-corpus-final/coringa/opcional/timestamps.png) |

Os SHA-256 dos dois originais coincidiram com a Fase Zero. Os dois MP4 novos passaram na decodificação integral. A conferência visual cobre os pontos registrados e a amostragem ao longo dos clipes. A qualidade do reconhecimento de fala continua condicionada à transcrição disponível. [Evidência técnica](../temp/fase-quatro-corpus-final/evidencia.json)

**Gate local aprovado.** Passaram 235 testes e 29 subtestes no Windows. As duas curadorias pendentes continuam na fila.
