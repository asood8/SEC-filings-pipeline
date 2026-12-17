"""The neural timeline model without PyTorch (ADR-0024, phase 3): its settings, the windows it
reads, and its forward pass in numpy. Production never installs PyTorch. `neural` trains the
model with it and saves the weights as numpy arrays; `NumpyModel` computes the same intensities
and details from them, and `test_inference.py` checks that the two agree.

**The same arithmetic.** Every step is PyTorch's: layer norms with eps 1e-5 and the biased
variance, attention as softmax(q·k/√d + bias)·v, with the bias fading with log(1 + days) and
-inf where a position may not look, and GELU on the exact error function. numpy has no error
function, so `_erf` is Abramowitz and Stegun's 7.1.26 (off by under 1.5e-7, about float32's
rounding). The arithmetic is float64 throughout; what differences remain come from PyTorch's
float32.
"""

import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from filings_timeline import features
from filings_timeline.hazard import Hazards
from filings_timeline.timeline import Timeline, Window

MIN_LOG_RATE = -30.0  # the lowest log intensity (per day) a hazard range can take
# The array older numpy (Kaggle's 2.1.3) saved from `np.savez(..., allow_pickle=False)`, in
# weights saved before 2026-12-17: not a weight.
STRAY = "allow_pickle"
LAYER_NORM_EPS = 1e-5  # PyTorch's default


@dataclass(frozen=True)
class Config:
    sizes: dict[str, int]  # every input's number of values (features.feature_sizes)
    tokens: tuple[str, ...]
    marks: tuple[str, ...] = ()  # the Form 3/4/5 details predicted
    context: int = 256  # events the model reads at once
    width: int = 128
    layers: int = 4
    heads: int = 4
    dropout: float = 0.1
    batch: int = 32  # windows per training step
    learning_rate: float = 1e-3
    weight_decay: float = 0.01
    epochs: int = 8
    warmup: int = 200  # steps of rising learning rate
    patience: int = 2  # epochs without a better validation score before stopping
    seed: int = 0
    # The highest log intensity (per day) a hazard range can take. A follow-up at the same
    # moment ends a stretch of no length, so its log intensity is rewarded at no cost; where
    # training always shows one, the rate climbs to this cap, and a case without one pays the
    # whole range (ADR-0024, "Phase 2 result"). 15, the first runs' value, allows 3.3 million a day.
    max_log_rate: float = 15.0

    def __post_init__(self) -> None:
        # Refused here, before any data is loaded: a context under 2 would make the windows
        # stop moving (make_chunks), and a width the heads don't divide can't be split.
        problems = [
            f"{name} must be at least {least}, not {getattr(self, name)}"
            for name, least in (
                ("context", 2),
                ("width", 1),
                ("layers", 1),
                ("heads", 1),
                ("batch", 1),
                ("epochs", 1),
                ("patience", 1),
            )
            if getattr(self, name) < least
        ]
        if self.heads >= 1 and self.width % self.heads:
            problems.append(f"width ({self.width}) must be a multiple of heads ({self.heads})")
        if not 0 <= self.dropout < 1:
            problems.append(f"dropout must be in [0, 1), not {self.dropout}")
        if self.max_log_rate <= MIN_LOG_RATE:
            problems.append(f"max_log_rate must be above {MIN_LOG_RATE}, not {self.max_log_rate}")
        if self.learning_rate <= 0 or self.weight_decay < 0 or self.warmup < 0:
            problems.append("learning_rate must be positive; weight_decay and warmup not negative")
        if problems:
            raise ValueError("; ".join(problems))

    @property
    def types(self) -> int:
        return len(self.tokens)

    def to_json(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, object]) -> "Config":
        values = dict(data)
        values["tokens"] = tuple(values["tokens"])  # type: ignore[arg-type]
        values["marks"] = tuple(values["marks"])  # type: ignore[arg-type]
        return cls(**values)  # type: ignore[arg-type]


@dataclass(frozen=True)
class Chunks:
    """Windows of one company's consecutive events for the model to read: [begin, end), the
    positions from `scored_from` on scoring the time after them, and `limit`, one past the
    company's last event before the scoring window ends."""

    begin: np.ndarray
    end: np.ndarray
    scored_from: np.ndarray
    limit: np.ndarray

    def __len__(self) -> int:
        return len(self.begin)

    def take(self, rows: np.ndarray) -> "Chunks":
        return Chunks(self.begin[rows], self.end[rows], self.scored_from[rows], self.limit[rows])


def make_chunks(timeline: Timeline, companies: np.ndarray, window: Window, context: int) -> Chunks:
    """The windows that score `window` for `companies`: from each company's last event before
    it starts (all of a company's events for a window starting at its beginning)."""
    if context < 2:
        raise ValueError(f"a window needs room for at least 2 events, not {context}")
    stride = context // 2
    begin, end, scored_from, limit = [], [], [], []
    for company in companies:
        s, e_all = int(timeline.starts[company]), int(timeline.starts[company + 1])
        days = timeline.days[s:e_all]
        e = s + int(np.searchsorted(days, window.end))
        if e <= s:
            continue
        pos = max(s, s + int(np.searchsorted(days, window.start)) - 1)
        while pos < e:
            a = max(s, pos - (context - stride))
            b = min(a + context, e)
            begin.append(a)
            end.append(b)
            scored_from.append(pos)
            limit.append(e)
            pos = b
    as_array = [np.array(x, dtype=np.int64) for x in (begin, end, scored_from, limit)]
    return Chunks(*as_array)


Weights = dict[str, np.ndarray]


def weight_shapes(config: Config) -> dict[str, tuple[int, ...]]:
    """Every weight the model has, by its PyTorch name, and its shape."""
    w, types, heads = config.width, config.types, config.heads
    shapes: dict[str, tuple[int, ...]] = {
        f"embed.{name}.weight": (size, w) for name, size in config.sizes.items()
    }
    for i in range(config.layers):
        p = f"blocks.{i}."
        shapes |= {
            p + "norm1.weight": (w,),
            p + "norm1.bias": (w,),
            p + "attention.fade": (heads,),
            p + "attention.qkv.weight": (3 * w, w),
            p + "attention.qkv.bias": (3 * w,),
            p + "attention.out.weight": (w, w),
            p + "attention.out.bias": (w,),
            p + "norm2.weight": (w,),
            p + "norm2.bias": (w,),
            p + "mlp.0.weight": (4 * w, w),
            p + "mlp.0.bias": (4 * w,),
            p + "mlp.2.weight": (w, 4 * w),
            p + "mlp.2.bias": (w,),
        }
    shapes |= {
        "norm.weight": (w,),
        "norm.bias": (w,),
        "hazard.weight": (types * features.BINS, w),
        "hazard.bias": (types * features.BINS,),
        "next_type.weight": (types, w),
        "mark_mlp.0.weight": (w,),
        "mark_mlp.0.bias": (w,),
        "mark_mlp.1.weight": (w, w),
        "mark_mlp.1.bias": (w,),
    }
    for name in config.marks:
        size = config.sizes[f"mark_{name}"]
        shapes |= {f"mark_heads.{name}.weight": (size, w), f"mark_heads.{name}.bias": (size,)}
    return shapes


class NumpyModel:
    """The trained model, one window of a company's consecutive events at a time."""

    def __init__(self, config: Config, weights: Mapping[str, np.ndarray]):
        expected = weight_shapes(config)
        problems = [f"missing {name}" for name in expected if name not in weights]
        problems += [f"unexpected {name}" for name in weights if name not in expected]
        problems += [
            f"{name} has shape {weights[name].shape}, not {shape}"
            for name, shape in expected.items()
            if name in weights and weights[name].shape != shape
        ]
        if problems:
            raise ValueError("the weights don't fit the settings: " + "; ".join(problems))
        self.config = config
        self.weights = {
            name: np.asarray(value, dtype=np.float64) for name, value in weights.items()
        }

    @classmethod
    def load(cls, path: Path) -> "NumpyModel":
        """The model `neural.save` wrote to `path` (`config.json`, `weights.npz`)."""
        config = Config.from_json(json.loads((path / "config.json").read_text()))
        with np.load(path / "weights.npz", allow_pickle=False) as saved:
            weights = {name: saved[name] for name in saved.files if name != STRAY}
        return cls(config, weights)

    def hidden(self, inputs: Mapping[str, np.ndarray], days: np.ndarray) -> np.ndarray:
        """Each position's summary of the events up to it, (length, width): `inputs` are the
        window's events' inputs (as `features.compute` gives them), `days` their times."""
        w = self.weights
        x = np.zeros((len(days), self.config.width))
        for name in self.config.sizes:
            x += w[f"embed.{name}.weight"][inputs[name]]
        elapsed = np.log1p(np.clip(days[:, None] - days[None, :], 0, None))
        allowed = np.tri(len(days), dtype=bool)  # itself and the events before it
        for i in range(self.config.layers):
            p = f"blocks.{i}."
            x = x + self._attention(p + "attention.", self._norm(p + "norm1", x), elapsed, allowed)
            h = _gelu(self._linear(p + "mlp.0", self._norm(p + "norm2", x)))
            x = x + self._linear(p + "mlp.2", h)
        return self._norm("norm", x)

    def log_hazard(self, hidden: np.ndarray) -> np.ndarray:
        """Log intensity of each type in each range after each position: (length, types, BINS)."""
        out = self._linear("hazard", hidden).reshape(len(hidden), self.config.types, features.BINS)
        result: np.ndarray = np.clip(out, MIN_LOG_RATE, self.config.max_log_rate)
        return result

    def mark_logits(self, hidden: np.ndarray, next_token: np.ndarray) -> dict[str, np.ndarray]:
        """The Form 3/4/5 details' log-odds, given each position's next event type."""
        z = hidden + self.weights["next_type.weight"][next_token]
        z = _gelu(self._linear("mark_mlp.1", self._norm("mark_mlp.0", z)))
        return {name: self._linear(f"mark_heads.{name}", z) for name in self.config.marks}

    def _linear(self, name: str, x: np.ndarray) -> np.ndarray:
        result: np.ndarray = x @ self.weights[f"{name}.weight"].T + self.weights[f"{name}.bias"]
        return result

    def _norm(self, name: str, x: np.ndarray) -> np.ndarray:
        mean = x.mean(axis=-1, keepdims=True)
        variance = x.var(axis=-1, keepdims=True)
        scaled = (x - mean) / np.sqrt(variance + LAYER_NORM_EPS)
        result: np.ndarray = scaled * self.weights[f"{name}.weight"] + self.weights[f"{name}.bias"]
        return result

    def _attention(
        self, prefix: str, x: np.ndarray, elapsed: np.ndarray, allowed: np.ndarray
    ) -> np.ndarray:
        heads, (length, width) = self.config.heads, x.shape
        size = width // heads
        qkv = self._linear(prefix + "qkv", x).reshape(length, 3, heads, size)
        q, k, v = qkv.transpose(1, 2, 0, 3)  # each (heads, length, size)
        fade = np.logaddexp(0.0, self.weights[prefix + "fade"])  # softplus
        scores = q @ k.transpose(0, 2, 1) / math.sqrt(size) - fade[:, None, None] * elapsed
        scores = np.where(allowed, scores, -np.inf)
        weights = np.exp(scores - scores.max(axis=-1, keepdims=True))
        weights /= weights.sum(axis=-1, keepdims=True)
        y = (weights @ v).transpose(1, 0, 2).reshape(length, width)
        return self._linear(prefix + "out", y)


def hazards(
    model: NumpyModel, timeline: Timeline, inputs: Mapping[str, np.ndarray] | None = None
) -> Hazards:
    """For `hazard.HazardModel`: the log intensities after every event a window needs, from
    the windows `neural.hazards` reads (`make_chunks`). `inputs`: `features.compute(timeline)`,
    computed here if not given."""
    every = features.compute(timeline) if inputs is None else inputs

    def compute(companies: np.ndarray, window: Window) -> tuple[np.ndarray, np.ndarray]:
        chunks = make_chunks(timeline, companies, window, model.config.context)
        index, rates = [], []
        for begin, end, scored_from in zip(
            chunks.begin, chunks.end, chunks.scored_from, strict=True
        ):
            rows = slice(int(begin), int(end))
            hidden = model.hidden({name: v[rows] for name, v in every.items()}, timeline.days[rows])
            index.append(np.arange(scored_from, end))
            rates.append(model.log_hazard(hidden)[scored_from - begin :])
        if not index:
            return np.zeros(0, dtype=np.int64), np.zeros((0, model.config.types, features.BINS))
        return np.concatenate(index), np.concatenate(rates)

    return compute


# Abramowitz and Stegun 7.1.26
_P = 0.3275911
_A = (0.254829592, -0.284496736, 1.421413741, -1.453152027, 1.061405429)


def _erf(x: np.ndarray) -> np.ndarray:
    """The error function, off by under 1.5e-7 everywhere."""
    t = 1.0 / (1.0 + _P * np.abs(x))
    poly = t * (_A[0] + t * (_A[1] + t * (_A[2] + t * (_A[3] + t * _A[4]))))
    result: np.ndarray = np.sign(x) * (1.0 - poly * np.exp(-x * x))
    return result


def _gelu(x: np.ndarray) -> np.ndarray:
    """PyTorch's exact GELU: x times the standard normal's distribution function at x."""
    result: np.ndarray = 0.5 * x * (1.0 + _erf(x / math.sqrt(2.0)))
    return result
