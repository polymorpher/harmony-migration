#!/usr/bin/env python3
"""Collect the chain data for a Smooth EPoS compensation run into one snapshot.

Ethereum (paid archive RPC, `RPC_URL` in airdrop/.env unless ETH_RPC_URL is set), at one
finalized block:
  - every GovernorDelegator vault: constructor `GovernorTransferred(0, governor)` events
    plus a code check of every catalog address, each runtime matched to the audited hash;
  - every `Deposit`, `Withdraw`, `FeeUpdated` and `GovernorTransferred` event of those
    vaults since the catalog's `start_block`, with each block's header;
  - `governor()`, `feeBps()`, token custody and each depositor's `balanceOf` at the block,
    to check the replay.
Base (same Alchemy key on base-mainnet unless BASE_RPC_URL is set), at its finalized
block: the signature time of each vault's governors.country agreement for vaults the
eligibility audit did not already accept, read the way the claim portal reads it.

Nothing is sent. RPC keys are never written; only the host is recorded.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE.parent / "bridge"))
import bridge_lib as bl  # noqa: E402
import contract_review_lib as crl  # noqa: E402

TOPICS = {
    "Deposit": "0x" + crl.keccak256(b"Deposit(address,address,uint256)").hex(),
    "Withdraw": "0x" + crl.keccak256(b"Withdraw(address,address,uint256)").hex(),
    "FeeUpdated": "0x" + crl.keccak256(b"FeeUpdated(uint16,uint16)").hex(),
    "GovernorTransferred": "0x" + crl.keccak256(b"GovernorTransferred(address,address)").hex(),
}
EVENTS = {topic: name for name, topic in TOPICS.items()}
ZERO_TOPIC = "0x" + "0" * 64
SEL = {
    "governor": crl.selector("governor()"),
    "feeBps": crl.selector("feeBps()"),
    "balanceOf": crl.selector("balanceOf(address)"),
    "agreements": crl.selector("agreements(bytes32)"),
    "getSignatureTimestamp": crl.selector("getSignatureTimestamp(bytes32,address)"),
    "getParties": crl.selector("getParties(bytes32)"),
}
AGREEMENT_REGISTRY = "0xa9E808B8eCBB60Bb19abF026B5b863215BC4c134"
DEFAULT_AGREEMENTS = "https://governors.country/agreements.json"


def utc(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def verified_inputs(folder: Path) -> dict[str, str]:
    sums = folder / "SHA256SUMS"
    pinned = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split(maxsplit=1)
            pinned[name.lstrip("*")] = digest
    for name, digest in pinned.items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != digest:
            raise SystemExit(f"{folder / name} does not match its SHA-256 in {sums}")
    return pinned


def env_value(path: Path, key: str) -> str | None:
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(rf"\s*(?:export\s+)?{key}\s*=\s*(.*)$", line)
        if m:
            return m.group(1).strip().strip("'\"") or None
    return None


def base_url_from(eth_url: str) -> str:
    parts = urllib.parse.urlsplit(eth_url)
    if not (parts.hostname or "").startswith("eth-mainnet."):
        raise SystemExit("set BASE_RPC_URL: the Ethereum URL is not an Alchemy eth-mainnet URL")
    return urllib.parse.urlunsplit(parts._replace(netloc=parts.netloc.replace("eth-mainnet.", "base-mainnet.", 1)))


def word(address: str) -> str:
    return address.lower().replace("0x", "").rjust(64, "0")


def topic_address(topic: str) -> str:
    return "0x" + topic[-40:].lower()


def calls_ok(rpc: bl.Rpc, calls: list[tuple[str, list]], what: str, reverts_as: str | None = None) -> list:
    """Results in order; a revert gives `reverts_as` when set, any other error stops the run."""
    out = []
    for (method, params), (result, error) in zip(calls, rpc.batch(calls)):
        if error is not None:
            if reverts_as is not None and bl.is_revert(error):
                out.append(reverts_as)
                continue
            raise SystemExit(f"{rpc.label} {what}: {method} {json.dumps(params)[:200]} failed: {error}")
        out.append(result)
    return out


def get_logs(rpc: bl.Rpc, address: list[str] | None, topics: list, start: int, end: int, span: int) -> list[dict]:
    """eth_getLogs over [start, end] in spans, halving a span the provider refuses or cuts off."""
    def one(lo: int, hi: int) -> list[dict]:
        query = {"topics": topics, "fromBlock": hex(lo), "toBlock": hex(hi)}
        if address is not None:
            query["address"] = address
        try:
            result, error = rpc.call_soft("eth_getLogs", [query])
        except (http.client.HTTPException, OSError) as e:
            result, error = None, {"message": f"{type(e).__name__}: {e}"[:200]}
        if error is None and isinstance(result, list):
            if any(log.get("removed") for log in result):
                raise SystemExit(f"{rpc.label}: removed log in {lo}..{hi}")
            return result
        if lo == hi:
            raise SystemExit(f"{rpc.label}: eth_getLogs failed at block {lo}: {error}")
        mid = lo + (hi - lo) // 2
        return one(lo, mid) + one(mid + 1, hi)

    out = []
    for lo in range(start, end + 1, span):
        out += one(lo, min(end, lo + span - 1))
    return out


def resolve_block(rpc: bl.Rpc, tag: str) -> dict:
    block = rpc.block(tag if not tag.isdigit() else int(tag))
    return {"number": int(block["number"], 16), "hash": block["hash"], "timestamp": int(block["timestamp"], 16)}


def decode_log(log: dict) -> dict:
    name = EVENTS[log["topics"][0]]
    data = log["data"][2:]
    out = {
        "vault": log["address"].lower(),
        "block": int(log["blockNumber"], 16),
        "block_hash": log["blockHash"],
        "transaction_hash": log["transactionHash"],
        "transaction_index": int(log["transactionIndex"], 16),
        "log_index": int(log["logIndex"], 16),
        "event": name,
    }
    if name in ("Deposit", "Withdraw"):
        out.update(caller=topic_address(log["topics"][1]), delegator=topic_address(log["topics"][2]), assets=str(int(data[:64], 16)))
    elif name == "FeeUpdated":
        out.update(previous_fee_bps=int(data[:64], 16), new_fee_bps=int(data[64:128], 16))
    else:
        out.update(previous=topic_address(log["topics"][1]), next=topic_address(log["topics"][2]))
    return out


def collect_ethereum(rpc: bl.Rpc, catalog: dict, runtime_hash: str, tag: str) -> dict:
    if rpc.chain_id() != 1:
        raise SystemExit("ETH RPC is not Ethereum mainnet")
    at = resolve_block(rpc, tag)
    start = int(catalog["start_block"])
    print(f"ethereum: block {at['number']} ({utc(at['timestamp'])}) from {rpc.host}", file=sys.stderr)

    constructors = get_logs(rpc, None, [TOPICS["GovernorTransferred"], ZERO_TOPIC], start, at["number"], 50_000)
    listed = {v["vault"].lower(): v for v in catalog["vaults"]}
    candidates = sorted({log["address"].lower() for log in constructors} | set(listed))
    codes = calls_ok(rpc, [("eth_getCode", [v, hex(at["number"])]) for v in candidates], "code")
    vaults, rejected = [], []
    for vault, code in zip(candidates, codes):
        if not code or code == "0x":
            continue
        digest = "0x" + crl.keccak256(bytes.fromhex(code[2:])).hex()
        if digest == runtime_hash:
            vaults.append(vault)
        elif vault in listed:
            rejected.append({"vault": vault, "runtime_keccak256": digest})
    unlisted = sorted(v for v in vaults if v not in listed)
    print(f"ethereum: {len(vaults)} vaults with the audited runtime, {len(unlisted)} not in the catalog", file=sys.stderr)

    logs = []
    for i in range(0, len(vaults), 100):
        logs += get_logs(rpc, vaults[i:i + 100], [list(TOPICS.values())], start, at["number"], 100_000)
    events = sorted((decode_log(log) for log in logs), key=lambda e: (e["block"], e["log_index"]))
    seen = set()
    for e in events:
        key = (e["block"], e["log_index"])
        if key in seen:
            raise SystemExit(f"duplicate log {key}")
        seen.add(key)
    blocks = sorted({e["block"] for e in events})
    headers = {}
    for number, block in zip(blocks, calls_ok(rpc, [("eth_getBlockByNumber", [hex(b), False]) for b in blocks], "headers")):
        headers[str(number)] = {"hash": block["hash"], "timestamp": int(block["timestamp"], 16)}
    for e in events:
        if headers[str(e["block"])]["hash"] != e["block_hash"]:
            raise SystemExit(f"log at block {e['block']} is not on the canonical header")
    print(f"ethereum: {len(events)} vault events in {len(blocks)} blocks", file=sys.stderr)

    owners = sorted({(e["vault"], e["delegator"] if e["event"] == "Deposit" else e["caller"])
                     for e in events if e["event"] in ("Deposit", "Withdraw")})
    block = hex(at["number"])
    token = catalog["token"]
    calls = []
    for v in vaults:
        calls += [("eth_call", [{"to": v, "data": SEL["governor"]}, block]),
                  ("eth_call", [{"to": v, "data": SEL["feeBps"]}, block]),
                  ("eth_call", [{"to": token, "data": SEL["balanceOf"] + word(v)}, block])]
    calls += [("eth_call", [{"to": v, "data": SEL["balanceOf"] + word(o)}, block]) for v, o in owners]
    results = calls_ok(rpc, calls, "state")
    state = {}
    for i, v in enumerate(vaults):
        governor, fee, custody = results[3 * i:3 * i + 3]
        state[v] = {"governor": "0x" + governor[-40:], "fee_bps": int(fee, 16), "custody_atto": str(int(custody, 16)), "balances": {}}
    for (v, o), value in zip(owners, results[3 * len(vaults):]):
        state[v]["balances"][o] = str(int(value, 16))
    return {
        "chain_id": 1,
        "rpc_host": rpc.host,
        "block": at,
        "start_block": start,
        "runtime_keccak256": runtime_hash,
        "vaults": vaults,
        "vaults_not_in_catalog": unlisted,
        "catalog_vaults_with_other_code": rejected,
        "events": events,
        "headers": headers,
        "state": state,
    }


def load_agreements(source: str, out: Path) -> tuple[dict[str, str], dict]:
    if re.match(r"https?://", source):
        req = urllib.request.Request(source, headers={"User-Agent": "harmony-migration-compensation"})
        raw = urllib.request.urlopen(req, timeout=60).read()
    else:
        raw = Path(source).expanduser().read_bytes()
    out.write_bytes(raw)
    payload = json.loads(raw)
    items = payload if isinstance(payload, list) else payload.get("primary", []) + payload.get("secondary", [])
    ids = {}
    for item in items:
        aid = str(item.get("agreementId", "")).lower()
        if not re.fullmatch(r"0x[0-9a-f]{64}", aid):
            raise SystemExit(f"agreement for {item.get('address')} has a bad agreementId {aid!r}")
        ids[str(item["address"]).lower()] = aid
    return ids, {"source": source, "sha256": hashlib.sha256(raw).hexdigest(), "count": len(ids)}


def collect_base(rpc: bl.Rpc, watches: dict[str, dict], tag: str) -> dict:
    if rpc.chain_id() != 8453:
        raise SystemExit("BASE RPC is not Base mainnet")
    at = resolve_block(rpc, tag)
    block = hex(at["number"])
    print(f"base: block {at['number']} ({utc(at['timestamp'])}) from {rpc.host}; {len(watches)} vaults to read", file=sys.stderr)

    def call(data):
        return ("eth_call", [{"to": AGREEMENT_REGISTRY, "data": data}, block])

    pairs = [(v, aid, w["validator"]) for v, w in watches.items() for aid in w["ids"]]
    ids = sorted({aid for _, aid, _ in pairs})
    counts = {aid: int(r[66:130], 16) if len(r) >= 130 else 0
              for aid, r in zip(ids, calls_ok(rpc, [call(SEL["agreements"] + aid[2:]) for aid in ids], "agreements", "0x"))}
    times = calls_ok(rpc, [call(SEL["getSignatureTimestamp"] + aid[2:] + word(s)) for _, aid, s in pairs], "signature times", "0x0")
    rows = [{"vault": v, "agreement_id": aid, "signer": s, "signer_role": "validator", "timestamp": int(t, 16),
             "num_signatures": counts[aid]} for (v, aid, s), t in zip(pairs, times)]
    others = [(v, aid) for (v, aid, _), t in zip(pairs, times) if int(t, 16) == 0 and counts[aid] > 0]
    if others:
        parties = calls_ok(rpc, [call(SEL["getParties"] + aid[2:]) for _, aid in others], "parties")
        party_pairs = []
        for (v, aid), raw in zip(others, parties):
            data = raw[2:]
            n = int(data[64:128], 16)
            party_pairs += [(v, aid, "0x" + data[128 + 64 * i + 24:128 + 64 * (i + 1)]) for i in range(n)]
        party_times = calls_ok(rpc, [call(SEL["getSignatureTimestamp"] + aid[2:] + word(s)) for _, aid, s in party_pairs],
                               "party times", "0x0")
        rows += [{"vault": v, "agreement_id": aid, "signer": s, "signer_role": "party", "timestamp": int(t, 16),
                  "num_signatures": counts[aid]} for (v, aid, s), t in zip(party_pairs, party_times)]
    return {"chain_id": 8453, "rpc_host": rpc.host, "block": at, "registry": AGREEMENT_REGISTRY, "signatures": rows}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--inputs", required=True, type=Path, help="pinned inputs folder with SHA256SUMS")
    p.add_argument("--out", required=True, type=Path, help="folder for snapshot.json and agreements.json")
    p.add_argument("--block", default="finalized", help="Ethereum block number or tag (default: finalized)")
    p.add_argument("--base-block", default="finalized", help="Base block number or tag (default: finalized)")
    p.add_argument("--agreements", default=DEFAULT_AGREEMENTS, help="governors.country agreements.json (URL or file)")
    p.add_argument("--env", type=Path, default=REPO / "airdrop" / ".env", help="file with RPC_URL (default: airdrop/.env)")
    args = p.parse_args()

    pinned = verified_inputs(args.inputs)
    catalog = json.loads((args.inputs / "vault-catalog.json").read_text(encoding="utf-8"))
    principal = json.loads((args.inputs / "current-vault-principal.json").read_text(encoding="utf-8"))
    eligibility = json.loads((args.inputs / "current-eligibility.json").read_text(encoding="utf-8"))
    runtime = {v["runtime_keccak256"] for v in principal["vaults"]}
    if len(runtime) != 1:
        raise SystemExit("the audit lists more than one vault runtime")

    eth_url = os.environ.get("ETH_RPC_URL") or env_value(args.env, "RPC_URL")
    if not eth_url:
        raise SystemExit(f"set ETH_RPC_URL or RPC_URL in {args.env}")
    base_url = os.environ.get("BASE_RPC_URL") or base_url_from(eth_url)
    eth = bl.Rpc(eth_url, "ethereum", batch_size=50, workers=6)
    base = bl.Rpc(base_url, "base", batch_size=50, workers=4)

    args.out.mkdir(parents=True, exist_ok=True)
    ethereum = collect_ethereum(eth, catalog, runtime.pop(), args.block)

    website, website_meta = load_agreements(args.agreements, args.out / "agreements.json")
    listed = {v["vault"].lower(): v for v in catalog["vaults"]}
    audited = {v["vault_address"].lower(): v for v in eligibility["vaults"]}
    watches = {}
    for vault in ethereum["vaults"]:
        entry = listed.get(vault)
        if entry is None:
            continue
        row = audited.get(vault)
        if row and row["accepted_agreement_ids"]:
            continue
        validator = entry["validator"].lower()
        ids = {website.get(validator), (entry.get("agreement") or {}).get("id"), (row or {}).get("current_website_agreement_id")}
        ids = sorted(i.lower() for i in ids if i)
        if ids:
            watches[vault] = {"validator": validator, "ids": ids}
    chain_base = collect_base(base, watches, args.base_block)

    snapshot = {
        "schema": "smooth-epos-chain-snapshot/v1",
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "inputs_sha256": pinned,
        "ethereum": ethereum,
        "base": chain_base,
        "agreements_website": website_meta,
        "website_agreement_ids": website,
    }
    path = args.out / "snapshot.json"
    path.write_text(json.dumps(snapshot, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    sums = "".join(f"{hashlib.sha256((args.out / n).read_bytes()).hexdigest()}  {n}\n" for n in ("agreements.json", "snapshot.json"))
    (args.out / "SHA256SUMS").write_text(sums, encoding="utf-8")
    print(f"wrote {path} ({eth.requests} Ethereum and {base.requests} Base requests)", file=sys.stderr)


if __name__ == "__main__":
    main()
