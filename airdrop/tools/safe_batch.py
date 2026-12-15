#!/usr/bin/env python3
"""Pay recipients directly from the reserve Safe, one Safe transaction per batch.

No airdrop contract is involved. Each Safe transaction is a batch of plain ERC-20
`transfer(recipient, amount)` calls sent by the Safe itself (through Safe's official
MultiSendCallOnly contract), and the Safe's signers approve every batch.

    # prepare the Safe transactions for a list (version, chain id and next nonce read from the Safe)
    python3 tools/safe_batch.py build --input selected.csv --out-dir runs/safe-batch-1 \
        --safe 0xSafe --token 0xToken --rpc-url URL [--nonce N]
    # or fully offline
    python3 tools/safe_batch.py build ... --chain-id 1 --nonce 42 --safe-version 1.4.1

    # anyone can recompute every file and hash from the list; add --rpc-url to check the chain too
    python3 tools/safe_batch.py verify --out-dir runs/safe-batch-1 [--rpc-url URL] [--balances]

    # hashes (and a decoded summary) of any Safe transaction, for example one already in the queue
    python3 tools/safe_batch.py hash --safe 0xSafe --chain-id 1 --nonce 42 --to 0x... --data-file data.hex --operation 1

    # every wallet and amount of the transactions waiting in the Safe's queue: queued.csv has the
    # reviewers' five columns, queued-details.csv the nonces, atto amounts and checks
    python3 tools/safe_batch.py show --safe 0xSafe --token 0xToken [--nonce 22-29] \
        --snapshot snapshot-20260911.csv --out queued.csv [--compare payment-list.csv]

    # the queued payment of a sheet pays exactly that sheet, and nobody the Safe already paid, nobody
    # in another queued transaction, and no exchange wallet (but those of a same-address exchange
    # named with --exchange, for its own manual delivery)
    python3 tools/safe_batch.py crosscheck --safe 0xSafe --token 0xToken --sheet sheet.csv \
        --exchange-wallets wallets-standardized.zip [--exchange crypto-com] [--exclude hold.txt] [--out-dir crosscheck]

For every Safe transaction `build` writes a file to import into the Safe web app's Transaction
Builder, the recipients of that transaction, and the exact transaction the Safe will be asked to
sign (target, call data, operation, nonce) with the three hashes a signer checks: the domain hash
and message hash that a hardware wallet displays while signing, and the Safe transaction hash that
the Safe web app displays. SIGNING-SHEET.md lists them all.
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import hashlib
import io
import json
import re
import shutil
import sys
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

FORMAT = "safe-direct-transfer/v1"
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
CALL, DELEGATECALL = 0, 1

# Official MultiSendCallOnly deployments (github.com/safe-global/safe-deployments). The Safe web app
# uses the first listed address for the Safe's version when it bundles several calls into one.
MULTISEND_CALL_ONLY = {
    "1.3.0": ["0x40A2aCCbd92BCA938b02010E17A5b8929b49130D", "0xA1dabEF33b3B82c7814B6D82A79e50F4AC44102B"],
    "1.4.1": ["0x9641d764fc13c8B624c04430C7356C1C7C8102e2"],
    "1.5.0": ["0xA83c336B20401Af773B6219BA5027174338D1836"],
}
MULTISEND_CALL_ONLY_CODE_HASH = {
    "1.3.0": "0xa9865ac2d9c7a1591619b188c4d88167b50df6cc0c5327fcbd1c8c75f7c066ad",
    "1.4.1": "0xecd5bd14a08c5d2122379900b2f272bdf107a7e92423c10dd5fe3254386c9939",
    "1.5.0": "0xcdbdcec38d2f1c7d961b0029ff8416b7e86e9974d6f0e9c9580c7d17fcfb6663",
}

# EIP-712 type hashes used by Safe 1.3.0 and later.
DOMAIN_TYPEHASH = common.keccak256(b"EIP712Domain(uint256 chainId,address verifyingContract)")
SAFE_TX_TYPEHASH = common.keccak256(
    b"SafeTx(address to,uint256 value,bytes data,uint8 operation,uint256 safeTxGas,uint256 baseGas,"
    b"uint256 gasPrice,address gasToken,address refundReceiver,uint256 nonce)"
)
assert DOMAIN_TYPEHASH.hex() == "47e79534a245952e8b16893a336b85a3d9ea9fa8c573f3d803afb92a79469218"
assert SAFE_TX_TYPEHASH.hex() == "bb8310d486368db6bd6f849402fdd73ad53d316b5a4b2644ad6efe0f941286d8"

TRANSFER_SELECTOR = common.selector("transfer(address,uint256)")
MULTISEND_SELECTOR = common.selector("multiSend(bytes)")

# One transfer to a fresh address costs roughly 30,000 gas inside a Safe batch. 300 transfers is
# about 9 million gas; 450 stays well below the 16,777,216 per-transaction cap (EIP-7825) even after
# the wallet adds its estimate margin.
DEFAULT_MAX_TRANSFERS = 300
MAX_TRANSFERS = 450

TX_BUILDER_VERSION = "1.19.0"
TRANSFER_METHOD = {
    "inputs": [
        {"internalType": "address", "name": "to", "type": "address"},
        {"internalType": "uint256", "name": "value", "type": "uint256"},
    ],
    "name": "transfer",
    "payable": False,
}


def word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def address_word(address: str) -> bytes:
    return word(int(address, 16))


# ---------------------------------------------------------------------------------------------
# call data
# ---------------------------------------------------------------------------------------------


def transfer_data(recipient: str, amount: int) -> bytes:
    return TRANSFER_SELECTOR + address_word(recipient) + word(amount)


def pack_call(to: str, data: bytes) -> bytes:
    """One entry of MultiSend's packed list: operation (1 byte), to (20), value (32), length (32), data."""
    return bytes([CALL]) + common.unhex(to) + word(0) + word(len(data)) + data


def multisend_data(token: str, rows: list[common.Row]) -> bytes:
    packed = b"".join(pack_call(token, transfer_data(r.address, r.amount)) for r in rows)
    padding = b"\x00" * (-len(packed) % 32)
    return MULTISEND_SELECTOR + word(32) + word(len(packed)) + packed + padding


@dataclass
class SafeTx:
    to: str
    value: int
    data: bytes
    operation: int
    nonce: int
    safe_tx_gas: int = 0
    base_gas: int = 0
    gas_price: int = 0
    gas_token: str = ZERO_ADDRESS
    refund_receiver: str = ZERO_ADDRESS


def transfers_tx(token: str, multisend: str, rows: list[common.Row], nonce: int) -> SafeTx:
    """The transaction the Safe web app creates from a Transaction Builder batch of these transfers.

    A batch of one is sent as a direct call to the token; two or more are bundled with
    MultiSendCallOnly and executed as a delegate call from the Safe.
    """
    if len(rows) == 1:
        return SafeTx(token, 0, transfer_data(rows[0].address, rows[0].amount), CALL, nonce)
    return SafeTx(multisend, 0, multisend_data(token, rows), DELEGATECALL, nonce)


# ---------------------------------------------------------------------------------------------
# Safe transaction hashes (EIP-712)
# ---------------------------------------------------------------------------------------------


def domain_hash(chain_id: int, safe: str) -> bytes:
    return common.keccak256(DOMAIN_TYPEHASH + word(chain_id) + address_word(safe))


def message_hash(tx: SafeTx) -> bytes:
    return common.keccak256(
        SAFE_TX_TYPEHASH + address_word(tx.to) + word(tx.value) + common.keccak256(tx.data) + word(tx.operation)
        + word(tx.safe_tx_gas) + word(tx.base_gas) + word(tx.gas_price) + address_word(tx.gas_token)
        + address_word(tx.refund_receiver) + word(tx.nonce)
    )


def safe_tx_hash(chain_id: int, safe: str, tx: SafeTx) -> bytes:
    return common.keccak256(b"\x19\x01" + domain_hash(chain_id, safe) + message_hash(tx))


def tx_record(chain_id: int, safe: str, tx: SafeTx) -> dict:
    """The Safe transaction and its hashes; without a nonce, the two hashes that depend on it are None."""
    return {
        "safe": safe,
        "chainId": chain_id,
        "to": tx.to,
        "value": str(tx.value),
        "data": common.hex0x(tx.data),
        "operation": tx.operation,
        "safeTxGas": str(tx.safe_tx_gas),
        "baseGas": str(tx.base_gas),
        "gasPrice": str(tx.gas_price),
        "gasToken": tx.gas_token,
        "refundReceiver": tx.refund_receiver,
        "nonce": tx.nonce,
        "dataKeccak256": common.hex0x(common.keccak256(tx.data)),
        "domainHash": common.hex0x(domain_hash(chain_id, safe)),
        "messageHash": None if tx.nonce is None else common.hex0x(message_hash(tx)),
        "safeTxHash": None if tx.nonce is None else common.hex0x(safe_tx_hash(chain_id, safe, tx)),
    }


# ---------------------------------------------------------------------------------------------
# Transaction Builder file (the Safe web app's batch format)
# ---------------------------------------------------------------------------------------------


def _tx_builder_serialize(obj) -> str:
    """Same serialization the Transaction Builder uses for its checksum (keys sorted at every level)."""
    if isinstance(obj, list):
        return "[" + ",".join(_tx_builder_serialize(x) for x in obj) + "]"
    if isinstance(obj, dict):
        keys = sorted(obj.keys())
        out = "{" + json.dumps(keys, separators=(",", ":"), ensure_ascii=False)
        for key in keys:
            out += _tx_builder_serialize(obj[key]) + ","
        return out + "}"
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def tx_builder_checksum(batch: dict) -> str:
    """keccak256 of the serialized batch with meta.name blanked and meta.checksum removed."""
    copy = json.loads(json.dumps(batch))
    copy["meta"].pop("checksum", None)
    copy["meta"]["name"] = None
    return common.hex0x(common.keccak256(_tx_builder_serialize(copy).encode("utf-8")))


def tx_builder_transactions(token: str, rows: list[common.Row]) -> list[dict]:
    return [
        {"to": token, "value": "0", "data": None, "contractMethod": TRANSFER_METHOD,
         "contractInputsValues": {"to": r.address, "value": str(r.amount)}}
        for r in rows
    ]


def tx_builder_file(chain_id: int, safe: str, token: str, rows: list[common.Row], name: str, description: str,
                    created_at_ms: int) -> dict:
    batch = {
        "version": "1.0",
        "chainId": str(chain_id),
        "createdAt": created_at_ms,
        "meta": {
            "name": name,
            "description": description,
            "txBuilderVersion": TX_BUILDER_VERSION,
            "createdFromSafeAddress": safe,
            "createdFromOwnerAddress": "",
        },
        "transactions": tx_builder_transactions(token, rows),
    }
    batch["meta"]["checksum"] = tx_builder_checksum(batch)
    return batch


# ---------------------------------------------------------------------------------------------
# decoding (for `hash`, so a signer can check call data copied from the Safe web app)
# ---------------------------------------------------------------------------------------------


def decode_multisend(data: bytes) -> list[tuple[int, str, int, bytes]] | None:
    if data[:4] != MULTISEND_SELECTOR or len(data) < 68:
        return None
    offset = int.from_bytes(data[4:36], "big")
    start = 4 + offset
    length = int.from_bytes(data[start:start + 32], "big")
    packed = data[start + 32:start + 32 + length]
    if len(packed) != length:
        raise common.InputError("multiSend data is shorter than its declared length")
    calls = []
    i = 0
    while i < len(packed):
        if i + 85 > len(packed):
            raise common.InputError("multiSend data ends in the middle of an entry")
        operation = packed[i]
        to = common.to_checksum("0x" + packed[i + 1:i + 21].hex())
        value = int.from_bytes(packed[i + 21:i + 53], "big")
        size = int.from_bytes(packed[i + 53:i + 85], "big")
        body = packed[i + 85:i + 85 + size]
        if len(body) != size:
            raise common.InputError("multiSend entry is shorter than its declared length")
        calls.append((operation, to, value, body))
        i += 85 + size
    return calls


def decode_transfer(body: bytes) -> tuple[str, int] | None:
    if len(body) != 68 or body[:4] != TRANSFER_SELECTOR or any(body[4:16]):
        return None
    return common.to_checksum("0x" + body[16:36].hex()), int.from_bytes(body[36:68], "big")


TOKEN_DECIMALS = 18  # decimals of the token being paid; set from --decimals or the manifest


def fmt(amount: int) -> str:
    return common.format_units(amount, TOKEN_DECIMALS)


def amount_column() -> str:
    """recipients.csv's amount column: `amount_atto` for 18-decimal tokens, as before."""
    return "amount_atto" if TOKEN_DECIMALS == 18 else "amount_smallest_unit"


def describe_calls(to: str, data: bytes, operation: int) -> tuple[list[str], list[tuple[str, str, int]]]:
    """Human summary lines plus (token, recipient, amount) for every ERC-20 transfer found."""
    lines: list[str] = []
    transfers: list[tuple[str, str, int]] = []
    calls = decode_multisend(data) if operation == DELEGATECALL else None
    if calls is None:
        single = decode_transfer(data)
        if single and operation == CALL:
            transfers.append((common.to_checksum(to), single[0], single[1]))
            lines.append(f"one ERC-20 transfer on token {common.to_checksum(to)}")
        else:
            lines.append("call data is not a MultiSend batch or a single ERC-20 transfer; not decoded")
        return lines, transfers
    other = 0
    for op, target, value, body in calls:
        decoded = decode_transfer(body)
        if op == CALL and value == 0 and decoded:
            transfers.append((target, decoded[0], decoded[1]))
        else:
            other += 1
    lines.append(f"MultiSend batch with {len(calls)} call(s): {len(transfers)} ERC-20 transfer(s), {other} other call(s)")
    tokens = sorted({t for t, _, _ in transfers})
    for token in tokens:
        amounts = [a for t, _, a in transfers if t == token]
        lines.append(f"  token {token}: {len(amounts)} transfer(s), total {sum(amounts)} ({fmt(sum(amounts))})")
    recipients = [r.lower() for _, r, _ in transfers]
    if len(set(recipients)) != len(recipients):
        lines.append("  WARNING: some recipient appears more than once")
    if other:
        lines.append("  WARNING: the batch contains calls that are not plain ERC-20 transfers")
    return lines, transfers


# ---------------------------------------------------------------------------------------------
# splitting a list into Safe transactions
# ---------------------------------------------------------------------------------------------


def split_sizes(count: int, max_transfers: int, first: int | None) -> list[int]:
    """Sizes of the Safe transactions: an optional small first one, then near-equal ones <= max."""
    sizes: list[int] = []
    left = count
    if first:
        sizes.append(min(first, left))
        left -= sizes[0]
    if left:
        parts = -(-left // max_transfers)
        base, extra = divmod(left, parts)
        sizes += [base + 1] * extra + [base] * (parts - extra)
    return sizes


def slices(rows: list[common.Row], sizes: list[int]) -> list[list[common.Row]]:
    out, start = [], 0
    for size in sizes:
        out.append(rows[start:start + size])
        start += size
    return out


def tx_dir(out_dir: Path, index: int, nonce: int | None) -> Path:
    return out_dir / (f"tx-{index:02d}" if nonce is None else f"tx-{index:02d}-nonce-{nonce}")


def write_recipients(path: Path, rows: list[common.Row]) -> str:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["address", amount_column(), "amount_tokens"])
        for row in rows:
            writer.writerow([row.address, str(row.amount), fmt(row.amount).replace(",", "")])
    return common.sha256_file(path)


def read_recipients(path: Path) -> list[common.Row]:
    rows, _ = common.read_rows(path, "address", amount_column(), "atto")
    return rows


def pairs(rows: list[common.Row]) -> list[tuple[str, int]]:
    return [(r.address, r.amount) for r in rows]


def multisend_for(version: str, override: str | None) -> str:
    if override:
        return common.normalize_address(override, "--multisend")
    return MULTISEND_CALL_ONLY[version][0]


def build_transactions(chain_id: int, safe: str, token: str, multisend: str, rows: list[common.Row],
                       sizes: list[int], first_nonce: int | None) -> list[tuple[list[common.Row], SafeTx]]:
    return [(chunk, transfers_tx(token, multisend, chunk, None if first_nonce is None else first_nonce + i))
            for i, chunk in enumerate(slices(rows, sizes))]


def signing_sheet(manifest: dict) -> str:
    lines = [
        f"# Signing sheet: {manifest['label'] or 'direct Safe payment'}",
        "",
        "Every value below is recomputed by `python3 tools/safe_batch.py verify --out-dir <this directory>`.",
        "Before signing, compare the Safe web app and the hardware wallet screen with this sheet.",
        "",
        f"- Chain id: `{manifest['chain_id']}`",
        f"- Safe: `{manifest['safe']}` (version {manifest['safe_version']})",
        f"- Token: `{manifest['token']}`",
        f"- MultiSendCallOnly: `{manifest['multisend_call_only']}`",
        f"- Recipients: {manifest['recipient_count']}; total {manifest['total_amount']} "
        f"(smallest unit) = {manifest['total_amount_display']} tokens",
        *([f"- Token decimals: {manifest['token_decimals']} (smallest unit = 10^-{manifest['token_decimals']} token)"]
          if manifest.get("token_decimals", 18) != 18 else []),
        f"- recipients.csv SHA-256: `{manifest['recipients_sha256']}`",
        f"- Domain hash (same for every transaction of this Safe on this chain): `{manifest['domain_hash']}`",
        "",
    ]
    nonce_free = manifest["first_nonce"] is None
    if nonce_free:
        lines += [
            "Built without a nonce. The Safe web app assigns one when a transaction is proposed, and the message",
            "hash and Safe transaction hash depend on it. Once proposed, get them from the queue with",
            "`safe-batch show`, or from a folder with",
            "`safe-batch hash --safe-transaction <folder>/safe-transaction.json --nonce <assigned nonce>`.",
            "",
        ]
    for tx in manifest["transactions"]:
        kind = "delegate call to MultiSendCallOnly" if tx["operation"] == DELEGATECALL else "direct call to the token"
        title = f"## Safe transaction {tx['index']} of {len(manifest['transactions'])}"
        lines += [
            title if nonce_free else f"{title}: nonce {tx['nonce']}",
            "",
            f"- Folder: `{tx['folder']}` (import `transaction-builder.json` into the Transaction Builder)",
            f"- Recipients: {tx['recipients']} (list positions {tx['first_position']} to "
            f"{tx['first_position'] + tx['recipients'] - 1}); total {tx['amount']} = {tx['amount_display']} tokens",
            f"- To: `{tx['to']}` ({kind}); value 0; operation {tx['operation']}",
            "- safeTxGas 0, baseGas 0, gasPrice 0, gasToken and refundReceiver the zero address",
            f"- Call data: {tx['data_bytes']} bytes, keccak-256 `{tx['data_keccak256']}`",
            f"- Domain hash: `{manifest['domain_hash']}`",
        ]
        if not nonce_free:
            lines += [
                f"- Message hash: `{tx['message_hash']}`",
                f"- Safe transaction hash: `{tx['safe_tx_hash']}`",
            ]
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------------------------


def resolve_safe(args: argparse.Namespace) -> dict:
    """Safe, token, chain id, Safe version and nonce: from flags, else .env, else the Safe contract."""
    env = common.load_env(args.env)
    safe_text = args.safe or env.get("RESERVE_ADDRESS", "")
    token_text = args.token or env.get("TOKEN_ADDRESS", "")
    if not safe_text or not token_text:
        raise common.InputError("need --safe and --token (or RESERVE_ADDRESS and TOKEN_ADDRESS in .env)")
    safe = common.normalize_address(safe_text, "--safe")
    token = common.normalize_address(token_text, "--token")
    no_nonce = getattr(args, "no_nonce", False)
    if no_nonce and args.nonce is not None:
        raise common.InputError("pass --nonce or --no-nonce, not both")
    sources = {"safe_version": "argument", "nonce": "none" if no_nonce else "argument", "chain_id": "argument"}
    chain_id, version, nonce = args.chain_id, args.safe_version, args.nonce
    rpc_url = args.rpc_url or env.get("RPC_URL", "")
    if version is None or chain_id is None or (nonce is None and not no_nonce):
        if not rpc_url:
            raise common.InputError(
                "need --rpc-url (or RPC_URL in .env) to read the Safe's version, nonce and chain id, "
                "or pass --safe-version, --chain-id and --nonce (or --no-nonce) to build offline"
            )
        rpc = common.Rpc(rpc_url)
        rpc_chain = rpc.chain_id()
        if chain_id is not None and chain_id != rpc_chain:
            raise common.InputError(f"--chain-id {chain_id} but the RPC is on chain {rpc_chain}")
        if rpc.call("eth_getCode", [safe, "latest"]) in ("0x", "0x0"):
            raise common.InputError(f"no contract at {safe} on chain {rpc_chain}; is this the Safe address?")
        chain_version = decode_string(rpc_call(rpc, safe, "VERSION()"))
        chain_nonce = common.decode_word(rpc_call(rpc, safe, "nonce()"))
        if version is not None and version != chain_version:
            raise common.InputError(f"--safe-version {version} but the Safe reports {chain_version}")
        if nonce is not None and nonce < chain_nonce:
            raise common.InputError(f"--nonce {nonce} is already used; the Safe's next nonce is {chain_nonce}")
        if chain_id is None:
            chain_id, sources["chain_id"] = rpc_chain, "chain"
        if version is None:
            version, sources["safe_version"] = chain_version, "chain"
        if nonce is None and not no_nonce:
            nonce, sources["nonce"] = chain_nonce, "chain"
    if version not in MULTISEND_CALL_ONLY:
        raise common.InputError(
            f"Safe version {version} is not one this tool knows ({', '.join(sorted(MULTISEND_CALL_ONLY))})"
        )
    if (nonce is not None and nonce < 0) or chain_id <= 0:
        raise common.InputError("--nonce must be >= 0 and --chain-id > 0")
    return {"safe": safe, "token": token, "chain_id": chain_id, "safe_version": version, "nonce": nonce,
            "sources": sources}


def cmd_build(args: argparse.Namespace) -> None:
    global TOKEN_DECIMALS
    try:
        if not 0 <= args.decimals <= 36:
            raise common.InputError("--decimals must be between 0 and 36")
        TOKEN_DECIMALS = args.decimals
        resolved = resolve_safe(args)
        safe, token = resolved["safe"], resolved["token"]
        args.chain_id, args.safe_version, args.nonce = resolved["chain_id"], resolved["safe_version"], resolved["nonce"]
        multisend = multisend_for(args.safe_version, args.multisend)
        if not 1 <= args.max_transfers <= MAX_TRANSFERS:
            raise common.InputError(f"--max-transfers must be between 1 and {MAX_TRANSFERS}")
        if args.first_transfers is not None and not 1 <= args.first_transfers <= args.max_transfers:
            raise common.InputError("--first-transfers must be between 1 and --max-transfers")
        rows, info = common.read_rows(args.input, args.address_column, args.amount_column, args.amount_unit,
                                      review_portal_exports=True, decimals=args.decimals)
        uses_chain = args.rpc_url or "chain" in resolved["sources"].values()
        rpc_url = (args.rpc_url or common.load_env(args.env).get("RPC_URL", "")) if uses_chain else ""
        if rpc_url:
            on_chain = common.decode_word(rpc_call(common.Rpc(rpc_url), token, "decimals()"))
            if on_chain != args.decimals:
                raise common.InputError(f"the token has {on_chain} decimals; pass --decimals {on_chain}")
        raw_count = len(rows)
        rows = common.consolidate(rows, args.order, args.merge_duplicates)
        for row in rows:
            if row.address.lower() in (safe.lower(), token.lower()):
                raise common.InputError(f"{row.source}: the Safe or the token itself cannot be a recipient")
        total = sum(r.amount for r in rows)
        if args.expect_total is not None and total != common.parse_amount(args.expect_total, "one", "--expect-total", args.decimals):
            raise common.InputError(f"list total {fmt(total)} differs from --expect-total {args.expect_total}")
        if args.expect_count is not None and len(rows) != args.expect_count:
            raise common.InputError(f"list has {len(rows)} recipients, --expect-count says {args.expect_count}")
        if args.out_dir.exists():
            if not args.force:
                raise common.InputError(f"{args.out_dir} already exists; pass --force to replace it")
            shutil.rmtree(args.out_dir)
    except common.InputError as exc:
        common.die(str(exc))
        return

    now = _dt.datetime.now(_dt.timezone.utc)
    created_ms = int(now.timestamp() * 1000)
    sizes = split_sizes(len(rows), args.max_transfers, args.first_transfers)
    txs = build_transactions(args.chain_id, safe, token, multisend, rows, sizes, args.nonce)

    args.out_dir.mkdir(parents=True)
    recipients_sha = write_recipients(args.out_dir / "recipients.csv", rows)
    dom = common.hex0x(domain_hash(args.chain_id, safe))
    entries = []
    position = 1
    for i, (chunk, tx) in enumerate(txs, start=1):
        folder = tx_dir(args.out_dir, i, tx.nonce)
        folder.mkdir()
        record = tx_record(args.chain_id, safe, tx)
        amount = sum(r.amount for r in chunk)
        name = f"{args.label or 'Direct payment'} - Safe tx {i} of {len(txs)}"
        description = f"{len(chunk)} ERC-20 transfers from {safe} on token {token}; total {amount}; "
        if tx.nonce is None:
            description += f"call data keccak-256 {record['dataKeccak256']}"
        else:
            name += f" - nonce {tx.nonce}"
            description += f"expected safeTxHash {record['safeTxHash']}"
        builder = tx_builder_file(args.chain_id, safe, token, chunk, name, description, created_ms)
        (folder / "transaction-builder.json").write_text(json.dumps(builder, indent=1) + "\n", encoding="utf-8")
        (folder / "safe-transaction.json").write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
        chunk_sha = write_recipients(folder / "recipients.csv", chunk)
        entries.append({
            "index": i,
            "nonce": tx.nonce,
            "folder": folder.name,
            "first_position": position,
            "recipients": len(chunk),
            "amount": str(amount),
            "amount_display": fmt(amount),
            "recipients_sha256": chunk_sha,
            "to": tx.to,
            "operation": tx.operation,
            "data_bytes": len(tx.data),
            "data_keccak256": record["dataKeccak256"],
            "message_hash": record["messageHash"],
            "safe_tx_hash": record["safeTxHash"],
            "tx_builder_checksum": builder["meta"]["checksum"],
        })
        position += len(chunk)

    manifest = {
        "format": FORMAT,
        "created_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "label": args.label,
        "keccak_backend": common.KECCAK_BACKEND,
        "chain_id": args.chain_id,
        "safe": safe,
        "safe_version": args.safe_version,
        "token": token,
        "token_decimals": args.decimals,
        "multisend_call_only": multisend,
        "multisend_is_official": multisend in MULTISEND_CALL_ONLY[args.safe_version],
        "sources": info["sources"],
        "address_column": info["address_column"],
        "amount_column": info["amount_column"],
        "amount_unit": info["amount_unit"],
        "order": args.order,
        "max_transfers": args.max_transfers,
        "first_transfers": args.first_transfers,
        "first_nonce": args.nonce,
        "parameter_sources": resolved["sources"],
        "recipient_count": len(rows),
        "total_amount": str(total),
        "total_amount_display": fmt(total),
        "recipients_sha256": recipients_sha,
        "domain_hash": dom,
        "transactions": entries,
    }
    (args.out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    (args.out_dir / "SIGNING-SHEET.md").write_text(signing_sheet(manifest) + "\n", encoding="utf-8")

    print(f"input            : {len(info['sources'])} file(s), {raw_count} rows, {len(rows)} recipients")
    print(f"columns          : address={info['address_column']!r} amount={info['amount_column']!r} unit={info['amount_unit']}")
    print(f"total            : {total} ({fmt(total)} tokens, {args.decimals} decimals)")
    src = resolved["sources"]
    print(f"safe / version   : {safe} / {args.safe_version} ({src['safe_version']}) on chain {args.chain_id} ({src['chain_id']})")
    if args.nonce is None:
        print("first nonce      : none (the Safe web app assigns it; Safe transaction hashes are not computed)")
    else:
        print(f"first nonce      : {args.nonce} ({src['nonce']})")
    if src["nonce"] == "chain":
        print("note: the nonce is the Safe's next executed nonce. If other transactions are already queued in the "
              "Safe web app, rebuild with --nonce set to the next free nonce there.", file=sys.stderr)
    print(f"token            : {token}")
    print(f"multisend        : {multisend}{'' if manifest['multisend_is_official'] else '  (NOT an official address for this version)'}")
    print(f"domain hash      : {dom}")
    print(f"recipients.csv   : sha256 {recipients_sha}")
    print(f"Safe transactions: {len(entries)}")
    for e in entries:
        if e["nonce"] is None:
            print(f"  #{e['index']:<3} {e['recipients']:>4} transfers  {e['amount_display']:>32}  "
                  f"call data keccak-256 {e['data_keccak256']}")
        else:
            print(f"  #{e['index']:<3} nonce {e['nonce']:<6} {e['recipients']:>4} transfers  {e['amount_display']:>32}  "
                  f"safeTxHash {e['safe_tx_hash']}")
    print(f"written to       : {args.out_dir} (see SIGNING-SHEET.md)")


# ---------------------------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------------------------


class Checks:
    def __init__(self):
        self.failures: list[str] = []
        self.warnings: list[str] = []

    def ok(self, condition: bool, message: str) -> None:
        if not condition:
            self.failures.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)


def verify_offline(out_dir: Path, checks: Checks) -> tuple[dict, list[common.Row]]:
    global TOKEN_DECIMALS
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format") != FORMAT:
        raise common.InputError(f"{out_dir}/manifest.json: unexpected format {manifest.get('format')!r}")
    TOKEN_DECIMALS = manifest.get("token_decimals", 18)
    chain_id, safe, token = manifest["chain_id"], manifest["safe"], manifest["token"]
    multisend = manifest["multisend_call_only"]
    rows = read_recipients(out_dir / "recipients.csv")
    checks.ok(common.sha256_file(out_dir / "recipients.csv") == manifest["recipients_sha256"], "recipients.csv SHA-256 differs from manifest")
    checks.ok(len({r.address.lower() for r in rows}) == len(rows), "recipients.csv has a duplicate address")
    checks.ok(len(rows) == manifest["recipient_count"], "recipient count differs from manifest")
    checks.ok(str(sum(r.amount for r in rows)) == manifest["total_amount"], "total differs from manifest")
    checks.ok(common.hex0x(domain_hash(chain_id, safe)) == manifest["domain_hash"], "domain hash differs from manifest")
    if multisend not in MULTISEND_CALL_ONLY.get(manifest["safe_version"], []):
        checks.warn(f"MultiSendCallOnly {multisend} is not an official address for Safe {manifest['safe_version']}")

    sizes = [t["recipients"] for t in manifest["transactions"]]
    checks.ok(sizes == split_sizes(len(rows), manifest["max_transfers"], manifest["first_transfers"]),
              "transaction sizes differ from the recorded split rule")
    checks.ok(sum(sizes) == len(rows), "transactions do not cover the list exactly")
    txs = build_transactions(chain_id, safe, token, multisend, rows, sizes, manifest["first_nonce"])
    for entry, (chunk, tx) in zip(manifest["transactions"], txs):
        label = f"transaction {entry['index']}" + ("" if entry["nonce"] is None else f" (nonce {entry['nonce']})")
        folder = out_dir / entry["folder"]
        record = tx_record(chain_id, safe, tx)
        checks.ok(entry["nonce"] == tx.nonce and entry["to"] == tx.to and entry["operation"] == tx.operation,
                  f"{label}: nonce/to/operation differ")
        checks.ok(entry["amount"] == str(sum(r.amount for r in chunk)), f"{label}: amount differs")
        checks.ok(entry["data_keccak256"] == record["dataKeccak256"], f"{label}: call data hash differs")
        checks.ok(entry["message_hash"] == record["messageHash"], f"{label}: message hash differs")
        checks.ok(entry["safe_tx_hash"] == record["safeTxHash"], f"{label}: Safe transaction hash differs")
        stored = json.loads((folder / "safe-transaction.json").read_text(encoding="utf-8"))
        checks.ok(stored == record, f"{label}: safe-transaction.json differs from the recomputed transaction")
        checks.ok(pairs(read_recipients(folder / "recipients.csv")) == pairs(chunk),
                  f"{label}: recipients.csv differs from its slice of the list")
        checks.ok(common.sha256_file(folder / "recipients.csv") == entry["recipients_sha256"], f"{label}: recipients.csv SHA-256 differs")
        builder = json.loads((folder / "transaction-builder.json").read_text(encoding="utf-8"))
        checks.ok(builder.get("chainId") == str(chain_id), f"{label}: Transaction Builder file is for another chain")
        checks.ok(builder.get("meta", {}).get("createdFromSafeAddress") == safe, f"{label}: Transaction Builder file names another Safe")
        checks.ok(builder.get("transactions") == tx_builder_transactions(token, chunk),
                  f"{label}: Transaction Builder calls differ from the list")
        checks.ok(builder.get("meta", {}).get("checksum") == tx_builder_checksum(builder),
                  f"{label}: Transaction Builder checksum does not match its content")
    return manifest, rows


def rpc_call(rpc: common.Rpc, to: str, signature: str, *args) -> str:
    return rpc.eth_call(to, common.encode_call(signature, *args))


def decode_string(result: str) -> str:
    raw = common.unhex(result)
    offset = int.from_bytes(raw[:32], "big")
    length = int.from_bytes(raw[offset:offset + 32], "big")
    return raw[offset + 32:offset + 32 + length].decode("utf-8", "replace")


def decode_address_array(result: str) -> list[str]:
    raw = common.unhex(result)
    offset = int.from_bytes(raw[:32], "big")
    count = int.from_bytes(raw[offset:offset + 32], "big")
    return [common.to_checksum("0x" + raw[offset + 32 + 32 * i + 12:offset + 64 + 32 * i].hex()) for i in range(count)]


def verify_chain(manifest: dict, rows: list[common.Row], rpc: common.Rpc, checks: Checks, balances: bool) -> None:
    chain_id = rpc.chain_id()
    checks.ok(chain_id == manifest["chain_id"], f"RPC chain id {chain_id} differs from manifest {manifest['chain_id']}")
    safe, token, multisend = manifest["safe"], manifest["token"], manifest["multisend_call_only"]
    print(f"block            : {rpc.block_number()}")

    if rpc.call("eth_getCode", [safe, "latest"]) in ("0x", "0x0"):
        checks.ok(False, f"no contract at the Safe address {safe}")
        return
    version = decode_string(rpc_call(rpc, safe, "VERSION()"))
    nonce = common.decode_word(rpc_call(rpc, safe, "nonce()"))
    threshold = common.decode_word(rpc_call(rpc, safe, "getThreshold()"))
    owners = decode_address_array(rpc_call(rpc, safe, "getOwners()"))
    print(f"safe             : version {version}, nonce {nonce}, threshold {threshold} of {len(owners)} owners")
    for owner in owners:
        print(f"  owner          : {owner}")
    checks.ok(version == manifest["safe_version"], f"Safe reports version {version}, manifest says {manifest['safe_version']}")
    first = manifest["first_nonce"]
    if first is not None:
        last = first + len(manifest["transactions"]) - 1
        if nonce > last:
            checks.warn(f"Safe nonce {nonce} is past every transaction here (nonces {first}-{last}): all were executed or replaced")
        elif nonce > first:
            checks.warn(f"Safe nonce {nonce}: nonces {first}-{nonce - 1} were already used (executed or replaced)")
        elif nonce < first:
            checks.warn(f"Safe nonce is {nonce}; nonces {nonce}-{first - 1} must be executed before this batch can run")

    code = rpc.call("eth_getCode", [multisend, "latest"])
    code_hash = common.hex0x(common.keccak256(common.unhex(code)))
    expected = MULTISEND_CALL_ONLY_CODE_HASH.get(manifest["safe_version"])
    checks.ok(code_hash == expected, f"code at MultiSendCallOnly {multisend} has hash {code_hash}, official is {expected}")

    decimals = common.decode_word(rpc_call(rpc, token, "decimals()"))
    symbol = decode_string(rpc_call(rpc, token, "symbol()"))
    balance = common.decode_word(rpc_call(rpc, token, "balanceOf(address)", safe))
    if first is None:
        pending = sum(int(t["amount"]) for t in manifest["transactions"])
        pending_note = "all transactions here; built without a nonce, so none is known to have run"
    else:
        pending = sum(int(t["amount"]) for t in manifest["transactions"] if t["nonce"] >= nonce)
        pending_note = f"transactions with nonce >= {nonce}"
    print(f"token            : {symbol}, {decimals} decimals; Safe balance {fmt(balance)}")
    print(f"still to send    : {fmt(pending)} ({pending_note})")
    checks.ok(decimals == TOKEN_DECIMALS, f"token has {decimals} decimals; the manifest says {TOKEN_DECIMALS}")
    checks.ok(balance >= pending, "the Safe holds less than the transactions still to send")

    with_code, delegated = [], []
    for start in range(0, len(rows), 100):
        part = rows[start:start + 100]
        codes = rpc.batch([("eth_getCode", [r.address, "latest"]) for r in part])
        for row, code in zip(part, codes):
            if code not in ("0x", "0x0"):
                (delegated if code.lower().startswith("0xef0100") else with_code).append(row.address)
    print(f"recipients       : {len(rows)} checked for code: {len(with_code)} contract(s), "
          f"{len(delegated)} EIP-7702 delegated account(s)")
    for address in with_code:
        checks.warn(f"recipient {address} is a contract on this chain; confirm its owners can use the tokens")

    if balances:
        holding = 0
        for start in range(0, len(rows), 100):
            part = rows[start:start + 100]
            results = rpc.batch([("eth_call", [{"to": token, "data": common.encode_call("balanceOf(address)", r.address)}, "latest"])
                                 for r in part])
            holding += sum(1 for row, res in zip(part, results) if common.decode_word(res) >= row.amount)
        print(f"balances         : {holding} of {len(rows)} recipients hold at least their amount")


def cmd_verify(args: argparse.Namespace) -> None:
    checks = Checks()
    try:
        manifest, rows = verify_offline(args.out_dir, checks)
        print(f"run              : {args.out_dir} ({manifest['label'] or 'no label'})")
        print(f"recipients       : {len(rows)}, total {fmt(sum(r.amount for r in rows))}")
        if manifest["first_nonce"] is None:
            print(f"Safe transactions: {len(manifest['transactions'])}, built without a nonce")
        else:
            print(f"Safe transactions: {len(manifest['transactions'])}, nonces {manifest['first_nonce']}-"
                  f"{manifest['first_nonce'] + len(manifest['transactions']) - 1}")
        env = common.load_env(args.env)
        rpc_url = args.rpc_url
        if not rpc_url and not args.offline and env.get("RPC_URL") and env.get("CHAIN_ID") == str(manifest["chain_id"]):
            rpc_url = env["RPC_URL"]
        if rpc_url:
            verify_chain(manifest, rows, common.Rpc(rpc_url), checks, args.balances)
        else:
            print("chain checks     : skipped (pass --rpc-url, or set RPC_URL and a matching CHAIN_ID in .env)")
    except common.InputError as exc:
        common.die(str(exc))
        return
    for message in checks.warnings:
        print(f"warning: {message}")
    for message in checks.failures:
        print(f"FAIL: {message}")
    if checks.failures:
        common.die(f"{len(checks.failures)} check(s) failed")
    for entry in manifest["transactions"]:
        if entry["nonce"] is None:
            print(f"  #{entry['index']:<3} {entry['folder']:<10} call data keccak-256 {entry['data_keccak256']}")
        else:
            print(f"  #{entry['index']:<3} nonce {entry['nonce']:<6} safeTxHash {entry['safe_tx_hash']}")
    print("OK: every file and hash matches the recipient list")


# ---------------------------------------------------------------------------------------------
# hash
# ---------------------------------------------------------------------------------------------


def cmd_hash(args: argparse.Namespace) -> None:
    global TOKEN_DECIMALS
    TOKEN_DECIMALS = args.decimals
    try:
        if args.safe_transaction:
            record = json.loads(Path(args.safe_transaction).read_text(encoding="utf-8"))
            safe = common.normalize_address(record["safe"], "safe")
            chain_id = int(record["chainId"])
            nonce = args.nonce if args.nonce is not None else record["nonce"]
            if nonce is None:
                raise common.InputError(f"{args.safe_transaction} was built without a nonce; pass --nonce with the one "
                                        "the Safe web app assigned")
            tx = SafeTx(common.normalize_address(record["to"], "to"), int(record["value"]), common.unhex(record["data"]),
                        int(record["operation"]), int(nonce), int(record["safeTxGas"]), int(record["baseGas"]),
                        int(record["gasPrice"]), record["gasToken"], record["refundReceiver"])
        else:
            if not (args.safe and args.chain_id and args.nonce is not None and args.to):
                raise common.InputError("need --safe, --chain-id, --nonce and --to (or --safe-transaction FILE)")
            safe = common.normalize_address(args.safe, "--safe")
            chain_id = args.chain_id
            if args.data_file:
                text = Path(args.data_file).read_text(encoding="utf-8").strip()
            else:
                text = args.data or "0x"
            data = common.unhex("".join(text.split()))
            to = common.normalize_address(args.to, "--to")
            gas_token = ZERO_ADDRESS if int(args.gas_token, 16) == 0 else common.normalize_address(args.gas_token, "--gas-token")
            refund = ZERO_ADDRESS if int(args.refund_receiver, 16) == 0 else common.normalize_address(args.refund_receiver, "--refund-receiver")
            tx = SafeTx(to, args.value, data, args.operation, args.nonce, args.safe_tx_gas, args.base_gas,
                        args.gas_price, gas_token, refund)
        lines, transfers = describe_calls(tx.to, tx.data, tx.operation)
    except (common.InputError, ValueError, KeyError) as exc:
        common.die(str(exc))
        return
    record = tx_record(chain_id, safe, tx)
    print(f"safe             : {safe} on chain {chain_id}, nonce {tx.nonce}")
    print(f"to / operation   : {tx.to} / {tx.operation} ({'delegate call' if tx.operation == DELEGATECALL else 'call'})")
    print(f"call data        : {len(tx.data)} bytes, keccak-256 {record['dataKeccak256']}")
    for line in lines:
        print(f"decoded          : {line}")
    print(f"domain hash      : {record['domainHash']}")
    print(f"message hash     : {record['messageHash']}")
    print(f"safeTxHash       : {record['safeTxHash']}")
    if args.list_out and transfers:
        with Path(args.list_out).open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(["token", "address", "amount_atto"])
            for token, recipient, amount in transfers:
                writer.writerow([token, recipient, str(amount)])
        print(f"decoded list     : {args.list_out}")


# ---------------------------------------------------------------------------------------------
# show: every transfer of the transactions waiting in the Safe's queue
# ---------------------------------------------------------------------------------------------

# Proposed Safe transactions are not on-chain until executed; the Safe web app keeps them in Safe's
# Transaction Service. `show` reads them there but trusts none of its interpretation: it decodes the
# raw call data itself and recomputes the Safe transaction hash, which is what the owners sign.
SAFE_TX_SERVICE = {
    1: "https://api.safe.global/tx-service/eth",
    11155111: "https://api.safe.global/tx-service/sep",
}
OFFICIAL_MULTISEND_CALL_ONLY = {a.lower() for addresses in MULTISEND_CALL_ONLY.values() for a in addresses}
# The reviewers' format (harmony-airdrop-tracking/snapshot-20260911.csv). migration_balance is
# the wallet part of the entitlement, what an airdrop pays the wallet, truncated to whole ONE;
# total_balance, in the other snapshot files, also counts vault principal and is never compared with
# a payment.
PAYMENT_COLUMNS = ["one1_address", "eth_address", "migration_balance", "last_signed", "last_inbound"]
SNAPSHOT_COLUMNS = {
    "one1_address": ("one1_address",),
    "eth_address": ("eth_address", "address"),
    "last_signed": ("last_signed", "last_signed_tx_date"),
    "last_inbound": ("last_inbound", "last_inbound_tx_date"),
}


def service_json(url: str, api_key: str | None):
    headers = {"Accept": "application/json", "User-Agent": "harmony-airdrop-tools/1"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60,
                                    context=common.https_context()) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        hint = " (the service may want an API key: --api-key or SAFE_API_KEY)" if exc.code in (401, 403, 429) else ""
        raise common.InputError(f"Safe Transaction Service answered HTTP {exc.code} for {url}{hint}") from None
    except (urllib.error.URLError, TimeoutError) as exc:
        raise common.InputError(f"cannot reach the Safe Transaction Service at {url}: {exc}") from None


def service_pages(url: str, api_key: str | None) -> list[dict]:
    results = []
    while url:
        page = service_json(url, api_key)
        results += page.get("results", [])
        url = page.get("next")
    return results


def parse_nonces(values: list[str] | None) -> list[int]:
    nonces: set[int] = set()
    for value in values or []:
        for part in value.split(","):
            part = part.strip()
            if not part:
                continue
            low, _, high = part.partition("-")
            try:
                first, last = int(low), int(high or low)
            except ValueError:
                raise common.InputError(f"--nonce: not a nonce or a range like 22-29: {part!r}") from None
            if first < 0 or last < first:
                raise common.InputError(f"--nonce: bad range {part!r}")
            nonces.update(range(first, last + 1))
    return sorted(nonces)


def one_per_nonce(records: list[dict]) -> tuple[list[dict], list[str]]:
    """The executed transaction of each nonce, else its only proposal; competing proposals are an error."""
    by_nonce: dict[int, list[dict]] = defaultdict(list)
    for record in records:
        by_nonce[int(record["nonce"])].append(record)
    picked, notes = [], []
    for nonce in sorted(by_nonce):
        group = by_nonce[nonce]
        executed = [r for r in group if r.get("isExecuted")]
        if executed:
            picked.append(executed[0])
            if len(group) > 1:
                notes.append(f"nonce {nonce}: ignoring {len(group) - 1} proposal(s) that were never executed")
        elif len(group) > 1:
            raise common.InputError(
                f"nonce {nonce} has {len(group)} competing proposals: {', '.join(r['safeTxHash'] for r in group)}; "
                "pick one with --safe-tx-hash"
            )
        else:
            picked.append(group[0])
    return picked, notes


def fetch_transactions(args: argparse.Namespace, safe: str, nonces: list[int], api_key: str | None):
    """(transactions, Safe info or None, where they came from, notes)."""
    if args.tx_json:
        payload = json.loads(args.tx_json.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and "results" in payload:
            payload = payload["results"]
        records = payload if isinstance(payload, list) else [payload]
        if nonces:
            records = [r for r in records if int(r["nonce"]) in nonces]
        return records, None, str(args.tx_json), []
    base = (args.service_url or SAFE_TX_SERVICE.get(args.chain_id, "")).rstrip("/")
    if not base:
        raise common.InputError(f"no known Safe Transaction Service for chain {args.chain_id}; pass --service-url")
    info = service_json(f"{base}/api/v1/safes/{safe}/", api_key)
    if args.safe_tx_hash:
        records = [service_json(f"{base}/api/v1/multisig-transactions/{h.strip()}/", api_key) for h in args.safe_tx_hash]
        return records, info, base, []
    if nonces:
        url = (f"{base}/api/v1/safes/{safe}/multisig-transactions/?nonce__gte={nonces[0]}&nonce__lte={nonces[-1]}"
               "&ordering=nonce&limit=100")
        records = [r for r in service_pages(url, api_key) if int(r["nonce"]) in nonces]
    else:
        url = (f"{base}/api/v1/safes/{safe}/multisig-transactions/?executed=false&nonce__gte={int(info['nonce'])}"
               "&ordering=nonce&limit=100")
        records = service_pages(url, api_key)
        if not records:
            raise common.InputError(f"nothing is waiting in the queue of {safe} (next nonce {info['nonce']})")
    records, notes = one_per_nonce(records)
    if nonces:
        missing = sorted(set(nonces) - {int(r["nonce"]) for r in records})
        if missing:
            notes.append(f"no transaction proposed at nonce(s) {', '.join(map(str, missing))}")
    return records, info, base, notes


def service_safe_tx(record: dict) -> SafeTx:
    def plain_address(value: str | None) -> str:
        text = value or ZERO_ADDRESS
        return ZERO_ADDRESS if int(text, 16) == 0 else common.normalize_address(text, "gas token / refund receiver")

    return SafeTx(
        common.normalize_address(record["to"], "to"), int(record["value"]), common.unhex(record.get("data") or "0x"),
        int(record["operation"]), int(record["nonce"]), int(record["safeTxGas"]), int(record["baseGas"]),
        int(record["gasPrice"]), plain_address(record.get("gasToken")), plain_address(record.get("refundReceiver")),
    )


def token_transfers(tx: SafeTx, token: str) -> tuple[list[tuple[str, int]], list[str]]:
    """(recipient, amount) of every transfer, plus every reason the transaction is not just that."""
    problems = []
    if tx.value:
        problems.append(f"sends {tx.value} wei of ETH")
    if tx.gas_price or int(tx.gas_token, 16) or int(tx.refund_receiver, 16):
        problems.append("pays a gas refund (gasPrice, gasToken or refundReceiver is set)")
    if tx.operation == CALL:
        single = decode_transfer(tx.data)
        if tx.to.lower() != token.lower() or not single:
            problems.append(f"is a call to {tx.to}, not a transfer of the token")
            return [], problems
        return [single], problems
    if tx.to.lower() not in OFFICIAL_MULTISEND_CALL_ONLY:
        problems.append(f"is a delegate call to {tx.to}, which is not an official MultiSendCallOnly contract")
    try:
        calls = decode_multisend(tx.data)
    except common.InputError as exc:
        problems.append(str(exc))
        return [], problems
    if calls is None:
        problems.append("is a delegate call whose data is not multiSend(bytes)")
        return [], problems
    transfers = []
    for i, (operation, target, value, body) in enumerate(calls, start=1):
        decoded = decode_transfer(body)
        if operation != CALL or value or target.lower() != token.lower() or not decoded:
            problems.append(f"call {i} is not a plain transfer of the token "
                            f"(operation {operation}, to {target}, value {value}, {len(body)} bytes of data)")
            continue
        transfers.append(decoded)
    return transfers, problems


def whole_one(text: str, where: str) -> int:
    """Whole ONE of a decimal amount, truncated."""
    try:
        value = Decimal(text.strip() or "0")
    except InvalidOperation:
        raise common.InputError(f"{where}: not a number: {text!r}") from None
    if not value.is_finite() or value < 0:
        raise common.InputError(f"{where}: not a non-negative amount: {text!r}")
    return int(value)


def read_snapshot(path: Path, wanted: set[str]) -> tuple[dict[str, dict], bool]:
    """Snapshot columns of the wanted (lower-case) addresses, and whether it has migration_balance."""
    if not path.is_file():
        raise common.InputError(f"snapshot not found: {path}")
    found = {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        header = [h.strip().lower() for h in next(reader, [])]
        payment_amounts = "migration_balance" in header
        index = {"migration_balance": header.index("migration_balance")} if payment_amounts else {}
        for name, candidates in SNAPSHOT_COLUMNS.items():
            hit = next((header.index(c) for c in candidates if c in header), None)
            if hit is None:
                raise common.InputError(f"{path}: no {' or '.join(candidates)} column; columns are {header}")
            index[name] = hit
        column = index["eth_address"]
        for record in reader:
            if len(record) > column and record[column].strip().lower() in wanted:
                found[record[column].strip().lower()] = {name: record[i].strip() for name, i in index.items()}
    return found, payment_amounts


FULL_SNAPSHOT_COLUMNS = ("eth_address", "exchange", "migration_stage", "self_stake_atto", "delegated_atto")


def read_full_snapshot(path: Path, wanted: set[str]) -> dict[str, dict]:
    """harmony-airdrop-tracking's snapshot-20260911-full.csv: exchange, migration stage and stake of the wanted
    (lower-case) addresses."""
    if not path.is_file():
        raise common.InputError(f"full snapshot not found: {path}")
    found = {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        header = [h.strip().lower() for h in next(reader, [])]
        missing = [c for c in FULL_SNAPSHOT_COLUMNS if c not in header]
        if missing:
            hint = " (a Git LFS pointer? run `git lfs pull` in harmony-airdrop-tracking)" if len(header) < 3 else ""
            raise common.InputError(f"{path}: no {', '.join(missing)} column{hint}")
        index = {c: header.index(c) for c in FULL_SNAPSHOT_COLUMNS}
        column = index["eth_address"]
        for record in reader:
            if len(record) > column and record[column].strip().lower() in wanted:
                found[record[column].strip().lower()] = {c: record[i].strip() for c, i in index.items()}
    return found


def all_safe_records(args: argparse.Namespace, safe: str, api_key: str | None) -> list[dict]:
    """Every transaction of the Safe, executed or not: from --tx-json when given, else the Transaction Service."""
    if args.tx_json:
        payload = json.loads(args.tx_json.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and "results" in payload:
            payload = payload["results"]
        return payload if isinstance(payload, list) else [payload]
    base = (args.service_url or SAFE_TX_SERVICE.get(args.chain_id, "")).rstrip("/")
    return service_pages(f"{base}/api/v1/safes/{safe}/multisig-transactions/?ordering=nonce&limit=100", api_key)


def write_table(path: Path | None, fmt: str, fields: list[str], rows: list[dict], meta: dict | None = None) -> None:
    table = [{k: row.get(k, "") for k in fields} for row in rows]
    if fmt == "json":
        text = json.dumps({**meta, "transfers": table} if meta else table, indent=1) + "\n"
    else:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(table)
        text = buffer.getvalue()
    if path:
        path.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


def cmd_show(args: argparse.Namespace) -> None:
    note = lambda *parts: print(*parts, file=sys.stderr)  # noqa: E731 - the listing itself goes to stdout
    try:
        env = common.load_env(args.env)
        safe_text = args.safe or env.get("RESERVE_ADDRESS", "")
        token_text = args.token or env.get("TOKEN_ADDRESS", "")
        if not safe_text or not token_text:
            raise common.InputError("need --safe and --token (or RESERVE_ADDRESS and TOKEN_ADDRESS in .env)")
        safe = common.normalize_address(safe_text, "--safe")
        token = common.normalize_address(token_text, "--token")
        nonces = parse_nonces(args.nonce)
        if nonces and args.safe_tx_hash:
            raise common.InputError("pass --nonce or --safe-tx-hash, not both")
        expected = None
        if args.compare:
            rows, _ = common.read_rows(args.compare, None, None, args.amount_unit)
            expected = {r.address.lower(): r.amount for r in common.consolidate(rows, "input", False)}
        api_key = args.api_key or env.get("SAFE_API_KEY")
        records, info, source, notes = fetch_transactions(args, safe, nonces, api_key)
        if not records:
            raise common.InputError("no matching transaction")
        history = all_safe_records(args, safe, api_key)
    except (common.InputError, KeyError, ValueError) as exc:
        common.die(str(exc))
        return

    failures, warnings = [], list(notes)
    domain = common.hex0x(domain_hash(args.chain_id, safe))
    listing, transactions, paid_in = [], [], {}
    for record in sorted(records, key=lambda r: int(r["nonce"])):
        nonce = int(record["nonce"])
        label = f"nonce {nonce}"
        if str(record.get("safe", "")).lower() != safe.lower():
            failures.append(f"{label}: belongs to Safe {record.get('safe')}, not {safe}")
            continue
        try:
            tx = service_safe_tx(record)
        except (KeyError, ValueError, common.InputError) as exc:
            failures.append(f"{label}: cannot read the transaction: {exc}")
            continue
        computed = tx_record(args.chain_id, safe, tx)
        if computed["safeTxHash"].lower() != str(record.get("safeTxHash", "")).lower():
            failures.append(f"{label}: listed as {record.get('safeTxHash')}, but its content hashes to "
                            f"{computed['safeTxHash']}; do not sign")
        transfers, problems = token_transfers(tx, token)
        failures += [f"{label}: {p}" for p in problems]
        if tx.safe_tx_gas or tx.base_gas:
            warnings.append(f"{label}: safeTxGas {tx.safe_tx_gas}, baseGas {tx.base_gas} (the Safe web app normally uses 0)")
        for position, (recipient, amount) in enumerate(transfers, start=1):
            key = recipient.lower()
            if key in paid_in:
                failures.append(f"{label}: {key} is also paid at nonce {paid_in[key]}")
            paid_in.setdefault(key, nonce)
            if amount == 0:
                warnings.append(f"{label}: transfer {position} to {key} is for 0 tokens")
            listing.append({"nonce": nonce, "position": position, "one1_address": common.to_one1(recipient),
                            "eth_address": key, "migration_balance": str(amount // common.ATTO_PER_ONE),
                            "last_signed": "", "last_inbound": "", "amount": common.format_one(amount).replace(",", ""),
                            "amount_atto": str(amount), "_amount": amount})
        confirmations = [c.get("owner") for c in record.get("confirmations") or []]
        transactions.append({
            "nonce": nonce,
            "safe_tx_hash": computed["safeTxHash"],
            "message_hash": computed["messageHash"],
            "to": tx.to,
            "operation": tx.operation,
            "executed": bool(record.get("isExecuted")),
            "execution_tx_hash": record.get("transactionHash"),
            "confirmations": confirmations,
            "confirmations_required": record.get("confirmationsRequired"),
            "transfers": len(transfers),
            "total_atto": str(sum(a for _, a in transfers)),
        })

    snapshot_missing, payment_snapshot = 0, False
    if args.snapshot:
        try:
            found, payment_snapshot = read_snapshot(args.snapshot, set(paid_in))
            for row in listing:
                match = found.get(row["eth_address"])
                if match is None:
                    snapshot_missing += 1
                    continue
                if match["one1_address"] and match["one1_address"].lower() != row["one1_address"]:
                    failures.append(f"snapshot gives {match['one1_address']} for {row['eth_address']}, "
                                    f"expected {row['one1_address']}")
                row["last_signed"], row["last_inbound"] = match["last_signed"], match["last_inbound"]
                if payment_snapshot:
                    row["snapshot_migration_balance"] = match["migration_balance"]
                    row["_snapshot_whole"] = whole_one(match["migration_balance"],
                                                       f"{args.snapshot.name} {row['eth_address']}")
        except common.InputError as exc:
            common.die(str(exc))
            return
    for row in listing:
        reasons = []
        if payment_snapshot:
            if "_snapshot_whole" not in row:
                reasons.append("not in snapshot")
            elif row["_snapshot_whole"] != row["_amount"] // common.ATTO_PER_ONE:
                reasons.append("differs from snapshot")
        if expected is not None:
            want = expected.get(row["eth_address"])
            row["list_amount_atto"] = "" if want is None else str(want)
            if want is None:
                reasons.append("not in list")
            elif want != row["_amount"]:
                reasons.append("differs from list")
        row["check"] = "; ".join(reasons) or "ok"

    # Paid before: by an executed Safe transaction outside the ones listed here (a repeat within them is reported
    # above), or by another proposal still waiting in the queue.
    reviewed = {t["safe_tx_hash"].lower() for t in transactions}
    next_nonce = int(info["nonce"]) if info else None
    paid_before, queued_elsewhere = defaultdict(list), defaultdict(list)
    executed_read = transfers_read = 0
    for p in read_proposals(history, args.chain_id, safe, token):
        if p.safe_tx_hash in reviewed:
            continue
        if p.executed and p.successful:
            executed_read += 1
            transfers_read += len(p.transfers)
            for address, amount in p.transfers:
                paid_before[address].append((p.nonce, amount))
        elif not p.executed and (next_nonce is None or p.nonce >= next_nonce):
            for address, amount in p.transfers:
                queued_elsewhere[address].append((p.nonce, amount))
    repeats = queued_repeats = 0
    for row in listing:
        earlier = [(n, a) for n, a in paid_before.get(row["eth_address"], []) if n < row["nonce"]]
        row["paid_before"] = "; ".join(f"nonce {n}: {common.format_one(a)}" for n, a in earlier)
        repeats += bool(earlier)
        queued_repeats += bool(queued_elsewhere.get(row["eth_address"]))
        for n, a in earlier:
            failures.append(f"nonce {row['nonce']}: {row['eth_address']} was already paid {common.format_one(a)} "
                            f"tokens by executed nonce {n}")
        for n, a in queued_elsewhere.get(row["eth_address"], []):
            failures.append(f"nonce {row['nonce']}: {row['eth_address']} is also paid {common.format_one(a)} tokens by "
                            f"queued nonce {n}")

    stages, exchanges = defaultdict(int), 0
    if args.full_snapshot:
        try:
            full = read_full_snapshot(args.full_snapshot, set(paid_in))
        except common.InputError as exc:
            common.die(str(exc))
            return
        for row in listing:
            match = full.get(row["eth_address"])
            row["snapshot_stage"] = "not in snapshot" if match is None else (match["migration_stage"] or "none")
            row["snapshot_exchange"] = (match or {}).get("exchange", "")
            stages[row["snapshot_stage"]] += 1
            if row["snapshot_exchange"] or row["snapshot_stage"] == "exchange_manual":
                exchanges += 1
                failures.append(f"nonce {row['nonce']}: {row['eth_address']} is an exchange wallet in "
                                f"{args.full_snapshot.name} ({row['snapshot_exchange'] or 'exchange_manual'}); "
                                "exchanges are paid manually")

    details_fields = ["nonce", "position", *PAYMENT_COLUMNS, "amount", "amount_atto", "paid_before"]
    if args.full_snapshot:
        details_fields += ["snapshot_stage", "snapshot_exchange"]
    if payment_snapshot:
        details_fields.append("snapshot_migration_balance")
    if expected is not None:
        details_fields.append("list_amount_atto")
    checked = payment_snapshot or expected is not None
    if checked:
        details_fields.append("check")
    fmt = args.format or ("json" if args.out and args.out.suffix.lower() == ".json" else "csv")
    details = args.details
    if details is None and args.out:
        details = args.out.with_name(f"{args.out.stem}-details{args.out.suffix}")
    write_table(args.out, fmt, PAYMENT_COLUMNS, listing)
    if details:
        meta = {"safe": safe, "chain_id": args.chain_id, "token": token, "domain_hash": domain, "source": source,
                "transactions": transactions}
        write_table(details, fmt, details_fields, listing, meta if fmt == "json" else None)

    total = sum(r["_amount"] for r in listing)
    if info:
        note(f"safe             : {safe} on chain {args.chain_id}, version {info.get('version')}, "
             f"{info.get('threshold')} of {len(info.get('owners') or [])} owners, next nonce {info.get('nonce')}")
    else:
        note(f"safe             : {safe} on chain {args.chain_id}")
    note(f"read from        : {source}")
    note(f"token            : {token}")
    note(f"domain hash      : {domain}")
    for t in transactions:
        status = "executed" if t["executed"] else "queued"
        signed = f"signed by {len(t['confirmations'])} of {t['confirmations_required']}"
        note(f"nonce {t['nonce']:<10} : {t['transfers']} transfers, {common.format_one(int(t['total_atto']))} tokens, "
             f"{status}, {signed}")
        note(f"  safeTxHash     : {t['safe_tx_hash']}")
        note(f"  message hash   : {t['message_hash']}")
    note(f"transfers        : {len(listing)} to {len(paid_in)} addresses, total {common.format_one(total)} tokens")
    if args.snapshot:
        found_count = len(listing) - snapshot_missing
        if payment_snapshot:
            same = sum(1 for r in listing if r.get("_snapshot_whole") == r["_amount"] // common.ATTO_PER_ONE)
            note(f"--snapshot       : {same} of {len(listing)} amounts equal migration_balance in {args.snapshot.name} "
                 f"to the whole ONE; {found_count - same} differ, {snapshot_missing} not in it")
            if expected is None:
                note("                   the snapshot is truncated to whole ONE; add --compare with the batch's "
                     "payment list to check every amount exactly")
        else:
            note(f"--snapshot       : {found_count} of {len(listing)} addresses found in {args.snapshot.name}; it has no "
                 "migration_balance column, so amounts were not compared")
    if expected is not None:
        same = sum(1 for r in listing if expected.get(r["eth_address"]) == r["_amount"])
        unpaid = [a for a in expected if a not in paid_in]
        note(f"--compare        : {same} of {len(listing)} amounts equal {args.compare.name} exactly; "
             f"{len(unpaid)} of its {len(expected)} rows ({common.format_one(sum(expected[a] for a in unpaid))} tokens) "
             "are not paid by these transactions")
    note(f"paid before      : {repeats} of {len(listing)} transfers go to an address an earlier executed Safe transaction "
         f"paid (read {executed_read} executed transactions, {transfers_read} transfers); {queued_repeats} to an address "
         "another queued transaction pays")
    if args.full_snapshot:
        note(f"--full-snapshot  : the {len(listing)} recipients in {args.full_snapshot.name}: "
             + ", ".join(f"{count} {stage}" for stage, count in sorted(stages.items(), key=lambda kv: -kv[1]))
             + f"; {exchanges} exchange wallet(s)")
    bad = sum(1 for r in listing if r["check"] != "ok")
    if checked and bad:
        failures.append(f"{bad} transfer(s) do not match (see the check column of the details file)")
    if args.out:
        note(f"written to       : {args.out}")
        note("                   one row per transfer, in payment order: one1 and 0x address, migration_balance (the "
             "amount paid, truncated to whole ONE)" + (", last_signed and last_inbound from the snapshot"
                                                       if args.snapshot else ""))
    if details:
        extra = (", the snapshot's migration_balance" if payment_snapshot else "") + \
                (", the list's amount" if expected is not None else "") + \
                (" and a check column (ok, or why not)" if checked else "")
        note(f"details          : {details}")
        note(f"                   one row per transfer with its nonce and position, the exact amount in ONE and in the "
             "smallest unit, any earlier payment by an executed Safe transaction"
             + (", the snapshot's migration stage and exchange" if args.full_snapshot else "") + extra)
    elif checked and bad:
        note("details          : pass --out or --details to write the per-transfer checks")
    for message in warnings:
        note(f"warning: {message}")
    for message in failures:
        note(f"FAIL: {message}")
    if failures:
        common.die(f"{len(failures)} check(s) failed; do not sign until they are explained")
    note("OK: each Safe transaction hash above was recomputed from the call data listed; every call is a plain "
         "transfer of the token; no recipient was paid by an earlier executed Safe transaction or is paid by another "
         "queued one" + ("" if not args.full_snapshot else ", and none is an exchange wallet in the snapshot")
         + ". Before signing, compare the hashes with the Safe web app and your wallet screen.")


# ---------------------------------------------------------------------------------------------
# diff: what changed between two versions of a payment
# ---------------------------------------------------------------------------------------------


def is_tx_hash(text: str) -> bool:
    body = text.strip().removeprefix("0x")
    return text.strip().startswith("0x") and len(body) == 64 and all(c in "0123456789abcdefABCDEF" for c in body)


def decode_proposal(record: dict, safe: str, token: str, chain_id: int):
    """(label, {address: amount}, problems) of one Safe transaction, decoded from its raw data."""
    tx_hash = str(record.get("safeTxHash", ""))
    problems = []
    if str(record.get("safe", "")).lower() != safe.lower():
        problems.append(f"{tx_hash} belongs to Safe {record.get('safe')}, not {safe}")
    tx = service_safe_tx(record)
    computed = tx_record(chain_id, safe, tx)["safeTxHash"]
    if computed.lower() != tx_hash.lower():
        problems.append(f"{tx_hash}: its content hashes to {computed}; do not sign")
    transfers, issues = token_transfers(tx, token)
    problems += [f"{tx_hash}: {p}" for p in issues]
    paid: dict[str, int] = {}
    for recipient, amount in transfers:
        if recipient.lower() in paid:
            problems.append(f"{tx_hash}: {recipient} is paid twice")
        paid[recipient.lower()] = paid.get(recipient.lower(), 0) + amount
    status = "executed" if record.get("isExecuted") else (
        f"queued, {len(record.get('confirmations') or [])} of {record.get('confirmationsRequired')} signatures")
    submitted = str(record.get("submissionDate") or "")[:16].replace("T", " ")
    label = (f"Safe transaction at nonce {tx.nonce} ({status}, submitted {submitted} UTC)\n"
             f"      Safe transaction hash {computed}, recomputed from its data")
    return label, paid, problems


def safe_proposals(source: str, safe: str, token: str, args: argparse.Namespace, api_key: str | None) -> list:
    """Every proposal for a Safe transaction hash or a nonce, decoded."""
    base = (args.service_url or SAFE_TX_SERVICE.get(args.chain_id, "")).rstrip("/")
    if not base:
        raise common.InputError(f"no known Safe Transaction Service for chain {args.chain_id}; pass --service-url")
    if is_tx_hash(source):
        records = [service_json(f"{base}/api/v1/multisig-transactions/{source.strip()}/", api_key)]
    else:
        records = service_pages(f"{base}/api/v1/safes/{safe}/multisig-transactions/?nonce={int(source)}&limit=100", api_key)
        if not records:
            raise common.InputError(f"nothing was proposed at nonce {source}")
    return [decode_proposal(r, safe, token, args.chain_id) for r in records]


def one_line(label: str, paid: dict[str, int]) -> str:
    """A short description of an unrelated proposal."""
    head = label.splitlines()[0].replace("Safe transaction at ", "")
    if len(paid) == 1:
        (address, amount), = paid.items()
        what = f"1 transfer, {common.format_one(amount)} ONE to {common.to_checksum(address)}"
    else:
        what = f"{len(paid)} transfers, {common.format_one(sum(paid.values()))} ONE"
    return f"{what}; {head}"


def listed_transfers(path: Path, nonce: int | None, amount_unit: str | None):
    """(label, {address: amount}, problems) of a CSV list, such as an earlier `show` details file."""
    if not path.is_file():
        raise common.InputError(f"not found: {path}")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        header = [h.strip().lower() for h in next(csv.reader(handle), [])]
    address = next((c for c in ("eth_address", "address", "destination_address", "recipient") if c in header), None)
    if address is None:
        raise common.InputError(f"{path}: no eth_address or address column; columns are {header}")
    amount = "amount_atto" if "amount_atto" in header else None
    rows: list[tuple[str, int, str]] = []
    if nonce is not None:
        if "nonce" not in header:
            raise common.InputError(f"{path} has no nonce column, so --old-nonce cannot select rows")
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            for line, record in enumerate(reader, start=2):
                record = {k.strip().lower(): v for k, v in record.items()}
                if record["nonce"].strip() == str(nonce):
                    unit = "atto" if amount else (amount_unit or common.detect_amount_unit("amount", amount_unit))
                    value = record[amount] if amount else record["amount"]
                    rows.append((common.normalize_address(record[address], f"{path}:{line}"),
                                 common.parse_amount(value, unit, f"{path}:{line}"), f"{path}:{line}"))
        if not rows:
            raise common.InputError(f"{path} has no rows with nonce {nonce}")
    else:
        read, _ = common.read_rows(path, address, amount, "atto" if amount else amount_unit)
        rows = [(r.address, r.amount, r.source) for r in read]
    paid: dict[str, int] = {}
    problems = []
    for recipient, value, source in rows:
        if recipient.lower() in paid:
            problems.append(f"{source}: {recipient} appears twice")
        paid[recipient.lower()] = paid.get(recipient.lower(), 0) + value
    label = f"{path}" + (f", rows with nonce {nonce}" if nonce is not None else "")
    return label, paid, problems


def cmd_diff(args: argparse.Namespace) -> None:
    out = print
    try:
        env = common.load_env(args.env)
        safe = common.normalize_address(args.safe or env.get("RESERVE_ADDRESS", ""), "--safe")
        token = common.normalize_address(args.token or env.get("TOKEN_ADDRESS", ""), "--token")
        api_key = args.api_key or env.get("SAFE_API_KEY")
        expected = {common.normalize_address(a, "--expect-removed").lower() for a in args.expect_removed or []}
        sides = {}
        for name, source in (("old", args.old), ("new", args.new)):
            if is_tx_hash(source) or source.strip().isdigit():
                sides[name] = safe_proposals(source, safe, token, args, api_key)
            else:
                sides[name] = [listed_transfers(Path(source), args.old_nonce if name == "old" else None, args.amount_unit)]
        if len(sides["old"]) > 1:
            raise common.InputError(f"nonce {args.old} has {len(sides['old'])} proposals; give --old as a Safe transaction "
                                    "hash or as the CSV list you reviewed")
        old_label, old, old_problems = sides["old"][0]
        # Several proposals can share a nonce (only one of them can execute): compare with the one
        # that pays recipients of the old list.
        related = [p for p in sides["new"] if set(p[1]) & set(old)]
        others = [p for p in sides["new"] if not set(p[1]) & set(old)]
        if len(sides["new"]) > 1 and len(related) != 1:
            raise common.InputError(f"nonce {args.new} has {len(sides['new'])} proposals and {len(related)} of them pay "
                                    "recipients of the old list; give --new as a Safe transaction hash")
        new_label, new, new_problems = related[0] if len(sides["new"]) > 1 else sides["new"][0]
    except (common.InputError, KeyError, ValueError) as exc:
        common.die(str(exc))
        return
    same = sorted(a for a in new if a in old and old[a] == new[a])
    changed = sorted(a for a in new if a in old and old[a] != new[a])
    added = sorted(a for a in new if a not in old)
    removed = sorted(a for a in old if a not in new)
    show = lambda atto: common.format_one(atto)  # noqa: E731
    checksum = lambda a: common.to_checksum(a)  # noqa: E731

    out(f"old : {old_label}")
    out(f"      {len(old)} transfers, {show(sum(old.values()))} ONE")
    out(f"new : {new_label}")
    out(f"      {len(new)} transfers, {show(sum(new.values()))} ONE")
    if len(sides["new"]) > 1:
        out(f"      also proposed at this nonce, paying no one on the old list (only one proposal per nonce "
            f"can execute):")
        for label, paid, _ in others:
            out(f"        {one_line(label, paid)}")
    out("")
    out(f"in both, same amount        : {len(same)}")
    out(f"removed (in old, not in new): {len(removed)}")
    for a in removed:
        out(f"    {checksum(a)}  {show(old[a])} ONE")
    out(f"added (in new, not in old)  : {len(added)}")
    for a in added:
        out(f"    {checksum(a)}  {show(new[a])} ONE")
    out(f"amount changed              : {len(changed)}")
    for a in changed:
        out(f"    {checksum(a)}  old {show(old[a])}  new {show(new[a])} ONE")
    out(f"old total - new total       : {show(sum(old.values()) - sum(new.values()))} ONE")
    out("")

    failures = old_problems + new_problems
    if added:
        failures.append(f"{len(added)} recipient(s) in the new version are not in the old one")
    if changed:
        failures.append(f"{len(changed)} amount(s) differ between the versions")
    if args.expect_removed is not None and set(removed) != expected:
        missing = sorted(expected - set(removed))
        extra = sorted(set(removed) - expected)
        if missing:
            failures.append("expected to be removed but still present or never listed: "
                            + ", ".join(checksum(a) for a in missing))
        if extra:
            failures.append("removed but not expected: " + ", ".join(checksum(a) for a in extra))
    for message in failures:
        out(f"FAIL: {message}")
    if failures:
        common.die(f"{len(failures)} check(s) failed; do not sign until they are explained")
    if removed:
        out(f"OK: the new version pays exactly the old list minus the {len(removed)} recipient(s) listed as removed. "
            "Nothing was added and no amount changed.")
    else:
        out("OK: the new version pays exactly the old list. Nothing was removed, added or changed.")


# ---------------------------------------------------------------------------------------------
# crosscheck: a queued payment against its sheet, everything the Safe paid, and the exchanges
# ---------------------------------------------------------------------------------------------

SHEET_ADDRESS_COLUMNS = ("address", "eth_address")
# migration_balance is the wallet part in the claim portal's confirmed-wallets sheet.
SHEET_AMOUNT_COLUMNS = ("migration_balance", "amount", "amount_one", "wallet_allocation_one")
HEX_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
LISTED = 20  # addresses printed per failed check; the CSV files have all of them


@dataclass
class SheetRow:
    address: str  # lower case
    shown: str  # the amount as the sheet shows it
    amount: int  # atto
    tolerance: int  # atto: half a unit of the last decimal the sheet shows
    line: int


def sheet_amount(text: str, where: str) -> tuple[int, int]:
    """(atto, tolerance) of an amount as a spreadsheet shows it, rounded to the decimals it shows."""
    try:
        value = Decimal(text.strip().replace(",", ""))
    except InvalidOperation:
        raise common.InputError(f"{where}: not a number: {text!r}") from None
    if not value.is_finite() or value < 0:
        raise common.InputError(f"{where}: not a non-negative amount: {text!r}")
    _, digits, exponent = value.as_tuple()
    if exponent < -18:
        raise common.InputError(f"{where}: more than 18 decimals: {text!r}")
    return int("".join(map(str, digits))) * 10 ** (18 + exponent), 10 ** (18 + exponent) // 2


def column_index(header: list[str], wanted: str | None, candidates: tuple[str, ...], where: str) -> int:
    lowered = [h.strip().lower() for h in header]
    for name in [wanted.strip().lower()] if wanted else candidates:
        if name in lowered:
            return lowered.index(name)
    raise common.InputError(f"{where}: no {' or '.join([wanted] if wanted else candidates)} column; columns are {header}")


def read_sheet(path: Path, amount_column: str | None) -> tuple[list[SheetRow], str]:
    """The rows a payment must equal, and the name of the amount column."""
    if not path.is_file():
        raise common.InputError(f"sheet not found: {path}")
    rows = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if not header:
            raise common.InputError(f"{path}: empty file")
        address = column_index(header, None, SHEET_ADDRESS_COLUMNS, str(path))
        amount = column_index(header, amount_column, SHEET_AMOUNT_COLUMNS, str(path))
        for line, record in enumerate(reader, start=2):
            if not any(cell.strip() for cell in record):
                continue
            where = f"{path.name}:{line}"
            if len(record) <= max(address, amount):
                raise common.InputError(f"{where}: too few columns")
            value, tolerance = sheet_amount(record[amount], where)
            rows.append(SheetRow(common.normalize_address(record[address], where).lower(), record[amount].strip(),
                                 value, tolerance, line))
    if not rows:
        raise common.InputError(f"{path}: no rows")
    return rows, header[amount].strip()


def read_address_list(path: Path) -> set[str]:
    """Lower-case addresses of a CSV with an address column, or of a plain list (one per line, # comments)."""
    if not path.is_file():
        raise common.InputError(f"not found: {path}")
    lines = [line for line in path.read_text(encoding="utf-8-sig").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    records = list(csv.reader(lines))
    if not records:
        raise common.InputError(f"{path}: no addresses")
    header = [h.strip().lower() for h in records[0]]
    column = next((header.index(c) for c in ("eth_address", "address_hex", *common.ADDRESS_COLUMNS) if c in header), None)
    body = records if column is None else records[1:]
    found = set()
    for record in body:
        text = record[column or 0].strip() if len(record) > (column or 0) else ""
        if text.lower().startswith("one1"):
            found.add(common.from_one1(text, checksum=False))
        else:
            found.add(common.normalize_address(text, str(path)).lower())
    return found


@dataclass
class Inventory:
    wallets: dict[str, str]  # exchange wallet (lower case): exchange
    destinations: dict[str, str]  # delivery address (lower case): whose
    files: dict[str, tuple[str, int]]  # file name: (sha256, rows)
    counts: dict[str, int]  # wallets per exchange
    problems: list[str]
    notes: list[str]
    has_summary: bool = False
    modes: dict[str, str] = field(default_factory=dict)  # exchange: destination_mode from summary.json

    def known_as(self, address: str) -> str:
        wallet = f"{self.wallets[address]} exchange wallet" if address in self.wallets else ""
        return "; ".join(x for x in (wallet, self.destinations.get(address, "")) if x)


def inventory_members(path: Path) -> dict[str, bytes]:
    """{file name: content} of the CSV files and summary.json in a directory or a zip, at any depth."""
    def wanted(name: str) -> bool:
        parts = Path(name).parts
        return (bool(parts) and "__MACOSX" not in parts and not parts[-1].startswith(".")
                and (parts[-1].lower().endswith(".csv") or parts[-1] == "summary.json"))

    found: list[tuple[str, bytes]] = []
    if path.is_dir():
        found = [(p.relative_to(path).as_posix(), p.read_bytes()) for p in sorted(path.rglob("*"))
                 if p.is_file() and wanted(p.relative_to(path).as_posix())]
    elif path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            found = [(i.filename, archive.read(i)) for i in archive.infolist() if not i.is_dir() and wanted(i.filename)]
    else:
        raise common.InputError(f"{path}: not found, or neither a folder nor a .zip file")
    members: dict[str, bytes] = {}
    for name, content in found:
        if Path(name).name in members:
            raise common.InputError(f"{path}: holds two files named {Path(name).name}")
        members[Path(name).name] = content
    return members


def read_inventory(path: Path) -> Inventory:
    """The exchanges' wallets (harmony-migration exchanges/wallets-standardized), checked against its summary.json."""
    members = inventory_members(path)
    summary = members.pop("summary.json", None)
    if not members:
        raise common.InputError(f"{path}: no exchange wallet .csv files in it")
    inventory = Inventory({}, {}, {}, defaultdict(int), [], [])
    for name, content in sorted(members.items()):
        reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
        fields = {f.strip().lower(): f for f in reader.fieldnames or []}
        if "address_hex" not in fields or "exchange_id" not in fields:
            raise common.InputError(f"{path}: {name} is not an exchange wallet file (no address_hex and exchange_id columns)")
        rows = 0
        for line, record in enumerate(reader, start=2):
            rows += 1
            exchange = record[fields["exchange_id"]].strip()
            wallet = record[fields["address_hex"]].strip().lower()
            if not HEX_ADDRESS.fullmatch(wallet):
                inventory.problems.append(f"{name}:{line}: not an address: {wallet!r}")
                continue
            if inventory.wallets.setdefault(wallet, exchange) != exchange:
                inventory.notes.append(f"{wallet} is listed by both {inventory.wallets[wallet]} and {exchange}")
            inventory.counts[exchange] += 1
            for column, what in (("configured_destination", "delivery address"),
                                 ("configured_staking_destination", "staking delivery address")):
                target = (record.get(fields.get(column, "")) or "").strip().lower()
                if HEX_ADDRESS.fullmatch(target):
                    inventory.destinations.setdefault(target, f"{exchange} {what}")
        inventory.files[name] = (hashlib.sha256(content).hexdigest(), rows)
    if summary is None:
        inventory.notes.append("no summary.json, so nothing confirms that every exchange's file is present")
        return inventory
    inventory.has_summary = True
    listed = json.loads(summary).get("exchanges", {})
    for exchange, info in sorted(listed.items()):
        inventory.modes[exchange] = str(info.get("destination_mode") or "")
        name = Path(str(info.get("output", ""))).name
        if name not in inventory.files:
            inventory.problems.append(f"{name} ({exchange}) is listed in summary.json but missing")
        elif inventory.files[name][0] != str(info.get("output_sha256", "")).lower().removeprefix("0x"):
            inventory.problems.append(f"{name} is not the file summary.json lists (its SHA-256 differs)")
        elif inventory.files[name][1] != int(info.get("normalized_rows", -1)):
            inventory.problems.append(f"{name} has {inventory.files[name][1]} rows, summary.json says "
                                      f"{info.get('normalized_rows')}")
    unlisted = sorted(set(inventory.files) - {Path(str(i.get("output", ""))).name for i in listed.values()})
    if unlisted:
        inventory.notes.append(f"not listed in summary.json, read anyway: {', '.join(unlisted)}")
    return inventory


@dataclass
class Proposal:
    nonce: int
    safe_tx_hash: str  # lower case, as the service lists it
    message_hash: str
    executed: bool
    successful: bool
    executed_at: str
    execution_tx: str
    signatures: str
    transfers: list[tuple[str, int]]  # (lower-case recipient, atto)
    other_calls: list[str]  # why it is not only plain transfers of the token
    unreadable: str | None  # why its record cannot be trusted


def read_proposals(records: list[dict], chain_id: int, safe: str, token: str) -> list[Proposal]:
    proposals = []
    for record in records:
        listed = str(record.get("safeTxHash", "")).lower()
        proposal = Proposal(int(record["nonce"]), listed, "", bool(record.get("isExecuted")),
                            record.get("isSuccessful") is not False, record.get("executionDate") or "",
                            record.get("transactionHash") or "",
                            f"{len(record.get('confirmations') or [])} of {record.get('confirmationsRequired')}",
                            [], [], None)
        if str(record.get("safe", "")).lower() != safe.lower():
            proposal.unreadable = f"belongs to Safe {record.get('safe')}"
        else:
            try:
                tx = service_safe_tx(record)
                computed = tx_record(chain_id, safe, tx)
                proposal.message_hash = computed["messageHash"]
                if computed["safeTxHash"].lower() != listed:
                    proposal.unreadable = f"listed as {listed}, but its content hashes to {computed['safeTxHash']}"
                transfers, proposal.other_calls = token_transfers(tx, token)
                proposal.transfers = [(recipient.lower(), amount) for recipient, amount in transfers]
            except (KeyError, ValueError, common.InputError) as exc:
                proposal.unreadable = f"cannot read it: {exc}"
        proposals.append(proposal)
    return proposals


def nonce_span(proposals: list[Proposal]) -> str:
    nonces = sorted({p.nonce for p in proposals})
    if not nonces:
        return "none"
    return f"nonce {nonces[0]}" if len(nonces) == 1 else f"nonces {nonces[0]}-{nonces[-1]}"


def cmd_crosscheck(args: argparse.Namespace) -> None:
    report: list[str] = []

    def out(text: str = "") -> None:
        print(text)
        report.append(text)

    try:
        env = common.load_env(args.env)
        safe_text = args.safe or env.get("RESERVE_ADDRESS", "")
        token_text = args.token or env.get("TOKEN_ADDRESS", "")
        if not safe_text or not token_text:
            raise common.InputError("need --safe and --token (or RESERVE_ADDRESS and TOKEN_ADDRESS in .env)")
        safe = common.normalize_address(safe_text, "--safe")
        token = common.normalize_address(token_text, "--token")
        sheet, amount_column = read_sheet(args.sheet, args.amount_column)
        inventory = read_inventory(args.exchange_wallets)
        own = set(getattr(args, "exchange", None) or [])
        for exchange in sorted(own):
            if exchange not in inventory.counts:
                raise common.InputError(f"--exchange {exchange}: no such exchange in {args.exchange_wallets.name}")
            if inventory.modes.get(exchange) != "same_address":
                raise common.InputError(
                    f"--exchange {exchange}: summary.json gives its destination_mode as "
                    f"{inventory.modes.get(exchange) or 'nothing'}; only an exchange delivered at its own wallets "
                    "(same_address) can be named")
        excluded = {path: read_address_list(path) for path in args.exclude or []}
        base = (args.service_url or SAFE_TX_SERVICE.get(args.chain_id, "")).rstrip("/")
        if not base:
            raise common.InputError(f"no known Safe Transaction Service for chain {args.chain_id}; pass --service-url")
        api_key = args.api_key or env.get("SAFE_API_KEY")
        info = service_json(f"{base}/api/v1/safes/{safe}/", api_key)
        records = service_pages(f"{base}/api/v1/safes/{safe}/multisig-transactions/?ordering=nonce&limit=100", api_key)
        next_nonce = int(info["nonce"])
        proposals = read_proposals(records, args.chain_id, safe, token)
        in_sheet = {row.address for row in sheet}
        if args.safe_tx_hash:
            wanted = {h.strip().lower() for h in args.safe_tx_hash}
            targets = [p for p in proposals if p.safe_tx_hash in wanted]
            missing = wanted - {p.safe_tx_hash for p in targets}
            if missing:
                raise common.InputError(f"not among the Safe's transactions: {', '.join(sorted(missing))}")
        else:
            targets = [p for p in proposals if not p.executed and p.nonce >= next_nonce
                       and any(address in in_sheet for address, _ in p.transfers)]
            if not targets:
                raise common.InputError("no transaction waiting in the Safe's queue pays any wallet of the sheet; "
                                        "propose it first, or pick one with --safe-tx-hash")
        by_nonce: dict[int, list[Proposal]] = defaultdict(list)
        for target in targets:
            by_nonce[target.nonce].append(target)
        competing = {n: group for n, group in by_nonce.items() if len(group) > 1}
        if competing:
            raise common.InputError(
                "competing proposals at one nonce pay wallets of the sheet, and only one of them can execute; pick "
                "one with --safe-tx-hash: "
                + "; ".join(f"nonce {n}: {', '.join(p.safe_tx_hash for p in g)}" for n, g in sorted(competing.items())))
    except (common.InputError, KeyError, ValueError) as exc:
        common.die(str(exc))
        return

    targets.sort(key=lambda p: p.nonce)
    chosen = {p.safe_tx_hash for p in targets}
    executed = [p for p in proposals if p.executed and p.safe_tx_hash not in chosen]
    queued = [p for p in proposals if not p.executed and p.nonce >= next_nonce and p.safe_tx_hash not in chosen]
    dropped = [p for p in proposals if not p.executed and p.nonce < next_nonce and p.safe_tx_hash not in chosen]
    show = common.format_one
    plain = lambda atto: show(atto).replace(",", "")  # noqa: E731
    failed_sections = []

    def verdict(section: str, problems: list[str]) -> None:
        for message in problems:
            out(f"   FAIL: {message}")
        if problems:
            failed_sections.append(section)
        out("   PASS" if not problems else f"   FAIL ({len(problems)})")
        out()

    def listing(lines: list[str]) -> list[str]:
        if len(lines) > LISTED:
            return lines[:LISTED] + [f"... and {len(lines) - LISTED} more (see the check column of payment-vs-sheet.csv)"]
        return lines

    def flagged(addresses: list[str]) -> list[str]:
        return listing([f"{common.to_checksum(a)}: {'; '.join(reasons[a])}" for a in addresses])

    out(f"Safe         : {safe} on chain {args.chain_id}, version {info.get('version')}, "
        f"{info.get('threshold')} of {len(info.get('owners') or [])} owners, next nonce {next_nonce}")
    out(f"token        : {token}")
    out(f"sheet        : {args.sheet.name}, {len(sheet)} rows, column {amount_column}, "
        f"total {show(sum(r.amount for r in sheet))} ONE")
    out(f"               sha256 {common.sha256_file(args.sheet)}")
    out()

    # 1. the payment equals the sheet
    out("1. The proposed Safe transaction pays exactly the sheet")
    problems = []
    paid: dict[str, tuple[Proposal, int, int]] = {}
    for target in targets:
        status = ("executed" if target.successful else "executed but FAILED") if target.executed else "queued"
        out(f"   nonce {target.nonce:<6}: Safe transaction hash {target.safe_tx_hash}")
        out(f"                 message hash {target.message_hash}")
        out(f"                 {status}, signed by {target.signatures}, {len(target.transfers)} transfers, "
            f"{show(sum(a for _, a in target.transfers))} ONE")
        if target.unreadable:
            problems.append(f"nonce {target.nonce}: {target.unreadable}")
        problems += [f"nonce {target.nonce}: {p}" for p in target.other_calls]
        if not target.executed and target.nonce < next_nonce:
            problems.append(f"nonce {target.nonce} is already used by another transaction; this one can never execute")
        for position, (address, amount) in enumerate(target.transfers, start=1):
            if address in paid:
                problems.append(f"{common.to_checksum(address)} is paid twice (nonce {paid[address][0].nonce} "
                                f"and nonce {target.nonce})")
            else:
                paid[address] = (target, position, amount)
        for rival in queued:
            if rival.nonce == target.nonce:
                out(f"   note        : nonce {target.nonce} also has proposal {rival.safe_tx_hash} (transfers: "
                    f"{len(rival.transfers)}, {show(sum(a for _, a in rival.transfers))} ONE); only one of the two "
                    "can execute")
    out(f"   domain hash : {common.hex0x(domain_hash(args.chain_id, safe))}")
    out("                 (each hash recomputed from the transaction's data)")
    rows_by_address: dict[str, SheetRow] = {}
    for row in sheet:
        if row.address in rows_by_address:
            problems.append(f"{args.sheet.name}:{row.line}: {common.to_checksum(row.address)} is listed twice "
                            f"(also line {rows_by_address[row.address].line})")
        else:
            rows_by_address[row.address] = row
    reasons: dict[str, list[str]] = defaultdict(list)
    equal, largest = 0, 0
    for address, (_, _, amount) in paid.items():
        row = rows_by_address.get(address)
        if row is None:
            reasons[address].append("not in the sheet")
        elif abs(amount - row.amount) > row.tolerance:
            reasons[address].append(f"pays {show(amount)} ONE, the sheet says {row.shown}")
        else:
            equal += 1
            largest = max(largest, abs(amount - row.amount))
    unpaid = [a for a in rows_by_address if a not in paid]
    for address in unpaid:
        reasons[address].append("in the sheet, not paid")
    total = sum(a for _, _, a in paid.values())
    out(f"   paid        : {len(paid)} wallets, {show(total)} ONE")
    out(f"   equal       : {equal} of {len(paid)} amounts equal the sheet, each rounded to the decimals the sheet "
        f"shows (largest rounding difference {show(largest)} ONE)")
    out(f"   not in sheet: {sum(1 for a in paid if a not in rows_by_address)}")
    out(f"   not paid    : {len(unpaid)} of the sheet's {len(rows_by_address)} rows")
    everyone = [*paid, *unpaid]
    verdict("1", problems + flagged([a for a in everyone if reasons[a]]))

    # 2. nobody in it was paid before
    out("2. Nobody in it was paid before by the Safe")
    problems = [f"nonce {p.nonce} ({p.safe_tx_hash}): {p.unreadable}; the Safe's history cannot be trusted"
                for p in executed if p.unreadable]
    history, before = [], []
    for p in executed:
        if not p.successful:
            continue
        for position, (address, amount) in enumerate(p.transfers, start=1):
            history.append({"nonce": p.nonce, "safe_tx_hash": p.safe_tx_hash, "executed_at": p.executed_at,
                            "execution_tx_hash": p.execution_tx, "position": position, "eth_address": address,
                            "one1_address": common.to_one1(address), "amount": plain(amount),
                            "amount_atto": str(amount), "known_as": inventory.known_as(address)})
    paid_before: dict[str, list[str]] = defaultdict(list)
    for row in history:
        paid_before[row["eth_address"]].append(f"paid {show(int(row['amount_atto']))} ONE at nonce {row['nonce']}")
    for address in everyone:
        if paid_before.get(address):
            reasons[address] += paid_before[address]
            before.append(address)
    successful = [p for p in executed if p.successful]
    out(f"   history     : {len(successful)} executed transactions ({nonce_span(successful)}), {len(history)} "
        f"transfers to {len(paid_before)} addresses, {show(sum(int(r['amount_atto']) for r in history))} ONE")
    for p in executed:
        if not p.successful:
            out(f"   note        : nonce {p.nonce} executed but failed, so it paid nothing")
        elif p.other_calls:
            out(f"   note        : nonce {p.nonce} (transfers: {len(p.transfers)}) also {'; '.join(p.other_calls)}"
                if p.transfers else f"   note        : nonce {p.nonce} pays no tokens: {'; '.join(p.other_calls)}")
    for p in dropped:
        out(f"   ignored     : nonce {p.nonce} proposal {p.safe_tx_hash} was never executed and no longer can be")
    out(f"   overlap     : {len(before)} of the {len(everyone)} wallets")
    verdict("2", problems + flagged(before))

    # 3. nobody in it is in another queued transaction
    out("3. Nobody in it is in another queued transaction")
    problems = [f"nonce {p.nonce} ({p.safe_tx_hash}): {p.unreadable}" for p in queued if p.unreadable]
    pending, elsewhere = [], []
    for p in queued:
        for position, (address, amount) in enumerate(p.transfers, start=1):
            pending.append({"nonce": p.nonce, "safe_tx_hash": p.safe_tx_hash, "signatures": p.signatures,
                            "position": position, "eth_address": address, "one1_address": common.to_one1(address),
                            "amount": plain(amount), "amount_atto": str(amount),
                            "known_as": inventory.known_as(address)})
    queued_for: dict[str, list[str]] = defaultdict(list)
    for row in pending:
        queued_for[row["eth_address"]].append(f"also queued at nonce {row['nonce']} ({row['safe_tx_hash'][:10]}...)")
    for address in everyone:
        if queued_for.get(address):
            reasons[address] += queued_for[address]
            elsewhere.append(address)
    out(f"   queued      : {len(queued)} other proposals ({', '.join(f'nonce {p.nonce}' for p in queued) or 'none'}), "
        f"{len(pending)} transfers")
    out(f"   overlap     : {len(elsewhere)} of the {len(everyone)} wallets")
    verdict("3", problems + flagged(elsewhere))

    # 4. nobody in it is an exchange wallet or delivery address, except the named exchanges' own wallets
    named = ", ".join(sorted(own))
    if own:
        out(f"4. Nobody in it is an exchange wallet or an exchange's delivery address, except {named}'s own "
            "wallets (--exchange: delivered at their own address)")
    else:
        out("4. Nobody in it is an exchange wallet or an exchange's delivery address (exchanges are paid manually)")
    exchanges = [a for a in everyone if inventory.known_as(a)]
    allowed = [a for a in exchanges if inventory.wallets.get(a) in own and a not in inventory.destinations]
    exchanges = [a for a in exchanges if a not in allowed]
    for address in exchanges:
        reasons[address].append(inventory.known_as(address))
    source = (f"sha256 {common.sha256_file(args.exchange_wallets)}" if args.exchange_wallets.is_file()
              else f"{len(inventory.files)} files")
    out(f"   inventory   : {args.exchange_wallets.name} ({source})")
    if inventory.has_summary and not inventory.problems:
        out("                 every exchange file listed in its summary.json is present and equal to it "
            "(SHA-256 and rows)")
    out(f"                 {len(inventory.wallets):,} wallets: "
        + ", ".join(f"{e} {c:,}" for e, c in sorted(inventory.counts.items())))
    out(f"                 {len(inventory.destinations)} delivery addresses")
    for note in listing(inventory.notes):
        out(f"   note        : {note}")
    if own:
        out(f"   own wallets : {len(allowed)} of the {len(everyone)} wallets are {named} wallets, paid at their own "
            "address")
    out(f"   overlap     : {len(exchanges)} of the {len(everyone)} wallets")
    verdict("4", listing(inventory.problems) + flagged(exchanges))

    # 5. nobody in it is on another do-not-pay list
    for number, (path, addresses) in enumerate(excluded.items(), start=5):
        out(f"{number}. Nobody in it is in {path.name} ({len(addresses)} addresses, sha256 {common.sha256_file(path)})")
        hits = [a for a in everyone if a in addresses]
        for address in hits:
            reasons[address].append(f"in {path.name}")
        out(f"   overlap     : {len(hits)} of the {len(everyone)} wallets")
        verdict(str(number), flagged(hits))

    args.out_dir.mkdir(parents=True, exist_ok=True)
    table = []
    for address, (target, position, amount) in paid.items():
        row = rows_by_address.get(address)
        table.append({"nonce": target.nonce, "safe_tx_hash": target.safe_tx_hash, "position": position,
                      "eth_address": address, "one1_address": common.to_one1(address), "paid": plain(amount),
                      "paid_atto": str(amount), "sheet_line": row.line if row else "", "sheet_amount": row.shown if row else "",
                      "check": "; ".join(reasons[address]) or "ok"})
    for address in unpaid:
        row = rows_by_address[address]
        table.append({"eth_address": address, "one1_address": common.to_one1(address), "sheet_line": row.line,
                      "sheet_amount": row.shown, "check": "; ".join(reasons[address])})
    files = {
        "payment-vs-sheet.csv": (["nonce", "safe_tx_hash", "position", "eth_address", "one1_address", "paid",
                                  "paid_atto", "sheet_line", "sheet_amount", "check"], table),
        "completed-safe-transfers.csv": (["nonce", "safe_tx_hash", "executed_at", "execution_tx_hash", "position",
                                          "eth_address", "one1_address", "amount", "amount_atto", "known_as"], history),
        "queued-safe-transfers.csv": (["nonce", "safe_tx_hash", "signatures", "position", "eth_address",
                                       "one1_address", "amount", "amount_atto", "known_as"], pending),
    }
    for name, (fields, rows) in files.items():
        write_table(args.out_dir / name, "csv", fields, rows)
    out("files        : " + ", ".join(str(args.out_dir / name) for name in [*files, "report.txt"]))
    if failed_sections:
        out(f"RESULT: FAIL in check {', '.join(failed_sections)}. Do not sign until every FAIL above is explained.")
    else:
        out(f"RESULT: PASS. The Safe transaction(s) above pay exactly the {len(rows_by_address)} wallets of "
            f"{args.sheet.name}; none of them was paid by the Safe before, is in another queued transaction, "
            "or is an exchange wallet" + (f" other than {named}'s own" if own else "")
            + (", or is on the --exclude lists" if excluded else "") + ". Before signing, "
            "check that the Safe web app and your wallet show the same hashes.")
    (args.out_dir / "report.txt").write_text("\n".join(report) + "\n", encoding="utf-8")
    if failed_sections:
        sys.exit(1)


# ---------------------------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    b = sub.add_parser("build", help="prepare the Safe transactions for a recipient list")
    b.add_argument("--input", required=True, type=Path,
                   help="CSV file or directory of CSV files with an address and an amount column. A claim portal "
                        "confirmed-wallets export must hold only approved, pending rows (export it with --decision "
                        "approved --wallet pending)")
    b.add_argument("--out-dir", required=True, type=Path, help="output directory, e.g. runs/safe-batch-1")
    b.add_argument("--safe", help="address of the Safe that holds the tokens (default: RESERVE_ADDRESS from .env)")
    b.add_argument("--token", help="address of the ERC-20 token (default: TOKEN_ADDRESS from .env)")
    b.add_argument("--rpc-url", help="read the chain id, Safe version and nonce from the chain (default: RPC_URL from .env)")
    b.add_argument("--chain-id", type=int, help="1 for Ethereum mainnet, 11155111 for Sepolia (default: from the RPC)")
    b.add_argument("--nonce", type=int,
                   help="Safe nonce of the first transaction, then +1 for each (default: the Safe's next nonce "
                        "on-chain; set it if other transactions are already queued in the Safe web app)")
    b.add_argument("--no-nonce", action="store_true",
                   help="do not tie the files to a nonce: no nonce in folder names or Transaction Builder text, and "
                        "no Safe transaction hashes (they depend on the nonce assigned at proposal; get them with "
                        "`show`, or `hash --safe-transaction FILE --nonce N`)")
    b.add_argument("--safe-version", choices=sorted(MULTISEND_CALL_ONLY), help="default: read from the Safe")
    b.add_argument("--env", type=Path, default=common.default_env_path())
    b.add_argument("--multisend", help="MultiSendCallOnly address, if not the official one for --safe-version")
    b.add_argument("--max-transfers", type=int, default=DEFAULT_MAX_TRANSFERS,
                   help=f"transfers per Safe transaction (default {DEFAULT_MAX_TRANSFERS}, max {MAX_TRANSFERS})")
    b.add_argument("--first-transfers", type=int, help="make the first Safe transaction this small (a pilot)")
    b.add_argument("--label", default="", help="optional name shown in the Transaction Builder and the signing sheet")
    b.add_argument("--order", choices=["input", "address"], default="input",
                   help="'input' keeps the file order (default); 'address' sorts by address")
    b.add_argument("--address-column", help="name of the address column (auto-detected by default)")
    b.add_argument("--amount-column", help="name of the amount column (auto-detected by default)")
    b.add_argument("--amount-unit", choices=["atto", "one"],
                   help="unit of the amount column: 'atto' is the token's smallest unit, 'one' whole tokens")
    b.add_argument("--decimals", type=int, default=18,
                   help="the token's decimals (default 18, as for ONE; 6 for USDT). Checked against the token when "
                        "the build reads the chain, and by `verify --rpc-url`")
    b.add_argument("--merge-duplicates", action="store_true", help="add up repeated addresses instead of failing")
    b.add_argument("--expect-total", help="stop unless the list total equals this many whole tokens")
    b.add_argument("--expect-count", type=int, help="stop unless the list has exactly this many recipients")
    b.add_argument("--force", action="store_true", help="replace an existing output directory")
    b.set_defaults(func=cmd_build)

    v = sub.add_parser("verify", help="recompute every file and hash from recipients.csv; optionally check the chain")
    v.add_argument("--out-dir", required=True, type=Path)
    v.add_argument("--rpc-url", help="check the Safe, token, MultiSendCallOnly and recipients on-chain (default: RPC_URL from .env)")
    v.add_argument("--offline", action="store_true", help="skip chain checks even if RPC_URL is set")
    v.add_argument("--balances", action="store_true", help="also count recipients whose balance covers their amount")
    v.add_argument("--env", type=Path, default=common.default_env_path())
    v.set_defaults(func=cmd_verify)

    h = sub.add_parser("hash", help="hashes and a decoded summary of any Safe transaction")
    h.add_argument("--safe-transaction", help="a safe-transaction.json written by build")
    h.add_argument("--safe")
    h.add_argument("--chain-id", type=int)
    h.add_argument("--nonce", type=int,
                   help="the Safe nonce; with --safe-transaction it overrides the file's (required for a file built "
                        "with --no-nonce)")
    h.add_argument("--to")
    h.add_argument("--value", type=int, default=0)
    h.add_argument("--data", help="call data as hex")
    h.add_argument("--data-file", help="file containing the call data as hex (for long data copied from the Safe web app)")
    h.add_argument("--operation", type=int, choices=[CALL, DELEGATECALL], default=CALL, help="0 = call, 1 = delegate call")
    h.add_argument("--safe-tx-gas", type=int, default=0)
    h.add_argument("--base-gas", type=int, default=0)
    h.add_argument("--gas-price", type=int, default=0)
    h.add_argument("--gas-token", default=ZERO_ADDRESS)
    h.add_argument("--refund-receiver", default=ZERO_ADDRESS)
    h.add_argument("--list-out", help="write the decoded ERC-20 transfers to this CSV")
    h.add_argument("--decimals", type=int, default=18, help="the token's decimals, for the amounts shown (default 18)")
    h.set_defaults(func=cmd_hash)

    s = sub.add_parser("show", help="every wallet and amount of the Safe transactions waiting in the queue (CSV or JSON)")
    s.add_argument("--safe", help="the Safe (default: RESERVE_ADDRESS from .env)")
    s.add_argument("--token", help="the only token the transactions may transfer (default: TOKEN_ADDRESS from .env)")
    s.add_argument("--chain-id", type=int, default=1, help="1 for Ethereum mainnet (default), 11155111 for Sepolia")
    s.add_argument("--nonce", action="append",
                   help="only these nonces, e.g. 22 or 22-29 (repeatable); default: every transaction still queued")
    s.add_argument("--safe-tx-hash", action="append", help="only this Safe transaction (repeatable)")
    s.add_argument("--compare", type=Path,
                   help="list the transfers must match exactly, e.g. payment-list.csv (address and amount columns)")
    s.add_argument("--amount-unit", choices=["atto", "one"], help="unit of the --compare amount column, if its name does not say")
    s.add_argument("--snapshot", type=Path,
                   help="harmony-airdrop-tracking's snapshot-20260911.csv: adds last_signed and last_inbound, and every "
                        "amount must equal its "
                        "migration_balance to the whole ONE (snapshot files without that column add the dates only)")
    s.add_argument("--full-snapshot", type=Path,
                   help="harmony-airdrop-tracking's snapshot-20260911-full.csv (Git LFS): fail on any recipient that is "
                        "an exchange wallet there, and count the recipients by migration stage")
    s.add_argument("--out", type=Path,
                   help="write the five-column list (one1_address,eth_address,migration_balance,last_signed,last_inbound; "
                        "whole ONE, truncated) here instead of printing it, and the details, with exact amounts, next to "
                        "it as <name>-details.csv (.json writes JSON)")
    s.add_argument("--details", type=Path, help="where to write the details file (nonce, position, atto amounts, checks)")
    s.add_argument("--format", choices=["csv", "json"], help="default: csv, or json when --out ends in .json")
    s.add_argument("--service-url", help="Safe Transaction Service base URL (default: Safe's hosted service for --chain-id)")
    s.add_argument("--api-key", help="Safe API key, if the service asks for one (default: SAFE_API_KEY from the environment)")
    s.add_argument("--tx-json", type=Path,
                   help="read the transaction(s) from a JSON file saved from the service's API instead of fetching them")
    s.add_argument("--env", type=Path, default=common.default_env_path())
    s.set_defaults(func=cmd_show)

    d = sub.add_parser("diff", help="compare two versions of a payment: which recipients were removed, added or changed")
    d.add_argument("--old", required=True,
                   help="the earlier version: a CSV (for example an earlier `show` details file), a Safe nonce, "
                        "or a Safe transaction hash")
    d.add_argument("--new", required=True,
                   help="the new version: a Safe nonce, a Safe transaction hash, or a CSV. If several proposals share "
                        "the nonce, the one paying recipients of the old list is compared and the others are named")
    d.add_argument("--old-nonce", type=int, help="with a `show` details file as --old, use only its rows with this nonce")
    d.add_argument("--expect-removed", action="append",
                   help="an address that must be the only change, removed from the old version (repeatable)")
    d.add_argument("--safe", help="the Safe (default: RESERVE_ADDRESS from .env)")
    d.add_argument("--token", help="the only token the transactions may transfer (default: TOKEN_ADDRESS from .env)")
    d.add_argument("--chain-id", type=int, default=1, help="1 for Ethereum mainnet (default)")
    d.add_argument("--amount-unit", choices=["atto", "one"], help="unit of a CSV's amount column if it has no amount_atto")
    d.add_argument("--service-url", help="Safe Transaction Service base URL (default: Safe's hosted service for --chain-id)")
    d.add_argument("--api-key", help="Safe API key, if the service asks for one (default: SAFE_API_KEY)")
    d.add_argument("--env", type=Path, default=common.default_env_path())
    d.set_defaults(func=cmd_diff)

    c = sub.add_parser("crosscheck",
                       help="check a queued payment against the sheet it pays, everything the Safe already paid, "
                            "the other queued transactions and the exchange wallets")
    c.add_argument("--sheet", required=True, type=Path,
                   help="the sheet the payment must equal, as CSV: an address column and migration_balance (or "
                        "amount) in ONE; amounts rounded by a spreadsheet are compared at the decimals shown")
    c.add_argument("--exchange-wallets", required=True, type=Path,
                   help="harmony-migration's exchanges/wallets-standardized, as the folder or a .zip of it")
    c.add_argument("--exchange", action="append",
                   help="the exchange this payment delivers to, when it is delivered at its own wallets "
                        "(destination_mode same_address in summary.json), e.g. crypto-com: its wallets may be paid; "
                        "every other exchange wallet and delivery address still fails (repeatable)")
    c.add_argument("--exclude", type=Path, action="append",
                   help="another list of addresses that must not be paid, e.g. a hold.txt (CSV with an address "
                        "column, or one address per line); repeatable")
    c.add_argument("--safe-tx-hash", action="append",
                   help="the Safe transaction(s) to check (repeatable); default: every queued transaction that "
                        "pays a wallet of the sheet")
    c.add_argument("--out-dir", type=Path, default=Path("crosscheck"),
                   help="where to write the report and the transfer lists (default: ./crosscheck)")
    c.add_argument("--amount-column", help="the sheet's amount column, if not migration_balance or amount")
    c.add_argument("--safe", help="the Safe (default: RESERVE_ADDRESS from .env)")
    c.add_argument("--token", help="the only token the transactions may transfer (default: TOKEN_ADDRESS from .env)")
    c.add_argument("--chain-id", type=int, default=1, help="1 for Ethereum mainnet (default)")
    c.add_argument("--service-url", help="Safe Transaction Service base URL (default: Safe's hosted service for --chain-id)")
    c.add_argument("--api-key", help="Safe API key, if the service asks for one (default: SAFE_API_KEY)")
    c.add_argument("--env", type=Path, default=common.default_env_path())
    c.set_defaults(func=cmd_crosscheck)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
