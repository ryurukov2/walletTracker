"""Turn raw Etherscan account history into per-transaction token movements and balances.

Everything in this module is pure (no I/O), so it can be unit-tested with fixtures.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

ETH = "eth"  # pseudo contract address used for native ether
ETH_DECIMALS = 18


@dataclass(frozen=True)
class TokenInfo:
    contract: str
    name: str
    symbol: str
    decimals: int


ETHER = TokenInfo(contract=ETH, name="Ethereum", symbol="ETH", decimals=ETH_DECIMALS)


@dataclass
class ParsedTransaction:
    hash: str
    block: int
    timestamp: int
    is_error: bool = False
    fee_eth: Decimal = Decimal(0)
    # Net movement per token contract, from the wallet's point of view.
    sent: dict[str, Decimal] = field(default_factory=dict)
    received: dict[str, Decimal] = field(default_factory=dict)

    @property
    def kind(self) -> str:
        if self.sent and self.received:
            return "trade"
        if self.sent:
            return "send"
        if self.received:
            return "receive"
        return "other"


@dataclass
class ParsedHistory:
    tokens: dict[str, TokenInfo]
    transactions: list[ParsedTransaction]  # oldest first
    balances: dict[str, Decimal]


def to_units(raw_value: str | int, decimals: int) -> Decimal:
    return Decimal(int(raw_value or 0)).scaleb(-decimals)


def parse_history(
    address: str,
    normal_txs: list[dict],
    internal_txs: list[dict],
    token_txs: list[dict],
) -> ParsedHistory:
    """Combine the three Etherscan account lists into a single per-transaction view.

    * ``normal_txs``   – ``txlist``: top-level transactions (ETH value + gas fees)
    * ``internal_txs`` – ``txlistinternal``: ETH moved by contracts (e.g. DEX payouts)
    * ``token_txs``    – ``tokentx``: ERC-20 transfers
    """
    address = address.lower()
    tokens: dict[str, TokenInfo] = {}
    txs: dict[str, ParsedTransaction] = {}
    deltas: dict[str, defaultdict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))

    def tx_for(entry: dict) -> ParsedTransaction:
        tx_hash = entry["hash"]
        if tx_hash not in txs:
            txs[tx_hash] = ParsedTransaction(
                hash=tx_hash, block=int(entry["blockNumber"]), timestamp=int(entry["timeStamp"])
            )
        return txs[tx_hash]

    def record(entry: dict, token: TokenInfo, raw_value: str) -> None:
        amount = to_units(raw_value, token.decimals)
        if not amount:
            return
        sender, recipient = entry.get("from", "").lower(), entry.get("to", "").lower()
        if recipient == address:
            deltas[entry["hash"]][token.contract] += amount
        if sender == address:
            deltas[entry["hash"]][token.contract] -= amount
        tokens.setdefault(token.contract, token)

    for entry in normal_txs:
        tx = tx_for(entry)
        # Gas is paid by the sender of the top-level transaction, even if it reverted.
        if entry.get("from", "").lower() == address and entry.get("gasUsed") and entry.get("gasPrice"):
            tx.fee_eth = to_units(int(entry["gasUsed"]) * int(entry["gasPrice"]), ETH_DECIMALS)
        if entry.get("isError") == "1":
            tx.is_error = True
            continue
        record(entry, ETHER, entry.get("value", "0"))

    for entry in internal_txs:
        tx = tx_for(entry)
        if entry.get("isError") == "1":
            continue
        record(entry, ETHER, entry.get("value", "0"))

    for entry in token_txs:
        tx_for(entry)
        token = TokenInfo(
            contract=entry["contractAddress"].lower(),
            name=(entry.get("tokenName") or "Unknown token")[:255],
            symbol=(entry.get("tokenSymbol") or "???")[:64],
            decimals=int(entry.get("tokenDecimal") or 0),
        )
        record(entry, token, entry.get("value", "0"))

    balances: defaultdict[str, Decimal] = defaultdict(Decimal)
    for tx_hash, tx in txs.items():
        if tx.is_error:
            deltas.pop(tx_hash, None)
        for contract, delta in deltas.get(tx_hash, {}).items():
            if delta > 0:
                tx.received[contract] = delta
            elif delta < 0:
                tx.sent[contract] = -delta
            balances[contract] += delta
        if tx.fee_eth:
            balances[ETH] -= tx.fee_eth
            tokens.setdefault(ETH, ETHER)

    transactions = sorted(txs.values(), key=lambda t: (t.timestamp, t.block))
    return ParsedHistory(tokens=tokens, transactions=transactions, balances=dict(balances))
