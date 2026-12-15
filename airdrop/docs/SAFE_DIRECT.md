# Paying directly from the Safe, without the airdrop contract

This is the second way to pay a list. Instead of deploying `CommittedBatchAirdrop` and letting an
operator wallet send pre-committed batches, the supply-reserve Safe sends the tokens itself. Each
Safe transaction carries a batch of ordinary token transfers, and the Safe's signers check and
sign every batch.

Use it when the signers want to approve each payment batch themselves, for example for a first
distribution to a few thousand wallets. There is nothing to deploy and no operator wallet, but
every batch is one more Safe transaction to check and sign. For very long lists the contract is
less work for the signers; see `docs/DESIGN.md`.

## How it works

- A batch is a list of `transfer(recipient, amount)` calls on the token, sent by the Safe.
- The Safe web app bundles such a list into one Safe transaction using Safe's official
  **MultiSendCallOnly** contract (it can only make plain calls, never change the Safe). All
  transfers in the transaction happen, or none do.
- `tools/safe_batch.py build` prepares exactly the transaction the Safe web app will create from
  the list, and computes the three numbers a signer checks:
  - the **domain hash**, which identifies this Safe on this chain (it is the same for every
    transaction of the Safe);
  - the **message hash**, a fingerprint of this transaction's content: target, call data,
    operation and nonce;
  - the **Safe transaction hash**, which combines the two. This is what the owners' signatures
    cover. The Safe web app shows it; a hardware wallet shows the domain hash and message hash
    while signing.
- If any address, amount, the order of the transfers, or the nonce differs from the prepared
  file, all three numbers you compare will differ. Signers never have to read thousands of rows on
  a small screen; they compare three short values with the signing sheet, and anyone can
  recompute those values from the published list.

## Step 1. Choose the recipients of this batch

```bash
./airdrop.py select-batch --input <full list>.csv --out-dir runs/batch-1-selection \
    --budget <largest total in whole tokens> \
    --include 0xAddressThatMustBeInThisBatch \
    --hold <addresses to keep out for now>.txt \
    --paid runs/<an earlier batch>/recipients.csv
```

Every recipient is paid its full amount or not at all. The default strategy, `smallest-first`,
fills the budget with the smallest amounts first, so a batch reaches as many recipients as
possible; `largest-first` and `input` (file order) are the alternatives. `--include` puts an
address in the batch whatever its size, `--hold` keeps addresses out without dropping them from
the list, and `--paid` removes recipients an earlier batch already paid (the tool stops if a paid
amount differs from the list). The tool writes `selected.csv` (the batch), `remaining.csv`
(everyone else, including held addresses) and `selection.json` (inputs, their SHA-256 and the
totals).

### A random mix of sizes

`--strategy random` draws a batch that mixes wallet sizes instead of taking the smallest first:
a few large wallets, a few medium ones, and many small ones, with smaller wallets more likely to be
drawn.

```bash
./airdrop.py select-batch --input <full list>.csv --out-dir runs/batch-1-selection \
    --budget <largest total> --strategy random --seed <announced block hash> \
    --large-count 1 --medium-count 5 [--small-count N]
```

Wallets are grouped by amount: large from `--large-from` (default 10,000,000 tokens), medium from
`--medium-from` (default 100,000 tokens), small below that. `--large-to` sets an upper limit for
the draw: wallets at or above it are not drawn and stay for a later batch. Large and medium wallets are drawn with
equal chances. Small wallets are drawn with a chance proportional to 1/amount (`--small-weight`
changes this to `inverse-sqrt`, `inverse-square` or `uniform`), until `--small-count`, the budget
or `--max-recipients` is reached. A drawn wallet that would exceed the budget is skipped. Every
draw, selected or skipped, is written to `draws.csv`, and `selection.json` records the seed and the
tier settings.

The draw is a deterministic function of the seed and the list, so anyone can repeat it. That only
means something if nobody could pick the seed after seeing the list. Announce in advance which
future Ethereum block's hash will be the seed, and use that hash. A block two or three ahead of
the announcement is enough; wait a block or two after it appears before reading its hash. `--include` addresses are listed
separately in `selection.json` as required addresses and do not take part in the draw.

## Step 2. Prepare the Safe transactions

The tool needs to know which Safe pays and which token it sends; they come from `--safe` and
`--token`, or from `RESERVE_ADDRESS` and `TOKEN_ADDRESS` in `.env`. With an RPC endpoint
(`--rpc-url`, or `RPC_URL` in `.env`) it reads everything else from the Safe contract:

```bash
./airdrop.py safe-batch build --input runs/batch-1-selection/selected.csv --out-dir runs/safe-batch-1 \
    --safe 0xReserveSafe --token 0xToken --rpc-url <endpoint>
```

Why those values matter: the transfers themselves only need the token address, but the three hashes
the signers compare depend on the Safe. The domain hash covers the chain id and the Safe's address.
The message hash covers the target contract, which is the MultiSendCallOnly contract for the Safe's
version, and the nonce. If any of these differs from what the Safe web app uses, the hashes will not
match and the signers must not sign.

The version and chain id read from the chain are always right. The nonce read from the chain is
the Safe's next *executed* nonce. If other transactions are already waiting in the Safe web app's
queue, pass `--nonce` with the next free nonce shown there. Passing `--safe-version`, `--nonce` and
`--chain-id` together builds without any RPC; with an RPC they are checked against the Safe.
`--label` is only a name shown in the Transaction Builder and on the signing sheet.

`--no-nonce` builds files that do not depend on where the transactions land in the queue, for a
record that stays correct whatever is proposed first. Folder names and Transaction Builder text
carry no nonce, and the message hash and Safe transaction hash are not computed, because they
depend on the nonce the Safe web app assigns. After proposing, read them from the queue with
`safe-batch show`, or compute them for one folder with
`safe-batch hash --safe-transaction <folder>/safe-transaction.json --nonce <assigned nonce>`.
The transfers, call data and Transaction Builder calls are the same as with a nonce.

**Tokens other than ONE:** amounts are read and shown with 18 decimals unless
you pass `--decimals`.
- For USDT (6 decimals), pass `--decimals 6`, with `--amount-unit one` for
  amounts in whole tokens (such as `40546.86`), or `--amount-unit atto` for
  amounts already in the token's smallest unit.
- When the build reads the chain, it checks `--decimals` against the token. It
  records the value in `manifest.json`, and `verify --rpc-url` checks it again.
- `recipients.csv` then names its amount column `amount_smallest_unit` instead
  of `amount_atto`.
- `hash --decimals N` shows a decoded transaction's amounts in whole tokens.
- `show`, `diff` and `crosscheck` compare against the ONE migration snapshot,
  so they are for ONE only.

Useful options: `--max-transfers N` (transfers per Safe transaction, default 300, at most 450),
`--first-transfers N` (make the first transaction small, as a pilot, before the large ones),
`--expect-total` and `--expect-count` (stop unless the list matches what you expect). The list
order is kept, so `--include` addresses from step 1 land in the first transaction.

Any list with an address and an amount column works. The claim portal's confirmed-wallets export
(`db/ops/confirmed-wallets.sh --csv`) also works, with `--address-column address --amount-column
wallet_allocation_atto`, but `build` (like `select-batch` and the contract `build`) recognises it by
its `decision` and `wallet_status` columns and pays it only if every row is `approved` and
`pending`. Export it with `--decision approved --wallet pending`; an unfiltered or older export
stops the build at the first unreviewed, rejected, blocked or already-paid wallet. The portal's
vault-shares export is refused here; it goes to `vault-batch`. Lists without those columns are read
as always.

Output:

```text
runs/safe-batch-1/SIGNING-SHEET.md             every value a signer compares, per transaction
runs/safe-batch-1/manifest.json                parameters, input hashes, per-transaction hashes
runs/safe-batch-1/recipients.csv               the whole batch, in payment order
runs/safe-batch-1/tx-01-nonce-42/transaction-builder.json   import into the Transaction Builder
runs/safe-batch-1/tx-01-nonce-42/safe-transaction.json      the exact Safe transaction and hashes
runs/safe-batch-1/tx-01-nonce-42/recipients.csv             who this transaction pays
runs/safe-batch-1/tx-02-nonce-43/...
```

## Step 3. A second person verifies the files

```bash
./airdrop.py safe-batch verify --out-dir runs/safe-batch-1                       # offline
./airdrop.py safe-batch verify --out-dir runs/safe-batch-1 --rpc-url <endpoint>  # plus the chain
```

Offline, it rebuilds every transaction and hash from `recipients.csv` alone and compares them with
every file, including the Transaction Builder files and their checksums. With `--rpc-url` it also
checks that the Safe reports the expected version, shows its owners, threshold and current nonce,
that the MultiSendCallOnly address holds Safe's official code, that the token has the decimals the
build recorded (18 unless built with `--decimals`) and the Safe holds enough for the transactions
still to send, and which recipients (if any) are contracts on this chain.

Independently, check that the batch total and count are what the accounting pipeline expects.

## Step 4. Propose each transaction in the Safe web app

For each `tx-NN-nonce-M` folder, in nonce order:

1. Open the Safe, then Apps, then **Transaction Builder**.
2. Drag `transaction-builder.json` into it (or use "choose a file"). It should list the expected
   number of `transfer` calls and show no checksum warning.
3. Create the batch and send it. In the review screen, set the nonce to the one on the signing
   sheet if the app proposes a different one.
4. Before signing, compare with the signing sheet: the target (`to`) is the MultiSendCallOnly
   address, the operation is a delegate call, the nonce, and the hashes shown under the
   transaction details.
5. Sign. The hardware wallet shows a domain hash and a message hash; both must equal the sheet.

A transaction with a single transfer is created by the Safe web app as a direct call to the token
instead of a MultiSendCallOnly batch; the sheet already shows the matching values.

## Step 5. The other signers confirm and sign

Each signer opens the queued transaction and compares its nonce and Safe transaction hash with the
signing sheet, and the hashes on the hardware wallet screen before approving.

To review every wallet and amount without trusting the prepared files, list what is actually in
the Safe's queue:

```bash
./airdrop.py safe-batch show --safe 0xReserveSafe --token 0xToken \
    --snapshot snapshot-20260911.csv --out queued.csv [--compare payment-list.csv]
```

Proposed Safe transactions are not on-chain until executed; the Safe web app stores them in Safe's
Transaction Service, and `show` reads them from there. It does not rely on the service's decoding:
it decodes the raw call data itself and recomputes each Safe transaction hash from it, so the list
is exactly what that hash (and the owners' signatures) covers. It fails if any call is not a plain
transfer of `--token`, if a transfer is not delegated through an official MultiSendCallOnly, if the
transaction pays a gas refund, or if an address is paid twice.

It also reads every other transaction of the Safe, executed or queued, and fails if a recipient was
already paid by an executed transaction or is paid by another proposal still in the queue. A
failed execution does not count, and nor do stale proposals at nonces the Safe has already used.
This is `crosscheck`'s second and third check, and it needs no files from us. With
`--full-snapshot harmony-airdrop-tracking/snapshot-20260911-full.csv` (a Git LFS file), `show` also
fails on any recipient that is an exchange wallet there, and counts the recipients by migration
stage (`deferred` for confirmed wallets, `initial` for the initial distribution).

It writes two files:

- `queued.csv` has exactly the reviewers' five columns,
  `one1_address,eth_address,migration_balance,last_signed,last_inbound`, one row per transfer in
  payment order. `migration_balance` is the amount the transaction pays, truncated to whole ONE as
  the reviewers asked. It is deliberately not called `total_balance`, which everywhere in these
  repositories means the whole entitlement, including self-stake and delegations that become
  validator-vault principal. The two dates come from `--snapshot`.
- `queued-details.csv` (or `--details PATH`) adds the nonce, the position in the transaction, the
  exact amount (in ONE and in the smallest unit), any earlier payment by an executed Safe
  transaction (`paid_before`), with `--full-snapshot` the snapshot's `snapshot_stage` and
  `snapshot_exchange`, the snapshot's `migration_balance` and a `check` column: `ok`, or why not
  (`differs from snapshot`, `not in snapshot`, `differs from list`, `not in list`).

`--snapshot` is `harmony-airdrop-tracking/snapshot-20260911.csv`: every address whose
whole entitlement is at least 1 ONE, in the same five columns, with `migration_balance` (the wallet
part of the entitlement) truncated the same way, so it is 0 for a payment under 1 ONE. Every
transfer must equal the wallet's `migration_balance` there to the whole ONE, so a row of
`queued.csv` is identical to that wallet's row in the snapshot. Because the snapshot has no
decimals, that check cannot see a difference smaller than 1 ONE; `--compare` with the batch's
`payment-list.csv` (or any list with address and amount columns) checks every amount exactly.
Snapshot files without a `migration_balance` column work for the dates only; their `total_balance`
is never compared with a payment.

By default `show` lists every transaction still queued; `--nonce 22-29` or `--safe-tx-hash` picks
some, and nonces of executed transactions work too, for checking afterwards. Without `--out` the
five columns go to standard output (`--format json` for JSON); the checks and hashes always go to
standard error. Compare the printed Safe transaction hashes with the Safe web app, and the domain
and message hashes with the hardware wallet screen.

When a queued payment is replaced by a corrected version, `diff` shows what changed between
the two, so a signer who approved the old list only has to check the difference:

```bash
./airdrop.py safe-batch diff --safe 0xReserveSafe --token 0xToken \
    --old old-queued-details.csv --old-nonce 39 --new 40
```

Each side is a CSV list, a Safe nonce, or a Safe transaction hash. Safe transactions are read from
the Safe Transaction Service, decoded from their raw data, and their hashes recomputed;
`--old-nonce` picks one transaction's rows from a `show` details file. If several proposals share
the new nonce, the one paying recipients of the old list is compared and the others are named.
The output lists the recipients in both with the same amount, and those removed, added or
changed, so the reviewer checks only the difference. It fails if anything was added or changed;
`--expect-removed ADDRESS` (repeatable) also makes it fail unless exactly those were removed.

### Checking a payment against its sheet, and against everything already paid

When the list comes from a spreadsheet (for example the confirmed-wallets sheet exported from the
claim portal), `crosscheck` checks the queued payment against that sheet and shows that nobody in
it has been paid already:

```bash
./airdrop.py safe-batch crosscheck --safe 0xReserveSafe --token 0xToken \
    --sheet ~/Downloads/confirmed.csv --exchange-wallets ~/Downloads/wallets-standardized.zip
```

- `--sheet` is the sheet saved as CSV: an `address` column and `migration_balance` (or `amount`,
  or `--amount-column NAME`) in ONE. A spreadsheet rounds what it exports, so each paid amount is
  compared at the decimals the sheet shows for it: `17788985.19` matches any amount from
  17,788,985.185 to 17,788,985.195 ONE. An amount with all 18 decimals has to match exactly.
- `--exchange-wallets` is harmony-migration's `exchanges/wallets-standardized`: the folder, or a
  .zip of it. Every exchange wallet is delivered manually, to the exchange, so none may appear in an
  airdrop. Each file must equal what the inventory's `summary.json` lists (SHA-256 and row count),
  so a missing or edited exchange file fails the check.
- `--exchange ID` (repeatable) is for a manual delivery to an exchange that takes it at its own
  wallets (`destination_mode` `same_address` in `summary.json`, such as `crypto-com`): that
  exchange's wallets may be paid, and every other exchange wallet and delivery address still fails.
  Naming any other kind of exchange stops the check.
- `--exclude FILE` (repeatable) adds another list of addresses that must not be paid, such as a
  batch's `hold.txt`: one address per line with `#` comments, or a CSV with an address column.
- By default the payment is every queued transaction that pays a wallet of the sheet;
  `--safe-tx-hash` (repeatable) picks it instead. Two proposals at one nonce that both pay
  wallets of the sheet must be told apart with `--safe-tx-hash`.

It reads all of the Safe's transactions from the Safe Transaction Service, decodes each one from
its raw data and recomputes its Safe transaction hash, then checks:

1. the payment pays exactly the sheet: every wallet in it, at its amount, and nobody else;
2. nobody in it received the token in an executed Safe transaction (the initial distribution
   batches, the exchange deliveries, tests, anything);
3. nobody in it is paid by another queued transaction;
4. nobody in it is an exchange wallet or an exchange's delivery address, except the wallets of the
   exchanges named with `--exchange`;
5. nobody in it is on an `--exclude` list.

It prints a report ending in `RESULT: PASS` or `RESULT: FAIL` (and exits with status 1), and writes
to `--out-dir` (default `./crosscheck`):

- `report.txt`: the printed report;
- `payment-vs-sheet.csv`: one row per wallet: what the transaction pays, what the sheet says, and
  a `check` column (`ok`, or every reason it is not);
- `completed-safe-transfers.csv`: every transfer the Safe has executed, with the nonce, execution
  time and Ethereum transaction hash. `known_as` names the exchange when the recipient is an
  exchange wallet or delivery address, so the manual exchange deliveries can be told apart;
- `queued-safe-transfers.csv`: the transfers of the other queued transactions.

A signer can also copy a transaction's raw data from the Safe web app into a file and run:

```bash
./airdrop.py safe-batch hash --safe 0xReserveSafe --chain-id 1 --nonce <nonce> \
    --to <MultiSendCallOnly address> --operation 1 --data-file data.hex --list-out decoded.csv
```

This recomputes the three hashes from the raw data, decodes every transfer (token, recipient,
amount), prints the count and total, and writes them to `decoded.csv` for comparison with the
published `recipients.csv` of that transaction.

**Do not sign if any value differs from the signing sheet.** The usual causes are a different
nonce (other transactions were queued first: rebuild with the right `--nonce`), or, in an offline
build, a `--safe-version` that does not match the Safe (the target address will differ: rebuild).

## Step 6. Execute, then confirm

Execute the transactions in nonce order. Each transfer to a new holder costs about 27,100 gas, so a
transaction of 300 transfers uses about 8.2 million gas and one of 450 about 12.2 million, below
Ethereum's per-transaction limit of 16,777,216.

Afterwards:

```bash
./airdrop.py safe-batch verify --out-dir runs/safe-batch-1 --rpc-url <endpoint> --balances
```

reports how many recipients now hold at least their amount. For the next batch, pass this batch's
`recipients.csv` to `select-batch --paid`, so nobody is paid twice and the tool confirms the amounts
still agree with the list.

## Official MultiSendCallOnly contracts

From [safe-global/safe-deployments](https://github.com/safe-global/safe-deployments); `verify
--rpc-url` compares the code at the address with the code hash below.

| Safe version | MultiSendCallOnly address | code hash |
|---|---|---|
| 1.3.0 | `0x40A2aCCbd92BCA938b02010E17A5b8929b49130D` (also `0xA1dabEF33b3B82c7814B6D82A79e50F4AC44102B` on some chains) | `0xa9865ac2d9c7a1591619b188c4d88167b50df6cc0c5327fcbd1c8c75f7c066ad` |
| 1.4.1 | `0x9641d764fc13c8B624c04430C7356C1C7C8102e2` | `0xecd5bd14a08c5d2122379900b2f272bdf107a7e92423c10dd5fe3254386c9939` |
| 1.5.0 | `0xA83c336B20401Af773B6219BA5027174338D1836` | `0xcdbdcec38d2f1c7d961b0029ff8416b7e86e9974d6f0e9c9580c7d17fcfb6663` |

## Exact rules, for anyone reimplementing the random draw

- Tiers: not drawn if amount >= large_to (when set), otherwise large if amount >= large_from,
  medium if amount >= medium_from, small otherwise (amounts in the smallest unit). Each tier's
  pool is every eligible wallet in it (not paid, held or required), sorted by lower-case address.
- Weights: 1 in the large and medium tiers. In the small tier, `10**80 // f(amount)` with f equal
  to 1, `isqrt(amount)`, `amount` or `amount**2` for `uniform`, `inverse-sqrt`, `inverse` and
  `inverse-square`.
- Tiers are drawn in the order large, medium, small. Draw k of a tier (k = 0, 1, 2, ...) computes
  r = the SHA-256 of the text `<seed>|<tier>|<k>` read as a big-endian integer, modulo the sum of
  the pool's current weights. The pick is the first pool entry whose running weight total is
  greater than r. It leaves the pool; it is selected if it fits the remaining budget and skipped
  otherwise.

## Exact rules, for anyone reimplementing the check

- Each transfer's call data is `transfer(address,uint256)`: selector `0xa9059cbb`, then the
  recipient and the amount as 32-byte words.
- MultiSendCallOnly's list packs each call as: operation (1 byte, 0 = call), target (20 bytes, the
  token), value (32 bytes, zero), data length (32 bytes), data. The Safe transaction's data is
  `multiSend(bytes)` (selector `0x8d80ff0a`) over that packed list.
- The Safe transaction is: to = MultiSendCallOnly, value 0, operation 1 (delegate call),
  safeTxGas 0, baseGas 0, gasPrice 0, gasToken and refundReceiver the zero address, and the nonce.
- Domain hash = keccak256(typeHash("EIP712Domain(uint256 chainId,address verifyingContract)"),
  chainId, Safe address). Message hash = keccak256 over the SafeTx type hash and the fields above,
  with the data replaced by its keccak256. Safe transaction hash = keccak256(0x19, 0x01, domain
  hash, message hash). These are the Safe contract's own rules (`getTransactionHash`) for versions
  1.3.0 and later.
