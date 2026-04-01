#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CSV-based matching engine (Python 3.10, no third-party packages).

檔案說明
--------
1) board.csv
   欄位: stock_name,last_price,limit_up,limit_down  (整數)

2) order.csv
   欄位: team,stock_name,side,price,stock_qty[,ts]
        side ∈ {buy,sell}; 價格與數量為整數

可選(若提供就做資格審查)
3) account.csv
   欄位: team,money  (整數)

4) holdings.csv
   欄位: team,stock_name,stock_qty  (整數)

輸出
----
- trade_records.csv  : stock_name,buyer,seller,end_price,end_qty
- rejected_orders.csv: 原欄位 + reason

撮合規則(每檔獨立)
-------------------
A) 排序：
   - 買單：最高價優先；同價時 stock_qty 較小者優先，
     再比 ts(升冪，空字串視為最早)，再比原始行序。
   - 賣單：最高價優先；同價時同上。

B) 成交價：
   1. 若 buy_price >= sell_price → 以賣家開價成交
   2. 否則若 (sell_price - buy_price) ≤ 3% * sell_price →
      以兩價平均(四捨五入至整數)
   3. 否則 → 該對手無法成交，嘗試換更便宜的賣方

C) 部分成交允許；成交量 = min(買方剩餘, 賣方剩餘)
D) 價格需位於 [limit_down, limit_up]
E) 資格審查(若有對應 CSV)：
   - 買：money ≥ price * qty
   - 賣：持股 ≥ qty
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# =============================================================================
# Utility
# =============================================================================

def read_csv_rows(path: Path) -> List[Dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8-sig") as fh:
        rows = []
        for row in csv.DictReader(fh):
            clean = {}
            for k, v in row.items():
                kk = (k or "").lstrip("\ufeff").strip()
                vv = (v or "").strip()
                clean[kk] = vv
            rows.append(clean)
        return rows



def write_csv_dicts(
    path: Path, rows: List[Dict[str, str]], header: List[str]
) -> None:
    """Write dictionaries to a CSV file with the provided header order."""
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=header)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in header})


def parse_int(field: str, text: str) -> Tuple[Optional[int], Optional[str]]:
    """Parse an integer from text, returning (value, error_tag)."""
    try:
        return int(text), None
    except ValueError:
        return None, f"invalid_int:{field}"


def round_half_up(value: float) -> int:
    """Round half up to the nearest integer (not bankers' rounding)."""
    sign = 1 if value >= 0 else -1
    return int(math.floor(value * sign + 0.5)) * sign


# =============================================================================
# Loaders
# =============================================================================

def _parse_board_row(
    row: Dict[str, str], index: int
) -> Tuple[Optional[Dict[str, int]], Optional[str]]:
    stock_name = (row.get("stock_name") or "").strip()
    if stock_name == "":
        return None, f"board:row{index}:missing stock_name"

    def to_num(s: str) -> Optional[float]:
        s = (s or "").strip()
        if s == "":
            return None
        try:
            return float(s)
        except ValueError:
            return None

    last_price = to_num(row.get("last_price"))
    limit_up   = to_num(row.get("limit_up"))
    limit_down = to_num(row.get("limit_down"))
    if None in (last_price, limit_up, limit_down):
        return None, f"board:row{index}:bad_number"

    parsed = {
        "last_price": int(round(last_price)),
        "limit_up":   int(round(limit_up)),
        "limit_down": int(round(limit_down)),
    }
    if parsed["limit_down"] > parsed["limit_up"]:
        return None, f"board:row{index}:limit_down>limit_up"
    return parsed, None



def load_board(board_path: Path) -> Tuple[Dict[str, Dict[str, int]], List[str]]:
    """Load board.csv into a mapping: stock_name -> {limit_up, limit_down, last_price}."""
    rows = read_csv_rows(board_path)
    board: Dict[str, Dict[str, int]] = {}
    errors: List[str] = []

    for idx, row in enumerate(rows, 1):
        parsed_row, err = _parse_board_row(row, idx)
        if err is not None:
            errors.append(err)
            continue

        name = (row.get("stock_name") or "").strip()
        if name in board:
            errors.append(f"board:row{idx}:duplicate stock_name:{name}")
            continue

        board[name] = parsed_row  # type: ignore[arg-type]

    return board, errors


def load_accounts(accounts_path: Optional[Path]) -> Dict[str, int]:
    """Load account.csv to mapping: team -> money. Missing file returns {}."""
    if accounts_path is None or not accounts_path.exists():
        return {}

    rows = read_csv_rows(accounts_path)
    accounts: Dict[str, int] = {}
    for row in rows:
        team = (row.get("team") or "").strip()
        money_str = (row.get("money") or "").strip()
        money, err = parse_int("money", money_str)
        if team != "" and err is None and money is not None:
            accounts[team] = money
    return accounts


def load_holdings(holdings_path: Optional[Path]) -> Dict[Tuple[str, str], int]:
    """Load holdings.csv to mapping: (team, stock_name) -> stock_qty. Missing file returns {}."""
    if holdings_path is None or not holdings_path.exists():
        return {}

    rows = read_csv_rows(holdings_path)
    holdings: Dict[Tuple[str, str], int] = {}
    for row in rows:
        team = (row.get("team") or "").strip()
        name = (row.get("stock_name") or "").strip()
        qty_str = (row.get("stock_qty") or "").strip()
        qty, err = parse_int("stock_qty", qty_str)
        if team != "" and name != "" and err is None and qty is not None:
            holdings[(team, name)] = qty
    return holdings


# =============================================================================
# Validation helpers
# =============================================================================

def validate_basic_fields(row: Dict[str, str]) -> Optional[str]:
    """Validate presence and basic values of essential order fields."""
    team = (row.get("team") or "").strip()
    name = (row.get("stock_name") or "").strip()
    side = (row.get("side") or "").strip().lower()

    if team == "" or name == "" or side not in ("buy", "sell"):
        return "missing_or_invalid_fields"

    price_str = (row.get("price") or "").strip()
    qty_str = (row.get("stock_qty") or "").strip()

    price, err_price = parse_int("price", price_str)
    qty, err_qty = parse_int("stock_qty", qty_str)

    if None in (price, qty) or err_price is not None or err_qty is not None:
        return "invalid_number"
    if price < 0 or qty <= 0:
        return "invalid_number"

    return None


def validate_price_limits(
    row: Dict[str, str], board: Dict[str, Dict[str, int]]
) -> Optional[str]:
    """Check stock exists and price within [limit_down, limit_up]."""
    name = (row.get("stock_name") or "").strip()
    entry = board.get(name)
    if entry is None:
        return "unknown_stock"

    price_str = (row.get("price") or "").strip()
    price, err_price = parse_int("price", price_str)
    if err_price is not None or price is None:
        return "invalid_number"

    if price < entry["limit_down"] or price > entry["limit_up"]:
        return "price_out_of_limit"

    return None


def validate_funds_shares(
    row: Dict[str, str],
    accounts: Dict[str, int],
    holdings: Dict[Tuple[str, str], int],
) -> Optional[str]:
    """
    Validate funds for buys and share quantity for sells.
    If the corresponding table is not provided, the check is skipped.
    """
    team = (row.get("team") or "").strip()
    name = (row.get("stock_name") or "").strip()
    side = (row.get("side") or "").strip().lower()

    price_str = (row.get("price") or "").strip()
    qty_str = (row.get("stock_qty") or "").strip()
    price, _ = parse_int("price", price_str)
    qty, _ = parse_int("stock_qty", qty_str)

    if side == "buy" and accounts:
        need_money = int(price) * int(qty)  # type: ignore[arg-type]
        if accounts.get(team, 0) < need_money:
            return "insufficient_funds"

    if side == "sell" and holdings:
        have_qty = holdings.get((team, name), 0)
        if have_qty < int(qty):  # type: ignore[arg-type]
            return "insufficient_shares"

    return None


# =============================================================================
# Order helpers
# =============================================================================

def sanitize_order_row(row: Dict[str, str], index: int) -> Dict[str, str]:
    """Return a cleaned copy of an order row with a stable input index."""
    cleaned = {k: (row.get(k) or "").strip() for k in row.keys()}
    # side 統一小寫，避免 'BUY'/'Sell' 之類
    if "side" in cleaned:
        cleaned["side"] = cleaned["side"].lower()
    cleaned["_idx"] = str(index)
    return cleaned


def _normalize_order_columns(rows: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """
    最小變動：只做欄位對齊。
    支援把常見舊欄位改到正式欄位：
      - symbol/ticker/stock        -> stock_name
      - order_side/action          -> side
      - order_price                -> price
      - qty/quantity/order_qty     -> stock_qty
    其他不動。
    """
    alias = {
        "symbol": "stock_name",
        "ticker": "stock_name",
        "stock": "stock_name",
        "order_side": "side",
        "action": "side",
        "order_price": "price",
        "qty": "stock_qty",
        "quantity": "stock_qty",
        "order_qty": "stock_qty",
    }
    out: List[Dict[str, str]] = []
    for r in rows:
        rr = dict(r)
        for k, v in list(rr.items()):
            if k in alias and alias[k] not in rr:
                rr[alias[k]] = v
        out.append(rr)
    return out


def route_order(
    record: Dict[str, str],
    board: Dict[str, Dict[str, int]],
    accounts: Dict[str, int],
    holdings: Dict[Tuple[str, str], int],
) -> Tuple[str, Dict[str, str]]:
    """
    Decide the route for an order.
    Returns ('reject', record_with_reason) or ('buy'/'sell', cleaned_record).
    """
    reason = validate_basic_fields(record)
    if reason is not None:
        record["reason"] = reason
        return "reject", record

    reason = validate_price_limits(record, board)
    if reason is not None:
        record["reason"] = reason
        return "reject", record

    reason = validate_funds_shares(record, accounts, holdings)
    if reason is not None:
        record["reason"] = reason
        return "reject", record

    return record["side"].lower(), record


def order_sort_key(order_row: Dict[str, str]) -> Tuple[int, int, str, int]:
    """排序鍵：
    1) price 降冪 (最高價優先)
    2) stock_qty 升冪 (同價位時，優先較小張)
    3) ts 升冪 (空字串視為最早)
    4) 原始輸入順序 升冪
    """
    price_text = order_row.get("price", "0")
    price_value, _ = parse_int("price", price_text)

    qty_text = order_row.get("stock_qty", "0")
    qty_value, _ = parse_int("stock_qty", qty_text)

    ts = order_row.get("ts", "")
    idx_value, _ = parse_int("_idx", order_row.get("_idx", "0"))
    return (-int(price_value or 0), int(qty_value or 0), ts, int(idx_value or 0))


def qualify_and_partition_orders(
    orders_path: Path,
    board: Dict[str, Dict[str, int]],
    accounts: Dict[str, int],
    holdings: Dict[Tuple[str, str], int],
) -> Tuple[
    Dict[str, List[Dict[str, str]]],
    Dict[str, List[Dict[str, str]]],
    List[Dict[str, str]],
]:
    """Split qualified orders into buy/sell buckets and collect rejected rows."""
    src_raw = read_csv_rows(orders_path)
    # 🔧 只新增這行：把舊欄位名正規化成正式欄位名
    src = _normalize_order_columns(src_raw)

    buys: Dict[str, List[Dict[str, str]]] = {}
    sells: Dict[str, List[Dict[str, str]]] = {}
    rejected: List[Dict[str, str]] = []

    for idx, raw in enumerate(src, 1):
        rec = sanitize_order_row(raw, idx)
        route, payload = route_order(rec, board, accounts, holdings)

        if route == "reject":
            rejected.append(payload)
            continue

        name = payload["stock_name"]
        if route == "buy":
            buys.setdefault(name, []).append(payload)
        else:
            sells.setdefault(name, []).append(payload)

    for key in list(buys.keys()):
        buys[key].sort(key=order_sort_key)
    for key in list(sells.keys()):
        sells[key].sort(key=order_sort_key)

    return buys, sells, rejected


# =============================================================================
# Price / Qty helpers (to reduce locals)
# =============================================================================

def get_price_int(row: Dict[str, str]) -> int:
    """Return order price as int, invalid treated as 0."""
    value, _ = parse_int("price", row.get("price", "0"))
    return int(value or 0)


def initialize_remaining_quantities(queue: List[Dict[str, str]]) -> None:
    """Attach '_qty_left' to each row based on 'stock_qty'."""
    for row in queue:
        row["_qty_left"] = row.get("stock_qty", "0")


def get_qty_left(row: Dict[str, str]) -> int:
    """Return remaining quantity as int (defaults to 0)."""
    qty_left, _ = parse_int("stock_qty", row.get("_qty_left", "0"))
    return int(qty_left or 0)


def set_qty_left(row: Dict[str, str], value: int) -> None:
    """Set remaining quantity as string."""
    row["_qty_left"] = str(value)


# =============================================================================
# Matching
# =============================================================================

def decide_trade_price(buy_price: int, sell_price: int) -> Optional[int]:
    """Return trade price; None if the pair is not tradable."""
    if buy_price >= sell_price:
        return sell_price
    gap = sell_price - buy_price
    if gap <= 0.03 * sell_price:
        return round_half_up((buy_price + sell_price) / 2.0)
    return None


def execute_trade(
    stock_name: str,
    buyer_row: Dict[str, str],
    seller_row: Dict[str, str],
    volume: int,
    trade_price: int,
) -> Dict[str, str]:
    """Build a trade record dictionary."""
    return {
        "stock_name": stock_name,
        "buyer": buyer_row.get("team", ""),
        "seller": seller_row.get("team", ""),
        "end_price": str(trade_price),
        "end_qty": str(volume),
    }


def match_one_stock(
    stock_name: str,
    buy_queue: List[Dict[str, str]],
    sell_queue: List[Dict[str, str]],
) -> List[Dict[str, str]]:
    """Match a single stock and return trade dictionaries.

    若最高買與當前最高賣不能成交(差距>賣方3%)，
    不直接停止，會往下一個更便宜的賣家繼續嘗試；
    仍保留部分成交與剩餘數量往下一筆延續。
    """
    trades: List[Dict[str, str]] = []
    buy_idx, sell_idx = 0, 0

    initialize_remaining_quantities(buy_queue)
    initialize_remaining_quantities(sell_queue)

    while buy_idx < len(buy_queue) and sell_idx < len(sell_queue):
        b_row = buy_queue[buy_idx]
        s_row = sell_queue[sell_idx]

        if get_qty_left(b_row) <= 0:
            buy_idx += 1
            continue
        if get_qty_left(s_row) <= 0:
            sell_idx += 1
            continue

        trade_price = decide_trade_price(get_price_int(b_row), get_price_int(s_row))
        if trade_price is None:
            # 差距超過 3%：嘗試尋找更便宜的賣方
            sell_idx += 1
            continue

        volume = min(get_qty_left(b_row), get_qty_left(s_row))
        trades.append(execute_trade(stock_name, b_row, s_row, volume, trade_price))

        set_qty_left(b_row, get_qty_left(b_row) - volume)
        set_qty_left(s_row, get_qty_left(s_row) - volume)

        if get_qty_left(b_row) == 0:
            buy_idx += 1
        if get_qty_left(s_row) == 0:
            sell_idx += 1

    return trades


def match_all(
    buys: Dict[str, List[Dict[str, str]]],
    sells: Dict[str, List[Dict[str, str]]],
) -> List[Dict[str, str]]:
    """Match all stocks and return the union of trade rows."""
    all_trades: List[Dict[str, str]] = []
    universe = sorted(set(buys.keys()) | set(sells.keys()))
    for name in universe:
        bq = buys.get(name, [])
        sq = sells.get(name, [])
        all_trades.extend(match_one_stock(name, bq, sq))
    return all_trades


# =============================================================================
# I/O wrappers
# =============================================================================

def write_trades_csv(output_path: Path, trades: List[Dict[str, str]]) -> None:
    """Write trades as required columns."""
    header = ["stock_name", "buyer", "seller", "end_price", "end_qty"]
    write_csv_dicts(output_path, trades, header)


def write_rejected_csv(output_path: Path, rejected: List[Dict[str, str]]) -> None:
    """Write rejected orders with original columns plus 'reason'."""
    header: List[str] = []
    for row in rejected:
        for key in row.keys():
            if key not in header:
                header.append(key)

    if "reason" not in header:
        header.append("reason")

    write_csv_dicts(output_path, rejected, header)


# =============================================================================
# Main
# =============================================================================

def main(argv: List[str]) -> int:
    """Program entry: parse arguments, run matching, and write outputs."""
    parser = argparse.ArgumentParser(
        description=(
            "CSV-based matching engine "
            "(no third-party packages)."
        )
    )
    # 依你的檔名：board.csv / order.csv / account.csv / holdings.csv
    parser.add_argument("--board", required=True, help="path to board.csv")
    parser.add_argument("--orders", required=True, help="path to order.csv")
    parser.add_argument("--accounts", help="path to account.csv (optional)")
    parser.add_argument("--holdings", help="path to holdings.csv (optional)")
    parser.add_argument("--out_trades", default="trade_records.csv")
    parser.add_argument("--out_rejected", default="rejected_orders.csv")
    args = parser.parse_args(argv)

    board, board_errors = load_board(Path(args.board))
    if board_errors:
        sys.stderr.write("\n".join(board_errors) + "\n")

    accounts = load_accounts(Path(args.accounts)) if args.accounts else {}
    holdings = load_holdings(Path(args.holdings)) if args.holdings else {}

    buys, sells, rejected = qualify_and_partition_orders(
        Path(args.orders), board, accounts, holdings
    )
    trades = match_all(buys, sells)

    write_trades_csv(Path(args.out_trades), trades)
    write_rejected_csv(Path(args.out_rejected), rejected)

    print(f"done. trades={len(trades)}, rejected={len(rejected)}")
    print(f" -> {args.out_trades}")
    print(f" -> {args.out_rejected}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
