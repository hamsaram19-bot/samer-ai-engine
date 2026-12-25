"""Atomic per-asset Spot balance reservations backed by fresh exchange observations."""
from __future__ import annotations
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import sqlite3
from typing import Any

class SpotInventoryError(RuntimeError): pass
class SpotReservationConflict(SpotInventoryError): pass

class SQLiteSpotInventory:
    ACTIVE={"RESERVED","SUBMITTED","UNKNOWN"}
    TRANSITIONS={"RESERVED":{"SUBMITTED","RELEASED","CONSUMED"},
                 "SUBMITTED":{"UNKNOWN","RELEASED","CONSUMED"},
                 "UNKNOWN":{"SUBMITTED","RELEASED","CONSUMED"}}
    def __init__(self,path:str,max_snapshot_age_seconds:int=30):
        if not isinstance(path,str) or not path.strip() or path==":memory:": raise ValueError("file_backed_spot_database_path_required")
        if not isinstance(max_snapshot_age_seconds,int) or max_snapshot_age_seconds<1: raise ValueError("invalid_snapshot_age_limit")
        self.path=path; self.max_age=max_snapshot_age_seconds
        with self.db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS samer_spot_reservations(
            reservation_key TEXT PRIMARY KEY,client_order_id TEXT NOT NULL UNIQUE,asset TEXT NOT NULL,
            amount TEXT NOT NULL,state TEXT NOT NULL,exchange_evidence_id TEXT NOT NULL,
            observed_at TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)""")
            c.execute("CREATE INDEX IF NOT EXISTS samer_spot_reservations_asset_state ON samer_spot_reservations(asset,state)")
            c.execute("""CREATE TABLE IF NOT EXISTS samer_spot_reservation_audit(
            id INTEGER PRIMARY KEY AUTOINCREMENT,reservation_key TEXT NOT NULL,from_state TEXT NOT NULL,
            to_state TEXT NOT NULL,evidence_id TEXT NOT NULL,recorded_at TEXT NOT NULL)""")
    def db(self):
        c=sqlite3.connect(self.path,timeout=15,isolation_level=None); c.row_factory=sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA synchronous=FULL"); return c
    @staticmethod
    def _amount(v,allow_zero=False):
        try: d=Decimal(str(v))
        except (InvalidOperation,TypeError,ValueError): raise SpotInventoryError("invalid_reservation_amount") from None
        if not d.is_finite() or (d<0 if allow_zero else d<=0): raise SpotInventoryError("invalid_reservation_amount")
        return d
    @staticmethod
    def _timestamp(v):
        try:
            d=datetime.fromisoformat(str(v).replace("Z","+00:00"))
            if d.tzinfo is None or d.utcoffset() is None: raise ValueError()
            return d.astimezone(timezone.utc)
        except (ValueError,TypeError,OverflowError): raise SpotInventoryError("timezone_aware_exchange_observation_required") from None
    @staticmethod
    def _now(): return datetime.now(timezone.utc).isoformat()
    def reserve(self,*,reservation_key:str,client_order_id:str,asset:str,amount:Any,
                available_balance:Any,observed_at:str,exchange_evidence_id:str):
        key=str(reservation_key).strip(); client=str(client_order_id).strip(); token=str(exchange_evidence_id).strip()
        asset=str(asset).upper().strip(); needed=self._amount(amount); available=self._amount(available_balance,allow_zero=True)
        if not key or not client or not asset or not token: raise SpotInventoryError("reservation_identifiers_required")
        observed=self._timestamp(observed_at); now=datetime.now(timezone.utc)
        age=(now-observed).total_seconds()
        if age < -2 or age > self.max_age: raise SpotInventoryError("stale_or_future_exchange_balance_snapshot")
        stamp=observed.isoformat(); now_s=self._now()
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            old=c.execute("SELECT * FROM samer_spot_reservations WHERE reservation_key=?",(key,)).fetchone()
            if old:
                if (old["client_order_id"],old["asset"],old["amount"])!=(client,asset,format(needed,"f")):
                    c.rollback(); raise SpotReservationConflict("reservation_key_reused_with_different_intent")
                c.commit(); return dict(old)
            if c.execute("SELECT 1 FROM samer_spot_reservations WHERE client_order_id=?",(client,)).fetchone():
                c.rollback(); raise SpotReservationConflict("client_order_id_already_reserved")
            rows=c.execute("SELECT amount FROM samer_spot_reservations WHERE asset=? AND state IN ('RESERVED','SUBMITTED','UNKNOWN')",(asset,)).fetchall()
            locked=sum((Decimal(row["amount"]) for row in rows),Decimal("0"))
            if needed > available-locked:
                c.rollback(); raise SpotReservationConflict("insufficient_unreserved_asset_balance")
            c.execute("""INSERT INTO samer_spot_reservations
            (reservation_key,client_order_id,asset,amount,state,exchange_evidence_id,observed_at,created_at,updated_at)
            VALUES (?,?,?,?, 'RESERVED',?,?,?,?)""",(key,client,asset,format(needed,"f"),token,stamp,now_s,now_s))
            c.execute("INSERT INTO samer_spot_reservation_audit(reservation_key,from_state,to_state,evidence_id,recorded_at) VALUES(?,?,?,?,?)",(key,"NONE","RESERVED",token,now_s))
            row=c.execute("SELECT * FROM samer_spot_reservations WHERE reservation_key=?",(key,)).fetchone(); c.commit(); return dict(row)
    def transition(self,reservation_key:str,target:str,*,exchange_evidence_id:str):
        target=str(target).upper(); evidence=str(exchange_evidence_id).strip()
        if not evidence: raise SpotInventoryError("exchange_evidence_required_for_reservation_transition")
        now=self._now()
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE"); row=c.execute("SELECT * FROM samer_spot_reservations WHERE reservation_key=?",(reservation_key,)).fetchone()
            if not row: c.rollback(); raise SpotInventoryError("spot_reservation_not_found")
            old=row["state"]
            if target==old: c.commit(); return dict(row)
            if target not in self.TRANSITIONS.get(old,set()): c.rollback(); raise SpotReservationConflict("unsafe_spot_reservation_transition")
            c.execute("UPDATE samer_spot_reservations SET state=?,exchange_evidence_id=?,updated_at=? WHERE reservation_key=?",(target,evidence,now,reservation_key))
            c.execute("INSERT INTO samer_spot_reservation_audit(reservation_key,from_state,to_state,evidence_id,recorded_at) VALUES(?,?,?,?,?)",(reservation_key,old,target,evidence,now))
            result=c.execute("SELECT * FROM samer_spot_reservations WHERE reservation_key=?",(reservation_key,)).fetchone(); c.commit(); return dict(result)
    def active_reserved(self,asset:str):
        with self.db() as c:
            rows=c.execute("SELECT * FROM samer_spot_reservations WHERE asset=? AND state IN ('RESERVED','SUBMITTED','UNKNOWN') ORDER BY created_at",(asset.upper(),)).fetchall()
            return [dict(row) for row in rows]
