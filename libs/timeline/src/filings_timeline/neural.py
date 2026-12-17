"""The neural timeline model (ADR-0024, phase 2): a small causal transformer over a company's
recent events. After each event it gives every type an intensity in each range of time since
the event (`features.HAZARD_EDGES`), and the details of a Form 3/4/5 given its type: a neural
temporal point process. It is trained on the exact log-likelihood the baselines are scored on.

PyTorch is needed only here, to train (dependency group `ml`, never in an image). The weights
are saved as numpy arrays, so phase 3 can run the model without it.

**Reading a history.** The model reads windows of at most `context` consecutive events of one
company. Attention is causal, and each head's weight on an earlier event fades with the time
between the two (at a rate it learns), so the model knows how long ago things happened, not
only in what order. A company with a longer history is read in overlapping windows, each
scoring only the events the window before hadn't, so every event has at least half a window
of history behind it (or all the company's history, if shorter).
"""

import json
import math
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import numpy as np
import torch
from torch import Tensor, nn
from torch.nn import functional

from filings_timeline import features
from filings_timeline.evaluate import insider_types
from filings_timeline.timeline import Timeline, Window

MIN_LOG_RATE = -30.0  # the lowest log intensity (per day) a hazard range can take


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


class Attention(nn.Module):
    def __init__(self, width: int, heads: int, dropout: float):
        super().__init__()
        self.heads = heads
        self.dropout = dropout
        self.qkv = nn.Linear(width, 3 * width)
        self.out = nn.Linear(width, width)
        # How fast each head's attention fades with log(1 + days between two events)
        self.fade = nn.Parameter(torch.linspace(-3.0, 1.0, heads))

    def forward(self, x: Tensor, elapsed: Tensor, allowed: Tensor) -> Tensor:
        b, length, width = x.shape
        qkv = self.qkv(x).view(b, length, 3, self.heads, width // self.heads)
        q, k, v = qkv.permute(2, 0, 3, 1, 4)
        bias = -functional.softplus(self.fade).view(1, -1, 1, 1) * elapsed.unsqueeze(1)
        bias = bias.masked_fill(~allowed.unsqueeze(1), float("-inf"))
        y = functional.scaled_dot_product_attention(
            q, k, v, attn_mask=bias, dropout_p=self.dropout if self.training else 0.0
        )
        result: Tensor = self.out(y.transpose(1, 2).reshape(b, length, width))
        return result


class Block(nn.Module):
    def __init__(self, width: int, heads: int, dropout: float):
        super().__init__()
        self.norm1 = nn.LayerNorm(width)
        self.attention = Attention(width, heads, dropout)
        self.norm2 = nn.LayerNorm(width)
        self.mlp = nn.Sequential(
            nn.Linear(width, 4 * width), nn.GELU(), nn.Linear(4 * width, width)
        )
        self.drop = nn.Dropout(dropout)

    def forward(self, x: Tensor, elapsed: Tensor, allowed: Tensor) -> Tensor:
        x = x + self.drop(self.attention(self.norm1(x), elapsed, allowed))
        result: Tensor = x + self.drop(self.mlp(self.norm2(x)))
        return result


class TimelineTransformer(nn.Module):
    def __init__(self, config: Config, prior_rate: np.ndarray | None = None):
        super().__init__()
        self.config = config
        width, types = config.width, config.types
        self.embed = nn.ModuleDict(
            {name: nn.Embedding(size, width) for name, size in config.sizes.items()}
        )
        self.blocks = nn.ModuleList(
            Block(width, config.heads, config.dropout) for _ in range(config.layers)
        )
        self.norm = nn.LayerNorm(width)
        self.hazard = nn.Linear(width, types * features.BINS)
        # It starts as the all-company rate model: every type at its average rate, always.
        nn.init.zeros_(self.hazard.weight)
        prior = np.full(types, -3.0) if prior_rate is None else np.log(prior_rate)
        with torch.no_grad():
            self.hazard.bias.copy_(
                torch.tensor(np.repeat(prior, features.BINS), dtype=torch.float32)
            )
        self.next_type = nn.Embedding(types, width)
        self.mark_mlp = nn.Sequential(nn.LayerNorm(width), nn.Linear(width, width), nn.GELU())
        self.mark_heads = nn.ModuleDict(
            {name: nn.Linear(width, config.sizes[f"mark_{name}"]) for name in config.marks}
        )

    def hidden(self, inputs: dict[str, Tensor], days: Tensor, valid: Tensor) -> Tensor:
        """Each position's summary of the events up to it, shape (batch, length, width)."""
        x = sum(self.embed[name](inputs[name]) for name in self.config.sizes)
        assert isinstance(x, Tensor)
        length = days.shape[1]
        elapsed = torch.log1p((days.unsqueeze(2) - days.unsqueeze(1)).clamp(min=0))
        causal = torch.ones(length, length, dtype=torch.bool, device=days.device).tril()
        itself = torch.eye(length, dtype=torch.bool, device=days.device)
        allowed = (causal & valid.unsqueeze(1)) | itself
        for block in self.blocks:
            x = block(x, elapsed, allowed)
        result: Tensor = self.norm(x)
        return result

    def log_hazard(self, hidden: Tensor) -> Tensor:
        """Log intensity of each type in each range after each position: (..., types, BINS)."""
        out: Tensor = self.hazard(hidden)
        shaped = out.view(*hidden.shape[:-1], self.config.types, features.BINS)
        return shaped.clamp(MIN_LOG_RATE, self.config.max_log_rate)

    def mark_logits(self, hidden: Tensor, next_token: Tensor) -> dict[str, Tensor]:
        z = self.mark_mlp(hidden + self.next_type(next_token))
        return {name: head(z) for name, head in self.mark_heads.items()}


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


@dataclass
class Batch:
    """Windows padded to one length, as tensors (batch, length); `index` is each position's
    event in the timeline (-1 for padding)."""

    index: np.ndarray
    inputs: dict[str, Tensor]
    days: Tensor  # days since the window's first event
    valid: Tensor
    scored: Tensor  # positions whose following stretch of time is scored
    has_next: Tensor  # ... ending in an event, rather than at the window's end
    lo: Tensor  # days since the event where scoring starts
    hi: Tensor  # days since the event to the next one, or to the window's end
    next_token: Tensor  # the next event's type (0 when there is none)
    next_marks: dict[str, Tensor]
    next_insider: Tensor  # the next event is a Form 3/4/5 whose details are scored


class Data:
    """The timeline with every event's inputs, for making batches."""

    def __init__(self, timeline: Timeline, marks: Sequence[str]):
        self.timeline = timeline
        self.features = features.compute(timeline)
        self.marks = tuple(marks)
        self.insider = insider_types(timeline.tokens)
        self.nonroutine = ~timeline.routine()

    def batch(self, chunks: Chunks, window: Window, device: torch.device) -> Batch:
        t = self.timeline
        length = int((chunks.end - chunks.begin).max())
        offsets = np.arange(length)
        index = chunks.begin[:, None] + offsets[None, :]
        valid = index < chunks.end[:, None]
        index = np.where(valid, index, -1)
        safe = np.maximum(index, 0)
        days = t.days[safe]
        nxt = safe + 1
        has_next = valid & (nxt < chunks.limit[:, None])
        next_safe = np.where(has_next, nxt, 0)
        next_days = t.days[next_safe]
        hi = np.where(has_next, next_days - days, window.end - days)
        lo = np.clip(window.start - days, 0, None)
        scored = (
            valid
            & (index >= chunks.scored_from[:, None])
            & np.where(has_next, next_days >= window.start, True)
        )
        next_token = np.where(has_next, t.token[next_safe], 0)
        inputs = {
            name: torch.from_numpy(values[safe].astype(np.int64)).to(device)
            for name, values in self.features.items()
        }

        def tensor(values: np.ndarray, dtype: torch.dtype = torch.float32) -> Tensor:
            return torch.from_numpy(np.ascontiguousarray(values)).to(device=device, dtype=dtype)

        return Batch(
            index=index,
            inputs=inputs,
            days=tensor(days - days[:, :1]),
            valid=tensor(valid, torch.bool),
            scored=tensor(scored, torch.bool),
            has_next=tensor(has_next & scored, torch.bool),
            lo=tensor(lo),
            hi=tensor(hi),
            next_token=tensor(next_token, torch.int64),
            next_marks={name: tensor(t.marks[name][next_safe], torch.int64) for name in self.marks},
            next_insider=tensor(has_next & scored & self.insider[next_token], torch.bool),
        )


@dataclass
class Sums:
    """Log-likelihood sums over scored events: time (all types and non-routine) and details."""

    loglik: float = 0.0
    events: int = 0
    loglik_nonroutine: float = 0.0
    events_nonroutine: int = 0
    marks_loglik: float = 0.0
    insider_events: int = 0

    def add(self, other: "Sums") -> None:
        for name in asdict(self):
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def nll(self) -> float:
        return -self.loglik / self.events if self.events else math.nan

    def nll_nonroutine(self) -> float:
        return (
            -self.loglik_nonroutine / self.events_nonroutine if self.events_nonroutine else math.nan
        )

    def marks_nll(self) -> float | None:
        return -self.marks_loglik / self.insider_events if self.insider_events else None


def overlap(lo: Tensor, hi: Tensor) -> Tensor:
    """`features.overlap` for tensors: (..., BINS)."""
    edges = torch.tensor(features.HAZARD_EDGES, dtype=lo.dtype, device=lo.device)
    ends = torch.cat([edges[1:], torch.tensor([math.inf], dtype=lo.dtype, device=lo.device)])
    a = torch.maximum(lo.unsqueeze(-1), edges)
    b = torch.minimum(hi.unsqueeze(-1), ends)
    return (b - a).clamp(min=0)


def bucket_of(since: Tensor) -> Tensor:
    edges = torch.tensor(features.HAZARD_EDGES, dtype=since.dtype, device=since.device)
    return torch.searchsorted(edges, since.contiguous(), right=True) - 1


def loglik(
    model: TimelineTransformer, batch: Batch, nonroutine: Tensor
) -> tuple[Tensor, Tensor, Sums]:
    """The batch's log-likelihood of event times and types (the baselines' measure) and of
    Form 3/4/5 details, as tensors to train on, and their sums."""
    hidden = model.hidden(batch.inputs, batch.days, batch.valid)
    log_rate = model.log_hazard(hidden)  # (b, l, types, bins)
    rate = log_rate.exp()
    share = overlap(batch.lo, batch.hi)
    bucket = bucket_of(batch.hi).clamp(0, features.BINS - 1)
    at_event = log_rate.gather(
        2, batch.next_token[..., None, None].expand(-1, -1, 1, features.BINS)
    ).squeeze(2)
    event_term = at_event.gather(-1, bucket.unsqueeze(-1)).squeeze(-1)
    compensator = (rate.sum(2) * share).sum(-1)
    compensator_nr = (rate[:, :, nonroutine].sum(2) * share).sum(-1)
    scored, has_next = batch.scored, batch.has_next
    time_ll = torch.where(has_next, event_term, 0.0) - torch.where(scored, compensator, 0.0)
    next_nr = has_next & nonroutine[batch.next_token]
    time_ll_nr = torch.where(next_nr, event_term, 0.0) - torch.where(scored, compensator_nr, 0.0)

    marks_ll = torch.zeros((), device=hidden.device)
    if model.config.marks and bool(batch.next_insider.any()):
        picked = hidden[batch.next_insider]
        logits = model.mark_logits(picked, batch.next_token[batch.next_insider])
        for name, values in logits.items():
            target = batch.next_marks[name][batch.next_insider]
            marks_ll = marks_ll - functional.cross_entropy(values, target, reduction="sum")
    time_total = time_ll.sum()
    sums = Sums(
        loglik=float(time_total.detach()),
        events=int(has_next.sum()),
        loglik_nonroutine=float(time_ll_nr.sum().detach()),
        events_nonroutine=int(next_nr.sum()),
        marks_loglik=float(marks_ll.detach()),
        insider_events=int(batch.next_insider.sum()),
    )
    return time_total, marks_ll, sums


def batches(chunks: Chunks, size: int, rng: np.random.Generator | None = None) -> Iterator[Chunks]:
    """Groups of windows of similar length (less padding), in random order if `rng`."""
    order = np.arange(len(chunks)) if rng is None else rng.permutation(len(chunks))
    pool = size * 50
    groups = []
    for i in range(0, len(order), pool):
        part = order[i : i + pool]
        part = part[np.argsort(chunks.end[part] - chunks.begin[part], kind="stable")]
        groups += [part[j : j + size] for j in range(0, len(part), size)]
    if rng is not None:
        groups = [groups[i] for i in rng.permutation(len(groups))]
    for group in groups:
        yield chunks.take(group)


def score(
    model: TimelineTransformer,
    data: Data,
    companies: np.ndarray,
    window: Window,
    device: torch.device,
    *,
    batch: int = 64,
) -> Sums:
    """The window's log-likelihood sums, without the walk (fast, for choosing epochs)."""
    model.eval()
    nonroutine = torch.from_numpy(data.nonroutine).to(device)
    total = Sums()
    chunks = make_chunks(data.timeline, companies, window, model.config.context)
    with torch.no_grad():
        for group in batches(chunks, batch):
            _, _, sums = loglik(model, data.batch(group, window, device), nonroutine)
            total.add(sums)
    return total


def hazards(
    model: TimelineTransformer,
    data: Data,
    device: torch.device,
    *,
    batch: int = 64,
) -> Callable[[np.ndarray, Window], tuple[np.ndarray, np.ndarray]]:
    """For `hazard.HazardModel`: the log intensities after every event a window needs."""

    def compute(companies: np.ndarray, window: Window) -> tuple[np.ndarray, np.ndarray]:
        model.eval()
        chunks = make_chunks(data.timeline, companies, window, model.config.context)
        index, rates = [], []
        with torch.no_grad():
            for group in batches(chunks, batch):
                b = data.batch(group, window, device)
                log_rate = model.log_hazard(model.hidden(b.inputs, b.days, b.valid))
                keep = b.valid.cpu().numpy() & (b.index >= group.scored_from[:, None])
                index.append(b.index[keep])
                rates.append(log_rate[torch.from_numpy(keep).to(device)].cpu().numpy())
        if not index:
            return np.zeros(0, dtype=np.int64), np.zeros((0, model.config.types, features.BINS))
        return np.concatenate(index), np.concatenate(rates)

    return compute


@dataclass
class Epoch:
    epoch: int
    train_nll: float
    validation_nll: float
    validation_nll_nonroutine: float
    validation_marks_nll: float | None
    seconds: float


@dataclass
class Training:
    config: Config
    parameters: int
    train_companies: int
    validation_companies: int
    epochs: list[Epoch] = field(default_factory=list)
    best_epoch: int = 0


def train(
    data: Data,
    config: Config,
    train_companies: np.ndarray,
    validation_companies: np.ndarray,
    *,
    device: torch.device,
    prior_rate: np.ndarray | None = None,
    log: Callable[[str], None] = print,
    steps_per_epoch: int | None = None,
) -> tuple[TimelineTransformer, Training]:
    """Fit on the training years of `train_companies`; after each epoch, score the validation
    years of `validation_companies` and keep the best model (by NLL per non-routine event)."""
    torch.manual_seed(config.seed)
    rng = np.random.default_rng(config.seed)
    timeline = data.timeline
    windows = timeline.windows()
    model = TimelineTransformer(config, prior_rate).to(device)
    nonroutine = torch.from_numpy(data.nonroutine).to(device)
    chunks = make_chunks(timeline, train_companies, windows["train"], config.context)
    per_epoch = math.ceil(len(chunks) / config.batch)
    if steps_per_epoch:
        per_epoch = min(per_epoch, steps_per_epoch)
    total_steps = per_epoch * config.epochs
    optimizer = torch.optim.AdamW(
        model.parameters(), lr=config.learning_rate, weight_decay=config.weight_decay
    )

    def schedule(step: int) -> float:
        if step < config.warmup:
            return (step + 1) / config.warmup
        progress = (step - config.warmup) / max(1, total_steps - config.warmup)
        return 0.1 + 0.9 * 0.5 * (1 + math.cos(math.pi * min(progress, 1.0)))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, schedule)
    parameters = sum(p.numel() for p in model.parameters())
    record = Training(config, parameters, len(train_companies), len(validation_companies))
    log(f"{parameters:,} parameters; {len(chunks):,} windows, {per_epoch:,} steps per epoch")
    best: tuple[float, dict[str, Tensor]] | None = None
    for epoch in range(1, config.epochs + 1):
        started = time.monotonic()
        model.train()
        epoch_sums = Sums()
        for step, group in enumerate(batches(chunks, config.batch, rng)):
            if step >= per_epoch:
                break
            b = data.batch(group, windows["train"], device)
            time_ll, marks_ll, sums = loglik(model, b, nonroutine)
            loss = -(time_ll + marks_ll) / max(sums.events, 1)
            optimizer.zero_grad(set_to_none=True)
            loss.backward()  # type: ignore[no-untyped-call]
            nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            scheduler.step()
            epoch_sums.add(sums)
            if step % 200 == 0:
                log(f"  epoch {epoch} step {step}: {sums.nll():.4f} nats per event")
        validation = score(model, data, validation_companies, windows["validation"], device)
        result = Epoch(
            epoch=epoch,
            train_nll=epoch_sums.nll(),
            validation_nll=validation.nll(),
            validation_nll_nonroutine=validation.nll_nonroutine(),
            validation_marks_nll=validation.marks_nll(),
            seconds=round(time.monotonic() - started, 1),
        )
        record.epochs.append(result)
        log(
            f"epoch {epoch}: train {result.train_nll:.4f}, validation "
            f"{result.validation_nll_nonroutine:.4f} per non-routine event "
            f"(details {_num(result.validation_marks_nll)}), {result.seconds:.0f} s"
        )
        if best is None or result.validation_nll_nonroutine < best[0]:
            best = (
                result.validation_nll_nonroutine,
                {k: v.detach().clone() for k, v in model.state_dict().items()},
            )
            record.best_epoch = epoch
        elif epoch - record.best_epoch >= config.patience:
            log(f"no better for {config.patience} epochs: stopping")
            break
    assert best is not None
    model.load_state_dict(best[1])
    return model, record


STRAY = "allow_pickle"


def save(model: TimelineTransformer, path: Path) -> None:
    """Weights as numpy arrays (`weights.npz`) and the settings (`config.json`)."""
    path.mkdir(parents=True, exist_ok=True)
    weights = {name: value.detach().cpu().numpy() for name, value in model.state_dict().items()}
    # No allow_pickle here: older numpy (Kaggle's 2.1.3) takes it for an array to save.
    # Loading is where pickles are refused, and plain arrays are never pickled.
    np.savez(path / "weights.npz", **weights)
    (path / "config.json").write_text(json.dumps(model.config.to_json(), indent=1))


def load(path: Path, device: torch.device | None = None) -> TimelineTransformer:
    config = Config.from_json(json.loads((path / "config.json").read_text()))
    model = TimelineTransformer(config)
    with np.load(path / "weights.npz", allow_pickle=False) as saved:
        # STRAY: the array older numpy saved from `allow_pickle=False` (before 2026-12-17)
        state = {name: torch.from_numpy(saved[name]) for name in saved.files if name != STRAY}
    model.load_state_dict(state)
    return model.to(device or torch.device("cpu")).eval()


def default_config(timeline: Timeline, **settings: object) -> Config:
    config = Config(
        sizes=features.feature_sizes(timeline),
        tokens=timeline.tokens,
        marks=tuple(timeline.marks),
    )
    return replace(config, **settings)  # type: ignore[arg-type]


def _num(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"
