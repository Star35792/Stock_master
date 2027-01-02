"""One fresh main-board seat per signal and per liquidation age, with actual dated fills."""

import sys
from bisect import bisect_right
from collections import Counter, deque
from decimal import Context, localcontext

from scripts.research import liquidity_exit_inputs as source

book, sim, run = source.book, source.sim, source.run
MIN_SPAN = 15


def window_end(days, i):
    """i is the signal close. j is the last permissible opening, including two retries."""
    if not 0 <= i < len(days)-1:
        return None
    deadline = book.stats.month_after(days[i+1])
    if deadline > days[-1]:
        return None
    j = bisect_right(days, deadline)-1
    if j-i-1 <= book.RETRIES or j-i >= run.panel.TRACK:
        raise ValueError("unexpected natural month window")
    return j


def cap(length):
    # The first two sessions are the signal day and the buy day.
    return length-2-book.RETRIES


class Probe(book.Account):
    """One simulated order at t, no further entry decision, independent sale at age k."""

    def decision(self, market, candidate, equity):
        i = len(self.days)-1
        if self.calendar[i] != market.day:
            raise ValueError("mismatched day in opportunity trial")
        if not i:
            return book.pure._entries(self, market, equity, (candidate,))
        if self.lots and i >= self.setup.interval:
            self.lots[candidate.symbol].intent = "scheduled"
            return {}
        return None


class FreeProbe(Probe):
    tariffs = book.NoImpact.tariffs


def exercise(sessions, days, pick, k, fee):
    if (not 1 <= k <= cap(len(days)) or fee not in book.FEES or len(days) != len(sessions)
            or days[-1] > book.stats.month_after(days[1])):
        raise ValueError("invalid planned sale")
    cls = FreeProbe if fee == "F" else Probe
    trade = cls(book.ledger.Setup("L", k, 0, False, fee == "stress"),
                sessions[0].batch.funds, days)
    for pos, market in enumerate(sessions):
        trade.step(market, pick)
        if trade.failure:
            return trade, "blocked:"+trade.failure
        if pos == 0 and not trade.pending:
            return trade, "no_order"
        if pos == 1 and not trade.fills:
            return trade, "rejected:"+trade.log[0][6]
        if pos >= 2 and not trade.holdings:
            break
    if trade.pending or trade.holdings:
        return trade, "unresolved"
    if len(trade.fills) != 2 or trade.overdue or trade.audit["orders"] != len(trade.log):
        raise ValueError("incomplete single-seat trial")
    buy, sale = trade.fills
    if (buy[:3] != (days[0], days[1], pick.symbol) or buy[3] <= 0 or buy[3] % 100
            or sale[2] != pick.symbol or sale[3] >= 0 or sale[1] < days[k+1]
            or sale[1] > book.stats.month_after(days[1]) or sale[0] < days[k]
            or -buy[7] > book.ledger.INITIAL*book.orders.SEAT):
        raise ValueError("invalid entry budget, liquidation age or month")
    ledger = trade.stocks.summary()
    if (ledger["tax"]["pending_tax"] or trade.cash != trade.equity[-1]
            or trade.cash != book.ledger.INITIAL+buy[7]+sale[7]+ledger["net_cash"]
            or trade.fees.keys() != set(book.ledger.FEES)
            or sum(trade.fees.values()) != buy[6]+sale[6]):
        raise ValueError("event settlement disagreement")
    return trade, "ok"


def paths(sessions, pick, fee):
    days = [session.day for session in sessions]
    limit = cap(len(days))
    entry, values, exceptions = None, [], {}
    for k in range(1, limit+1):
        t, status = exercise(sessions, days, pick, k, fee)
        if not t.fills:
            if k != 1:
                raise ValueError("age-dependent purchase")
            return dict(status=status, attempts=t.log, decisions=t.audit)
        buy = t.fills[0]
        if entry is None:
            entry = buy
        if buy != entry:
            raise ValueError("changed purchase in the same opportunity")
        if status == "ok":
            age = len(t.days)-2
            # Keep net cash and the actual age. The audit can reprice both legs from market.
            values.append((age, t.cash-book.ledger.INITIAL))
            if age != k or len(t.log) > 2:
                exceptions[str(k)] = (status, t.log[1:])
        else:
            values.append(None)
            exceptions[str(k)] = (status, t.log[1:], t.holdings, t.pending)
    return dict(
        status="filled", quantity=entry[3], price=entry[5], fee=entry[6],
        outcomes=values, exceptions=exceptions,
    )


def opportunities(tape, i, days):
    close = tape[days[i]]
    liquid = {p.symbol for p in close.candidates("L")}
    matched = {p.symbol for p in close.candidates("ML")}
    for pick in close.queue:
        if pick.symbol in liquid | matched:
            yield pick, pick.symbol in liquid, pick.symbol in matched


def persistence(tape, days, i, symbol, limit):
    marks = []
    for day in days[i+1:i+1+limit]:
        reading = tape[day].evidence.get(symbol)
        signal = reading.passes("L") if reading else None
        marks.append("?" if signal is None else str(int(signal)))
    if len(marks) != limit:
        raise ValueError("missing signal statuses")
    return "".join(marks)


def rolling(prepared, width, proofs):
    """Retain calendar references for at most one month. Each book sees one day at a time."""
    days = list(prepared.tape)
    buffer = deque()
    head = 0

    def carry(lo):
        return {
            p.symbol for d in days[max(0, lo-run.panel.TRACK):lo] for p in prepared.tape[d].queue
        }

    for lo, chunk, batch in sim.batches(
        prepared.data, prepared.bridge, prepared.issuer, days, carry, width,
    ):
        proofs.append(batch.proof)
        for t, d in enumerate(chunk, lo):
            buffer.append(batch.day(d))
            while head < len(days)-1 and window_end(days, head) == t:
                if len(buffer) != t-head+1 or buffer[0].day != days[head]:
                    raise ValueError("incomplete event observation span")
                yield head, list(buffer)
                head += 1
                buffer.popleft()
        if (lo+len(chunk)) % 120 == 0:
            print("event coverage through", d, head, flush=True)
    if any(window_end(days, j) is not None for j in range(head, len(days))):
        raise ValueError("missing complete calendar windows")


def simulate(prepared, width=60):
    def context():
        return source.header(prepared, sys.modules[__name__])

    guard = context()
    tape, days = prepared.tape, list(prepared.tape)
    events, proofs, counts = [], [], Counter()
    for i, span in rolling(prepared, width, proofs):
        counts["signal_dates"] += 1
        maximum = cap(len(span))
        for pick, liquid, matched in opportunities(tape, i, days):
            trials = {fee: paths(span, pick, fee) for fee in book.FEES}
            counts.update(L=liquid, ML=matched, overlap=liquid and matched, unique=1)
            events.append(dict(
                i=i, symbol=pick.symbol, industry=pick.industry, L=liquid, ML=matched, cap=maximum,
                activity=persistence(tape, days, i, pick.symbol, maximum), trials=trials,
            ))
    total = run.breadth(tape)
    if counts["L"] != counts["ML"] or counts["unique"]+counts["overlap"] != 2*counts["L"]:
        raise ValueError("unpaired selection coverage")
    # breadth checks exact ML cardinality on every date and stores only the L total.
    counts.update(tail_L=total["L"]-counts["L"], tail_ML=total["L"]-counts["ML"])
    if context() != guard:
        raise ValueError("changed observations during event simulation")
    return dict(
        **guard, part="events", dates=days, counts=counts, events=events, proof=proofs,
        events_sha256=run.panel.digest(events),
    )


def save(prepared, prefix):
    path = source.path_for(prefix, "events")
    if path.exists():
        raise FileExistsError(path)
    with localcontext(Context(prec=28)):
        doc = simulate(prepared)
        print("events", doc["counts"], doc["events_sha256"], flush=True)
        return source.save(path, doc)
