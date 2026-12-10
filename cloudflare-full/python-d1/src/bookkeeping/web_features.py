"""Account-isolated mobile services built on the desktop ledger rules."""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import multiprocessing
import os
import re
import secrets
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from .cloud_pull import PullState, automatic_pull, local_revision

from .backup_scope import DEFAULT_BACKUP_SCOPE, normalize_backup_scope
from .balance_reconciliation import record_credit_snapshot
from .cash_management import managed_balances, reconcile_account_balances
from .credit_management import (
    credit_card_overview, credit_repayment_schedules, record_credit_card_repayment,
    delete_credit_repayment_schedule, save_credit_repayment_schedule,
    set_credit_repayment_schedule_enabled,
    process_due_credit_repayments,
)
from .financial_statements import build_balance_sheet, build_profit_statement
from .food_categories import FOOD_GROUP_LABELS
from .localization import translate
from .food_review import build_food_review_answer
from .github_sync import (
    GITHUB_APP_CLIENT_ID, GitHubClient, GitHubSyncError,
    create_sync_bundle, restore_sync_bundle, request_device_code, poll_device_token,
    sync_bundle_created_at,
)
from .github_app_config import GITHUB_APP_INSTALL_URL
from .gitee_sync import GiteeClient, GiteeSyncError, MAX_GITEE_SYNC_BUNDLE_BYTES
from .natural_language import load_image_attachment
from .product_learning import remember_category_correction
from .region_time import (
    DEFAULT_TIME_ZONE, is_supported_time_zone, normalize_time_zone,
    regional_now, regional_today,
)
from .payment_preferences import PaymentPromptSettingsConflict, PaymentPromptStore
from .point_rewards import process_due_point_rewards
from .recurring_transactions import (
    list_recurring_schedules, save_recurring_schedule, delete_recurring_schedule,
    set_recurring_schedule_enabled, process_due_recurring_transactions,
)
from .request_worker import run_isolated_request, merge_isolated_database
from .skill_settings import BookkeepingSkillStore, FoodHealthSkillStore, BookkeepingSkillError
from .storage import Database, LedgerError, to_minor_allow_zero, parse_date, billing_cycle, format_account_amount

WEB_DEFAULTS = Path(__file__).with_name("web_defaults")
JST = timezone(timedelta(hours=9))


def today(time_zone: str | None = None) -> str:
    return regional_today(time_zone or DEFAULT_TIME_ZONE)


def serial(value):
    if isinstance(value, sqlite3.Row):
        value = dict(value)
    if isinstance(value, dict):
        return {k: serial(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [serial(v) for v in value]
    # Money remains integers throughout Python. JS receives decimal strings.
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value


def atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.chmod(temporary, 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    os.replace(temporary, path)


class MobileWorkspace:
    def __init__(self, server):
        self.server = server
        self.root = server.data_dir / "mobile"
        self.root.mkdir(parents=True, exist_ok=True)
        key_path = self.root / ".credential-key"
        if not key_path.exists():
            # Exclusive creation avoids two startups choosing different keys.
            try:
                with key_path.open("xb") as stream:
                    os.chmod(key_path, 0o600)
                    stream.write(Fernet.generate_key())
            except FileExistsError:
                pass
        self.cipher = Fernet(key_path.read_bytes())
        self.jobs = {}
        self.guard = threading.RLock()
        self.locks = {}
        self.cloud_upload_locks = {}
        self.conversations = {}
        self.auto_pending = set()
        self.auto_running = set()
        self.auto_status = {}
        self.generations = {}
        self.pulling = set()
        self.stop_event = threading.Event()
        threading.Thread(target=self._scheduled_entries, daemon=True).start()

    def lock(self, uid):
        # Same lock as basic web writes, imports and exports.
        from .web import _get_user_lock
        return _get_user_lock(uid)

    def _cloud_upload_lock(self, uid, provider):
        with self.guard:
            return self.cloud_upload_locks.setdefault((uid, provider), threading.Lock())

    def folder(self, uid):
        if not re.fullmatch(r"[a-f0-9-]{32,36}", uid):
            raise LedgerError("账号标识无效。")
        path = self.root / uid
        path.mkdir(parents=True, exist_ok=True)
        return path

    def db_path(self, uid):
        return self.server.ledger_dir / f"{uid}.sqlite3"

    @staticmethod
    def receipt_image_archive_enabled():
        return os.environ.get("HOUSEHOLD_WEB_DISABLE_RECEIPT_IMAGE_ARCHIVE") != "1"

    def config(self, uid):
        path = self.folder(uid) / "settings.enc"
        if path.exists():
            value = json.loads(self.cipher.decrypt(path.read_bytes()))
        else:
            value = {}
        value.setdefault("profiles", [])
        value.setdefault("agents", {"bookkeeping": "", "food_health": ""})
        value.setdefault("visionAgents", dict(value["agents"]))
        value.setdefault("scope", dict(DEFAULT_BACKUP_SCOPE))
        value["timeZoneConfigured"] = bool(value.get("timeZoneConfigured", "timeZone" in value))
        value["timeZone"] = normalize_time_zone(value.get("timeZone"))
        try:
            cycle_start_day = int(value.get("billingCycleStartDay", 15))
        except (TypeError, ValueError):
            cycle_start_day = 15
        value["billingCycleStartDay"] = cycle_start_day if 1 <= cycle_start_day <= 31 else 15
        value.setdefault("autoSync", True)
        value.setdefault("saveImages", self.receipt_image_archive_enabled())
        if not self.receipt_image_archive_enabled():
            value["saveImages"] = False
        value.setdefault("cloud", {})
        value.setdefault("pointRewardWarnings", [])
        value.setdefault("deleteLinkedPointRewards", True)
        return value

    def local_now(self, uid):
        return regional_now(self.config(uid).get("timeZone", DEFAULT_TIME_ZONE))

    def local_today(self, uid):
        return self.local_now(uid).date().isoformat()

    def save_config(self, uid, value):
        atomic(self.folder(uid) / "settings.enc",
               self.cipher.encrypt(json.dumps(value, ensure_ascii=False).encode()))

    def stores(self, uid):
        folder = self.folder(uid)
        return {
            "payment_store": PaymentPromptStore(folder / "payment_prompts.json"),
            "bookkeeping_skill_store": BookkeepingSkillStore(
                folder / "bookkeeping_skill.json", default_path=WEB_DEFAULTS / "bookkeeping.md",
                managed_paths=(folder / "restored_skills" / "bookkeeping.md", folder / "bookkeeping.md")),
            "food_skill_store": BookkeepingSkillStore(
                folder / "food_skill.json", default_path=WEB_DEFAULTS / "food-health.md",
                managed_paths=(folder / "restored_skills" / "food_health.md", folder / "food_health.md")),
            "receipt_image_directory": folder / "receipt_images",
        }

    def public_settings(self, uid):
        cfg = deepcopy(self.config(uid))
        cfg["pointRewardRules"] = []
        cfg["pointRewardRevision"] = hashlib.sha256(b"[]").hexdigest()
        cfg["deleteLinkedPointRewards"] = True
        for profile in cfg["profiles"]:
            profile["keyPresent"] = bool(profile.pop("api_key", ""))
        for cloud in cfg["cloud"].values():
            cloud["connected"] = bool(cloud.pop("token", ""))
            cloud.pop("refresh_token", None)
            cloud.pop("snapshotCheckpoint", None)
        cfg["githubInstallUrl"] = GITHUB_APP_INSTALL_URL
        stores = self.stores(uid)
        payment, revision = stores["payment_store"].load_snapshot()
        payment_profiles = payment.get("profiles", [])
        database_path = self.db_path(uid)
        if database_path.is_file():
            db = Database(database_path)
            try:
                tables = {str(row["name"]) for row in db.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()}
                if {"accounts", "settings"} <= tables:
                    cfg["deleteLinkedPointRewards"] = db.get_setting(
                        "delete_linked_point_rewards_v1", "true"
                    ).strip().lower() not in {"0", "false", "no", "off"}
                    aliases = {}
                    account_rows = db.connection.execute("SELECT id,name FROM accounts").fetchall()
                    accounts_by_id = {str(int(account["id"])): str(account["name"]) for account in account_rows}
                    active_names = {str(account["name"]) for account in account_rows}
                    for account in account_rows:
                        current_name = str(account["name"])
                        raw = db.get_setting(f"account_name_aliases_{int(account['id'])}", "[]")
                        try:
                            previous_names = json.loads(raw)
                        except (TypeError, json.JSONDecodeError):
                            previous_names = []
                        if isinstance(previous_names, list):
                            for previous_name in previous_names:
                                if isinstance(previous_name, str) and previous_name and previous_name not in active_names:
                                    aliases[previous_name] = current_name
                    for profile in payment_profiles:
                        if profile.get("payment_method") in aliases:
                            profile["payment_method"] = aliases[profile["payment_method"]]
                        sources = profile.get("account_order_sources")
                        if isinstance(sources, list) and len(sources) == len(profile.get("account_order") or []):
                            normalized_order = []
                            for source in sources:
                                if not isinstance(source, dict):
                                    continue
                                account_id = str(source.get("account_id") or "")
                                current_name = accounts_by_id.get(account_id)
                                if current_name:
                                    source["account_name"] = current_name
                                normalized_order.append(str(source.get("account_name") or ""))
                            if len(normalized_order) == len(sources):
                                profile["account_order"] = normalized_order
                        elif isinstance(profile.get("account_order"), list):
                            profile["account_order"] = [
                                aliases.get(name, name) for name in profile["account_order"]
                            ]
                        purpose = profile.get("purpose")
                        if isinstance(purpose, str):
                            for previous_name, current_name in sorted(
                                aliases.items(), key=lambda item: len(item[0]), reverse=True
                            ):
                                purpose = purpose.replace(previous_name, current_name)
                            profile["purpose"] = purpose
                    point_rules = []
                    point_rules_raw = db.get_setting("point_reward_rules_v1", "[]")
                    cfg["pointRewardRevision"] = hashlib.sha256(
                        point_rules_raw.encode("utf-8")
                    ).hexdigest()
                    try:
                        configured_point_rules = json.loads(point_rules_raw)
                    except (TypeError, ValueError):
                        configured_point_rules = []
                    if isinstance(configured_point_rules, list):
                        for rule in configured_point_rules:
                            if not isinstance(rule, dict):
                                continue
                            try:
                                if any(isinstance(rule.get(key), bool) for key in (
                                    "payment_account_id", "points_account_id", "rate_bps", "step_jpy",
                                    "points_per_step", "days_after", "monthly_day",
                                )):
                                    continue
                                payment_id = int(rule.get("payment_account_id"))
                                points_id = int(rule.get("points_account_id"))
                                calculation_mode = str(rule.get("mode", "rate"))
                                timing = str(rule.get("timing", "immediate"))
                                rate_bps = int(rule.get("rate_bps", 0))
                                step_jpy = int(rule.get("step_jpy", 0))
                                points_per_step = int(rule.get("points_per_step", 0))
                                days_after = int(rule.get("days_after", 0))
                                monthly_day = int(rule.get("monthly_day", 0))
                            except (TypeError, ValueError, OverflowError):
                                continue
                            payment = db.connection.execute(
                                "SELECT id,name,account_type,currency FROM accounts WHERE id=?",
                                (payment_id,),
                            ).fetchone()
                            points = db.connection.execute(
                                "SELECT id,name,account_type,currency FROM accounts WHERE id=?",
                                (points_id,),
                            ).fetchone()
                            if (payment is None or payment["account_type"] == "points"
                                    or points is None or points["account_type"] != "points"
                                    or points["currency"] != "JPY"):
                                continue
                            if calculation_mode == "rate":
                                if not 1 <= rate_bps <= 10000:
                                    continue
                                step_jpy = points_per_step = 0
                            elif calculation_mode == "threshold":
                                if not 1 <= step_jpy <= 1_000_000_000 or not 1 <= points_per_step <= 1_000_000_000:
                                    continue
                                rate_bps = 0
                            else:
                                continue
                            if timing == "after_days":
                                if not 1 <= days_after <= 365:
                                    continue
                                monthly_day = 0
                            elif timing == "monthly_day":
                                if not 1 <= monthly_day <= 31:
                                    continue
                                days_after = 0
                            elif timing == "immediate":
                                days_after = monthly_day = 0
                            else:
                                continue
                            point_rules.append({
                                "rule_id": str(rule.get("rule_id") or f"legacy:{payment_id}:{len(point_rules)}"),
                                "payment_account_id": payment_id,
                                "payment_account_name": str(payment["name"]),
                                "points_account_id": points_id,
                                "points_account_name": str(points["name"]),
                                "mode": calculation_mode,
                                "rate_bps": rate_bps,
                                "step_jpy": step_jpy,
                                "points_per_step": points_per_step,
                                "timing": timing,
                                "days_after": days_after,
                                "monthly_day": monthly_day,
                                "note": str(rule.get("note") or "")[:500],
                                "enabled": rule.get("enabled", True) is not False,
                            })
                    cfg["pointRewardRules"] = point_rules
            finally:
                db.close()
        cfg["paymentRules"] = payment_profiles
        cfg["paymentRevision"] = revision
        cfg["skillErrors"] = {}
        for agent, key in (("bookkeeping", "bookkeeping_skill_store"), ("food_health", "food_skill_store")):
            try:
                loaded = stores[key].load()
            except BookkeepingSkillError:
                # A broken optional Agent configuration must not hide the
                # ledger, reports, or the settings page needed to repair it.
                loaded = None
                cfg["skillErrors"][agent] = True
            cfg.setdefault("skills", {})[agent] = loaded["content"] if loaded else ""
        cfg["autoStatus"] = self.auto_status.get(uid, "")
        return cfg

    def snapshot(self, uid, language="zh-CN", report_date=None):
        time_zone = self.config(uid).get("timeZone", DEFAULT_TIME_ZONE)
        local_now = regional_now(time_zone)
        current_date = local_now.date().isoformat()
        report_date = parse_date(report_date, time_zone).isoformat() if report_date else current_date
        with self.lock(uid):
            db = Database(self.db_path(uid))
            try:
                db.initialize()
                db.time_zone = time_zone
                cycle_start_day = int(self.config(uid).get("billingCycleStartDay", 15))
                setting_rows = db.connection.execute(
                    "SELECT key,value FROM settings WHERE key NOT LIKE 'web_%'"
                ).fetchall()
                settings = {row["key"]: row["value"] for row in setting_rows}
                try:
                    investments = json.loads(settings.pop("investment_positions_v1", "[]"))
                    if not isinstance(investments, list):
                        investments = []
                    investments = [row for row in investments if isinstance(row, dict)]
                except (TypeError, ValueError):
                    investments = []
                settings.pop("point_reward_rules_v1", None)
                bills = db.transactions_between("1900-01-01", "2199-12-31")
                food = db.connection.execute(
                    "SELECT * FROM food_purchase_items ORDER BY purchase_date DESC,id DESC LIMIT 500"
                ).fetchall()
                eaten = db.connection.execute(
                    "SELECT * FROM food_consumption_records ORDER BY consumed_on DESC,id DESC LIMIT 500"
                ).fetchall()
                cards = credit_card_overview(db, current_date)
                history = {
                    str(card["account_id"]): {
                        "snapshots": db.credit_snapshot_history(card["account_id"]),
                        "transactions": db.credit_transaction_history(card["account_id"]),
                    } for card in cards
                }
                point_calendars = {}
                calendar_start_index = int(current_date[:4]) * 12 + int(current_date[5:7]) - 1 - 11
                calendar_start_year = calendar_start_index // 12
                calendar_start_month = calendar_start_index % 12 + 1
                for account in db.connection.execute(
                    "SELECT id FROM accounts WHERE account_type='points' AND currency='JPY' ORDER BY id"
                ).fetchall():
                    account_id = int(account["id"])
                    point_calendars[str(account_id)] = db.point_calendar_months(
                        account_id, calendar_start_year, calendar_start_month, 14,
                    )
                errors, reviews = db.validate()
                value = {
                    "date": current_date, "cash": managed_balances(db),
                    "cards": cards, "creditHistory": history,
                    "repaymentPlans": credit_repayment_schedules(db),
                    "recurring": list_recurring_schedules(db),
                    "pendingPointRewards": db.pending_point_reward_schedules(),
                    "pointCalendars": point_calendars,
                    "assets": db.list_fixed_assets(),
                    "investments": investments,
                    "balanceSheet": build_balance_sheet(db, current_date),
                    "profit": build_profit_statement(db, current_date, cycle_start_day),
                    "reports": {"date": report_date,
                        "balanceSheet": build_balance_sheet(db, report_date),
                        "profit": build_profit_statement(db, report_date, cycle_start_day)},
                    "settings": settings,
                    "food": food, "eaten": eaten, "foodGroups": FOOD_GROUP_LABELS,
                    "foodReview": build_food_review_answer(db, "最近20天吃了什么", local_now.date()),
                    "transactions": bills[:2000],
                    "validation": {"errors": errors, "reviews": reviews},
                }
            finally:
                db.close()
            for report in (value, value["reports"]):
                for row in report["balanceSheet"]["rows"]:
                    for key in ("section", "status", "account_type_label"):
                        if key in row:
                            row[key] = translate(row[key], language)
            value["foodGroups"] = {key: translate(label, language) for key, label in FOOD_GROUP_LABELS.items()}
            value["foodReview"] = translate(value["foodReview"], language)
            value["preferences"] = self.public_settings(uid)
            value["preferences"]["baseCurrency"] = value["settings"].get("base_currency", "JPY")
            value["backups"] = self.backups(uid)
            image_dir = self.folder(uid) / "receipt_images"
            value["receipts"] = sorted([p.name for p in image_dir.iterdir() if p.is_file() and not p.is_symlink()])[-200:] if image_dir.exists() else []
            return serial(value)

    def backups(self, uid):
        folder = self.folder(uid) / "backups"
        if not folder.exists():
            return []
        return [
            {"name": p.name, "size": str(p.stat().st_size),
             "date": datetime.fromtimestamp(p.stat().st_mtime, regional_now(self.config(uid).get("timeZone")).tzinfo).isoformat()}
            for p in sorted(folder.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)[:100]
        ]

    def backup(self, uid, prefix="manual", full=False):
        folder = self.folder(uid) / "backups"
        name = f"{prefix}-{self.local_now(uid):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}.zip"
        with self.lock(uid):
            cfg = self.config(uid)
            time_zone = normalize_time_zone(cfg.get("timeZone", DEFAULT_TIME_ZONE))
            metadata_db = Database(self.db_path(uid))
            try:
                metadata_db.initialize()
                # Keep the region used by date and schedule logic in the
                # portable ledger data so desktop restores use the same zone.
                if metadata_db.get_setting("time_zone", "") != time_zone:
                    metadata_db.set_setting(
                        "time_zone", time_zone, "Region used for dates and scheduled operations"
                    )
            finally:
                metadata_db.close()
            body = create_sync_bundle(
                self.db_path(uid), folder / name, **self.stores(uid),
                include_scope=DEFAULT_BACKUP_SCOPE if full else cfg["scope"],
                include_receipt_images=self.receipt_image_archive_enabled(),
                max_bundle_bytes=512 * 1024 * 1024 if full else 60 * 1024 * 1024,
                created_at=getattr(self, "_backup_created_at", None),
                deterministic=bool(getattr(self, "_deterministic_backup", False)),
            )
        return name, body

    def backup_file(self, uid, name):
        if not re.fullmatch(r"[\w.-]+\.zip", name):
            raise LedgerError("备份文件名无效。")
        file = self.folder(uid) / "backups" / name
        if not file.is_file() or file.is_symlink():
            raise LedgerError("找不到此备份。")
        return file

    def restore(self, uid, body, provider="github"):
        with self.lock(uid):
            stores = self.stores(uid)
            before = restore_sync_bundle(
                body, self.db_path(uid), **stores,
                backup_directory=self.folder(uid) / "backups", backup_provider=provider,
                skill_restore_directory=self.folder(uid) / "restored_skills",
            )
            self.conversations.pop((uid, "bookkeeping"), None)
            self.conversations.pop((uid, "food_health"), None)
            self.generations[uid] = self.generations.get(uid, 0) + 1
            return {"message": "恢复完成，恢复前的数据已另外备份。", "backup": before.name}

    def _journal(self, uid):
        db = sqlite3.connect(self.folder(uid) / "actions.sqlite3", timeout=20)
        db.execute("CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, state TEXT NOT NULL, result TEXT NOT NULL)")
        return db

    def start(self, uid, action, data, opid):
        if not isinstance(data, dict) or not re.fullmatch(r"[a-zA-Z0-9_-]{12,80}", opid):
            raise LedgerError("操作编号或数据无效，请重新打开页面。")
        fingerprint = hashlib.sha256(json.dumps([action, data], sort_keys=True).encode()).hexdigest()
        key = uid + ":" + opid
        with self.guard:
            if key in self.jobs:
                job = self.jobs[key]
                if job["fingerprint"] != fingerprint:
                    raise LedgerError("同一操作编号的数据发生变化，请刷新页面。")
                return self.job(uid, opid)
            journal = self._journal(uid)
            try:
                row = journal.execute("SELECT fingerprint,state,result FROM actions WHERE id=?", (opid,)).fetchone()
                if row:
                    if row[0] != fingerprint:
                        raise LedgerError("操作编号冲突。")
                    if row[1] == "running":
                        raise LedgerError("此操作在服务重启前已开始，请先核对账本结果，避免重复执行。")
                    return {"id": opid, "state": row[1], "result": json.loads(row[2])}
                if sum(j["state"] == "running" and j["uid"] == uid for j in self.jobs.values()) >= 2:
                    raise LedgerError("已有操作正在执行，请等待完成。")
                journal.execute("INSERT INTO actions VALUES(?,?,?,?)", (opid, fingerprint, "running", "{}"))
                journal.commit()
            finally:
                journal.close()
            self.jobs[key] = {"id": opid, "uid": uid, "state": "running",
                              "fingerprint": fingerprint, "cancel": threading.Event(),
                              "message": "正在处理…", "result": {}, "started": time.time()}
            thread = threading.Thread(target=self._work, args=(uid, action, data, opid), daemon=True)
            thread.start()
        return self.job(uid, opid)

    def job(self, uid, opid):
        with self.guard:
            item = self.jobs.get(uid + ":" + opid)
            if not item:
                journal = self._journal(uid)
                try:
                    row = journal.execute("SELECT state,result FROM actions WHERE id=?", (opid,)).fetchone()
                finally:
                    journal.close()
                if not row:
                    raise LedgerError("找不到此操作。")
                return {"id": opid, "state": "failed" if row[0] == "running" else row[0],
                        "result": json.loads(row[1]), "message": "服务已重启，请核对操作结果。"}
            result = {k: serial(item[k]) for k in ("id", "state", "message", "result")}
            if item.get("persisting"):
                result["state"] = "running"
            return result

    def cancel(self, uid, opid):
        item = self.jobs.get(uid + ":" + opid)
        if item and item["state"] == "running":
            item["cancel"].set()
        return {"ok": True}

    def _work(self, uid, action, data, opid):
        job = self.jobs[uid + ":" + opid]
        job["persisting"] = True
        try:
            if action in {"agent", "cloud_upload", "cloud_restore", "cloud_connect", "github_auth", "startup_pull"}:
                result = self._remote(uid, action, data, job)
            else:
                with self.lock(uid):
                    result = self._action(uid, action, data)
            job.update(state="done", message="已完成", result=result or {"ok": True})
        except Exception as exc:
            message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "操作未完成，请核对输入或服务连接后重试。"
            cfg = self.config(uid)
            for profile in cfg["profiles"]:
                if profile.get("api_key"):
                    message = message.replace(profile["api_key"], "••••")
            for cloud in cfg["cloud"].values():
                for key in ("token", "refresh_token"):
                    if cloud.get(key):
                        message = message.replace(cloud[key], "••••")
            job.update(state="failed", message=message, result={"error": message})
        finally:
            journal = self._journal(uid)
            try:
                journal.execute("UPDATE actions SET state=?,result=? WHERE id=?",
                                (job["state"], json.dumps(serial(job["result"]), ensure_ascii=False), opid))
                journal.commit()
            finally:
                journal.close()
                job["persisting"] = False
            # Completed job payloads expire in memory; durable receipts remain.
            with self.guard:
                for key, item in list(self.jobs.items()):
                    if item["state"] != "running" and time.time() - item["started"] > 86400:
                        self.jobs.pop(key, None)

    def _action(self, uid, action, data):
        if action == 'keep_local_cloud':
            PullState(self.folder(uid) / 'cloud_pull_state.json').pause_downloads()
            return {'status': 'local_kept', 'restored': False}
        if action == "backup":
            name, _ = self.backup(uid)
            return {"message": "备份已创建。", "name": name}
        if action == "restore_local":
            self._confirmed(data)
            return self.restore(uid, self.backup_file(uid, str(data["name"])).read_bytes())
        if action == "settings":
            result = self._save_settings(uid, data)
            self.after_write(uid)
            return result
        if action == "onboarding_save":
            first_run = not bool(self.config(uid).get("onboardingCompleted", True))
            settings = data.get("settings")
            account = data.get("account")
            accounts = data.get("accounts")
            category_changes = data.get("categoryChanges", [])
            adjustments = data.get("balanceChanges", data.get("adjustments", {}))
            post_differences = (
                data.get("postDifferences") is True
                or "postDifferences" not in data and data.get("confirmBalanceAdjustments") is True
            )
            if not isinstance(settings, dict):
                raise LedgerError("教程设置无效，请重新检查后提交。")
            if accounts is None:
                accounts = [account] if account is not None else []
            if not isinstance(accounts, list) or any(not isinstance(item, dict) for item in accounts):
                raise LedgerError("新账户资料无效，请检查后重试。")
            if not isinstance(category_changes, list) or any(
                not isinstance(item, dict) or item.get("action") not in {"category", "category_translation"}
                or not isinstance(item.get("data"), dict)
                for item in category_changes
            ):
                raise LedgerError("类别修改资料无效，请检查后重试。")
            if not isinstance(adjustments, dict):
                raise LedgerError("账户余额调整资料无效。")
            setup_confirmations = data.get("setupConfirmations", {})
            if first_run and (
                not isinstance(setup_confirmations, dict)
                or setup_confirmations.get("baseCurrency") is not True
                or setup_confirmations.get("billingCycleStartDay") is not True
                or setup_confirmations.get("timeZone") is not True
            ):
                raise LedgerError("首次设置必须先在实际设置页面确认主要记账货币、所在地区和每月统计起始日。")
            if adjustments and post_differences and data.get("confirmBalanceAdjustments") is not True:
                raise LedgerError("请先确认余额差额将记入调整流水。")

            saved_settings = dict(settings)
            saved_settings["onboardingStep"] = "skills"
            saved_settings["completeOnboarding"] = True

            account_results = []
            if accounts:
                from ledger_runtime import _save_web_account
                db = Database(self.db_path(uid))
                try:
                    db.initialize()
                    account_results = [_save_web_account(db, item) for item in accounts]
                    db.connection.commit()
                finally:
                    db.close()

            adjustment_result = []
            if adjustments:
                adjustment_date = str(data.get("adjustmentDate") or "").strip()
                if not adjustment_date:
                    raise LedgerError("请选择余额核对日期。")
                db = Database(self.db_path(uid))
                try:
                    db.initialize()
                    adjustment_result = serial(reconcile_account_balances(
                        db, adjustments, adjustment_date, post_differences=post_differences,
                    ))
                finally:
                    db.close()

            if category_changes:
                db = Database(self.db_path(uid))
                try:
                    db.initialize()
                    for change in category_changes:
                        action, category_data = change["action"], change["data"]
                        if action == "category":
                            category_id = db.add_category(category_data["name"], category_data["kind"])
                            for language in ("zh-CN", "ja-JP", "en-US"):
                                if category_data.get(language):
                                    db.set_category_translation(category_id, language, category_data[language])
                        else:
                            db.set_category_translation(
                                int(category_data["id"]), category_data["language"], category_data["name"],
                            )
                    db.connection.commit()
                finally:
                    db.close()

            settings_result = self._save_settings(uid, saved_settings)
            self.after_write(uid)
            return {
                "message": "教程中的全部修改已统一保存。",
                "settings": settings_result,
                "accounts": account_results,
                "categories": len(category_changes),
                "adjustments": adjustment_result,
            }
        if action == "payment_rules":
            if any(key[0] == uid for key in self.locks):
                raise LedgerError("请先等待当前 Agent 请求完成。")
            rules = data.get("profiles", [])
            if not isinstance(rules, list):
                raise LedgerError("付款规则格式无效，请刷新后重试。")
            db = Database(self.db_path(uid))
            try:
                account_rows = db.connection.execute(
                    "SELECT id,name,account_type,currency FROM accounts"
                ).fetchall()
                accounts_by_id = {str(int(row["id"])): row for row in account_rows}
                for rule in rules:
                    if not isinstance(rule, dict):
                        raise LedgerError("付款规则格式无效，请刷新后重试。")
                    parent = db.account(rule["payment_method"])
                    if parent["account_type"] == "points":
                        raise LedgerError("普通支付账户不能选择积分。")
                    order = rule.get("account_order", [rule["payment_method"]])
                    sources = rule.get("account_order_sources")
                    allocation_mode = str(rule.get("allocation_mode") or "split")
                    if sources is not None:
                        if not isinstance(sources, list) or len(sources) != len(order):
                            raise LedgerError("每个扣款来源都必须绑定一个账户和不足处理策略。")
                        normalized_sources = []
                        normalized_order = []
                        seen_source_ids = set()
                        for source in sources:
                            if not isinstance(source, dict):
                                raise LedgerError("扣款来源账户引用无效。")
                            raw_id = source.get("account_id")
                            if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
                                raise LedgerError("扣款来源账户引用无效。")
                            try:
                                source_id = str(int(raw_id))
                            except (TypeError, ValueError):
                                raise LedgerError("扣款来源账户引用无效。") from None
                            account = accounts_by_id.get(source_id)
                            if account is None:
                                raise LedgerError("扣款顺序中有账户已删除或无法识别，请移除该来源后再保存。")
                            if source_id in seen_source_ids:
                                raise LedgerError("扣款顺序不能包含重复账户。")
                            seen_source_ids.add(source_id)
                            strategy = source.get("insufficient_strategy")
                            if strategy not in {"partial", "skip"}:
                                raise LedgerError("不足处理策略只能选择可付一部分或不足时跳过。")
                            name = str(account["name"])
                            normalized_order.append(name)
                            normalized_sources.append({
                                "account_id": source_id,
                                "account_name": name,
                                "insufficient_strategy": strategy,
                            })
                        rule["account_order"] = normalized_order
                        rule["account_order_sources"] = normalized_sources
                        order_accounts = [accounts_by_id[source["account_id"]] for source in normalized_sources]
                    else:
                        order_accounts = [db.account(name) for name in order]
                        if allocation_mode == "per_source":
                            raise LedgerError("逐来源模式要求每个扣款来源都绑定账户和处理策略。")
                    currencies = {account["currency"] for account in order_accounts}
                    if len(currencies) != 1:
                        raise LedgerError("一个扣款顺序必须使用同一币种。")
                    if rule.get("currency") and rule["currency"] not in currencies:
                        raise LedgerError("规则币种必须与扣款账户一致。")
                try:
                    revision = self.stores(uid)["payment_store"].save_profiles(
                        rules, expected_revision=data.get("revision"),
                    )
                except PaymentPromptSettingsConflict as exc:
                    raise LedgerError("付款规则已在其他设备更新，请载入最新规则后手动合并。") from exc
            finally:
                db.close()
            self.after_write(uid)
            return {"message": "付款规则已保存。", "revision": revision}
        if action == "point_rewards":
            if any(key[0] == uid for key in self.locks):
                raise LedgerError("请先等待当前 Agent 请求完成。")
            rules = data.get("rules", [])
            if not isinstance(rules, list) or len(rules) > 100:
                raise LedgerError("积分返还规则无效，最多可设置100条。")
            delete_linked_rewards = data.get("deleteLinkedPointRewards", True)
            if not isinstance(delete_linked_rewards, bool):
                raise LedgerError("删除账目时的积分处理设置无效，请刷新页面后重试。")
            db = Database(self.db_path(uid))
            try:
                db.initialize()
                current_rules_raw = db.get_setting("point_reward_rules_v1", "[]")
                expected_revision = data.get("revision")
                current_revision = hashlib.sha256(current_rules_raw.encode("utf-8")).hexdigest()
                if expected_revision is not None and str(expected_revision) != current_revision:
                    raise LedgerError("积分返还规则已在其他设备更新，请载入最新规则后手动合并。")
                accounts = {
                    int(row["id"]): row for row in db.connection.execute(
                        "SELECT id,name,account_type,currency FROM accounts"
                    ).fetchall()
                }
                normalized = []
                blank_note_payment_ids = set()
                rule_ids = set()
                for rule in rules:
                    if not isinstance(rule, dict):
                        raise LedgerError("积分返还规则格式无效，请刷新页面后重试。")
                    payment_id = rule.get("payment_account_id")
                    points_id = rule.get("points_account_id")
                    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0
                           for value in (payment_id, points_id)):
                        raise LedgerError("请为每条规则选择有效的付款账户和积分账户。")
                    calculation_mode = str(rule.get("mode", "rate"))
                    timing = str(rule.get("timing", "immediate"))
                    def integer_value(key, default=0):
                        value = rule.get(key, default)
                        if isinstance(value, bool) or not isinstance(value, int):
                            raise LedgerError("积分返还规则中的数字格式无效，请检查后重试。")
                        return value

                    rate_bps = integer_value("rate_bps")
                    step_jpy = integer_value("step_jpy")
                    points_per_step = integer_value("points_per_step")
                    days_after = integer_value("days_after")
                    monthly_day = integer_value("monthly_day")
                    note = str(rule.get("note") or "").strip()
                    if len(note) > 500:
                        raise LedgerError("返还规则备注最多500个字符。")
                    rule_id = str(rule.get("rule_id") or "").strip()
                    if not rule_id:
                        rule_id = secrets.token_hex(12)
                    if len(rule_id) > 80 or not re.fullmatch(r"[A-Za-z0-9:_-]+", rule_id):
                        raise LedgerError("返还规则编号无效，请刷新页面后重试。")
                    if rule_id in rule_ids:
                        raise LedgerError("返还规则编号重复，请刷新页面后重试。")
                    rule_ids.add(rule_id)
                    payment = accounts.get(payment_id)
                    points = accounts.get(points_id)
                    if payment is None or payment["account_type"] == "points":
                        raise LedgerError("请选择有效的普通付款账户。")
                    if points is None or points["account_type"] != "points" or points["currency"] != "JPY":
                        raise LedgerError("返还积分必须存入已设置的积分账户。")
                    if calculation_mode == "rate":
                        if not 1 <= rate_bps <= 10000:
                            raise LedgerError("返还比例必须大于0且不超过100%。")
                        step_jpy = points_per_step = 0
                    elif calculation_mode == "threshold":
                        if not 1 <= step_jpy <= 1_000_000_000 or not 1 <= points_per_step <= 1_000_000_000:
                            raise LedgerError("每档消费金额和返还积分必须是1至1,000,000,000之间的整数。")
                        rate_bps = 0
                    else:
                        raise LedgerError("请选择有效的积分计算方式。")
                    if timing == "immediate":
                        days_after = monthly_day = 0
                    elif timing == "after_days":
                        if not 1 <= days_after <= 365:
                            raise LedgerError("延迟到账天数必须是1至365天之间的整数。")
                        monthly_day = 0
                    elif timing == "monthly_day":
                        if not 1 <= monthly_day <= 31:
                            raise LedgerError("每月到账日期必须是1日至31日。")
                        days_after = 0
                    else:
                        raise LedgerError("请选择有效的积分到账时间。")
                    if not note:
                        if payment_id in blank_note_payment_ids:
                            raise LedgerError("同一个付款账户只能有一条不带备注的默认返还规则。")
                        blank_note_payment_ids.add(payment_id)
                    normalized.append({
                        "rule_id": rule_id,
                        "payment_account_id": payment_id,
                        "points_account_id": points_id,
                        "mode": calculation_mode,
                        "rate_bps": rate_bps,
                        "step_jpy": step_jpy,
                        "points_per_step": points_per_step,
                        "timing": timing,
                        "days_after": days_after,
                        "monthly_day": monthly_day,
                        "note": note,
                        "enabled": rule.get("enabled", True) is not False,
                    })
                db.set_setting(
                    "point_reward_rules_v1",
                    json.dumps(normalized, ensure_ascii=False, separators=(",", ":")),
                    "Automatic points rewards by payment account",
                )
                db.set_setting(
                    "delete_linked_point_rewards_v1",
                    "true" if delete_linked_rewards else "false",
                    "Delete linked posted rewards when deleting a purchase",
                )
            finally:
                db.close()
            self.after_write(uid)
            saved_rules_raw = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
            return {
                "message": "积分返还规则已保存。", "count": len(normalized),
                "revision": hashlib.sha256(saved_rules_raw.encode("utf-8")).hexdigest(),
            }
        if action == "agent_reset":
            agent = str(data.get("agent", "bookkeeping"))
            if agent == "ledger_query":
                for specialist in ("bookkeeping", "food_health"):
                    self.conversations.pop((uid, specialist), None)
            elif agent in {"bookkeeping", "food_health"}:
                self.conversations.pop((uid, agent), None)
            else:
                raise LedgerError("Agent 无效。")
            return {"ok": True}
        if action == "cloud_disconnect":
            self._confirmed(data)
            cfg = self.config(uid)
            cfg["cloud"].pop(data["provider"], None)
            self.save_config(uid, cfg)
            return {"message": "已断开连接。"}
        db = Database(self.db_path(uid))
        try:
            db.initialize()
            db.time_zone = self.config(uid).get("timeZone", DEFAULT_TIME_ZONE)
            result = {"message": "已保存。"}
            if action in {"delete_transaction", "delete_transactions", "delete_account", "delete_asset", "delete_recurring",
                          "delete_food", "restore_credit", "delete_category"}:
                self._confirmed(data)
                self.backup(uid, "before-change", full=True)
            if action == "point_calendar_set":
                account_id = data.get("accountId")
                if isinstance(account_id, bool) or not isinstance(account_id, int):
                    raise LedgerError("请选择有效的积分账户。")
                result["pointCalendar"] = db.set_point_calendar_total(
                    account_id, str(data.get("date") or ""), data.get("amount"),
                )
                result["message"] = "积分日历已更新。"
            elif action == "point_calendar_pending_set":
                account_id = data.get("accountId")
                if isinstance(account_id, bool) or not isinstance(account_id, int):
                    raise LedgerError("请选择有效的积分账户。")
                result["pointCalendar"] = db.set_point_calendar_pending_total(
                    account_id, str(data.get("date") or ""), data.get("amount"),
                )
                result["message"] = "待到账积分计划已更新。"
            elif action == "point_reward_correct":
                transaction_id = data.get("transactionId")
                points_id = data.get("pointsAccountId")
                basis_minor = data.get("basisMinor")
                if isinstance(transaction_id, bool) or not isinstance(transaction_id, int) or transaction_id <= 0:
                    raise LedgerError("请选择有效的消费记录。")
                transaction = db.connection.execute(
                    "SELECT t.id,t.occurred_on,t.kind,t.account_id,t.balance_effect,t.needs_review,t.source,"
                    "t.currency,t.jpy_equiv_minor "
                    "FROM transactions t WHERE t.id=?",
                    (transaction_id,),
                ).fetchone()
                if (transaction is None or transaction["kind"] != "expense"
                        or transaction["balance_effect"] != "posted" or bool(transaction["needs_review"])
                        or transaction["account_id"] is None
                        or str(transaction["source"] or "").startswith("auto_point_reward:")):
                    raise LedgerError("所选记录已变化或不是有效的已入账消费，请刷新后重试。")
                payment_id = int(transaction["account_id"])
                if "savedRuleIds" in data:
                    if transaction["currency"] != "JPY" and transaction["jpy_equiv_minor"] is None:
                        raise LedgerError("这笔消费缺少日元参考汇率，请手动填写积分参考金额。")
                    rule_ids = data["savedRuleIds"]
                    if (not isinstance(rule_ids, list) or not 1 <= len(rule_ids) <= 100
                            or any(not isinstance(value, str) or not value for value in rule_ids)
                            or len(set(rule_ids)) != len(rule_ids)):
                        raise LedgerError("请选择有效的已保存积分规则。")
                    rules_raw = db.get_setting("point_reward_rules_v1", "[]")
                    if str(data.get("ruleRevision") or "") != hashlib.sha256(rules_raw.encode("utf-8")).hexdigest():
                        raise LedgerError("积分返还规则已更新，请刷新后重试。")
                    configured = json.loads(rules_raw)
                    selected = [
                        rule for rule in configured
                        if isinstance(rule, dict) and rule.get("enabled", True) is not False
                        and rule.get("payment_account_id") == payment_id
                        and rule.get("rule_id") in rule_ids
                    ]
                    if {rule["rule_id"] for rule in selected} != set(rule_ids):
                        raise LedgerError("所选积分规则不再适用于该付款账户，请刷新后重试。")
                    with db.connection:
                        reward_minor = db._sync_auto_point_reward(transaction_id, rule_overrides=selected)
                else:
                    if isinstance(points_id, bool) or not isinstance(points_id, int) or points_id <= 0:
                        raise LedgerError("请选择有效的积分账户。")
                    if (isinstance(basis_minor, bool) or not isinstance(basis_minor, int)
                            or not 0 <= basis_minor <= 9_223_372_036_854_775_807):
                        raise LedgerError("积分参考金额必须是0至可记录范围内的日元整数。")
                    points_account = db.connection.execute(
                        "SELECT id,account_type,currency FROM accounts WHERE id=?", (points_id,),
                    ).fetchone()
                    if (points_account is None or points_account["account_type"] != "points"
                            or points_account["currency"] != "JPY"):
                        raise LedgerError("请选择有效的日元积分账户。")
                    mode = str(data.get("mode") or "")
                    timing = str(data.get("timing") or "immediate")
                    def correction_integer(key):
                        value = data.get(key, 0)
                        if isinstance(value, bool) or not isinstance(value, int):
                            raise LedgerError("积分修正规则中的数字格式无效。")
                        return value
                    rate_bps = correction_integer("rateBps")
                    step_jpy = correction_integer("stepJpy")
                    points_per_step = correction_integer("pointsPerStep")
                    days_after = correction_integer("daysAfter")
                    monthly_day = correction_integer("monthlyDay")
                    if mode == "rate":
                        if not 1 <= rate_bps <= 10000:
                            raise LedgerError("返还比例必须大于0且不超过100%。")
                        step_jpy = points_per_step = 0
                    elif mode == "threshold":
                        if not 1 <= step_jpy <= 1_000_000_000 or not 1 <= points_per_step <= 1_000_000_000:
                            raise LedgerError("每档消费金额和积分必须是有效整数。")
                        rate_bps = 0
                    else:
                        raise LedgerError("请选择有效的积分计算方式。")
                    if timing == "immediate":
                        days_after = monthly_day = 0
                    elif timing == "after_days":
                        if not 1 <= days_after <= 365:
                            raise LedgerError("延迟到账天数必须为1至365天。")
                        monthly_day = 0
                    elif timing == "monthly_day":
                        if not 1 <= monthly_day <= 31:
                            raise LedgerError("每月到账日期必须为1日至31日。")
                        days_after = 0
                    else:
                        raise LedgerError("请选择有效的积分到账时间。")
                    rule_override = {
                        "payment_account_id": payment_id,
                        "points_account_id": points_id,
                        "mode": mode,
                        "rate_bps": rate_bps,
                        "step_jpy": step_jpy,
                        "points_per_step": points_per_step,
                        "timing": timing,
                        "days_after": days_after,
                        "monthly_day": monthly_day,
                    }
                    with db.connection:
                        reward_minor = db._sync_auto_point_reward(
                            transaction_id, rule_override=rule_override,
                            basis_minor_override=basis_minor,
                        )
                db.set_setting(
                    f"point_reward_manual_at:{transaction_id}",
                    (getattr(self, "_backup_created_at", None) or datetime.now(timezone.utc)).isoformat(),
                    "Protect manual points corrections from older background jobs",
                )
                cfg = self.config(uid)
                warning_rows = cfg.get("pointRewardWarnings", [])
                if isinstance(warning_rows, list):
                    cfg["pointRewardWarnings"] = [
                        row for row in warning_rows
                        if not isinstance(row, dict)
                        or transaction_id not in [int(value) for value in row.get("transactionIds", [])
                                                  if str(value).isdigit()]
                    ]
                self.save_config(uid, cfg)
                result.update({"message": "积分修正已保存。", "transactionId": transaction_id,
                               "rewardMinor": reward_minor})
            elif action == "reconcile":
                result["adjustments"] = serial(reconcile_account_balances(
                    db, data["amounts"], data.get("date") or self.local_today(uid),
                    post_differences=bool(data.get("postDifferences", True))))
            elif action == "rename_account":
                account_id = int(data.get("accountId") or 0)
                new_name = str(data.get("name") or "")
                account_row = db.connection.execute(
                    "SELECT id,name FROM accounts WHERE id=?", (account_id,)
                ).fetchone()
                if account_row is None:
                    raise LedgerError("找不到要修改的账户。请刷新后重试。")
                old_name = str(account_row["name"])
                if data.get("oldName") and str(data["oldName"]) != old_name:
                    raise LedgerError("这个账户已在其他操作中改名，请刷新后重试。")
                db.connection.execute("BEGIN IMMEDIATE")
                try:
                    db.rename_account(
                        account_id,
                        new_name,
                        expected_name=old_name,
                        commit=False,
                    )
                    db.connection.commit()
                except Exception:
                    db.connection.rollback()
                    raise
                result["message"] = f"账户称呼已改为“{new_name.strip()}”。"
            elif action == "credit_snapshot":
                result["snapshot"] = record_credit_snapshot(
                    db, data["account"], str(data["limit"]), str(data["available"]),
                    data.get("date") or self.local_today(uid), data.get("note", ""),
                    include_difference=bool(data.get("includeDifference", False)),
                )
                adjustment = result["snapshot"]
                if adjustment["transaction_id"]:
                    amount_text = format_account_amount(
                        abs(int(adjustment["difference_minor"])),
                        int(adjustment["minor_digits"]), adjustment["currency"], "credit",
                    )
                    basis_text = str(adjustment.get("comparison_basis") or "账面信用卡欠款")
                    previous_available = adjustment.get("previous_available_minor")
                    if previous_available is not None:
                        previous_available_text = format_account_amount(
                            int(previous_available), int(adjustment["minor_digits"]),
                            adjustment["currency"], "credit",
                        )
                        current_available_text = format_account_amount(
                            int(adjustment["available_minor"]), int(adjustment["minor_digits"]),
                            adjustment["currency"], "credit",
                        )
                        available_change = f"可用额度 {previous_available_text} → {current_available_text}；"
                    else:
                        available_change = ""
                    result["message"] = (
                        f"{available_change}额度快照已保存，与{basis_text}相比，"
                        f"已记入{adjustment['category_name']} {amount_text}。"
                    )
                elif data.get("includeDifference"):
                    result["message"] = "额度快照已保存，本次欠款估算与对比基准一致，未生成调整流水。"
                else:
                    result["message"] = "额度快照已保存，未计入账本。"
            elif action == "credit_repay":
                result["transaction_id"] = record_credit_card_repayment(
                    db, card_name=data["card"], source_account_name=data["source"],
                    amount=str(data["amount"]), occurred_on=data.get("date") or self.local_today(uid),
                    description=data.get("description", "信用卡还款"),
                    recovery_date=data.get("recoveryDate") or data.get("date") or self.local_today(uid),
                )
            elif action == "credit_plan":
                save_credit_repayment_schedule(db, card_name=data["card"], source_account_name=data["source"],
                                               first_due_date=data["date"], due_time=data.get("time") or "09:00",
                                               amount=data.get("amount") or None,
                                               recovery_mode=data.get("recoveryMode") or "same_day",
                                               recovery_day=int(data.get("recoveryDay") or 1),
                                               today_value=self.local_today(uid))
            elif action == "credit_plan_toggle":
                set_credit_repayment_schedule_enabled(db, card_name=data["card"], enabled=bool(data["enabled"]),
                                                      today_value=self.local_today(uid))
            elif action == "credit_plan_delete":
                delete_credit_repayment_schedule(db, card_name=data["card"])
            elif action == "restore_credit":
                db.restore_credit_snapshot_history(int(data["accountId"]), data["snapshotType"], int(data["snapshotId"]))
            elif action == "recurring":
                save_recurring_schedule(
                    db, name=data["name"], kind=data["kind"], amount=str(data["amount"]),
                    account_name=data["account"], category_name=data["category"],
                    frequency=data["frequency"], interval_count=int(data.get("interval", 1)),
                    first_date=data["date"], currency_code=data.get("currency") or None,
                    schedule_id=int(data["id"]) if data.get("id") else None)
            elif action == "recurring_toggle":
                set_recurring_schedule_enabled(db, int(data["id"]), bool(data["enabled"]))
            elif action == "delete_recurring":
                delete_recurring_schedule(db, int(data["id"]))
            elif action == "run_due":
                local_now = self.local_now(uid)
                current_date = local_now.date().isoformat()
                result["credit"] = serial(process_due_credit_repayments(db, current_date, local_now.strftime("%H:%M")))
                result["recurring"] = serial(process_due_recurring_transactions(db, current_date))
                result["points"] = serial(process_due_point_rewards(db, current_date))
            elif action == "asset":
                code = data["currency"]
                digits = db.currency(code)["minor_digits"]
                db.save_fixed_asset(
                    name=data["name"], acquisition_month=data["month"],
                    cost_minor=to_minor_allow_zero(str(data["cost"]), code, digits), currency=code,
                    useful_life_months=int(data["months"]),
                    include_in_balance_sheet=bool(data.get("included", True)),
                    disposal_month=data.get("disposal") or None,
                    asset_id=int(data["id"]) if data.get("id") else None)
            elif action == "delete_asset":
                db.delete_fixed_asset(int(data["id"]))
            elif action == "asset_toggle":
                db.set_fixed_asset_inclusion(int(data["id"]), bool(data["included"]))
            elif action == "food_purchase":
                db.add_food_purchases(data.get("date") or self.local_today(uid), data["items"])
            elif action == "food_eaten":
                db.add_food_consumptions(data.get("date") or self.local_today(uid), data["items"],
                                         meal=data.get("meal", ""), note=data.get("note", ""))
            elif action == "food_group":
                db.set_food_purchase_group(int(data["id"]), data["group"])
            elif action == "delete_food":
                if data["kind"] == "eaten":
                    db.delete_food_consumption(int(data["id"]))
                else:
                    db.delete_food_purchase_item(int(data["id"]))
            elif action in {"delete_transaction", "delete_transactions"}:
                raw_transaction_ids = [data["id"]] if action == "delete_transaction" else data.get("ids")
                if not isinstance(raw_transaction_ids, list):
                    raise LedgerError("批量删除列表无效，请刷新后重试。")
                if any(isinstance(value, bool) for value in raw_transaction_ids):
                    raise LedgerError("批量删除流水编号无效，请刷新后重试。")
                try:
                    transaction_ids = [int(value) for value in raw_transaction_ids]
                except (TypeError, ValueError, OverflowError) as exc:
                    raise LedgerError("批量删除流水编号无效，请刷新后重试。") from exc
                db.delete_transactions_with_backup(transaction_ids)
                cfg = self.config(uid)
                warning_rows = cfg.get("pointRewardWarnings", [])
                if isinstance(warning_rows, list):
                    deleted_ids = {str(value) for value in transaction_ids}
                    def warning_matches_deleted_transaction(warning):
                        if not isinstance(warning, dict):
                            return False
                        warning_transaction_ids = warning.get("transactionIds", [])
                        if not isinstance(warning_transaction_ids, (list, tuple, set)):
                            warning_transaction_ids = []
                        return (
                            str(warning.get("id", "")) in deleted_ids
                            or str(warning.get("transactionId", "")) in deleted_ids
                            or bool(deleted_ids.intersection(str(value) for value in warning_transaction_ids))
                        )

                    cfg["pointRewardWarnings"] = [
                        warning for warning in warning_rows
                        if not warning_matches_deleted_transaction(warning)
                    ]
                    self.save_config(uid, cfg)
            elif action == "edit_transaction":
                transaction_id = int(data["id"])
                before = db.connection.execute(
                    "SELECT t.kind,t.description,c.name AS category_name "
                    "FROM transactions t LEFT JOIN categories c ON c.id=t.category_id WHERE t.id=?",
                    (transaction_id,),
                ).fetchone()
                item_names = [str(row["item_name"]) for row in db.connection.execute(
                    "SELECT item_name FROM food_purchase_items WHERE transaction_id=? ORDER BY line_number",
                    (transaction_id,),
                ).fetchall()]
                backup_path = db.update_transaction_with_backup(
                    transaction_id,
                    occurred_on=str(data.get("date", "")),
                    kind=str(data.get("kind", "")),
                    amount=str(data.get("amount", "")),
                    currency=str(data.get("currency", "")),
                    description=str(data.get("description", "")),
                    category_name=data.get("category_name") or None,
                    account_name=data.get("account_name") or None,
                    to_account_name=data.get("to_account_name") or None,
                    to_amount=data.get("to_amount") or None,
                    memo_only=bool(data.get("memo_only", False)),
                    needs_review=bool(data.get("needs_review", False)),
                )
                after = db.connection.execute(
                    "SELECT t.kind,t.description,c.name AS category_name "
                    "FROM transactions t LEFT JOIN categories c ON c.id=t.category_id WHERE t.id=?",
                    (transaction_id,),
                ).fetchone()
                if (
                    before is not None and after is not None
                    and before["kind"] == "expense" and after["kind"] == "expense"
                    and before["category_name"] != after["category_name"]
                ):
                    remember_category_correction(
                        db,
                        old_description=str(before["description"] or ""),
                        new_description=str(after["description"] or ""),
                        category_name=str(after["category_name"] or ""),
                        item_names=item_names,
                    )
                result["backup"] = backup_path.name
                result["transactionIds"] = [transaction_id]
            elif action == "review_transaction":
                db.confirm_transaction_review(int(data["id"]), account_name=data.get("account") or None)
            elif action == "delete_account":
                db.delete_managed_account(data["name"])
            elif action == "category":
                category_id = db.add_category(data["name"], data["kind"])
                for language in ("zh-CN", "ja-JP", "en-US"):
                    if data.get(language):
                        db.set_category_translation(category_id, language, data[language])
            elif action == "category_translation":
                db.set_category_translation(int(data["id"]), data["language"], data["name"])
            elif action == "delete_category":
                row = db.connection.execute("SELECT * FROM categories WHERE id=?", (int(data["id"]),)).fetchone()
                if not row:
                    raise LedgerError("类别不存在。")
                db.connection.execute("UPDATE categories SET is_active=0 WHERE id=?", (int(data["id"]),))
                db.connection.commit()
            elif action == "budget":
                raw_items = data.get("items", {})
                if not isinstance(raw_items, dict):
                    raise LedgerError("预算分类格式无效，请重新填写。")
                items = {name: to_minor_allow_zero(str(value), "JPY", 0) for name, value in raw_items.items()}
                amount = sum(items.values())
                db.set_setting("monthly_jpy_budget_minor", str(amount), "Web budget")
                cycle_start_day = int(self.config(uid).get("billingCycleStartDay", 15))
                start, _ = billing_cycle(self.local_now(uid).date(), cycle_start_day)
                for key in (f"savings_plan:{start.isoformat()}", "savings_plan:monthly_template"):
                    db.set_setting(key, json.dumps({"items": items}, ensure_ascii=False))
                if data.get("goal") is not None:
                    db.set_setting("savings_goal_jpy", str(to_minor_allow_zero(str(data["goal"]), "JPY", 0)))
            elif action == "investment_save":
                positions = data.get("positions")
                if not isinstance(positions, list) or len(positions) > 200:
                    raise LedgerError("投资持仓资料无效，最多保存200项。")
                normalized = []
                seen_ids = set()
                allowed_kinds = {"fund", "jp_stock", "us_stock", "other"}
                allowed_currencies = {"JPY", "CNY", "USD"}
                time_zone = self.config(uid).get("timeZone", DEFAULT_TIME_ZONE)
                for row in positions:
                    if not isinstance(row, dict):
                        raise LedgerError("投资持仓资料无效，请重新填写。")
                    name = str(row.get("name") or "").strip()
                    if not name or len(name) > 120:
                        raise LedgerError("请填写产品名称（最多120个字）。")
                    kind = str(row.get("kind") or "other")
                    if kind not in allowed_kinds:
                        raise LedgerError("请选择有效的投资类型。")
                    currency = str(row.get("currency") or "JPY").upper()
                    if currency not in allowed_currencies:
                        raise LedgerError("投资币种目前支持 JPY、CNY 和 USD。")
                    digits = int(db.currency(currency)["minor_digits"])
                    cost_minor = to_minor_allow_zero(str(row.get("cost") or ""), currency, digits)
                    value_text = row.get("value")
                    if value_text is None or str(value_text).strip() == "":
                        value_text = row.get("cost")
                    value_minor = to_minor_allow_zero(str(value_text or ""), currency, digits)
                    if cost_minor <= 0:
                        raise LedgerError("累计投入金额必须大于0。")
                    position_id = str(row.get("id") or uuid.uuid4().hex).strip()
                    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", position_id) or position_id in seen_ids:
                        raise LedgerError("投资持仓编号无效或重复，请刷新后重试。")
                    seen_ids.add(position_id)
                    quantity = str(row.get("quantity") or "").strip()
                    if quantity and (len(quantity) > 32 or not re.fullmatch(r"\d{1,16}(?:\.\d{1,8})?", quantity)):
                        raise LedgerError("数量请填写非负数字，最多支持8位小数。")
                    fund_code = str(row.get("fundCode", row.get("fund_code", "")) or "").strip()
                    if fund_code and (kind != "fund" or not re.fullmatch(r"\d{6}", fund_code)):
                        raise LedgerError("自动估值目前只支持三菱UFJ资管基金的6位基金代码。")
                    if fund_code and (not quantity or float(quantity) <= 0):
                        raise LedgerError("填写基金代码后，持有口数必须大于0。")
                    updated_on = parse_date(str(row.get("updatedOn") or self.local_today(uid)), time_zone).isoformat()
                    normalized.append({
                        "id": position_id, "name": name, "kind": kind, "currency": currency,
                        "minor_digits": digits, "cost_minor": str(cost_minor), "value_minor": str(value_minor),
                        "quantity": quantity, "fund_code": fund_code, "updated_on": updated_on,
                    })
                db.set_setting(
                    "investment_positions_v1",
                    json.dumps(normalized, ensure_ascii=False, separators=(",", ":")),
                    "Manual investment holdings; excluded from account ledger totals",
                )
                result["message"] = "投资持仓已保存。"
                result["count"] = len(normalized)
            elif action == "food_preference":
                db.set_setting("food_review_purchases_count_as_eaten", "1" if data["enabled"] else "0")
            else:
                raise LedgerError("不支持此操作。")
        finally:
            db.close()
        self.after_write(uid)
        return result

    @staticmethod
    def _confirmed(data):
        if data.get("confirmed") is not True:
            raise LedgerError("请确认此操作后重试。")

    def _save_settings(self, uid, data):
        if any(key[0] == uid for key in self.locks):
            raise LedgerError("请先等待当前 Agent 请求完成。")
        cfg = self.config(uid)
        onboarding_step = str(data.get("onboardingStep") or "")
        completing_onboarding = data.get("completeOnboarding") is True
        if not bool(cfg.get("onboardingCompleted", True)):
            if onboarding_step not in {"base", "api", "agents", "skills"}:
                raise LedgerError("请按步骤完成新手引导。")
            if "baseCurrency" not in data or "billingCycleStartDay" not in data or "timeZone" not in data:
                raise LedgerError("请先设置主要记账货币、所在地区和每月统计起始日。")
            if completing_onboarding and onboarding_step != "skills":
                raise LedgerError("请先完成 API、Agent 和 Skill 设置。")
        requested_time_zone = data.get("timeZone", cfg.get("timeZone", DEFAULT_TIME_ZONE))
        if not is_supported_time_zone(requested_time_zone):
            raise LedgerError("请选择有效的所在地区。")
        if not bool(cfg.get("onboardingCompleted", True)) and "timeZone" not in data:
            raise LedgerError("请先设置所在地区。")
        previous_cycle_start_day = int(cfg.get("billingCycleStartDay", 15))
        requested_cycle_day = data.get("billingCycleStartDay", previous_cycle_start_day)
        if (
            isinstance(requested_cycle_day, bool)
            or not isinstance(requested_cycle_day, (int, str))
            or isinstance(requested_cycle_day, str) and not requested_cycle_day.strip().isdigit()
        ):
            raise LedgerError("账期起始日必须在1到31之间。")
        try:
            cycle_start_day = int(requested_cycle_day)
        except (TypeError, ValueError) as exc:
            raise LedgerError("账期起始日必须在1到31之间。") from exc
        if not 1 <= cycle_start_day <= 31:
            raise LedgerError("账期起始日必须在1到31之间。")
        current = {p["id"]: p for p in cfg["profiles"]}
        profiles = data.get("profiles", [])
        if not isinstance(profiles, list) or len(profiles) > 20:
            raise LedgerError("API 服务数量无效。")
        clean = []
        for profile in profiles:
            profile = dict(profile)
            profile["id"] = str(profile.get("id") or uuid.uuid4().hex)
            endpoint = str(profile.get("api_url", "")).strip()
            self._check_endpoint(endpoint)
            if not str(profile.get("name", "")).strip() or not str(profile.get("model", "")).strip():
                raise LedgerError("API 服务名称和模型不能为空。")
            if not profile.get("api_key") and not profile.get("clearKey"):
                profile["api_key"] = current.get(profile["id"], {}).get("api_key", "")
            profile.pop("keyPresent", None)
            profile.pop("clearKey", None)
            clean.append(profile)
        ids = {p["id"] for p in clean}
        for group in ("agents", "visionAgents"):
            mapping = data.get(group, cfg[group])
            if any(value and value not in ids for value in mapping.values()):
                raise LedgerError("Agent 所选服务已不存在。")
            cfg[group] = mapping
        cfg["profiles"] = clean
        if not bool(cfg.get("onboardingCompleted", True)) and onboarding_step == "api":
            if not any(str(profile.get("api_key") or "").strip() for profile in clean):
                raise LedgerError("请添加至少一个 API 服务并填写有效密钥。")
        if not bool(cfg.get("onboardingCompleted", True)) and onboarding_step in {"agents", "skills"}:
            for group in ("agents", "visionAgents"):
                for agent in ("bookkeeping", "food_health"):
                    profile_id = cfg[group].get(agent)
                    if not profile_id or not any(
                        profile["id"] == profile_id and str(profile.get("api_key") or "").strip()
                        for profile in clean
                    ):
                        raise LedgerError("请为记账和饮食 Agent 分配有效的文字及图片 API 服务。")
        cfg["scope"] = normalize_backup_scope(data.get("scope", cfg["scope"]))
        if not any(cfg["scope"].values()):
            raise LedgerError("至少选择一项备份内容。")
        cfg["autoSync"] = bool(data.get("autoSync", cfg["autoSync"]))
        cfg["saveImages"] = (
            self.receipt_image_archive_enabled()
            and bool(data.get("saveImages", cfg["saveImages"]))
        )
        for agent in ("bookkeeping", "food_health"):
            if self.conversations.get((uid, agent), {}).get("pending"):
                raise LedgerError("请先完成或取消当前记账，再更改设置。")
        skills = data.get("skills", {})
        if not isinstance(skills, dict) or any(not isinstance(content, str) or len(content.encode()) > 256 * 1024 for content in skills.values()):
            raise LedgerError("Skill 文本无效或超过256KB。")
        if completing_onboarding and any(not str(skills.get(agent) or "").strip() for agent in ("bookkeeping", "food_health")):
            raise LedgerError("请确认记账和饮食 Agent 都有 Skill 文本。")
        for agent, store_key in (("bookkeeping", "bookkeeping_skill_store"), ("food_health", "food_skill_store")):
            if agent in skills:
                content = str(skills[agent])
                if len(content.encode()) > 256 * 1024:
                    raise LedgerError("Skill 超过256KB。")
                store = self.stores(uid)[store_key]
                if content.strip():
                    target = self.folder(uid) / f"{agent}.md"
                    atomic(target, content.encode())
                    store.save_path(target)
                else:
                    store.clear()
        cfg["timeZone"] = requested_time_zone
        cfg["timeZoneConfigured"] = True
        cfg["billingCycleStartDay"] = cycle_start_day
        db = Database(self.db_path(uid))
        try:
            db.initialize()
            db.time_zone = requested_time_zone
            if completing_onboarding:
                account_count = int(db.connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])
                if account_count < 1:
                    raise LedgerError("请先至少添加一个账户资产。")
            requested_base_currency = data.get("baseCurrency")
            if requested_base_currency is not None:
                base_currency = str(requested_base_currency).strip().upper()
                try:
                    currency_row = db.currency(base_currency)
                except LedgerError as exc:
                    raise LedgerError("本位币仅支持 JPY、CNY 或 USD。") from exc
                if not bool(currency_row["is_monetary"]):
                    raise LedgerError("本位币必须选择货币币种。")
                if base_currency not in {"JPY", "CNY", "USD"}:
                    raise LedgerError("本位币仅支持 JPY、CNY 或 USD。")
                db.set_setting("base_currency", base_currency, "Web ledger base currency")
            now = regional_now(requested_time_zone).date()
            previous_start, _ = billing_cycle(now, previous_cycle_start_day)
            current_start, _ = billing_cycle(now, cycle_start_day)
            previous_plan_key = f"savings_plan:{previous_start.isoformat()}"
            current_plan_key = f"savings_plan:{current_start.isoformat()}"
            previous_plan = db.get_setting(previous_plan_key)
            if previous_plan and not db.get_setting(current_plan_key):
                db.set_setting(current_plan_key, previous_plan, "Carry budget to the updated billing cycle")
            db.set_setting(
                "time_zone", requested_time_zone,
                "Region used for dates and scheduled operations",
            )
            db.set_setting("billing_cycle_start_day", str(cycle_start_day), "Web billing cycle")
        finally:
            db.close()
        if completing_onboarding:
            cfg["onboardingCompleted"] = True
            cfg["onboardingStage"] = "complete"
        elif not bool(cfg.get("onboardingCompleted", True)):
            cfg["onboardingStage"] = {"base": "assets", "api": "agents", "agents": "skills"}.get(
                onboarding_step, str(cfg.get("onboardingStage") or "base"),
            )
        self.save_config(uid, cfg)
        self.conversations.pop((uid, "bookkeeping"), None)
        self.conversations.pop((uid, "food_health"), None)
        return {"message": "设置已应用。"}

    def _check_endpoint(self, endpoint):
        parts = urlsplit(endpoint)
        if parts.username or parts.password or not parts.hostname or parts.fragment:
            raise LedgerError("模型接口地址无效。")
        allow_local = os.environ.get("HOUSEHOLD_WEB_ALLOW_LOCAL_API") == "1"
        if parts.scheme != "https" and not (
            allow_local and parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}
        ):
            raise LedgerError("模型接口必须使用 HTTPS；本机模型需管理员开启本机接口。")
        try:
            addresses = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        except OSError as exc:
            raise LedgerError("无法解析模型接口地址。") from exc
        for address in addresses:
            ip = ipaddress.ip_address(address[4][0])
            if not ip.is_global and not (allow_local and ip.is_loopback):
                raise LedgerError("模型接口不能指向内网或系统元数据地址。")

    def _remote(self, uid, action, data, job):
        if action == 'startup_pull':
            if data.get('pendingOutbox'):
                raise LedgerError('手机有离线待同步记录，已暂停自动下载；请先完成同步。')
            return self._startup_pull(uid, cancelled=job.get('cancel'))
        if action == "agent":
            return self._agent(uid, data, job)
        provider = data.get("provider", "github")
        if provider not in {"github", "gitee"}:
            raise LedgerError("备份服务无效。")
        if action == "github_auth":
            with self.lock(uid):
                PullState(self.folder(uid) / 'cloud_pull_state.json').pause_downloads(choice_pending=True)
            challenge = request_device_code(GITHUB_APP_CLIENT_ID)
            job["result"] = {"userCode": challenge["user_code"], "verificationUri": challenge["verification_uri"],
                             "installUrl": GITHUB_APP_INSTALL_URL}
            job["message"] = "请在 GitHub 输入授权码并确认，再返回此页面。"
            tokens = poll_device_token(GITHUB_APP_CLIENT_ID, challenge["device_code"],
                                       challenge["interval"], challenge["expires_in"], job["cancel"].is_set)
            token, refresh = tokens["access_token"], tokens.get("refresh_token", "")
            client = GitHubClient(token, refresh_token=refresh, client_id=GITHUB_APP_CLIENT_ID)
        else:
            with self.lock(uid):
                cfg = self.config(uid)
                cloud = cfg["cloud"].get(provider, {})
            token = str(data.get("token") or cloud.get("token", ""))
            refresh = cloud.get("refresh_token", "")
            client = GitHubClient(token, refresh_token=refresh) if provider == "github" else GiteeClient(token)
        with self.lock(uid):
            cfg = self.config(uid)
            cloud = cfg["cloud"].get(provider, {})
        if action in {"github_auth", "cloud_connect"}:
            identity = client.current_user()
            name = str(data.get("repositoryName") or cloud.get("repositoryName") or "household-bookkeeping-data")
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name):
                raise LedgerError("仓库名无效。")
            repository, created = client.ensure_private_repository(identity["login"], name)
            # Connecting never uploads over an existing snapshot.
            sha = client.bundle_sha(repository)
            with self.lock(uid):
                cfg = self.config(uid)
                cfg["cloud"][provider] = {"token": client.token, "refresh_token": getattr(client, "refresh_token", ""),
                    "repositoryName": name, "repository": repository, "lastSha": None, "cloudSha": sha}
                self.save_config(uid, cfg)
            return {"message": "已连接。请选择上传或恢复现有备份。" if sha else "已连接，可以上传备份。",
                    "repository": repository, "hasBackup": bool(sha)}
        repository = cloud.get("repository")
        if not repository:
            raise LedgerError("请先连接备份服务。")
        if action == "cloud_restore":
            self._confirmed(data)
            with self.lock(uid):
                version = self.generations.get(uid, 0)
            body, sha = client.download_bundle_with_revision(repository)
            with self.lock(uid):
                if self.generations.get(uid, 0) != version:
                    raise LedgerError("下载期间本地数据已更新，请重新恢复，避免覆盖刚保存的记录。")
                result = self.restore(uid, body, provider)
                sync_revision = local_revision(self.db_path(uid), **self.stores(uid))
                PullState(self.folder(uid) / 'cloud_pull_state.json').resume_downloads()
        else:
            if not data.get("automatic"):
                self._confirmed(data)
            return self._upload_cloud_backup(uid, provider, client, repository, data, cloud)
        with self.lock(uid):
            cfg = self.config(uid)
            if cfg["cloud"].get(provider, {}).get("repository") == repository:
                cfg["cloud"][provider].update(lastSha=sha, token=client.token,
                                               refresh_token=getattr(client, "refresh_token", ""))
                self.save_config(uid, cfg)
                PullState(self.folder(uid) / 'cloud_pull_state.json').synced(
                    provider, repository, sha, sync_revision, sync_bundle_created_at(body))
        return result

    def _upload_cloud_backup(self, uid, provider, client, repository, data, cloud):
        automatic = bool(data.get("automatic"))
        with self._cloud_upload_lock(uid, provider):
            with self.lock(uid):
                cfg = self.config(uid)
                if automatic and not cfg["autoSync"]:
                    return {"skipped": True, "disabled": True, "message": "自动云备份已关闭。"}
                selected = cfg["cloud"].get(provider, {})
                if selected.get("repository") != repository or not selected.get("token"):
                    raise LedgerError("云端备份连接已变化，请刷新后重试。")
                cloud = deepcopy(selected)
                sync_revision = local_revision(self.db_path(uid), **self.stores(uid))

            checkpoint = PullState(self.folder(uid) / 'cloud_pull_state.json').load()
            known = checkpoint.get("clouds", {}).get(provider + ":" + repository, {})
            if automatic:
                remote_sha = client.bundle_sha(repository)
                with self.lock(uid):
                    cfg = self.config(uid)
                    selected = cfg["cloud"].get(provider, {})
                    if selected.get("repository") == repository:
                        selected.update(token=client.token,
                                        refresh_token=getattr(client, "refresh_token", ""))
                        self.save_config(uid, cfg)
                if remote_sha != cloud.get("lastSha"):
                    self.auto_status[uid] = f"{provider.title()} 存在其他设备的新备份；本机没有覆盖云端数据。"
                    return {"skipped": True, "remoteUpdated": True, "remoteSha": remote_sha}
                if (cloud.get("lastSha") and checkpoint.get("revision") == sync_revision
                        and known.get("sha") == cloud.get("lastSha")):
                    self.auto_status[uid] = f"{provider.title()} 云端备份已是最新。"
                    return {"skipped": True, "message": "云端备份已是最新。"}

            with self.lock(uid):
                sync_revision = local_revision(self.db_path(uid), **self.stores(uid))
                name, body = self.backup(uid, "upload")
            if provider == "gitee" and len(body) > MAX_GITEE_SYNC_BUNDLE_BYTES:
                raise LedgerError("备份包超过 Gitee 容量限制。")
            expected = cloud.get("lastSha") if automatic else client.bundle_sha(repository)
            sha = client.upload_bundle(repository, body, expected_sha=expected)
            with self.lock(uid):
                cfg = self.config(uid)
                selected = cfg["cloud"].get(provider, {})
                if selected.get("repository") == repository:
                    selected.update(lastSha=sha, token=client.token,
                                    refresh_token=getattr(client, "refresh_token", ""))
                    self.save_config(uid, cfg)
                    PullState(self.folder(uid) / 'cloud_pull_state.json').synced(
                        provider, repository, sha, sync_revision, sync_bundle_created_at(body))
            self.auto_status[uid] = f"{provider.title()} 自动备份完成。" if automatic else f"{provider.title()} 备份已上传。"
            return {"message": "上传完成。", "backup": name}

    def _startup_pull(self, uid, cancelled=None):
        with self.guard:
            if uid in self.pulling:
                raise LedgerError('此账号正在下载最新云端账本，请稍后再试。')
            if any(key[0] == uid for key in self.locks):
                raise LedgerError('Agent 正在处理请求，已暂停自动下载，请稍后重试。')
            self.pulling.add(uid)
        candidates = []
        try:
            with self.lock(uid):
                cfg = self.config(uid)
            for provider, cloud in cfg['cloud'].items():
                if provider not in {'github', 'gitee'} or not cloud.get('token') or not cloud.get('repository'):
                    continue
                repository = cloud['repository']
                client = (GitHubClient(cloud['token'], refresh_token=cloud.get('refresh_token', ''), client_id=GITHUB_APP_CLIENT_ID)
                          if provider == 'github' else GiteeClient(cloud['token']))
                def save(sha, provider=provider, repository=repository, client=client):
                    current = self.config(uid)
                    selected = current['cloud'].get(provider, {})
                    if selected.get('repository') != repository:
                        raise LedgerError('下载期间云端连接已改变，请重试。')
                    selected.update(lastSha=sha, token=client.token, refresh_token=getattr(client, 'refresh_token', ''))
                    self.save_config(uid, current)
                candidates.append((provider, repository, client, save))
            result = automatic_pull(self.db_path(uid), candidates,
                PullState(self.folder(uid) / 'cloud_pull_state.json'),
                lambda body, provider: self.restore(uid, body, provider)['backup'],
                stores=self.stores(uid), lock=self.lock(uid),
                cancelled=lambda: self.stop_event.is_set() or (cancelled is not None and cancelled.is_set()))
            self.auto_status[uid] = ('已自动下载最新云端账本，恢复前已备份本机数据。' if result['restored'] else
                                     '当前已是最新云端账本。' if result['status'] == 'current' else '')
            return result
        finally:
            # A GitHub refresh token may rotate during a read, even when the
            # later restore is paused by a local conflict. Keep it encrypted.
            try:
                with self.lock(uid):
                    current = self.config(uid)
                    for provider, repository, client, _ in candidates:
                        selected = current['cloud'].get(provider, {})
                        if selected.get('repository') == repository:
                            selected.update(token=client.token, refresh_token=getattr(client, 'refresh_token', ''))
                    if candidates:
                        self.save_config(uid, current)
            finally:
                with self.guard:
                    self.pulling.discard(uid)

    def _agent(self, uid, data, job):
        agent = data.get("agent", "bookkeeping")
        if agent not in {"bookkeeping", "food_health"}:
            raise LedgerError("Agent 无效。")
        key = (uid, agent)
        with self.guard:
            if key in self.locks:
                raise LedgerError("此 Agent 正在处理上一条请求。")
            self.locks[key] = True
        process = None
        receive = send = None
        try:
            cfg = self.config(uid)
            state = self.conversations.get(key, {})
            generation = self.generations.get(uid, 0)
            use_vision = bool(data.get("images"))
            profile_id = state.get("profileId") if state.get("pending") else (
                cfg["visionAgents" if use_vision else "agents"].get(agent)
            )
            profile = next((p for p in cfg["profiles"] if p["id"] == profile_id), None)
            if not profile:
                raise LedgerError("请先在设置中配置并分配 Agent 的 API 服务。")
            self._check_endpoint(profile["api_url"])
            stores = self.stores(uid)
            loaded = stores["bookkeeping_skill_store" if agent == "bookkeeping" else "food_skill_store"].load()
            hints = stores["payment_store"].load().get("profiles", [])
            with tempfile.TemporaryDirectory(prefix="ledger-mobile-agent-") as temp:
                directory = Path(temp)
                images = []
                incoming = data.get("images", [])
                if not isinstance(incoming, list) or len(incoming) > 5:
                    raise LedgerError("最多上传5张图片。")
                for index, image in enumerate(incoming):
                    raw = base64.b64decode(image["data"], validate=True)
                    if len(raw) > 10 * 1024 * 1024:
                        raise LedgerError("单张图片超过10MB。")
                    suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(image.get("type"))
                    if not suffix:
                        raise LedgerError("请使用 JPEG、PNG 或 WebP 图片。")
                    file = directory / f"image-{index}{suffix}"
                    file.write_bytes(raw)
                    images.append(load_image_attachment(file))
                context = multiprocessing.get_context("spawn")
                receive, send = context.Pipe(duplex=False)
                config = {**profile, "timeout": 600 if "127.0.0.1" in profile["api_url"] else 300}
                process = context.Process(target=run_isolated_request, args=(
                    str(self.db_path(uid)), str(directory / "baseline.sqlite3"), str(directory / "candidate.sqlite3"),
                    config, str(data.get("text", ""))[:24000], state.get("history", []),
                    state.get("pending"), hints, loaded["content"] if loaded else "", images, agent,
                    data.get("language", "zh-CN"), send), daemon=True)
                process.start()
                send.close()
                deadline = time.monotonic() + config["timeout"] + 60
                while not receive.poll(0.15):
                    if job["cancel"].is_set() or time.monotonic() > deadline:
                        process.terminate()
                        process.join(5)
                        if process.is_alive():
                            process.kill()
                            process.join()
                        raise LedgerError("请求已中断，本次结果未写入账本。")
                    if not process.is_alive():
                        raise LedgerError("处理进程已退出，本次结果未写入账本。")
                message = receive.recv()
                process.join(5)
                if job["cancel"].is_set():
                    raise LedgerError("请求已中断，本次结果未写入账本。")
                status, answer, history, pending, usage = message
                if status != "ok":
                    raise LedgerError(answer)
                with self.lock(uid):
                    if self.generations.get(uid, 0) != generation:
                        raise LedgerError("请求期间账本已更新，本次 Agent 结果没有写入。")
                    changed = merge_isolated_database(
                        self.db_path(uid), directory / "baseline.sqlite3", directory / "candidate.sqlite3")
                    receipt_images = images or state.get("receiptImages", [])
                    self.conversations[key] = {"history": history, "pending": pending,
                                               "profileId": profile_id,
                                               "receiptImages": receipt_images if pending else []}
                    if changed and agent == "bookkeeping" and cfg["saveImages"]:
                        from .receipt_images import archive_receipt_image
                        for attachment in receipt_images:
                            archive_receipt_image(attachment, stores["receipt_image_directory"])
                if changed:
                    self.after_write(uid)
                return {"answer": answer, "pending": pending is not None, "transactionIds": changed,
                        "usage": usage, "agent": agent}
        finally:
            if process is not None and process.is_alive():
                process.terminate()
                process.join(5)
            if receive:
                receive.close()
            if send:
                send.close()
            with self.guard:
                self.locks.pop(key, None)

    def after_write(self, uid):
        self.generations[uid] = self.generations.get(uid, 0) + 1
        try:
            self.backup(uid, "automatic", full=True)
            folder = self.folder(uid) / "backups"
            for old in sorted(folder.glob("automatic-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)[50:]:
                old.unlink()
        except Exception:
            self.auto_status[uid] = "记账已保存，但自动本地备份失败，请手动备份。"
        cfg = self.config(uid)
        if not cfg["autoSync"] or not cfg["cloud"]:
            return
        with self.guard:
            self.auto_pending.add(uid)
            if uid in self.auto_running:
                return
            self.auto_running.add(uid)
        threading.Thread(target=self._auto_upload, args=(uid,), daemon=True).start()

    def _auto_upload(self, uid):
        try:
            while True:
                with self.guard:
                    if uid not in self.auto_pending:
                        break
                    self.auto_pending.discard(uid)
                cfg = self.config(uid)
                for provider, cloud in cfg["cloud"].items():
                    if not cloud.get("token"):
                        continue
                    try:
                        result = self._remote(uid, "cloud_upload", {"provider": provider, "automatic": True}, {})
                        if result.get("remoteUpdated"):
                            self.auto_status[uid] = f"{provider.title()} 存在其他设备的新备份；本机没有覆盖云端数据。"
                        elif result.get("skipped"):
                            self.auto_status[uid] = f"{provider.title()} 云端备份已是最新。"
                        else:
                            self.auto_status[uid] = f"{provider.title()} 自动备份完成。"
                    except Exception:
                        self.auto_status[uid] = f"{provider.title()} 自动备份未完成，请检查网络、授权或云端版本。账目已保存。"
        finally:
            with self.guard:
                self.auto_running.discard(uid)

    def _scheduled_entries(self):
        while not self.stop_event.wait(60):
            for file in self.server.ledger_dir.glob("*.sqlite3"):
                uid = file.stem
                if not re.fullmatch(r"[a-f0-9-]{32,36}", uid):
                    continue
                try:
                    with self.lock(uid):
                        if uid in self.pulling or any(key[0] == uid for key in self.locks):
                            continue
                        db = Database(file)
                        try:
                            db.initialize()
                            config = self.config(uid)
                            time_zone = config.get("timeZone", DEFAULT_TIME_ZONE)
                            current_time = regional_now(time_zone)
                            db.time_zone = time_zone
                            local_date = current_time.date().isoformat()
                            credit = process_due_credit_repayments(db, local_date, current_time.strftime("%H:%M"))
                            recurring = process_due_recurring_transactions(db, local_date)
                            points = process_due_point_rewards(db, local_date)
                        finally:
                            db.close()
                    if any(row.get("transaction_id") for row in credit + recurring + points):
                        self.after_write(uid)
                except Exception:
                    self.auto_status[uid] = "到期项目未能自动记账，请在定期付款中检查。"
