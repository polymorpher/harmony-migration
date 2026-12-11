#!/usr/bin/env node
// Replays a compute-quarter.py run with the claim portal's own estimate module
// (frontend/src/vault/compensation.ts) on the same snapshot, and compares each eligible
// vault's quarter-so-far allocation, governor fees and current share. It also records the
// portal's quarter-so-far for every depositor: the portal counts only credited balances
// for an account, so a planned starting deposit earns nothing for its delegator before
// the reserve funds it. Node 22.18+ runs the TypeScript module directly.
//
//   node crosscheck-portal.mjs --portal ~/git/harmony-claim-portal --inputs DIR --chain DIR --results DIR
import { readFileSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { parseArgs } from "node:util";

const { values: arg } = parseArgs({
  options: { portal: { type: "string" }, inputs: { type: "string" }, chain: { type: "string" }, results: { type: "string" } },
});
const portal = await import(resolve(arg.portal, "frontend/src/vault/compensation.ts"));
const json = (dir, name) => JSON.parse(readFileSync(join(dir, name), "utf8"));
const csv = (path) => {
  const [head, ...lines] = readFileSync(path, "utf8").trim().split("\n");
  const keys = head.split(",");
  return lines.map((line) => {
    const cells = [];
    let cur = "", quoted = false;
    for (const ch of line) {
      if (ch === '"') quoted = !quoted;
      else if (ch === "," && !quoted) { cells.push(cur); cur = ""; }
      else cur += ch;
    }
    cells.push(cur);
    return Object.fromEntries(keys.map((k, i) => [k, cells[i]]));
  });
};

const snap = json(arg.chain, "snapshot.json");
const catalog = json(arg.inputs, "vault-catalog.json");
const design = json(arg.inputs, "smooth-epos-inputs.json");
const vaults = csv(join(arg.results, "vaults.csv"));
const governors = csv(join(arg.results, "governors.csv"));
const depositors = csv(join(arg.results, "depositors.csv"));
const listed = new Map(catalog.vaults.map((v) => [v.vault.toLowerCase(), v]));
const startingDeposit = new Map(design.vaults.map((v) => [v.vault.toLowerCase(), BigInt(v.initial_deposit_atto)]));
const asOf = snap.ethereum.block.timestamp;
const quarter = portal.QUARTERS[0];

const logs = snap.ethereum.events.map((e) => {
  const base = { address: e.vault, blockNumber: BigInt(e.block), logIndex: e.log_index, eventName: e.event };
  if (e.event === "Deposit" || e.event === "Withdraw") return { ...base, args: { caller: e.caller, delegator: e.delegator, assets: BigInt(e.assets) } };
  if (e.event === "FeeUpdated") return { ...base, args: { previousFeeBps: e.previous_fee_bps, newFeeBps: e.new_fee_bps } };
  return { ...base, args: { previous: e.previous, next: e.next } };
});
const changes = portal.changesFromLogs(logs, catalog.reserve);
const time = (block) => snap.ethereum.headers[String(block)].timestamp;
const timed = changes.map((c) => ({ ...c, time: time(c.blockNumber) }));

const starting = new Map(vaults.map((v) => [v.vault, startingDeposit.get(v.vault) ?? 0n]));
const earnsFrom = new Map(vaults.filter((v) => v.earns_from_utc).map((v) => [v.vault, Date.parse(v.earns_from_utc) / 1000]));
const rule = JSON.parse(readFileSync(join(arg.results, "summary.json"), "utf8")).rule.prefunding;
if (rule !== "full" && rule !== "kept-in-program-to-end") throw new Error(`the portal has no --prefunding ${rule}`);
const plan = rule === "full"
  ? undefined
  : portal.startingPlan(timed.filter((c) => c.kind === "credit" || c.kind === "debit"), starting,
      { signed: new Set(earnsFrom.keys()), end: Math.min(asOf + 1, quarter.end) });
const state = portal.books(changes);
const now = vaults.map((v) => ({
  vault: v.vault,
  deposits: portal.counted(state.get(v.vault), starting.get(v.vault)),
  eligible: earnsFrom.has(v.vault) && earnsFrom.get(v.vault) <= asOf,
}));

// The CSVs round USDT down to 6 decimals and shares to 4 decimals of a percent.
let worst = { allocation_usdt: 0, governor_fee_usdt: 0, share_pct_points: 0 };
const rows = [];
const accounts = { positions: 0, python_usdt: 0, portal_usdt: 0, shown_over_1pct_low: 0, ratios: [] };
for (const v of vaults.filter((r) => r.eligible === "True")) {
  const entry = listed.get(v.vault);
  const input = {
    changes: timed.filter((c) => c.kind === "credit" || c.kind === "debit" || c.vault === v.vault),
    starting, earnsFrom, vault: v.vault, fallbackFee: Number(entry.commission_rate),
    initialGovernor: entry.governor, quarter, until: asOf, plan,
  };
  const got = portal.accrue(input);
  for (const d of depositors.filter((r) => r.vault === v.vault)) {
    const shown = portal.accrue({ ...input, account: d.depositor }).account;
    const mine = Number(d.accrued_usdt);
    accounts.positions++;
    accounts.python_usdt += mine;
    accounts.portal_usdt += shown;
    if (shown < mine * 0.99) accounts.shown_over_1pct_low++;
    if (mine > 0.01) accounts.ratios.push(shown / mine);
  }
  const est = portal.estimate(now, v.vault, portal.feeFraction(state.get(v.vault)?.feeBps ?? 0, entry.commission_rate));
  const allocation = Math.abs(got.vault - Number(v.accrued_usdt));
  let fees = 0;
  for (const [g, usdt] of got.governors) {
    const mine = governors.find((r) => r.vault === v.vault && r.governor === g);
    fees = Math.max(fees, Math.abs(usdt - Number(mine?.accrued_fee_usdt ?? 0)));
  }
  const share = Math.abs(est.share * 100 - Number(v.share_now_pct));
  worst = {
    allocation_usdt: Math.max(worst.allocation_usdt, allocation),
    governor_fee_usdt: Math.max(worst.governor_fee_usdt, fees),
    share_pct_points: Math.max(worst.share_pct_points, share),
  };
  rows.push({ vault: v.vault, portal_accrued_usdt: got.vault, python_accrued_usdt: Number(v.accrued_usdt), difference_usdt: allocation });
}
const ratios = accounts.ratios.sort((a, b) => a - b);
const accountSummary = {
  positions: accounts.positions,
  python_quarter_so_far_usdt: Number(accounts.python_usdt.toFixed(6)),
  portal_quarter_so_far_usdt: Number(accounts.portal_usdt.toFixed(6)),
  positions_shown_over_1pct_low: accounts.shown_over_1pct_low,
  median_portal_to_python_ratio: ratios.length ? Number(ratios[ratios.length >> 1].toFixed(4)) : null,
};
const out = {
  as_of_utc: new Date(asOf * 1000).toISOString(), compared_vaults: rows.length, max_absolute_difference: worst,
  accounts: accountSummary, vaults: rows,
};
writeFileSync(join(arg.results, "portal-crosscheck.json"), JSON.stringify(out, null, 1) + "\n");
console.log(JSON.stringify({ compared_vaults: rows.length, max_absolute_difference: worst, accounts: accountSummary }));
