"""Durable idempotent Spot order/fill ledger."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib, json, sqlite3
from typing import Any

class SpotLedgerError(RuntimeError): pass
class SpotIdempotencyConflict(SpotLedgerError): pass
class SpotStateConflict(SpotLedgerError): pass

@dataclass(frozen=True)
class SpotOrderRecord:
    idempotency_key:str; client_order_id:str; symbol:str; side:str; order_type:str
    quantity:str; quote_quantity:str|None; price:str|None; state:str
    exchange_order_id:str|None; executed_quantity:str; created_at:str; updated_at:str

class SQLiteSpotOrderLedger:
    TERMINAL={"FILLED","CANCELED","REJECTED","EXPIRED"}
    def __init__(self,path:str):
        if not isinstance(path,str) or not path.strip() or path==":memory:": raise ValueError("file_backed_spot_database_path_required")
        self.path=path
        with self.db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS samer_spot_order_intents(
            idempotency_key TEXT PRIMARY KEY,client_order_id TEXT NOT NULL UNIQUE,intent_hash TEXT NOT NULL,
            symbol TEXT NOT NULL,side TEXT NOT NULL,order_type TEXT NOT NULL,quantity TEXT NOT NULL,
            quote_quantity TEXT,price TEXT,state TEXT NOT NULL,exchange_order_id TEXT UNIQUE,
            executed_quantity TEXT NOT NULL DEFAULT '0',created_at TEXT NOT NULL,updated_at TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS samer_spot_fills(
            exchange_trade_id TEXT PRIMARY KEY,exchange_order_id TEXT NOT NULL,client_order_id TEXT NOT NULL,
            symbol TEXT NOT NULL,side TEXT NOT NULL,quantity TEXT NOT NULL,price TEXT NOT NULL,
            quote_quantity TEXT NOT NULL,commission TEXT NOT NULL,commission_asset TEXT NOT NULL,
            trade_time TEXT,recorded_at TEXT NOT NULL)""")
            c.execute("CREATE INDEX IF NOT EXISTS samer_spot_fills_order_idx ON samer_spot_fills(exchange_order_id)")
    def db(self):
        c=sqlite3.connect(self.path,timeout=15,isolation_level=None); c.row_factory=sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA synchronous=FULL"); return c
    @staticmethod
    def now(): return datetime.now(timezone.utc).isoformat()
    @staticmethod
    def num(v,field,zero=False):
        try: d=Decimal(str(v))
        except (InvalidOperation,TypeError,ValueError): raise SpotLedgerError("invalid_"+field) from None
        if not d.is_finite() or (d<0 if zero else d<=0): raise SpotLedgerError("invalid_"+field)
        return format(d,"f")
    @staticmethod
    def rec(r): return SpotOrderRecord(**{k:r[k] for k in SpotOrderRecord.__dataclass_fields__})
    def register_intent(self,*,idempotency_key,client_order_id,symbol,side,order_type,quantity,quote_quantity=None,price=None):
        side=str(side).upper().strip(); typ=str(order_type).upper().strip()
        vals={"idempotency_key":str(idempotency_key).strip(),"client_order_id":str(client_order_id).strip(),
        "symbol":str(symbol).upper().strip(),"side":side,"order_type":typ,"quantity":self.num(quantity,"quantity"),
        "quote_quantity":self.num(quote_quantity,"quote_quantity") if quote_quantity is not None else None,
        "price":self.num(price,"price") if price is not None else None}
        if not all(vals[k] for k in ("idempotency_key","client_order_id","symbol")): raise SpotLedgerError("spot_intent_identifiers_required")
        if side not in {"BUY","SELL"} or typ not in {"MARKET","LIMIT","LIMIT_MAKER"}: raise SpotLedgerError("unsupported_spot_intent")
        if typ in {"LIMIT","LIMIT_MAKER"} and vals["price"] is None: raise SpotLedgerError("limit_price_required")
        if typ=="MARKET" and vals["price"] is not None: raise SpotLedgerError("market_price_forbidden")
        if side=="BUY" and typ=="MARKET":
            if vals["quote_quantity"] is not None and Decimal(vals["quote_quantity"])!=Decimal(vals["quantity"]): raise SpotLedgerError("market_buy_quote_quantity_must_match_api_quantity")
            vals["quote_quantity"]=vals["quantity"]
        if side=="SELL" and vals["quote_quantity"] is not None: raise SpotLedgerError("sell_quote_quantity_forbidden")
        digest=hashlib.sha256(json.dumps(vals,sort_keys=True,separators=(",",":")).encode()).hexdigest(); now=self.now()
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE"); old=c.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?",(vals["idempotency_key"],)).fetchone()
            if old:
                if old["intent_hash"]!=digest: c.rollback(); raise SpotIdempotencyConflict("idempotency_key_reused_with_different_intent")
                c.commit(); return self.rec(old)
            try:
                c.execute("""INSERT INTO samer_spot_order_intents
                (idempotency_key,client_order_id,intent_hash,symbol,side,order_type,quantity,quote_quantity,price,state,exchange_order_id,executed_quantity,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,'INTENT',NULL,'0',?,?)""",
                (vals["idempotency_key"],vals["client_order_id"],digest,vals["symbol"],side,typ,vals["quantity"],vals["quote_quantity"],vals["price"],now,now))
            except sqlite3.IntegrityError: c.rollback(); raise SpotIdempotencyConflict("client_order_id_already_used") from None
            row=c.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?",(vals["idempotency_key"],)).fetchone(); c.commit(); return self.rec(row)
    def transition(self,key,allowed,target):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE"); r=c.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?",(key,)).fetchone()
            if not r: c.rollback(); raise SpotLedgerError("spot_intent_not_found")
            if r["state"]==target: c.commit(); return self.rec(r)
            if r["state"] not in allowed: c.rollback(); raise SpotStateConflict("unsafe_spot_order_state_transition")
            c.execute("UPDATE samer_spot_order_intents SET state=?,updated_at=? WHERE idempotency_key=?",(target,self.now(),key))
            r=c.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?",(key,)).fetchone(); c.commit(); return self.rec(r)
    def mark_submitting(self,key): return self.transition(key,{"INTENT"},"SUBMITTING")
    def mark_unknown(self,key): return self.transition(key,{"SUBMITTING"},"UNKNOWN")
    def record_exchange_update(self,*,idempotency_key,state,exchange_order_id,executed_quantity):
        target=str(state).upper()
        if target not in {"OPEN","PARTIALLY_FILLED","FILLED","CANCELED","REJECTED","EXPIRED"}: raise SpotLedgerError("unsupported_exchange_order_state")
        if not isinstance(exchange_order_id,str) or not exchange_order_id.strip(): raise SpotLedgerError("exchange_order_id_required")
        executed=self.num(executed_quantity,"executed_quantity",True)
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE"); r=c.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?",(idempotency_key,)).fetchone()
            if not r: c.rollback(); raise SpotLedgerError("spot_intent_not_found")
            old,new,total=Decimal(r["executed_quantity"]),Decimal(executed),Decimal(r["quantity"])
            if new<old or new>total: c.rollback(); raise SpotStateConflict("spot_cumulative_fill_regression_or_overfill")
            if r["state"] in self.TERMINAL and (r["state"]!=target or new!=old or r["exchange_order_id"]!=exchange_order_id):
                c.rollback(); raise SpotStateConflict("terminal_spot_order_is_immutable")
            if target=="FILLED" and new!=total: c.rollback(); raise SpotStateConflict("filled_state_requires_full_quantity")
            if target=="PARTIALLY_FILLED" and not Decimal("0")<new<total: c.rollback(); raise SpotStateConflict("partial_fill_quantity_out_of_range")
            if target=="OPEN" and new!=0: c.rollback(); raise SpotStateConflict("open_state_requires_zero_fill")
            try: c.execute("UPDATE samer_spot_order_intents SET state=?,exchange_order_id=?,executed_quantity=?,updated_at=? WHERE idempotency_key=?",(target,exchange_order_id,executed,self.now(),idempotency_key))
            except sqlite3.IntegrityError: c.rollback(); raise SpotStateConflict("exchange_order_id_already_linked") from None
            r=c.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?",(idempotency_key,)).fetchone(); c.commit(); return self.rec(r)
    def record_fill(self,*,exchange_trade_id,exchange_order_id,client_order_id,symbol,side,quantity,price,quote_quantity,commission,commission_asset,trade_time=None):
        if any(not isinstance(x,str) or not x.strip() for x in (exchange_trade_id,exchange_order_id,client_order_id,symbol,side,commission_asset)): raise SpotLedgerError("spot_fill_identifiers_required")
        side=side.upper(); symbol=symbol.upper()
        if side not in {"BUY","SELL"}: raise SpotLedgerError("invalid_spot_fill_side")
        q=self.num(quantity,"fill_quantity"); p=self.num(price,"fill_price"); qq=self.num(quote_quantity,"fill_quote_quantity"); fee=self.num(commission,"commission",True)
        if abs(Decimal(qq)-Decimal(q)*Decimal(p))>max(Decimal("1e-18"),Decimal(qq)*Decimal("1e-12")): raise SpotLedgerError("fill_quote_value_inconsistent")
        vals=(exchange_trade_id,exchange_order_id,client_order_id,symbol,side,q,p,qq,fee,commission_asset.upper(),trade_time,self.now())
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE"); link=c.execute("""SELECT * FROM samer_spot_order_intents WHERE client_order_id=? AND exchange_order_id=? AND symbol=? AND side=?""",(client_order_id,exchange_order_id,symbol,side)).fetchone()
            if not link: c.rollback(); raise SpotLedgerError("spot_fill_not_linked_to_exact_order")
            old=c.execute("SELECT * FROM samer_spot_fills WHERE exchange_trade_id=?",(exchange_trade_id,)).fetchone()
            if old:
                keys=("exchange_order_id","client_order_id","symbol","side","quantity","price","quote_quantity","commission","commission_asset","trade_time")
                if tuple(old[k] for k in keys)!=vals[1:11]: c.rollback(); raise SpotLedgerError("exchange_trade_id_reused_with_different_fill")
                c.commit(); return False
            prior=c.execute("SELECT quantity FROM samer_spot_fills WHERE exchange_order_id=?",(exchange_order_id,)).fetchall()
            prior_qty=sum((Decimal(row["quantity"]) for row in prior),Decimal("0"))
            if prior_qty+Decimal(q)>Decimal(link["executed_quantity"]):
                c.rollback(); raise SpotLedgerError("recorded_fill_sum_exceeds_exchange_cumulative")
            c.execute("""INSERT INTO samer_spot_fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",vals); c.commit(); return True
    def get_order(self,key):
        with self.db() as c:
            r=c.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?",(key,)).fetchone()
            return self.rec(r) if r else None
    def list_fills(self,exchange_order_id):
        with self.db() as c:
            rows=c.execute("SELECT * FROM samer_spot_fills WHERE exchange_order_id=? ORDER BY trade_time,exchange_trade_id",(exchange_order_id,)).fetchall()
            return [{k:r[k] for k in r.keys()} for r in rows]
