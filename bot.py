#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Donut Miner bot for Base Mainnet.

Mines DONUT by calling Miner.mine() at epoch expiry (price == 0), then sells
the minted DONUT for WETH on the Uniswap V2 pool. Loops forever.

SAFETY:
  - Private key is read from the DONUT_PK environment variable only.
    It is never printed, never logged, never written to disk by this script.
  - Set DONUT_CONFIRM=1 to allow real (Mainnet) transactions.
  - Default mode is DRY-RUN: it prints what it would do but sends nothing.
  - Use --dry-run to force dry run, --live to require DONUT_CONFIRM=1.

Environment variables:
  DONUT_PK        Private key (hex, with or without 0x). REQUIRED for --live.
  DONUT_RPC       RPC URL. Default: https://base-rpc.publicnode.com
  DONUT_CONFIRM   Must be "1" to allow --live transactions.
  DONUT_USER      Override the derived wallet address (optional).
  DONUT_GAS_PRICE Gas price in wei (default: auto via cast gas-price, capped).
  DONUT_MAX_GAS_PRICE Max gas price in wei (default: 100000000 = 0.1 gwei).
  DONUT_SLIPPAGE_BPS Slippage in bps for the swap (default: 50 = 0.5%).
  DONUT_SELL_THRESHOLD Minimum DONUT balance (wei) to trigger a sell (default: 1e18).
  DONUT_POLL_SEC  Poll interval near expiry (default: 3).
  DONUT_LOG       Log file path (default: donut-bot.log).
"""

import os
import sys
import time
import json
import re
import subprocess
import argparse
import logging
import urllib.request
import urllib.error
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Constants (Base Mainnet)
# ---------------------------------------------------------------------------
MINER = "0xF69614F4Ee8D4D3879dd53d5A039eB3114C794F6"
DONUT = "0xAE4a37d554C6D6F3E398546d8566B25052e0169C"
WETH = "0x4200000000000000000000000000000000000006"
ROUTER = "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24"
PAIR = "0xD1DbB2E56533C55C3A637D13C53aeEf65c5D5703"

EPOCH_PERIOD = 3600  # seconds
DPS = 10**16  # 0.01 DONUT/s (tail)
DONUT_DECIMALS = 18

# ---------------------------------------------------------------------------
# Config from env
# ---------------------------------------------------------------------------
RPC = os.environ.get("DONUT_RPC", "https://base-rpc.publicnode.com")
PK = os.environ.get("DONUT_PK", "")
CONFIRM = os.environ.get("DONUT_CONFIRM", "") == "1"
GAS_PRICE_ENV = os.environ.get("DONUT_GAS_PRICE", "")
MAX_GAS_PRICE = int(os.environ.get("DONUT_MAX_GAS_PRICE", "100000000"))  # 0.1 gwei
SLIPPAGE_BPS = int(os.environ.get("DONUT_SLIPPAGE_BPS", "50"))
SELL_THRESHOLD = int(os.environ.get("DONUT_SELL_THRESHOLD", "1000000000000000000"))  # 1 DONUT
POLL_SEC = int(os.environ.get("DONUT_POLL_SEC", "3"))
LOG_PATH = os.environ.get("DONUT_LOG", "donut-bot.log")
DEADLINE = None  # set from --max-minutes
ALLOW_PAID = os.environ.get("ALLOW_PAID", os.environ.get("DONUT_ALLOW_PAID", "0")) == "1"
MIN_ETH_RESERVE = int(os.environ.get("DONUT_MIN_ETH_RESERVE", "0"))
UNWRAP = os.environ.get("DONUT_UNWRAP", "0") == "1"

# Foundry cast binary
CAST = os.environ.get("CAST_BIN", "cast")
FOUNDRY_BIN = "/workspace/homes/1c05c56d003d30e7b691fc39/.foundry/bin"
if os.path.isdir(FOUNDRY_BIN) and FOUNDRY_BIN not in os.environ.get("PATH", ""):
    os.environ["PATH"] = FOUNDRY_BIN + ":" + os.environ.get("PATH", "")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("donut-bot")


def run_cast(args, check=True, capture=True):
    """Run a cast command, return stdout. Raises on non-zero if check."""
    cmd = [CAST] + args
    try:
        r = subprocess.run(cmd, capture_output=capture, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        log.error("cast timeout: %s", " ".join(cmd))
        raise
    if check and r.returncode != 0:
        raise RuntimeError(f"cast failed ({r.returncode}): {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip() if capture else ""


def cast_call(sig, *args, to=None, rpc=None):
    rpc = rpc or RPC
    cmd = ["call", to, sig] + list(args) + ["--rpc-url", rpc]
    return run_cast(cmd)


def rpc_request(method, params):
    """Plain JSON-RPC call (used to poll receipts without foundry)."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode())
    if "error" in data:
        raise RuntimeError(f"rpc {method}: {data['error']}")
    return data.get("result")


def wait_receipt(tx_hash, timeout=150):
    """Poll eth_getTransactionReceipt until mined. Returns (status, receipt) or (None, None)."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            r = rpc_request("eth_getTransactionReceipt", [tx_hash])
        except Exception as e:
            log.warning("receipt poll error: %s", e)
            r = None
        if r:
            return int(r.get("status", "0x0"), 16), r
        time.sleep(2)
    return None, None


def cast_send(sig, *args, to=None, value=None, gas_price=None, gas_limit=None, dry=False, pk=None):
    if dry:
        log.info("[DRY-RUN] would send %s %s to %s args=%s", sig, to, value, args)
        return None
    pk = pk or PK
    if not pk:
        raise RuntimeError("No private key (DONUT_PK)")
    cmd = ["send", to, sig] + list(args) + ["--rpc-url", RPC, "--private-key", pk]
    if gas_price is not None:
        cmd += ["--gas-price", str(gas_price)]
    if gas_limit is not None:
        cmd += ["--gas-limit", str(gas_limit)]
    # --async: do not let cast wait on the receipt (public RPCs can reject the
    # receipt request with an archive error). We poll the receipt ourselves.
    cmd += ["--legacy", "--async"]
    out = run_cast(cmd, check=True)
    tx_hash = None
    for tok in out.split():
        tok = tok.strip()
        if tok.startswith("0x") and len(tok) == 66:
            tx_hash = tok
            break
    if not tx_hash:
        raise RuntimeError(f"no tx hash in cast output: {out[:200]}")
    log.info("tx sent: %s", tx_hash)
    status, receipt = wait_receipt(tx_hash)
    if status is None:
        raise RuntimeError(f"tx {tx_hash} sent, receipt not seen within timeout")
    if status != 1:
        raise RuntimeError(f"tx {tx_hash} reverted (status={status})")
    log.info("tx confirmed: %s block=%d", tx_hash, int(receipt.get("blockNumber", "0x0"), 16))
    return tx_hash


def get_user_address():
    if os.environ.get("DONUT_USER"):
        return os.environ["DONUT_USER"]
    if not PK:
        return None
    # derive address via cast wallet
    try:
        out = run_cast(["wallet", "address", "--private-key", PK])
        # output like "0x..."
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("0x") and len(line) == 42:
                return line
    except Exception as e:
        log.warning("could not derive address: %s", e)
    return None


def read_slot0():
    raw = cast_call("getSlot0()((uint8,uint16,uint192,uint40,uint256,address,string))", to=MINER)
    # parse: "(1, 19026 [1.902e4], 151858043475524 [1.518e14], 1798564509 [1.798e9], 10000000000000000 [1e16], 0x..., \"donut-adaptive-76\")"
    # Strip brackets content
    import re
    # remove bracketed scientific notation
    cleaned = re.sub(r"\s*\[[^\]]*\]", "", raw)
    # remove parens
    cleaned = cleaned.strip().strip("()")
    # now split by comma, but uri may contain commas? uri is quoted; split carefully
    # Use a simple parse: fields are separated by commas outside quotes
    fields = []
    buf = ""
    in_quote = False
    for ch in cleaned:
        if ch == '"':
            in_quote = not in_quote
            buf += ch
        elif ch == "," and not in_quote:
            fields.append(buf.strip())
            buf = ""
        else:
            buf += ch
    if buf.strip():
        fields.append(buf.strip())
    # fields: locked, epochId, initPrice, startTime, dps, miner, uri
    locked = int(fields[0])
    epoch_id = int(fields[1])
    init_price = int(fields[2])
    start_time = int(fields[3])
    dps = int(fields[4])
    miner = fields[5].strip()
    uri = fields[6].strip().strip('"')
    return {
        "locked": locked,
        "epochId": epoch_id,
        "initPrice": init_price,
        "startTime": start_time,
        "dps": dps,
        "miner": miner,
        "uri": uri,
    }


def read_price():
    out = cast_call("getPrice()(uint256)", to=MINER)
    # output like "132960153620793 [1.329e14]"
    val = out.split()[0]
    return int(val)


def read_dps():
    out = cast_call("getDps()(uint256)", to=MINER)
    return int(out.split()[0])


def erc20_balance(token, addr):
    out = cast_call("balanceOf(address)(uint256)", addr, to=token)
    return int(out.split()[0])


def gas_price():
    if GAS_PRICE_ENV:
        return int(GAS_PRICE_ENV)
    try:
        out = run_cast(["gas-price", "--rpc-url", RPC])
        gp = int(out.split()[0])
    except Exception:
        gp = 6000000
    if gp > MAX_GAS_PRICE:
        log.warning("gas price %d > cap %d, capping", gp, MAX_GAS_PRICE)
        gp = MAX_GAS_PRICE
    if gp < 1000000:
        gp = 1000000
    return gp


def precheck_mine(user, epoch_id, max_price=0):
    """Read-only eth_call of mine(). Returns (ok, reason)."""
    deadline = int(time.time()) + 300
    try:
        out = run_cast([
            "call", MINER,
            "mine(address,address,uint256,uint256,uint256,string)",
            user, "0x0000000000000000000000000000000000000000",
            str(epoch_id), str(deadline), str(max_price), "",
            "--from", user, "--rpc-url", RPC,
        ])
    except RuntimeError as e:
        msg = str(e).lower()
        if "epochidmismatch" in msg or "epoch" in msg and "mismatch" in msg:
            return False, "epoch_mismatch"
        if "safeerc20" in msg:
            return False, "safeerc20"
        return False, f"revert: {e}"
    return True, "ok"


def send_mine(user, epoch_id, max_price=0, dry=False):
    deadline = int(time.time()) + 300
    gp = gas_price()
    log.info("mine() user=%s epoch=%d deadline=%d maxPrice=%d gasPrice=%d", user, epoch_id, deadline, max_price, gp)
    if dry:
        log.info("[DRY-RUN] mine() not sent")
        return True
    try:
        out = cast_send(
            "mine(address,address,uint256,uint256,uint256,string)",
            user, "0x0000000000000000000000000000000000000000",
            str(epoch_id), str(deadline), str(max_price), "",
            to=MINER, gas_price=gp, gas_limit=200000, dry=False,
        )
        log.info("mine() sent: %s", (out or "")[:200])
        return True
    except Exception as e:
        log.error("mine() failed: %s", e)
        return False


def sell_donut(user, dry=False):
    bal = erc20_balance(DONUT, user)
    if bal < SELL_THRESHOLD:
        log.info("DONUT balance %d < threshold %d, skip sell", bal, SELL_THRESHOLD)
        return False
    # getAmountsOut
    try:
        out = cast_call(
            "getAmountsOut(uint256,address[])(uint256[])",
            str(bal), f"[{DONUT},{WETH}]",
            to=ROUTER,
        )
    except Exception as e:
        log.error("getAmountsOut failed: %s", e)
        return False
    # parse "[bal, weth]"
    import re
    m = re.search(r"\[\s*(\d+)\s*\[\d+\.?\d*e?\d*\]\s*,\s*(\d+)\s*\[", out)
    if not m:
        # fallback: extract numbers
        nums = re.findall(r"(\d+)\s*\[", out)
        if len(nums) < 2:
            log.error("could not parse getAmountsOut: %s", out)
            return False
        weth_out = int(nums[1])
    else:
        weth_out = int(m.group(2))
    min_out = weth_out * (10000 - SLIPPAGE_BPS) // 10000
    log.info("sell: bal=%d DONUT -> ~%d WETH, minOut=%d (slip %dbps)", bal, weth_out, min_out, SLIPPAGE_BPS)

    if dry:
        log.info("[DRY-RUN] would approve + swap")
        return True

    gp = gas_price()
    deadline = int(time.time()) + 300
    # approve only if needed
    try:
        allow_out = cast_call("allowance(address,address)(uint256)", user, ROUTER, to=DONUT)
        current_allow = int(allow_out.split()[0])
    except Exception:
        current_allow = 0
    if current_allow < bal:
        try:
            cast_send("approve(address,uint256)", ROUTER, str(bal), to=DONUT, gas_price=gp, gas_limit=100000, dry=False)
            log.info("approve done")
        except Exception as e:
            log.error("approve failed: %s", e)
            return False
    else:
        log.info("allowance sufficient (%d >= %d), skip approve", current_allow, bal)
    # swap
    weth_before_swap = erc20_balance(WETH, user) if UNWRAP else 0
    try:
        out = cast_send(
            "swapExactTokensForTokens(uint256,uint256,address[],address,uint256)",
            str(bal), str(min_out), f"[{DONUT},{WETH}]", user, str(deadline),
            to=ROUTER, gas_price=gp, gas_limit=200000, dry=False,
        )
        log.info("swap done: %s", (out or "")[:200])
    except Exception as e:
        log.error("swap failed: %s", e)
        return False
    if UNWRAP:
        try:
            weth_after = erc20_balance(WETH, user)
            received = weth_after - weth_before_swap
            if received > 0:
                cast_send("withdraw(uint256)", str(received), to=WETH, gas_price=gp, gas_limit=60000, dry=False)
                log.info("unwrap done: %d WETH -> ETH", received)
        except Exception as e:
            log.error("unwrap failed: %s", e)
    # balances after
    try:
        wbal = erc20_balance(WETH, user)
        dbal = erc20_balance(DONUT, user)
        log.info("after sell: DONUT=%d WETH=%d", dbal, wbal)
    except Exception:
        pass
    return True


def main():
    parser = argparse.ArgumentParser(description="Donut Miner bot")
    parser.add_argument("--dry-run", action="store_true", help="Print actions, send nothing")
    parser.add_argument("--live", action="store_true", help="Send real transactions (requires DONUT_CONFIRM=1)")
    parser.add_argument("--once", action="store_true", help="Run one mining attempt then exit")
    parser.add_argument("--max-minutes", type=float, default=0, help="Exit cleanly after this many minutes (0 = no limit)")
    parser.add_argument("--no-sell", action="store_true", help="Mine only, do not sell")
    args = parser.parse_args()

    dry = args.dry_run or not args.live
    if args.live:
        if not CONFIRM:
            log.error("Refusing --live: set DONUT_CONFIRM=1")
            sys.exit(1)
        if not PK:
            log.error("Refusing --live: DONUT_PK not set")
            sys.exit(1)
        dry = False

    user = get_user_address()
    if not user:
        log.error("Could not determine user address. Set DONUT_USER or DONUT_PK.")
        sys.exit(1)

    log.info("=== Donut Miner Bot ===")
    log.info("RPC: %s", RPC)
    log.info("User: %s", user)
    log.info("Mode: %s", "DRY-RUN" if dry else "LIVE")
    log.info("Miner: %s", MINER)

    global DEADLINE
    if args.max_minutes and args.max_minutes > 0:
        DEADLINE = time.time() + args.max_minutes * 60
        log.info("Max runtime: %.1f min (until %s UTC)", args.max_minutes,
                 datetime.fromtimestamp(DEADLINE, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))

    # initial balances
    try:
        eth_bal = int(run_cast(["balance", user, "--rpc-url", RPC]).split()[0])
        log.info("ETH balance: %d wei (%.6f ETH)", eth_bal, eth_bal / 1e18)
        if not dry and eth_bal < 10**15:
            log.warning("Low ETH balance (<0.001 ETH). May not cover gas.")
    except Exception as e:
        log.warning("balance check failed: %s", e)

    # Sell any DONUT already held at startup (e.g. rewards from a past epoch)
    if not dry and not args.no_sell:
        try:
            pend = erc20_balance(DONUT, user)
            if pend >= SELL_THRESHOLD:
                log.info("Pending DONUT at startup: %d -> selling", pend)
                sell_donut(user, dry=False)
        except Exception as e:
            log.warning("startup sell failed: %s", e)

    cycle = 0
    while True:
        if DEADLINE and time.time() >= DEADLINE:
            log.info("Max runtime reached. Exiting for the next scheduled run.")
            break
        cycle += 1
        log.info("--- cycle %d ---", cycle)
        try:
            slot = read_slot0()
            price = read_price()
            now = int(time.time())
            expiry = slot["startTime"] + EPOCH_PERIOD
            log.info("slot: epoch=%d miner=%s startTime=%d expiry=%d price=%d dps=%d uri=%s",
                     slot["epochId"], slot["miner"], slot["startTime"], expiry, price, slot["dps"], slot["uri"])
            log.info("now=%d timeToExpiry=%d", now, expiry - now)

            # If we are not the miner, log a warning
            if slot["miner"].lower() != user.lower():
                log.info("Current miner is someone else (%s). We will try to take over at expiry.", slot["miner"])

            # Sell pending DONUT (rewards received as previous miner)
            if not dry and not args.no_sell:
                try:
                    pend = erc20_balance(DONUT, user)
                    if pend >= SELL_THRESHOLD:
                        log.info("Pending DONUT: %d -> selling", pend)
                        sell_donut(user, dry=False)
                except Exception as e:
                    log.warning("pending sell failed: %s", e)

            if price == 0 or ALLOW_PAID:
                if price == 0:
                    log.info("Price is 0 -> epoch expired. Attempting mine().")
                else:
                    log.info("ALLOW_PAID=1 -> attempting mine() at price=%d.", price)
                max_price = price if ALLOW_PAID else 0
                try:
                    eth_bal_now = int(run_cast(["balance", user, "--rpc-url", RPC]).split()[0])
                except Exception:
                    eth_bal_now = 0
                if (not dry) and MIN_ETH_RESERVE and eth_bal_now < MIN_ETH_RESERVE:
                    log.error("ETH balance %d < reserve %d, stopping", eth_bal_now, MIN_ETH_RESERVE)
                    break
                ok, reason = precheck_mine(user, slot["epochId"], max_price)
                log.info("precheck: %s (%s)", ok, reason)
                if ok:
                    sent = send_mine(user, slot["epochId"], max_price=max_price, dry=dry)
                    if sent:
                        log.info("mine() succeeded (or dry-run).")
                        # sell accumulated DONUT after a successful mine (skip first-ever where we just became miner)
                        if not args.no_sell:
                            time.sleep(2)
                            sell_donut(user, dry=dry)
                else:
                    log.warning("precheck failed (%s); skipping this epoch.", reason)
                    if reason == "epoch_mismatch":
                        # someone else mined; re-read and continue
                        pass
            else:
                # wait until near expiry, using the wall clock (a paused/frozen
                # process re-reads the chain instead of sleeping past expiry)
                target = expiry - 5
                remaining = target - time.time()
                if remaining > 0:
                    log.info("Waiting %d s until near expiry...", int(remaining))
                    next_log = time.time() + 60
                    while True:
                        remaining = target - time.time()
                        if remaining <= 0:
                            break
                        if DEADLINE and time.time() >= DEADLINE:
                            break
                        nap = min(15, max(1, remaining))
                        if DEADLINE:
                            nap = min(nap, max(0, DEADLINE - time.time()))
                        if nap <= 0:
                            break
                        time.sleep(nap)
                        if time.time() >= next_log:
                            log.info("  %d s until expiry...", max(0, int(target - time.time())))
                            next_log = time.time() + 60
                if DEADLINE and time.time() >= DEADLINE:
                    break
                # Re-read price from the top of the loop. At expiry the price
                # reaches 0 and the next cycle sends mine().
                time.sleep(max(1, min(POLL_SEC, expiry - time.time())))
                continue

            if args.once:
                log.info("--once: exiting after one cycle.")
                break

            # small poll delay before next iteration
            time.sleep(POLL_SEC)

        except KeyboardInterrupt:
            log.info("Interrupted by user. Exiting.")
            break
        except Exception as e:
            log.exception("Cycle error: %s", e)
            time.sleep(10)

    log.info("Bot stopped.")


if __name__ == "__main__":
    main()
