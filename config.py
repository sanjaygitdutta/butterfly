"""
Configuration settings for Butterfly Pricing Engine.
"""
import os
from dataclasses import dataclass, field
from typing import Dict, List, Tuple
from dotenv import load_dotenv

load_dotenv()

@dataclass
class UpstoxConfig:
    api_key: str = os.getenv("UPSTOX_API_KEY", "")
    api_secret: str = os.getenv("UPSTOX_API_SECRET", "")
    redirect_uri: str = os.getenv("UPSTOX_REDIRECT_URI", "http://localhost:8000/callback")
    analytics_token: str = os.getenv("UPSTOX_ANALYTICS_TOKEN", "")
    access_token: str = os.getenv("UPSTOX_ACCESS_TOKEN", "")

    @property
    def best_token(self) -> str:
        """Prefers the 1-year Analytics Token, falling back to daily OAuth access_token."""
        return (os.getenv("UPSTOX_ANALYTICS_TOKEN") or self.analytics_token or os.getenv("UPSTOX_ACCESS_TOKEN") or self.access_token).strip()

@dataclass
class EngineConfig:
    symbol: str = "NIFTY"
    strike_step: int = 50
    strikes_above_below: int = 10
    default_lot_size: int = 65
    default_spot: float = 25299.0
    app_passcode: str = os.getenv("APP_PASSCODE", "6262")
    
    # Strategy Combos: Tuple of (Gap, Wing, Label)
    combos_current: List[Tuple[int, int, str]] = field(default_factory=lambda: [
        (1200, 400, "1200/400"),
        (1000, 500, "1000/500"),
        (1000, 400, "1000/400"),
        (1000, 300, "1000/300"),
        (900, 400, "900/400"),
        (900, 300, "900/300"),
        (800, 300, "800/300"),
        (700, 300, "700/300"),
        (700, 200, "700/200"),
        (600, 300, "600/300"),
        (600, 200, "600/200"),
        (500, 200, "500/200"),
        (400, 200, "400/200"),
        (400, 150, "400/150"),
    ])
    
    combos_next: List[Tuple[int, int, str]] = field(default_factory=lambda: [
        (1500, 600, "1500/600 nxt"),
        (1500, 500, "1500/500 nxt"),
        (1500, 400, "1500/400 nxt"),
        (1400, 600, "1400/600 nxt"),
        (1400, 500, "1400/500 nxt"),
        (1400, 400, "1400/400 nxt"),
        (1300, 600, "1300/600 nxt"),
        (1300, 500, "1300/500 nxt"),
        (1300, 400, "1300/400 nxt"),
        (1200, 600, "1200/600 nxt"),
        (1200, 500, "1200/500 nxt"),
        (1200, 400, "1200/400 nxt"),
        (1200, 300, "1200/300 nxt"),
        (1100, 600, "1100/600 nxt"),
        (1100, 500, "1100/500 nxt"),
        (1100, 400, "1100/400 nxt"),
        (1100, 300, "1100/300 nxt"),
        (1000, 600, "1000/600 nxt"),
        (1000, 500, "1000/500 nxt"),
        (1000, 400, "1000/400 nxt"),
        (1000, 300, "1000/300 nxt"),
        (900, 600, "900/600 nxt"),
        (900, 500, "900/500 nxt"),
        (900, 400, "900/400 nxt"),
        (900, 300, "900/300 nxt"),
        (800, 300, "800/300 nxt"),
        (700, 300, "700/300 nxt"),
        (400, 200, "400/200 nxt"),
    ])

    # ATM-only Sell Signal target levels: base_combo -> (min_trigger, high_target)
    # Generates a SELL signal ONLY at the ATM strike when SCmp >= min_trigger.
    sell_signal_targets: Dict[str, Tuple[float, float]] = field(default_factory=lambda: {
        "700/300": (125.0, 126.0),
        "900/300": (99.0, 100.0),
        "1200/400": (130.0, 131.0),
        "900/400": (174.0, 175.0),
        "800/300": (108.0, 109.0),
        "1000/300": (90.0, 91.0),
        "1500/500": (244.0, 245.0),
    })

upstox_config = UpstoxConfig()
engine_config = EngineConfig()
