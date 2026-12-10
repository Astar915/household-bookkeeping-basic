"""Cloudflare Worker payment-rule persistence without OS-specific locks."""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from bookkeeping.payment_preferences import PaymentPromptStore


class WorkerPaymentPromptStore:
    """Persist payment rules with the same validation and schema as the local store."""

    def __init__(self, path: Path):
        self.path = path
        self.backup_path = path.with_suffix(path.suffix + ".bak")
        self._store_type = PaymentPromptStore

    @staticmethod
    def _digest(payload: bytes | None) -> str:
        return hashlib.sha256(payload if payload is not None else b"<missing-payment-settings>").hexdigest()

    @staticmethod
    def _mode_is_explicit(profile: dict[str, Any]) -> bool:
        marker = profile.get("_allocation_mode_explicit")
        if marker is None:
            return "allocation_mode" in profile
        if not isinstance(marker, bool):
            raise ValueError("profile allocation mode marker is invalid")
        return marker

    def _parse_saved_settings(self, saved: dict[str, Any]) -> dict[str, Any]:
        value = self._store_type._parse_settings(saved)
        raw_profiles = saved.get("profiles", [])
        for raw, profile in zip(raw_profiles, value["profiles"]):
            marker = raw.get("_allocation_mode_explicit")
            if not isinstance(marker, bool):
                marker = "allocation_mode" in raw
            profile["_allocation_mode_explicit"] = marker
        return value

    def load_snapshot(self) -> tuple[dict[str, Any], str]:
        choices = []
        errors = []
        for path in (self.path, self.backup_path):
            if not path.is_file():
                continue
            try:
                payload = path.read_bytes()
                saved = json.loads(payload.decode("utf-8"))
                value = self._parse_saved_settings(saved)
                revision = saved.get("revision")
                choices.append((int(revision or 0), path, value, payload))
            except Exception as exc:
                errors.append(exc)
        if not choices:
            if errors:
                raise ValueError("支付规则和备份都无法读取，请重新保存支付规则。") from errors[-1]
            return {"profiles": [], "default_index": None}, self._digest(None)
        _revision, source, value, payload = max(choices, key=lambda item: item[0])
        if source != self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_bytes(payload)
        return value, self._digest(payload)

    def load(self) -> dict[str, Any]:
        return self.load_snapshot()[0]

    def save_profiles(self, profiles, *, expected_revision=None) -> str:
        current, revision = self.load_snapshot()
        if expected_revision is not None and expected_revision != revision:
            raise ValueError("支付规则已在其他设备修改，请刷新后再保存。")

        raw_profiles = [dict(profile) for profile in profiles]
        explicit_modes = [self._mode_is_explicit(profile) for profile in raw_profiles]
        parse_profiles = []
        for profile, is_explicit in zip(raw_profiles, explicit_modes):
            profile.pop("_allocation_mode_explicit", None)
            if not is_explicit:
                profile.pop("allocation_mode", None)
            parse_profiles.append(profile)
        normalized = self._store_type._parse_settings({
            "version": 2,
            "profiles": parse_profiles,
            "default_index": current.get("default_index"),
        })
        persisted = []
        for profile, is_explicit in zip(normalized["profiles"], explicit_modes):
            row = dict(profile)
            if not is_explicit:
                row.pop("allocation_mode", None)
            persisted.append(row)

        previous_revision = 0
        for candidate in (self.path, self.backup_path):
            try:
                previous_revision = max(
                    previous_revision,
                    int(json.loads(candidate.read_text("utf-8")).get("revision", 0)),
                )
            except Exception:
                pass
        body = json.dumps({
            "version": 2,
            "revision": previous_revision + 1,
            "profiles": persisted,
            "default_index": normalized["default_index"],
        }, ensure_ascii=False, indent=2).encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file():
            shutil.copyfile(self.path, self.backup_path)
        self._store_type._write_bytes_atomically(self.path, body)
        return self._digest(body)
