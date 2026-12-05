"""
Quick test script to verify Upstox Access Token and REST API connectivity.
Uses direct REST requests (does not require upstox-python-sdk).
"""
import os
from dotenv import load_dotenv
from feed.upstox_feed import UpstoxMarketFeed, UpstoxTokenExpiredError, verify_upstox_token

load_dotenv()

access_token = (os.getenv("UPSTOX_ANALYTICS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN") or "").strip()


def test_connection():
    if not access_token:
        print("Neither UPSTOX_ANALYTICS_TOKEN nor UPSTOX_ACCESS_TOKEN is set in .env.")
        return False

    print(f"Testing Upstox token: {access_token[:12]}...{access_token[-8:]}")

    # 1. Verify User Profile
    try:
        user_name = verify_upstox_token(access_token, use_cache=False)
        print(f"Successfully authenticated as: {user_name}")
    except UpstoxTokenExpiredError as e:
        print(f"Token expired/unauthorized: {e}")
        return False
    except Exception as e:
        print(f"Profile API error: {e}")
        return False

    # 2. Fetch live/closing NIFTY 50 Spot via REST LTP endpoint
    feed = UpstoxMarketFeed(access_token=access_token)
    try:
        spot = feed._fetch_spot_rest()
        print(f"Live NIFTY 50 Spot Price from Upstox: {spot}")
    except Exception as e:
        print(f"Market Quote API error: {e}")
        return False

    return True


if __name__ == "__main__":
    test_connection()
