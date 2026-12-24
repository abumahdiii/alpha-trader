"""AI news analysis (P13): a model reads the economic calendar and news feeds and may make the live price-blocks system
MORE CAUTIOUS only (pause new signals, smaller volume, refuse one direction, a lower-risk preset for the next session).

The safety cap is code (:mod:`.decision`, :mod:`.presets`), not the prompt; the model is off until a provider key is
set, and the default mode is ``shadow`` (analyse and record, apply nothing). Signal-only code: nothing here talks to a
terminal or can place an order. Knowledge doc: ``.claude/wiki/knowledge/ai-news.md``.
"""

from .decision import Decision, Effect, ModelAnswer, clamp, combine, parse_answer
from .filter import AiEntryFilter, Board
from .service import AiNewsService
from .settings import AiSettings

__all__ = ["AiEntryFilter", "AiNewsService", "AiSettings", "Board", "Decision", "Effect", "ModelAnswer", "clamp",
           "combine", "parse_answer"]
