"""
Pricing Matrix Engine with Dynamic ATM Centering (ATM +/- 10 strikes real-time sliding window).
Thread-safe for concurrent background market feed updates and async/sync HTTP readers.
"""
import threading
from typing import Dict, List, Tuple, Any, Optional
from .combo import OptionQuote, ComboResult, generate_6leg_butterfly, calculate_straddle
from .churn_tracker import ChurnTracker
from config import engine_config

class PricingMatrix:
    def __init__(
        self,
        initial_spot: float = engine_config.default_spot,
        strikes_above_below: int = engine_config.strikes_above_below,
        step: int = engine_config.strike_step,
        combos_current: Optional[List[Tuple[int, int, str]]] = None,
        combos_next: Optional[List[Tuple[int, int, str]]] = None,
        current_expiry: str = "current",
        next_expiry: str = "nxt"
    ):
        self._lock = threading.RLock()
        self.step = step
        self.strikes_above_below = strikes_above_below
        self.spot = initial_spot
        self.atm = int(round(initial_spot / self.step) * self.step)
        
        # 10 strikes below ATM, ATM, 10 strikes above ATM -> 21 rows
        self.centers = [self.atm + (i * self.step) for i in range(-self.strikes_above_below, self.strikes_above_below + 1)]
        
        self.combos_current = combos_current or engine_config.combos_current
        self.combos_next = combos_next or engine_config.combos_next
        self.current_expiry = current_expiry
        self.next_expiry = next_expiry
        self.current_expiry_date: str = "Current Expiry"
        self.next_expiry_date: str = "Next Expiry"
        self.lot_size: int = engine_config.default_lot_size
        
        # Real-time Churning Tracker (Strict High Level detection)
        self.churn_tracker = ChurnTracker(band_tolerance=0.15, min_channel_pts=2.0)
        
        # Real-time SCmp Peak / Sell Signal Detector (ATM-only configured target levels)
        # Key: (combo_label, center) -> {"min": float, "max": float, "last": float, "peak": bool}
        self.scmp_extremes: Dict[Tuple[str, float], Dict[str, Any]] = {}
        self.sell_signal_targets: Dict[str, Tuple[float, float]] = dict(engine_config.sell_signal_targets)
        
        # Cache for quotes: key is f"{expiry}_{strike}_{opt_type}" or f"{strike}_{opt_type}"
        self.quotes_map: Dict[str, OptionQuote] = {}
        
        # Computed results
        self.results_current: Dict[str, Dict[float, ComboResult]] = {}
        self.results_next: Dict[str, Dict[float, ComboResult]] = {}
        self.straddles_current: Dict[float, Dict[str, Optional[float]]] = {}

    def set_metadata(self, current_exp: Optional[str] = None, next_exp: Optional[str] = None, lot_size: Optional[int] = None):
        with self._lock:
            if current_exp:
                self.current_expiry_date = current_exp
            if next_exp:
                self.next_expiry_date = next_exp
            if lot_size and lot_size > 0:
                self.lot_size = int(lot_size)

    def set_spot(self, spot: float):
        """
        Updates spot price in real time. If ATM shifts, slides the 21-strike window dynamically.
        """
        if spot <= 0:
            return
        with self._lock:
            self.spot = spot
            new_atm = int(round(spot / self.step) * self.step)
            if new_atm != self.atm:
                print(f"[PricingMatrix] ATM Strike Shifted: {self.atm} -> {new_atm} (Spot: {spot})")
                self.atm = new_atm
                self.centers = [self.atm + (i * self.step) for i in range(-self.strikes_above_below, self.strikes_above_below + 1)]
                self.recompute_all()

    def get_required_strikes(self) -> Dict[str, set]:
        """
        Determines all unique (strike, option_type) required for subscription.
        Covers a wide range (+/- 25 strikes around spot) to ensure no dropped subscriptions during intraday trends.
        """
        with self._lock:
            req_current = set()
            req_next = set()
            
            base_atm = int(round(self.spot / self.step) * self.step)
            extended_centers = [base_atm + (i * self.step) for i in range(-25, 26)]
            
            for center in extended_centers:
                # Current expiry combos
                for gap, wing, _ in self.combos_current:
                    pe_mid = center - (gap / 2.0)
                    ce_mid = center + (gap / 2.0)
                    req_current.add((pe_mid - wing, "PE"))
                    req_current.add((pe_mid, "PE"))
                    req_current.add((pe_mid + wing, "PE"))
                    req_current.add((ce_mid - wing, "CE"))
                    req_current.add((ce_mid, "CE"))
                    req_current.add((ce_mid + wing, "CE"))
                    
                # Next expiry combos
                for gap, wing, _ in self.combos_next:
                    pe_mid = center - (gap / 2.0)
                    ce_mid = center + (gap / 2.0)
                    req_next.add((pe_mid - wing, "PE"))
                    req_next.add((pe_mid, "PE"))
                    req_next.add((pe_mid + wing, "PE"))
                    req_next.add((ce_mid - wing, "CE"))
                    req_next.add((ce_mid, "CE"))
                    req_next.add((ce_mid + wing, "CE"))
                    
                # Straddles
                req_current.add((center, "CE"))
                req_current.add((center, "PE"))
                
            return {
                "current": req_current,
                "next": req_next
            }
        
    def update_quote(self, quote: OptionQuote):
        with self._lock:
            key = f"{quote.expiry}_{int(quote.strike)}_{quote.option_type}"
            self.quotes_map[key] = quote
            if quote.expiry == self.current_expiry or not quote.expiry:
                self.quotes_map[f"{int(quote.strike)}_{quote.option_type}"] = quote

    def update_quotes_batch(self, quotes: List[OptionQuote]):
        with self._lock:
            for q in quotes:
                key = f"{q.expiry}_{int(q.strike)}_{q.option_type}"
                self.quotes_map[key] = q
                if q.expiry == self.current_expiry or not q.expiry:
                    self.quotes_map[f"{int(q.strike)}_{q.option_type}"] = q

    def _get_sell_target(self, label: str) -> Optional[Tuple[float, float]]:
        """
        Resolves the configured (min_trigger, high_target) for a combo label
        (e.g., '700/300' or '700/300 nxt' -> (125.0, 126.0)).
        Returns None for combos that do not generate sell signals.
        """
        base_combo = label.split()[0]
        target = self.sell_signal_targets.get(base_combo)
        if not target:
            return None
        low_lvl, high_lvl = float(target[0]), float(target[1])
        return (min(low_lvl, high_lvl), max(low_lvl, high_lvl))

    def _update_and_check_scmp_peak(self, label: str, center: float, scmp: float) -> bool:
        """
        Evaluates whether to generate a SELL signal for (label, center).

        Strict Rules:
        1. ONLY at the ATM strike (`center == self.atm`). Non-ATM strikes never trigger.
        2. ONLY for configured target combos:
           700/300 (125/126), 900/300 (99/100), 1200/400 (130/131),
           900/400 (174/175), 800/300 (108/109), 1000/300 (90/91),
           1500/500 (244/245).
        3. Generates SELL signal when SCmp reaches or exceeds the target level (`scmp >= min_trigger`).
        """
        ext = self.scmp_extremes.setdefault((label, center), {
            "min": scmp,
            "max": scmp,
            "last": scmp,
            "peak": False,
            "updates": 0
        })
        ext["updates"] = ext.get("updates", 0) + 1
        if scmp > ext["max"]:
            ext["max"] = scmp
        if scmp < ext["min"]:
            ext["min"] = scmp
        ext["last"] = scmp

        is_sell_signal = False
        if center == self.atm:
            target = self._get_sell_target(label)
            if target is not None and scmp >= target[0]:
                is_sell_signal = True

        ext["peak"] = is_sell_signal
        return is_sell_signal

    def get_active_sell_signals(self) -> List[Dict[str, Any]]:
        """
        Returns all currently active ATM-only Sell Signals across Current and Next expiries.
        """
        with self._lock:
            signals: List[Dict[str, Any]] = []
            for section_name, combos, results in (
                ("current", self.combos_current, self.results_current),
                ("next", self.combos_next, self.results_next),
            ):
                for _, _, label in combos:
                    target = self._get_sell_target(label)
                    if target is None:
                        continue
                    res = results.get(label, {}).get(self.atm)
                    if res and res.is_valid and res.scmp is not None and res.scmp >= target[0]:
                        signals.append({
                            "section": section_name,
                            "combo": label,
                            "strike": self.atm,
                            "scmp": round(res.scmp, 2),
                            "target_min": target[0],
                            "target_high": target[1],
                            "target_label": f"{int(target[0])}/{int(target[1])}",
                        })
            return signals

    def recompute_all(self):
        """
        Recomputes all combos for the active centers (ATM +/- 10 strikes).
        """
        with self._lock:
            # Current Expiry
            for gap, wing, label in self.combos_current:
                if label not in self.results_current:
                    self.results_current[label] = {}
                for center in self.centers:
                    res = generate_6leg_butterfly(center, gap, wing, self.quotes_map, expiry=self.current_expiry)
                    self.results_current[label][center] = res
                    if res.is_valid and res.scmp is not None:
                        self.churn_tracker.update_price(label, center, res.scmp)
                        self._update_and_check_scmp_peak(label, center, res.scmp)

            # Next Expiry
            for gap, wing, label in self.combos_next:
                if label not in self.results_next:
                    self.results_next[label] = {}
                for center in self.centers:
                    res = generate_6leg_butterfly(center, gap, wing, self.quotes_map, expiry=self.next_expiry)
                    self.results_next[label][center] = res
                    if res.is_valid and res.scmp is not None:
                        self.churn_tracker.update_price(label, center, res.scmp)
                        self._update_and_check_scmp_peak(label, center, res.scmp)

            # Straddles
            for center in self.centers:
                self.straddles_current[center] = calculate_straddle(center, self.quotes_map, expiry=self.current_expiry)

    def get_strategy_result(self, center: float, gap: int, wing: int, expiry: str = "current") -> Tuple[ComboResult, str, int]:
        """
        Thread-safe lookup/computation of a 6-leg butterfly strategy plus expiry label & lot size.
        """
        with self._lock:
            is_nxt = (expiry in ("next", "nxt"))
            exp_tag = self.next_expiry if is_nxt else self.current_expiry
            exp_date = self.next_expiry_date if is_nxt else self.current_expiry_date
            results_dict = self.results_next if is_nxt else self.results_current
            combos_list = self.combos_next if is_nxt else self.combos_current

            res = None
            for (g, w, lbl) in combos_list:
                if g == gap and w == wing:
                    res = results_dict.get(lbl, {}).get(center)
                    break

            if not res:
                res = generate_6leg_butterfly(center, gap, wing, self.quotes_map, expiry=exp_tag)

            return res, exp_date, self.lot_size

    def to_table_data(self, section: str = "current") -> List[Dict[str, Any]]:
        with self._lock:
            rows = []
            combos = self.combos_current if section == "current" else self.combos_next
            results = self.results_current if section == "current" else self.results_next

            for center in self.centers:
                is_atm = (center == self.atm)
                row: Dict[str, Any] = {
                    "Strike": center,
                    "is_atm": is_atm,
                    "offset_from_atm": int((center - self.atm) / self.step)
                }
                for _, _, label in combos:
                    res = results.get(label, {}).get(center)
                    ext = self.scmp_extremes.get((label, center), {})
                    c_combo_stats = self.churn_tracker.stats.get((label, center))
                    target = self._get_sell_target(label)
                    target_label = f"{int(target[0])}/{int(target[1])}" if target else None
                    if res and res.is_valid:
                        is_sell = bool(is_atm and target is not None and res.scmp is not None and res.scmp >= target[0])
                        row[f"{label}_BCmp"] = res.bcmp
                        row[f"{label}_SCmp"] = res.scmp
                        row[f"{label}_SCmp_Peak"] = is_sell
                        row[f"{label}_SCmp_Max"] = round(ext.get("max", 0.0), 2)
                        row[f"{label}_SCmp_Min"] = round(ext.get("min", 0.0), 2)
                        if target_label:
                            row[f"{label}_Sell_Target"] = target_label
                    else:
                        row[f"{label}_BCmp"] = "-"
                        row[f"{label}_SCmp"] = "-"
                        row[f"{label}_SCmp_Peak"] = False
                        if target_label:
                            row[f"{label}_Sell_Target"] = target_label

                    if c_combo_stats and (c_combo_stats.churn_count > 0 or c_combo_stats.min_price < float("inf")):
                        row[f"{label}_churn_count"] = c_combo_stats.churn_count
                        row[f"{label}_churn_min"] = round(c_combo_stats.min_price, 2)
                        row[f"{label}_churn_max"] = round(c_combo_stats.max_price, 2)
                        row[f"{label}_churn_range"] = c_combo_stats.price_range
                        row[f"{label}_churn_phase"] = c_combo_stats.current_phase
                    else:
                        row[f"{label}_churn_count"] = 0
                        row[f"{label}_churn_min"] = 0.0
                        row[f"{label}_churn_max"] = 0.0
                        row[f"{label}_churn_range"] = 0.0
                        row[f"{label}_churn_phase"] = "INITIALIZING"

                if section == "current":
                    strd = self.straddles_current.get(center, {})
                    row["Straddle"] = strd.get("straddle", "-")
                    row["1-2"] = strd.get("ratio_1_2", "-")

                # Default fallback churn stats (500/200 for current, combos_next[0] for next)
                default_combo = "500/200" if section == "current" else (self.combos_next[0][2] if self.combos_next else "1000/300 Nxt")
                c_stats = self.churn_tracker.stats.get((default_combo, center))
                if c_stats and (c_stats.churn_count > 0 or c_stats.min_price < float("inf")):
                    row["churn_count"] = c_stats.churn_count
                    row["churn_min"] = round(c_stats.min_price, 2)
                    row["churn_max"] = round(c_stats.max_price, 2)
                    row["churn_range"] = c_stats.price_range
                    row["churn_phase"] = c_stats.current_phase
                    row["churn_armed"] = c_stats.armed_from_high
                    row["churn_avg_pts"] = c_stats.avg_points
                else:
                    row["churn_count"] = 0
                    row["churn_min"] = 0.0
                    row["churn_max"] = 0.0
                    row["churn_range"] = 0.0
                    row["churn_phase"] = "INITIALIZING"
                    row["churn_armed"] = False
                    row["churn_avg_pts"] = 0.0

                rows.append(row)
            return rows
