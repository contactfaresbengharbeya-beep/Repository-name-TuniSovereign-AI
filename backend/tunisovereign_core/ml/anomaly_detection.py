"""
Anomaly detection for medication monitoring (Week 2).

THE IDEA IN SIMPLE ENGLISH
--------------------------
IsolationForest is an "odd one out" detector. It builds many random decision trees. Each tree keeps cutting
the data with random questions ("is the value above 3.7?") until every point is alone in its own box.
  * A normal point sits in a crowd, so it needs MANY cuts to be isolated.
  * An unusual point is far from the crowd, so it is isolated after only a FEW cuts.
The average number of cuts becomes the anomaly score: fewer cuts = more unusual.

WHAT WE FEED THE MODEL
----------------------
A small clinic and a big hospital dispense very different amounts, so raw numbers cannot be compared.
We divide each number by that position's own "normal level" (its average during training). A value of 1.0
means "normal for this position", 4.0 means "four times its normal level". Four features per hour:
  1. dispensed_vs_normal           units dispensed this hour
  2. prescriptions_vs_normal       prescriptions dispensed this hour
  3. unexplained_stock_loss        stock that disappeared WITHOUT being dispensed
  4. last_6h_dispensed_vs_normal   units dispensed during the last 6 hours (a slower, smoother signal)

A SECOND, SIMPLE CHECK: THE STOCK-BALANCE RULE
----------------------------------------------
IsolationForest only notices things that vary in its training data. If a position never lost stock
without dispensing during training, the "unexplained stock loss" feature is always 0 and the forest
cannot learn to cut on it (our first evaluation showed exactly this blind spot). So we add a plain
accounting rule: stock cannot fall by more than what was dispensed. If it does, by at least
``stock_loss_ratio_threshold`` times the position's normal hourly level (and at least 1 unit), the hour
is flagged too. Every result says which check found it (``detected_by``).

IMPORTANT: an anomaly is only a statistical warning for a human to look at. It does not prove fraud,
theft or wrongdoing. Real causes can be an epidemic, a new clinic opening, or a data entry error.
"""
from dataclasses import dataclass
from datetime import timedelta
from typing import Dict, List, Optional

import numpy as np
from sklearn.ensemble import IsolationForest

from .records import HourlyRecord, InsufficientDataError, InvalidInputError

# Rule: a "normal level" is never smaller than this, so we never divide by zero for a quiet position.
MINIMUM_NORMAL_LEVEL = 0.25
MIN_UNEXPLAINED_LOSS_UNITS = 1.0  # the stock-balance rule ignores losses smaller than this (rounding noise)

DISCLAIMER = (
    "Statistical warning for human review only. An anomaly does not prove fraud or wrongdoing; "
    "an epidemic, a data entry error or a supply change can look the same."
)


@dataclass
class DetectorSettings:
    """Model parameters. Everything is configurable; the defaults are explained in the comments."""

    n_estimators: int = 100  # number of random trees (more = more stable, slower)
    contamination: float = 0.02  # share of training hours we EXPECT to be unusual (0 < x <= 0.5)
    random_state: int = 42  # fixed seed so the same data always gives the same answer
    min_training_rows: int = 48  # fewer hourly records than this is not enough to learn "normal"
    # Stock-balance rule: flag an hour when the unexplained stock loss is at least this many times the
    # position's normal hourly dispensing. 3.0 is a round, documented default (not tuned on test data).
    stock_loss_ratio_threshold: float = 3.0

    def validate(self) -> None:
        if not isinstance(self.n_estimators, int) or self.n_estimators < 10:
            raise InvalidInputError("n_estimators must be a whole number of at least 10.")
        if not isinstance(self.contamination, (int, float)) or not 0 < self.contamination <= 0.5:
            raise InvalidInputError("contamination must be a number above 0 and at most 0.5.")
        if not isinstance(self.min_training_rows, int) or self.min_training_rows < 10:
            raise InvalidInputError("min_training_rows must be a whole number of at least 10.")
        if not isinstance(self.stock_loss_ratio_threshold, (int, float)) or self.stock_loss_ratio_threshold <= 0:
            raise InvalidInputError("stock_loss_ratio_threshold must be a number above 0.")


@dataclass
class AnomalyResult:
    """The model's verdict for one hour of one medication position."""

    node_code: str
    timestamp: object  # datetime
    anomaly_score: float  # higher = more unusual (about 0.3 normal ... 0.7+ very unusual)
    is_unusual: bool
    kind_hint: str  # which kind of behaviour looks odd
    explanation: str  # plain-English reason
    observed: Dict[str, float]  # the actual numbers behind the verdict
    detected_by: str = "none"  # "isolation_forest", "stock_balance_rule" or "both"

    def to_dict(self) -> dict:
        return {
            "node_code": self.node_code,
            "timestamp": self.timestamp.isoformat(),
            "anomaly_score": round(self.anomaly_score, 4),
            "is_unusual": self.is_unusual,
            "kind_hint": self.kind_hint,
            "explanation": self.explanation,
            "observed": self.observed,
            "detected_by": self.detected_by,
        }


def _group_by_node(records: List[HourlyRecord]) -> Dict[str, List[HourlyRecord]]:
    groups: Dict[str, List[HourlyRecord]] = {}
    for record in records:
        groups.setdefault(record.node_code, []).append(record)
    for rows in groups.values():
        rows.sort(key=lambda r: r.timestamp)
    return groups


def _check_records(records) -> None:
    if not isinstance(records, list) or any(not isinstance(r, HourlyRecord) for r in records):
        raise InvalidInputError("records must be a list of HourlyRecord objects.")


class MedicationAnomalyDetector:
    """Learn what 'normal' looks like from training records, then score any records."""

    def __init__(self, settings: Optional[DetectorSettings] = None):
        self.settings = settings or DetectorSettings()
        self.settings.validate()
        self.model: Optional[IsolationForest] = None
        # node_code -> (normal dispensed per hour, normal prescriptions per hour)
        self.normal_levels: Dict[str, tuple] = {}

    # ------------------------------------------------------------------ learning
    def fit(self, training_records: List[HourlyRecord]) -> "MedicationAnomalyDetector":
        _check_records(training_records)
        if len(training_records) < self.settings.min_training_rows:
            raise InsufficientDataError(
                f"Need at least {self.settings.min_training_rows} clean hourly records to learn what is normal, "
                f"but only {len(training_records)} are available."
            )

        # Step 1: the normal level of every position = its average during training.
        self.normal_levels = {}
        for node_code, rows in _group_by_node(training_records).items():
            average_dispensed = sum(r.dispensed_units for r in rows) / len(rows)
            average_rx = sum(r.rx_count for r in rows) / len(rows)
            self.normal_levels[node_code] = (
                max(average_dispensed, MINIMUM_NORMAL_LEVEL),
                max(average_rx, MINIMUM_NORMAL_LEVEL),
            )

        # Step 2: turn the training hours into numbers and let IsolationForest learn from them.
        features, _ = self._build_features(training_records)
        self.model = IsolationForest(
            n_estimators=self.settings.n_estimators,
            contamination=self.settings.contamination,
            random_state=self.settings.random_state,
        )
        self.model.fit(features)
        return self

    # ------------------------------------------------------------------ scoring
    def score(self, records: List[HourlyRecord]) -> List[AnomalyResult]:
        """Score every record. Records of a position that was not seen during training are skipped."""
        if self.model is None:
            raise InvalidInputError("The detector has not been trained yet. Call fit() first.")
        _check_records(records)
        known = [r for r in records if r.node_code in self.normal_levels]
        if not known:
            return []

        features, ordered = self._build_features(known)
        raw_scores = -self.model.score_samples(features)  # flip the sign so that higher = more unusual
        flags = self.model.predict(features) == -1  # -1 means "outlier" in scikit-learn

        results = []
        for record, row, score, model_flag in zip(ordered, features, raw_scores, flags):
            normal_dispensed = self.normal_levels[record.node_code][0]
            loss_ratio = float(row[2])
            loss_units = loss_ratio * normal_dispensed

            # Check 1: IsolationForest says "odd one out".  Check 2: the stock-balance rule (see top of file).
            rule_flag = (
                loss_ratio >= self.settings.stock_loss_ratio_threshold and loss_units >= MIN_UNEXPLAINED_LOSS_UNITS
            )
            is_unusual = bool(model_flag) or rule_flag

            if not is_unusual:
                kind, explanation, found_by = "NORMAL", "Within the normal range for this position.", "none"
            elif rule_flag and not model_flag:
                kind, explanation = self._explain_stock_loss(loss_units, normal_dispensed)
                found_by = "stock_balance_rule"
            else:
                kind, explanation = self._explain(record, row)
                found_by = "both" if rule_flag else "isolation_forest"
                if rule_flag and kind != "UNEXPECTED_STOCK_DEPLETION":
                    # Both checks fired, for different reasons: do not hide the stock loss.
                    _, loss_text = self._explain_stock_loss(loss_units, normal_dispensed)
                    explanation += " In addition, " + loss_text[0].lower() + loss_text[1:]

            results.append(
                AnomalyResult(
                    node_code=record.node_code,
                    timestamp=record.timestamp,
                    anomaly_score=float(score),
                    is_unusual=is_unusual,
                    kind_hint=kind,
                    explanation=explanation,
                    observed={
                        "dispensed_units": record.dispensed_units,
                        "prescriptions": record.rx_count,
                        "stock_level": record.stock_level,
                    },
                    detected_by=found_by,
                )
            )
        return results

    # ------------------------------------------------------------------ helpers
    def _build_features(self, records: List[HourlyRecord]):
        """Return (feature matrix, records in the same row order). Uses only the PAST of each hour."""
        rows, ordered = [], []
        for node_code, node_records in _group_by_node(records).items():
            normal_dispensed, normal_rx = self.normal_levels[node_code]
            for index, record in enumerate(node_records):
                previous = node_records[index - 1] if index > 0 else None

                # Stock that vanished without being dispensed. Deliveries only ADD stock, so a fall in
                # stock that is bigger than the dispensed amount is "unexplained". We need the previous
                # hour to compute it; if the previous hour is missing we use 0 (we do not guess).
                unexplained_loss = 0.0
                if previous is not None and record.timestamp - previous.timestamp == timedelta(hours=1):
                    stock_drop = previous.stock_level - record.stock_level
                    unexplained_loss = max(0.0, stock_drop - record.dispensed_units)

                # Units dispensed during this hour and the 5 hours before it.
                last_six_hours = [
                    r.dispensed_units
                    for r in node_records[max(0, index - 5): index + 1]
                    if record.timestamp - r.timestamp < timedelta(hours=6)
                ]

                rows.append([
                    record.dispensed_units / normal_dispensed,
                    record.rx_count / normal_rx,
                    unexplained_loss / normal_dispensed,
                    sum(last_six_hours) / (6 * normal_dispensed),
                ])
                ordered.append(record)
        return np.array(rows, dtype=float), ordered

    @staticmethod
    def _explain_stock_loss(loss_units: float, normal_dispensed: float) -> tuple:
        return (
            "UNEXPECTED_STOCK_DEPLETION",
            f"Stock fell by about {loss_units:.1f} units more than dispensing explains "
            f"(this position normally dispenses {normal_dispensed:.1f} units per hour).",
        )

    def _explain(self, record: HourlyRecord, features) -> tuple:
        """Pick the feature that looks most unusual and describe it in plain English."""
        normal_dispensed, normal_rx = self.normal_levels[record.node_code]
        dispensed_ratio, rx_ratio, loss_ratio, six_hour_ratio = (float(x) for x in features)

        # The feature with the biggest value is the main reason for the warning.
        strongest = max(
            [("dispensed", dispensed_ratio), ("rx", rx_ratio), ("loss", loss_ratio), ("six_hour", six_hour_ratio)],
            key=lambda pair: pair[1],
        )[0]

        if strongest == "loss":
            return self._explain_stock_loss(loss_ratio * normal_dispensed, normal_dispensed)
        if strongest == "rx":
            return (
                "ABNORMAL_DISPENSING_ACTIVITY",
                f"{record.rx_count:.0f} prescriptions were dispensed this hour, {rx_ratio:.1f} times the normal "
                f"level of {normal_rx:.1f} per hour.",
            )
        if strongest == "six_hour":
            return (
                "UNUSUAL_CONSUMPTION",
                f"Consumption over the last 6 hours is {six_hour_ratio:.1f} times the normal level "
                f"({normal_dispensed:.1f} units per hour).",
            )
        return (
            "UNUSUAL_CONSUMPTION",
            f"{record.dispensed_units:.0f} units were dispensed this hour, {dispensed_ratio:.1f} times the "
            f"normal level of {normal_dispensed:.1f} units per hour.",
        )
