"""Offline tests never read or write the connected market-data cache or hit live providers."""
import os
os.environ['MARKET_CACHE_ENABLED'] = 'false'
os.environ['MARKET_PROVIDERS_ENABLED'] = 'false'
