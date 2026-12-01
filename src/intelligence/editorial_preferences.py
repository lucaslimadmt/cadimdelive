"""Recuperação local de decisões parecidas com um corte."""

from collections import Counter
from math import log1p, sqrt

from src.intelligence.curator import _terms
from src.intelligence.scoring import Feedback, History

STOPWORDS = set(("a o as os um uma uns umas e ou de do da dos das em no na nos nas com por para que "
                 "ao aos se eu ele ela eles elas voce seu sua isso esse essa este esta foi vai muito "
                 "mais como quando onde tudo todo so nao tinha tem fica acabou").split())
_FLOW_TAGS = {"corte seco", "repetido"}
_CONTENT_TAGS = {"sem graça", "vazio/andando"}


class EditorialPreferences:
    def __init__(self, history: History) -> None:
        self.examples = [(item, self._tokens(item.title)) for item in history.choices
                         if item.approved or not set(item.tags) & _FLOW_TAGS or set(item.tags) & _CONTENT_TAGS]
        self.counts = Counter(token for _, tokens in self.examples for token in tokens)

    @staticmethod
    def _tokens(text: str) -> set[str]:
        return {token for token in _terms(text) if len(token) >= 3 and token not in STOPWORDS}

    def neighbors(self, title: str, phase: str) -> list[tuple[float, Feedback]]:
        tokens = self._tokens(title)
        matches = []
        for example, terms in self.examples:
            shared = tokens & terms
            if len(shared) < 2:
                continue
            overlap = sum(1 + log1p(len(self.examples) / self.counts[token]) for token in shared)
            weight = overlap / sqrt(len(tokens) * len(terms))
            if example.phase.casefold() != phase.casefold():
                weight *= .6
            matches.append((weight, example))
        return sorted(matches, key=lambda match: (-match[0], -match[1].at.timestamp()))[:4]

    def adjustment(self, title: str, phase: str) -> float:
        matches = self.neighbors(title, phase)
        signed = sum(weight if item.approved else -weight for weight, item in matches)
        return 3 * signed / (2 + sum(weight for weight, _ in matches))
