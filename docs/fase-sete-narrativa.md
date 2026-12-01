# Fase Sete · Narrativa e feedback

## O caminho do corte

1. A descoberta e a confirmação da Fase Seis localizam a virada e o desfecho. A fala disponível e a prova visual continuam definindo quais momentos entram no ranking.
2. O Cadim fecha o início e o fim usando as palavras, a pontuação e pausas de pelo menos 420 ms. Cada borda pode se mover até quatro segundos dentro da janela selecionada. O clímax e a reação ficam dentro do corte. O bruto continua com margem para reedição.
3. O ranking consulta até quatro avaliações de títulos semelhantes, com mais peso para a mesma fase. A preferência ajusta a ordem em até três pontos por corte depois do crivo editorial. Uma rejeição marcada apenas como corte seco ou repetido não vira voto contra aquele tipo de assunto.
4. A escrita final recebe a transcrição dentro do corte fechado e a descrição do acontecimento já confirmado. Gera o gancho de quatro segundos, o título e a legenda em lotes de três. O Cadim verifica a cópia da abertura, o tamanho do gancho e a presença de detalhes sustentados pela janela. Se a API falhar ou o texto vier desconexo, preserva a versão local baseada no acontecimento e no título de referência.

A escrita usa o roteador R$0, reaproveita respostas salvas e tem um teto adicional de 40 segundos por VOD dentro do orçamento editorial. As preferências são consultadas no banco local. Cada nova decisão pode influenciar sugestões futuras sem treinamento externo.

## Validação local

O ensaio de 28/11/2026 usou o histórico local de 69 avaliações. Para medir bordas, os mesmos 33 clipes editoriais com transcrição, manifesto e avaliação foram comparados com a regra antiga e a nova. A janela disponível de cada clipe ficou restrita à margem bruta já gravada.

| Medição | Antes | Depois |
|---|---:|---:|
| Bordas no meio de uma fala nos 15 clipes aprovados | 6 | 0 |
| Bordas no meio de uma fala nos 18 clipes rejeitados | 1 | 0 |
| Aprovados acima dos rejeitados no teste de ranking | 66,86% | 67,06% |

O teste de ranking começou com 20 avaliações e avaliou cada decisão restante com o histórico anterior a ela. Compôs 510 pares a partir de 47 clipes com nota. O ajuste afetou 8 deles. A diferença na ordenação foi pequena. A regra lexical funciona como preferência leve dentro dos candidatos que já passaram no crivo.

O ensaio de bordas verificou que as mudanças preservavam o auge, o desfecho e os limites do bruto. Os testes automatizados da escrita verificam que o modelo recebe apenas a janela final, que o gancho copiado mantém o texto local e que o resultado válido é reutilizado. A qualidade dos novos ganchos em uma rodada de revisão humana segue pendente. [Dados do ensaio local](../temp/fase-sete-narrativa/evidencia.json)

```powershell
.\.venv\Scripts\python.exe -m scripts.validar_narrativa --output temp/fase-sete-narrativa/repeticao.json
```

**Suíte local.** Passaram 252 testes e 29 subtestes, com 11 avisos.
